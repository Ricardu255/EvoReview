"""A lost submit response must not invalidate a consumer or a different round."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_f02_execution_ownership import DIFF, ISSUE_URL, TENANT, TaggedClient, make_service


class SubmissionFailureTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "reviews.db"
        self.sender, self.queue, _ = make_service(self.db, TaggedClient("P"))
        self.addCleanup(self.sender.close)
        self.worker, self.next_queue, self.obs = make_service(self.db, TaggedClient("B"))
        self.addCleanup(self.worker.close)
        self.store = self.worker.store

    def enqueue(self):
        return self.sender.enqueue_review(
            "org/a", DIFF, 1, tenant_id=TENANT, github_issue_url=ISSUE_URL,
        )

    def interrupt(self, after_submit, resume=None):
        """Run a consumer action before the sender sees a lost response."""
        observed = {}
        error = TimeoutError("submit response lost")

        def submit(payload, message_id):
            tid = payload["task_id"]
            self.assertEqual(payload.get("resume_id") or tid, message_id)
            after_submit(payload)
            observed.update(self.store.get(tid, TENANT))
            raise error

        with patch.object(self.queue, "submit", side_effect=submit):
            with self.assertRaises(TimeoutError) as raised:
                if resume:
                    self.sender.resume_task(resume, TENANT, additional_tokens=64000)
                else:
                    self.enqueue()
        self.assertIs(raised.exception, error)
        return observed, self.store.get(observed["id"], TENANT)

    def pause(self, payload):
        limited, _, _ = make_service(self.db, TaggedClient("L"), review_task_token_budget=1)
        self.addCleanup(limited.close)
        limited._process_queued(payload)
        task = self.store.get(payload["task_id"], TENANT)
        self.assertEqual("PAUSED_BUDGET", task["state"])

    def test_late_error_keeps_success_and_history(self):
        before, after = self.interrupt(self.worker._process_queued)
        self.assertEqual("SUCCESS", before["state"])
        self.assertIsNotNone(before["report"])
        self.assertEqual(1, len(self.obs.comments))
        self.assertEqual(before["state"], after["state"])
        self.assertEqual(before, after)

    def test_late_resume_error_keeps_success_and_budget(self):
        task = self.enqueue()
        self.pause(self.queue.messages[-1]["payload"])
        before, after = self.interrupt(self.worker._process_queued, task["task_id"])
        self.assertEqual("SUCCESS", before["state"])
        self.assertEqual(64000, before["input"]["additional_budget_tokens"])
        self.assertEqual(1, len(self.obs.comments))
        self.assertEqual(before["state"], after["state"])
        self.assertEqual(before, after)

    def test_late_error_keeps_budget_pause(self):
        before, after = self.interrupt(self.pause)
        self.assertEqual("PAUSED_BUDGET", before["state"])
        self.assertEqual(before["state"], after["state"])
        self.assertEqual(before, after)

    def test_late_error_keeps_cancelled_task(self):
        def cancel(payload):
            self.assertTrue(self.worker.cancel_task(payload["task_id"], TENANT))
            self.worker._process_queued(payload)

        before, after = self.interrupt(cancel)
        self.assertEqual("CANCELLED", before["state"])
        self.assertEqual([], self.worker.chat_client.calls)
        self.assertEqual(before["state"], after["state"])
        self.assertEqual(before, after)

    def test_late_error_cannot_fail_claimed_pending_task(self):
        def claim(payload):
            result = self.store.claim_execution(
                payload["task_id"], TENANT, "consumer", expected_resume_id="",
                generation=1, epoch=0,
            )
            self.assertEqual("claimed", result.status)

        before, after = self.interrupt(claim)
        self.assertEqual("PENDING", before["state"])
        self.assertTrue(self.store.execution_owned(before["id"], "consumer"))
        self.assertEqual(before["state"], after["state"])
        self.assertEqual(before, after)

    def test_late_error_cannot_fail_unclaimed_next_round(self):
        def resume(payload):
            self.pause(payload)
            self.worker.resume_task(payload["task_id"], TENANT, 64000)

        before, after = self.interrupt(resume)
        self.assertEqual("PENDING", before["state"])
        self.assertTrue(self.store.execution_owned(before["id"], None))
        self.assertEqual(self.next_queue.messages[-1]["message_id"], before["input"]["resume_id"])
        self.assertEqual(before["state"], after["state"])
        self.assertEqual(before, after)

    def test_late_error_keeps_worker_failure(self):
        def fail(payload):
            self.worker.chat_client.fail_role = "security"
            with self.assertRaisesRegex(RuntimeError, "model failure"):
                self.worker._process_queued(payload)

        before, after = self.interrupt(fail)
        self.assertEqual("FAILED", before["state"])
        self.assertEqual("model failure", before["error"])
        self.assertEqual(before["error"], after["error"])
        self.assertEqual(before, after)

    def test_timeout_before_claim_leaves_history_but_no_error_on_success(self):
        messages = []
        _, failed = self.interrupt(messages.append)
        self.assertEqual("FAILED", failed["state"])
        self.worker._process_queued(messages[0])
        after = self.store.get(failed["id"], TENANT)
        self.assertEqual("SUCCESS", after["state"])
        self.assertIsNone(after["error"])
        self.assertEqual(failed["trace"][0], after["trace"][0])
        self.assertEqual(1, len(self.obs.comments))

    def test_requested_cancel_wins_before_claim(self):
        def cancel(payload):
            self.assertTrue(self.worker.cancel_task(payload["task_id"], TENANT))

        before, after = self.interrupt(cancel)
        self.assertTrue(before["cancel_requested"])
        self.assertEqual("CANCELLED", after["state"])
        self.assertIsNone(after["error"])
        self.assertEqual(["CANCELLED"], [e["state"] for e in after["trace"]])

    def test_store_outage_does_not_mask_submission_error(self):
        with patch.object(self.sender.store, "record_submission_failure",
                          side_effect=RuntimeError("store unavailable")):
            with self.assertLogs("evoagent", level="ERROR") as logs:
                self.interrupt(lambda payload: None)
        self.assertIn("store unavailable", "\n".join(logs.output))

    def test_failed_current_submission_can_be_resumed(self):
        before, after = self.interrupt(lambda payload: None)
        self.assertEqual("PENDING", before["state"])
        self.assertEqual("FAILED", after["state"])
        self.assertEqual("submit response lost", after["error"])
        self.assertEqual(["FAILED"], [e["state"] for e in after["trace"]])
        result = self.worker.resume_task(before["id"], TENANT)
        self.assertTrue(result["resumed"])
        self.assertEqual(1, len(self.next_queue.messages))

    def test_failed_current_resume_can_be_retried(self):
        tid = self.enqueue()["task_id"]
        self.pause(self.queue.messages[-1]["payload"])
        before, after = self.interrupt(lambda payload: None, tid)
        self.assertEqual("PENDING", before["state"])
        self.assertEqual("FAILED", after["state"])
        self.assertEqual(before["input"]["resume_id"], after["input"]["resume_id"])
        self.assertEqual("submit response lost", after["error"])
        self.assertEqual(1, sum(e["state"] == "FAILED" for e in after["trace"]))
        self.assertTrue(self.worker.resume_task(tid, TENANT)["resumed"])
        self.assertNotEqual(after["input"]["resume_id"], self.next_queue.messages[-1]["message_id"])
