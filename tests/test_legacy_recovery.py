import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evoagent.errors import ExecutionOwnershipLost, TaskCancelled
from evoagent.domain.models import TaskState, TraceEvent
from evoagent.time_utils import utc_now
from test_f02_execution_ownership import (
    DIFF, ISSUE_URL, TENANT, TaggedClient, enqueue, make_service,
)


class LegacyRecoveryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "tasks.db"
        self.app, self.queue, _ = self.service(False)

    def service(self, batched=True):
        app, queue, obs = make_service(
            self.path, TaggedClient("clock"), review_batching_enabled=batched,
        )
        self.addCleanup(app.close)
        return app, queue, obs

    def recover(self, app):
        with patch("evoagent.service.Timer"):
            app._recover_local_tasks()

    def test_unmarked_queue_task_restarts_in_place_and_fences_previous_owner(self):
        tid, _ = enqueue(self.app, self.queue)
        store = self.app.store
        store.claim_execution(tid, TENANT, "old", expected_resume_id="")
        store.transition(tid, TraceEvent(1, TaskState.EXECUTING, "working", utc_now()),
                         execution_token="old")
        before = store.get_tenant_usage(TENANT, utc_now()[:10])["reviews"]
        self.app.close()

        app, queue, obs = self.service()
        self.recover(app)
        self.assertEqual(1, len(queue.messages))
        message = queue.messages[0]
        self.assertEqual(tid, message["message_id"])
        self.assertEqual(TENANT, message["payload"]["tenant_id"])
        self.assertEqual(ISSUE_URL, message["payload"]["github_issue_url"])
        with patch.object(app._reviews_app.execution, "batch_runner") as batch:
            app._process_queued(message["payload"])
            calls = list(app.chat_client.calls)
            app._process_queued(message["payload"])
            batch.assert_not_called()
        self.assertEqual(calls, app.chat_client.calls)
        self.assertEqual("SUCCESS", app.store.get(tid, TENANT)["state"])
        self.assertEqual(1, len(obs.comments))
        self.assertEqual(before, app.store.get_tenant_usage(TENANT, utc_now()[:10])["reviews"])
        with self.assertRaises(ExecutionOwnershipLost):
            store.save_checkpoint(tid, "late", {}, execution_token="old")

    def test_explicit_resume_keeps_its_delivery_id_on_restart(self):
        tid, _ = enqueue(self.app, self.queue)
        self.app.store.transition(tid, TraceEvent(1, TaskState.FAILED, "failed", utc_now()))
        self.app.resume_task(tid, TENANT)
        resume_id = self.queue.messages[-1]["message_id"]
        self.assertNotEqual(tid, resume_id)
        self.app.close()
        app, queue, _ = self.service()
        self.recover(app)
        self.assertEqual([resume_id], [m["message_id"] for m in queue.messages])
        self.assertEqual(resume_id, queue.messages[0]["payload"]["resume_id"])

    def test_cancelled_draft_does_not_publish_on_recovery(self):
        tid, payload = enqueue(self.app, self.queue)
        with patch.object(self.app.store, "succeed", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.app._process_queued(payload)
        self.assertEqual("completed", self.app.store.load_checkpoints(tid)["reviewing"]["status"])
        self.app.close()
        app, queue, obs = self.service()
        self.recover(app)
        self.assertEqual(1, len(queue.messages))
        app.store.request_cancel(tid, TENANT)
        with self.assertRaises(TaskCancelled):
            app._process_queued(queue.messages[0]["payload"])
        self.assertEqual("CANCELLED", app.store.get(tid, TENANT)["state"])
        self.assertEqual([], app.chat_client.calls)
        self.assertEqual([], obs.comments)

    def test_ineligible_tasks_do_not_start_a_review(self):
        store = self.app.store
        for values in (
            {"source": "shadow"}, {"primary_task_id": "primary"},
            {"diff_pending": True}, {"review_engine": "unknown"},
        ):
            tid, _ = enqueue(self.app, self.queue)
            store.update_task_input(tid, values)
        complete, _ = enqueue(self.app, self.queue)
        changed, _ = enqueue(self.app, self.queue)
        store.save_task_payload(changed, DIFF + "+different\n")
        # Persist metadata without a diff to model a partial write.
        store.create("incomplete", "org/a", 1, store.get(complete)["input"], TENANT)
        self.queue.messages.clear()
        self.recover(self.app)
        self.assertEqual([complete], [m["message_id"] for m in self.queue.messages])

    def test_cancelled_success_failed_paused_tasks_are_not_queued(self):
        q = self.app.queue
        states = [TaskState.CANCELLED, TaskState.SUCCESS,
                  TaskState.FAILED, TaskState.PAUSED_BUDGET]
        ids = [enqueue(self.app, q)[0] for _ in states]
        q.messages.clear()
        for tid, state in zip(ids, states):
            self.app.store.transition(
                tid, TraceEvent(1, state, state.value, utc_now()))
        self.recover(self.app)
        self.assertEqual([], q.messages)
        for tid, state in zip(ids, states):
            self.assertEqual(state.value, self.app.store.get(tid)["state"])

    def test_unmarked_pending_synchronous_task_is_not_queued(self):
        q = self.app.queue
        tid = self.app._create_task("org/a", DIFF, 1, "api", TENANT)
        self.recover(self.app)
        self.assertEqual([], q.messages)
        self.assertEqual(TaskState.PENDING.value, self.app.store.get(tid)["state"])


if __name__ == "__main__":
    unittest.main()
