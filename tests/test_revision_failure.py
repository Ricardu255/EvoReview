import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from evoagent.agent.lead_session import CHECKPOINT_NAME
from test_f02_execution_ownership import TENANT, TaggedClient, enqueue, make_service

SECRET = "private provider detail"
WORKERS = {"security", "correctness-reliability"}


def _task(user):
    return json.loads(json.loads(user)["task"])


class RevisionClient(TaggedClient):
    def __init__(self, tag, requests=(), revision_failure_role="", failures=0, empty=()):
        super().__init__(tag)
        self.requests = list(requests)
        self.revision_failure_role = revision_failure_role
        self.failures = failures
        self.empty = set(empty)
        self.attempts = []
        self.revisions = []
        self.phases = []

    def complete_json(self, role, system, user, ledger=None, max_tokens=None):
        if role == "lead":
            task = _task(user)
            self.phases.append(task["phase"])
            result = super().complete_json(role, system, user, ledger, max_tokens)
            if task["phase"] == "delegate":
                result["risk_level"] = "high"
            if task["phase"] == "assess-workers" and self.requests:
                result["revision_requests"] = self.requests
            return result
        revision = False
        if role in WORKERS:
            assignment = _task(user).get("lead_assignment") or {}
            revision = assignment.get("revision_round") == 1
            self.attempts.append((role, assignment.get("assignment_id"), revision))
        result = super().complete_json(role, system, user, ledger, max_tokens)
        if revision:
            self.revisions.append(role)
            if role == self.revision_failure_role and (
                self.failures is None or self.failures > 0
            ):
                if self.failures is not None:
                    self.failures -= 1
                raise RuntimeError(SECRET)
            if role in self.empty:
                result = dict(result)
                result["findings"] = []
        return result


class RevisionFailureTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "tasks.db"

    def service(self, client):
        app, queue, obs = make_service(self.db, client, review_batching_enabled=False)
        self.addCleanup(app.close)
        return app, queue, obs

    def test_persistent_revision_failure_blocks_publication_and_resumes(self):
        request = {
            "assignment_id": "security-1", "guidance": "Re-check authorization.",
            "required_evidence": ["Show the authorization check."],
        }
        client = RevisionClient(
            "original", [request], revision_failure_role="security", failures=None
        )
        app, queue, obs = self.service(client)
        tid, payload = enqueue(app, queue)
        with self.assertRaisesRegex(RuntimeError, "security"):
            app._process_queued(payload)
        self.assertEqual(3, client.revisions.count("security"))
        row = app.store.get(tid, TENANT)
        self.assertEqual("FAILED", row["state"])
        self.assertNotIn(SECRET, row["error"])
        self.assertFalse(row.get("report"))
        self.assertEqual([], obs.comments)
        self.assertEqual(0, client.calls.count("critic"))
        self.assertNotIn("finalize", client.phases)
        checkpoints = app.store.load_checkpoints(tid)
        results = checkpoints[CHECKPOINT_NAME]["state"]["session"]["worker_results"]
        self.assertEqual("completed", results["security-1"]["status"])
        self.assertEqual("fresh-original", results["security-1"]["findings"][0]["title"])
        failures = app.store.list_task_failure_cases(tid, TENANT)
        self.assertNotIn(SECRET, repr(failures))
        self.assertNotIn(SECRET, repr(checkpoints))
        app.close()

        healthy = RevisionClient("healthy")
        resumed, queue, obs = self.service(healthy)
        resumed.resume_task(tid, TENANT)
        resumed._process_queued(queue.messages[-1]["payload"])
        row = resumed.store.get(tid, TENANT)
        self.assertEqual("SUCCESS", row["state"])
        self.assertEqual(["fresh-healthy"], [x["title"] for x in row["report"]["findings"]])
        self.assertEqual([("security", "security-1", True)], healthy.attempts)
        self.assertEqual(["finalize"], healthy.phases)
        self.assertCountEqual(["security", "critic", "lead"], healthy.calls)
        self.assertEqual(1, len(obs.comments))

    def test_old_failed_revision_cannot_reuse_a_clean_draft(self):
        request = {"assignment_id": "security-1", "guidance": "Re-check authorization."}
        client = RevisionClient("old", [request], empty={"security"})
        app, queue, obs = self.service(client)
        tid, payload = enqueue(app, queue)
        with patch.object(app.store, "succeed", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                app._process_queued(payload)
        checkpoints = app.store.load_checkpoints(tid)
        self.assertEqual("completed", checkpoints["reviewing"]["status"])
        self.assertEqual([], obs.comments)

        # Older versions promoted a failed revision over the original result
        # and saved an empty report. Neither output is safe to reuse.
        state = checkpoints[CHECKPOINT_NAME]["state"]
        saved = state["session"]
        saved["worker_results"]["security-1"].update(status="failed", error="offline")
        saved["revision_results"]["1:security-1"].update(status="failed", error="offline")
        app.store.save_checkpoint(tid, CHECKPOINT_NAME, state)
        app.close()

        healthy = RevisionClient("recovered")
        resumed, _, obs = self.service(healthy)
        resumed._process_queued(payload)
        task = resumed.store.get(tid, TENANT)
        self.assertEqual("SUCCESS", task["state"])
        self.assertEqual(["fresh-recovered"], [x["title"] for x in task["report"]["findings"]])
        self.assertEqual(
            [("security", "security-1", False), ("security", "security-1", True)],
            healthy.attempts,
        )
        self.assertEqual(["finalize"], healthy.phases)
        self.assertEqual(1, len(obs.comments))

    def test_transient_dual_revision_retries_only_incomplete_work(self):
        base = {"guidance": "Re-check the finding.", "required_evidence": ["Show the code."]}
        requests = [
            {**base, "assignment_id": "security-1"},
            {**base, "assignment_id": "reliability-1"},
        ]
        client = RevisionClient(
            "original", requests, revision_failure_role="correctness-reliability",
            failures=1, empty={"security"},
        )
        app, queue, obs = self.service(client)
        tid, payload = enqueue(app, queue)
        app._process_queued(payload)
        self.assertCountEqual(
            client.revisions,
            ["security", "correctness-reliability", "correctness-reliability"],
        )
        self.assertCountEqual(
            client.attempts,
            [
                ("security", "security-1", False),
                ("correctness-reliability", "reliability-1", False),
                ("security", "security-1", True),
                ("correctness-reliability", "reliability-1", True),
                ("correctness-reliability", "reliability-1", True),
            ],
        )
        self.assertCountEqual(
            ["delegate", "assess-workers", "finalize"], client.phases
        )
        self.assertEqual(1, client.calls.count("critic"))
        row = app.store.get(tid, TENANT)
        self.assertEqual("SUCCESS", row["state"])
        self.assertEqual([], row["report"]["findings"])
        self.assertEqual(1, len(obs.comments))


if __name__ == "__main__":
    unittest.main()
