"""Single-pass reviews require every initial worker before finalization."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from evoagent.agent.lead_session import CHECKPOINT_NAME
from evoagent.agent.runtime import RuntimeBudgetExceeded, RuntimeCancelled
from test_f02_execution_ownership import DIFF, TENANT, TaggedClient, enqueue, make_service


class WorkerClient(TaggedClient):
    def __init__(self, fail_role="security", high=False):
        super().__init__("restored", fail_role=fail_role, error="private provider detail")
        self.high = high
        self.phases = []

    def complete_json(self, role, system, user, ledger=None, max_tokens=None):
        if role == "lead":
            self.phases.append(json.loads(json.loads(user)["task"])["phase"])
        result = super().complete_json(role, system, user, ledger, max_tokens)
        if role == "lead" and "delegations" in result and self.high:
            result["risk_level"] = "high"
        return result


class InitialWorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "tasks.db"

    def service(self, client, batched=False):
        app, queue, obs = make_service(self.db, client, review_batching_enabled=batched)
        self.addCleanup(app.close)
        return app, queue, obs

    def test_permanent_outage_cannot_produce_a_clean_report(self):
        client = WorkerClient()
        app, _, _ = self.service(client)
        with self.assertRaisesRegex(RuntimeError, "security"):
            app.create_review("org/a", DIFF, tenant_id=TENANT)
        task, = app.store.list_tasks(tenant_id=TENANT)
        row = app.store.get(task["id"], TENANT)
        self.assertEqual("FAILED", row["state"])
        self.assertFalse(row.get("report"))
        self.assertNotIn(client.error, row["error"])
        self.assertEqual(["delegate"], client.phases)
        self.assertNotIn("critic", client.calls)
        self.assertEqual(3, client.calls.count("security"))
        self.assertEqual(1, client.calls.count("correctness-reliability"))
        checkpoints = app.store.load_checkpoints(task["id"])
        self.assertEqual("failed", checkpoints["executing"]["status"])
        self.assertNotIn("reviewing", checkpoints)
        session = checkpoints[CHECKPOINT_NAME]["state"]["session"]
        self.assertEqual("failed", session["worker_results"]["security-1"]["status"])
        self.assertEqual("completed", session["worker_results"]["reliability-1"]["status"])

    def test_high_risk_failure_stops_before_assessment_and_publication(self):
        client = WorkerClient("correctness-reliability", high=True)
        app, queue, obs = self.service(client)
        tid, payload = enqueue(app, queue)
        with self.assertRaisesRegex(RuntimeError, "correctness-reliability"):
            app._process_queued(payload)
        self.assertEqual("FAILED", app.store.get(tid, TENANT)["state"])
        self.assertEqual([], obs.comments)
        self.assertEqual(["delegate"], client.phases)
        results = app.store.load_checkpoints(tid)[CHECKPOINT_NAME]["state"]["session"]["worker_results"]
        self.assertEqual("SEC-AUTHORIZATION", results["security-1"]["findings"][0]["rule_id"])

    def test_transient_worker_error_retries_only_the_missing_work(self):
        client = WorkerClient("")
        app, _, _ = self.service(client)
        original = client.complete_json
        security = []

        def transient(role, *args, **kwargs):
            if role == "security":
                security.append(role)
                if len(security) == 1:
                    raise TimeoutError("first attempt")
            return original(role, *args, **kwargs)

        with patch.object(client, "complete_json", side_effect=transient):
            result = app.create_review("org/a", DIFF, tenant_id=TENANT)
        self.assertEqual("SUCCESS", result["state"])
        self.assertEqual(["security", "security"], security)
        self.assertEqual(1, client.calls.count("correctness-reliability"))
        self.assertEqual(["delegate", "finalize"], client.phases)
        self.assertEqual(["SEC-AUTHORIZATION"], [x["rule_id"] for x in result["report"]["findings"]])

    def test_failed_task_resumes_with_the_original_engine_and_completed_sibling(self):
        first, queue, obs = self.service(WorkerClient())
        tid, payload = enqueue(first, queue)
        with self.assertRaises(RuntimeError):
            first._process_queued(payload)
        self.assertEqual([], obs.comments)
        first.close()

        client = WorkerClient("")
        app, queue, obs = self.service(client, batched=True)
        app.resume_task(tid, TENANT)
        app._process_queued(queue.messages[-1]["payload"])
        row = app.store.get(tid, TENANT)
        self.assertEqual("SUCCESS", row["state"])
        self.assertEqual(["finalize"], client.phases)
        self.assertNotIn("correctness-reliability", client.calls)
        self.assertEqual(1, client.calls.count("security"))
        self.assertEqual(["SEC-AUTHORIZATION"], [x["rule_id"] for x in row["report"]["findings"]])
        self.assertEqual(1, len(obs.comments))

    def test_old_failed_result_invalidates_stale_decisions_and_node_outputs(self):
        client = WorkerClient("")
        app, queue, obs = self.service(client)
        tid, payload = enqueue(app, queue)
        # A pre-upgrade process could checkpoint an empty report before
        # committing SUCCESS. Simulate a crash at that boundary.
        original = client.complete_json

        def empty(role, *args, **kwargs):
            if role == "security":
                return {"action": "final", "findings": []}
            return original(role, *args, **kwargs)

        with patch.object(client, "complete_json", side_effect=empty), \
                patch.object(app.store, "succeed", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                app._process_queued(payload)
        checkpoints = app.store.load_checkpoints(tid)
        self.assertEqual("completed", checkpoints["reviewing"]["status"])
        state = checkpoints[CHECKPOINT_NAME]["state"]
        state["session"]["worker_results"]["security-1"].update(status="failed", error="offline")
        app.store.save_checkpoint(tid, CHECKPOINT_NAME, state)
        client.calls.clear()
        client.phases.clear()
        app._process_queued(payload)
        row = app.store.get(tid, TENANT)
        self.assertEqual(["SEC-AUTHORIZATION"], [x["rule_id"] for x in row["report"]["findings"]])
        self.assertEqual(["finalize"], client.phases)
        self.assertEqual(1, client.calls.count("security"))
        self.assertNotIn("correctness-reliability", client.calls)
        self.assertEqual(1, len(obs.comments))

    def test_worker_cancellation_remains_cancellation(self):
        client = WorkerClient("")
        app, _, _ = self.service(client)
        original = client.complete_json

        def cancel(role, *args, **kwargs):
            if role == "security":
                raise RuntimeCancelled()
            return original(role, *args, **kwargs)

        with patch.object(client, "complete_json", side_effect=cancel):
            with self.assertRaises(RuntimeCancelled):
                app.create_review("org/a", DIFF, tenant_id=TENANT)
        row, = app.store.list_tasks(tenant_id=TENANT)
        self.assertEqual("CANCELLED", row["state"])

    def test_budget_error_does_not_restart_the_worker(self):
        client = WorkerClient("")
        app, _, _ = self.service(client)
        original = client.complete_json
        calls = []

        def exhausted(role, *args, **kwargs):
            if role == "security":
                calls.append(role)
                raise RuntimeBudgetExceeded("role limit")
            return original(role, *args, **kwargs)

        with patch.object(client, "complete_json", side_effect=exhausted):
            with self.assertRaises(RuntimeBudgetExceeded):
                app.create_review("org/a", DIFF, tenant_id=TENANT)
        self.assertEqual(["security"], calls)

    def test_invalid_response_blocks_retry_even_if_another_worker_fails(self):
        client = WorkerClient("correctness-reliability")
        app, _, _ = self.service(client)
        original = client.complete_json
        calls = []

        def invalid(role, *args, **kwargs):
            if role == "security":
                calls.append(role)
                return {"action": "invalid", "detail": client.error}
            return original(role, *args, **kwargs)

        with patch.object(client, "complete_json", side_effect=invalid):
            with self.assertRaisesRegex(ValueError, "security"):
                app.create_review("org/a", DIFF, tenant_id=TENANT)
        self.assertEqual(["security"], calls)
        self.assertEqual(1, client.calls.count("correctness-reliability"))
        task, = app.store.list_tasks(tenant_id=TENANT)
        self.assertEqual("FAILED", task["state"])
        self.assertNotIn(client.error, app.store.get(task["id"], TENANT)["error"])

    def test_batched_review_still_reports_worker_failure(self):
        app, queue, obs = self.service(WorkerClient(), batched=True)
        tid, payload = enqueue(app, queue)
        with self.assertRaises(RuntimeError):
            app._process_queued(payload)
        self.assertEqual("FAILED", app.store.get(tid, TENANT)["state"])
        self.assertEqual([], obs.comments)
