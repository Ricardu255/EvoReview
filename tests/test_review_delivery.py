"""Review handoff tests with real SQLite and a controlled queue boundary."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from evoagent.app.review_delivery import ReviewDeliveryRecovery
from test_f02_execution_ownership import DIFF, ISSUE_URL, TENANT, TaggedClient, make_service


class ReviewDeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app, self.queue, self.obs = make_service(Path(tmp.name) / "reviews.db", TaggedClient("A"))
        self.addCleanup(self.app.close)
        self.store = self.app.store
        self.queue.backend = "redis-streams"
        self.queue.coordination_ready = True
        self.recovery = ReviewDeliveryRecovery(self.store, self.queue, lambda: self.app.chat_client is not None)

    def expire(self):
        with self.store._transaction(write=True) as conn:
            conn.execute("UPDATE review_outbox SET due_at=0")

    def enqueue(self, key=""):
        return self.app.enqueue_review(
            "org/a", DIFF, 1, tenant_id=TENANT, github_issue_url=ISSUE_URL,
            installation_id=17, request_key_hash=key,
        )

    def interrupted(self, key=""):
        with patch.object(self.queue, "submit", side_effect=SystemExit) as submit:
            with self.assertRaises(SystemExit):
                self.enqueue(key)
        self.expire()
        return submit.call_args.kwargs["message_id"]

    def test_no_key_crash_and_redis_retry_preserve_target_and_quota(self):
        tid = self.interrupted()
        with patch.object(self.queue, "submit", side_effect=TimeoutError), self.assertLogs("evoagent", "ERROR"):
            self.recovery.dispatch_due()
        self.assertEqual("PENDING", self.store.get(tid)["state"])
        self.recovery.dispatch_due()
        self.assertEqual([], self.queue.messages)
        self.expire()
        self.recovery.dispatch_due()
        message, = self.queue.messages
        self.assertEqual(tid, message["message_id"])
        payload = message["payload"]
        self.assertEqual((ISSUE_URL, 17, TENANT), (
            payload["github_issue_url"], payload["installation_id"], payload["tenant_id"],
        ))
        self.app._process_queued(payload)
        self.assertEqual("SUCCESS", self.store.get(tid)["state"])
        self.assertEqual(1, self.app.quota.status(TENANT)["usage"]["reviews"])
        self.assertEqual(1, len(self.obs.comments))

    def test_key_retry_does_not_trigger_or_erase_background_delivery(self):
        tid = self.interrupted("key")
        self.assertEqual({"task_id": tid, "state": "PENDING", "replayed": True}, self.enqueue("key"))
        self.assertEqual([], self.queue.messages)
        self.recovery.dispatch_due()
        self.expire()
        self.recovery.dispatch_due()
        self.assertEqual([tid], [m["message_id"] for m in self.queue.messages])

    def test_recovery_waits_for_model_and_coordination(self):
        tid = self.interrupted()
        with patch.object(self.app, "chat_client", None):
            self.recovery.dispatch_due()
        with patch.object(self.queue, "coordination_ready", False):
            self.recovery.dispatch_due()
        self.assertEqual([], self.queue.messages)
        self.recovery.dispatch_due()
        self.assertEqual(tid, self.queue.messages[0]["message_id"])

    def test_lost_confirmation_and_worker_claim_retire_the_same_round(self):
        with patch.object(self.store, "confirm_review_delivery", side_effect=OSError), self.assertLogs("evoagent"):
            receipt = self.enqueue()
        message, = self.queue.messages
        self.assertEqual(receipt["task_id"], message["message_id"])
        self.app._process_queued(message["payload"])
        self.expire()
        self.recovery.dispatch_due()
        self.assertEqual(1, len(self.queue.messages))
        self.assertEqual(1, len(self.obs.comments))

    def test_cancellation_between_lease_and_submit_fences_late_message(self):
        tid = self.interrupted()
        submit = self.queue.submit

        def cancel_then_submit(payload, message_id):
            self.assertTrue(self.app.cancel_task(tid, TENANT))
            return submit(payload, message_id)

        with patch.object(self.queue, "submit", side_effect=cancel_then_submit):
            self.recovery.dispatch_due()
        self.app._process_queued(self.queue.messages[0]["payload"])
        self.assertEqual("CANCELLED", self.store.get(tid)["state"])
        self.assertEqual([], self.app.chat_client.calls)
        self.assertEqual([], self.obs.comments)

    def test_resume_crash_preserves_original_message_without_another_reservation(self):
        tid = self.interrupted()
        self.app.cancel_task(tid, TENANT)
        self.store.update_task_input(tid, {"head_sha": "abc", "diff_url": "example"})
        with patch.object(self.queue, "submit", side_effect=SystemExit) as submit:
            with self.assertRaises(SystemExit):
                self.app.resume_task(tid, TENANT, additional_tokens=400)
        self.expire()
        self.recovery.dispatch_due()
        message, = self.queue.messages
        self.assertEqual(submit.call_args.args[0], message["payload"])
        self.assertEqual(submit.call_args.kwargs["message_id"], message["message_id"])
        self.assertNotEqual(tid, message["message_id"])
        self.assertEqual(400, self.store.get(tid)["input"]["additional_budget_tokens"])
        self.assertEqual(2, self.app.quota.status(TENANT)["usage"]["reviews"])

    def test_slow_producer_error_cannot_fail_confirmed_background_submission(self):
        submit = self.queue.submit

        def timeout(payload, message_id):
            self.expire()
            with patch.object(self.queue, "submit", submit):
                self.recovery.dispatch_due()
            raise TimeoutError("late producer timeout")

        with patch.object(self.queue, "submit", side_effect=timeout):
            with self.assertRaisesRegex(TimeoutError, "late producer"):
                self.enqueue()
        message, = self.queue.messages
        tid = message["message_id"]
        self.assertEqual("PENDING", self.store.get(tid)["state"])
        self.app._process_queued(message["payload"])
        task = self.store.get(tid)
        self.assertEqual("SUCCESS", task["state"])
        self.assertNotIn("FAILED", [event["state"] for event in task["trace"]])

    def test_memory_and_deferred_tasks_do_not_create_redis_work(self):
        self.queue.backend = "memory-acked"
        self.enqueue("key")
        self.queue.backend = "redis-streams"
        self.app._reviews_app.lifecycle.create_deferred_task("org/a", 1, "github", TENANT, {})
        self.expire()
        self.assertEqual([], self.store.lease_review_deliveries())
