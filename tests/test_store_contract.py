"""One behavioural contract for every StoreProtocol backend.

The same ``StoreContract`` tests run against the SQLite store and — when
``EVOAGENT_TEST_DATABASE_URL`` points at a live PostgreSQL instance — against
``PostgresTaskStore``, so the two backends cannot drift apart silently.
Identifiers are randomised per run so the suite can be re-run against a
persistent PostgreSQL database.
"""
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from evoagent.domain.models import ReviewReport, TaskState, TraceEvent
from evoagent.errors import ExecutionOwnershipLost, QuotaExceeded, ReviewRequestConflict
from evoagent.adapters.stores.sqlite.store import TaskStore
from evoagent.time_utils import utc_now
from evoagent.ports.stores import StoreProtocol
from evoagent.ports.execution import CLAIMED, GENERATION_CONFLICT, STALE_EPOCH

DATABASE_URL = os.environ.get("EVOAGENT_TEST_DATABASE_URL", "")
EXPIRED = "2020-01-01T00:00:00+00:00"


def _uid() -> str:
    return uuid.uuid4().hex[:10]


def _trace(step: int, state: TaskState = TaskState.PLANNING) -> TraceEvent:
    return TraceEvent(step, state, "step %d" % step, utc_now())


def _report(repository: str = "demo/api") -> ReviewReport:
    return ReviewReport(
        repository=repository, pull_request=1, summary="ok", risk="low",
    )


def _memory(memory_id: str, **overrides) -> dict:
    value = {
        "id": memory_id, "tenant_id": "default", "repository": "demo/api",
        "task_id": "t1", "agent": "lead", "scope": "working",
        "kind": "observation", "content": "content", "keywords": ["alpha"],
        "metadata": {"key": "value"}, "importance": 0.5,
        "created_at": utc_now(), "expires_at": None,
    }
    value.update(overrides)
    return value


class StoreContract:
    """Behavioural contract shared by every store backend test-case."""

    def make_store(self):
        raise NotImplementedError

    def setUp(self):
        self.store = self.make_store()
        self.assertIsInstance(self.store, StoreProtocol)

    def test_task_list_filters_by_state_and_repository(self):
        run = _uid()
        self.store.create("filter-a-%s" % run, "org/a", 1, {}, "tenant-a")
        self.store.create("filter-b-%s" % run, "org/b", 1, {}, "tenant-a")
        self.store.transition(
            "filter-a-%s" % run, _trace(1, TaskState.EXECUTING),
        )
        states = {
            item["id"]: item["state"]
            for item in self.store.list_tasks(50, "tenant-a", state="EXECUTING")
        }
        self.assertEqual({"filter-a-%s" % run: "EXECUTING"}, states)
        repositories = {
            item["id"]
            for item in self.store.list_tasks(
                50, "tenant-a", repository="org/b",
            )
        }
        self.assertEqual({"filter-b-%s" % run}, repositories)

    def test_retention_uses_the_latest_terminal_event_and_a_strict_cutoff(self):
        cutoff = "2026-01-31T00:00:00+00:00"
        old = "2026-01-01T00:00:00+00:00"
        tasks = {}
        for state in (TaskState.SUCCESS, TaskState.FAILED, TaskState.CANCELLED):
            for when in (old, cutoff, "2026-01-31T00:00:00.000001+00:00"):
                task = _uid()
                with patch("evoagent.adapters.stores.shared.tasks.utc_now", return_value=old):
                    self.store.create(task, "org/repo", 1, {}, "tenant-a")
                self.store.save_task_payload(task, "diff")
                self.store.transition(task, TraceEvent(1, state, "finished", when))
                tasks[task] = when

        counts = self.store.purge_expired_task_data(cutoff)
        self.assertEqual(3, counts["tasks"])
        for task, when in tasks.items():
            with self.subTest(task=task, when=when):
                self.assertEqual(when == old, self.store.get_task_payload(task) is None)

    def test_retention_starts_over_after_resume_but_not_on_metadata_edits(self):
        resumed, edited = _uid(), _uid()
        with patch("evoagent.adapters.stores.shared.tasks.utc_now", return_value=EXPIRED):
            for task in (resumed, edited):
                self.store.create(task, "org/repo", 1, {}, "tenant-a")
                self.store.save_task_payload(task, "diff")
                self.store.fail(task, "old", TraceEvent(1, TaskState.FAILED, "old", EXPIRED))
        self.assertTrue(self.store.prepare_resume(resumed, "tenant-a", resume_id="again"))
        self.store.fail(resumed, "recent", TraceEvent(
            2, TaskState.FAILED, "recent", "2020-02-10T00:00:00+00:00",
        ))
        self.store.update_task_input(edited, {"extra": True})

        counts = self.store.purge_expired_task_data("2020-02-01T00:00:00+00:00")
        self.assertEqual(1, counts["tasks"])
        self.assertEqual("diff", self.store.get_task_payload(resumed))
        self.assertIsNone(self.store.get_task_payload(edited))

    def test_retention_keeps_legacy_tasks_without_a_matching_end_event(self):
        task = _uid()
        self.store.create(task, "org/repo", 1, {}, "tenant-a")
        self.store.save_task_payload(task, "diff")
        with self.store._transaction(write=True) as conn:
            conn.execute(self.store._sql(
                "UPDATE tasks SET state=? WHERE id=?"
            ), (TaskState.FAILED.value, task))
        counts = self.store.purge_expired_task_data("2999-01-01T00:00:00+00:00")
        self.assertEqual(0, counts["tasks"])
        self.assertEqual("diff", self.store.get_task_payload(task))

    def test_retention_advances_past_cleaned_tasks(self):
        checkpoint, message = _uid(), _uid()
        for task in (checkpoint, message):
            self.store.create(task, "org/repo", 1, {}, "tenant-a")
        self.store.save_checkpoint(checkpoint, "planning", {"ok": True})
        self.store.record_agent_message(message, {
            "sender": "lead", "recipient": "security", "kind": "assignment",
            "content": {"objective": "review"},
        })
        for task in (checkpoint, message):
            self.store.succeed(task, _report(), _trace(1, TaskState.SUCCESS))

        batches = [
            self.store.purge_expired_task_data("2999-01-01T00:00:00+00:00", limit=1)
            for _ in range(3)
        ]
        self.assertEqual([1, 1, 0], [batch["tasks"] for batch in batches])
        for table in ("checkpoints", "agent_messages"):
            self.assertEqual(1, sum(batch[table] for batch in batches))
        for task in (checkpoint, message):
            row = self.store.get(task, "tenant-a")
            self.assertEqual("SUCCESS", row["state"])
            self.assertIsNotNone(row["report"])
            self.assertEqual(1, len(row["trace"]))
            self.assertEqual([], row["collaboration"])
            self.assertEqual({}, self.store.load_checkpoints(task))

    def test_retention_skips_empty_terminal_and_keeps_active_tasks(self):
        empty = _uid()
        self.store.create(empty, "org/repo", 1, {}, "tenant-a")
        self.store.succeed(empty, _report(), _trace(1, TaskState.SUCCESS))
        active = []
        for state in (TaskState.EXECUTING, TaskState.PAUSED_BUDGET):
            task = _uid()
            active.append(task)
            self.store.create(task, "org/repo", 1, {}, "tenant-a")
            self.store.save_task_payload(task, "diff")
            self.store.save_checkpoint(task, "planning", {"ok": True})
            self.store.transition(task, _trace(1, state))

        counts = self.store.purge_expired_task_data("2999-01-01T00:00:00+00:00")
        self.assertEqual(0, counts["tasks"])
        for task in active:
            self.assertEqual("diff", self.store.get_task_payload(task))
            self.assertIn("planning", self.store.load_checkpoints(task))

    def test_purge_expired_task_data_keeps_the_task_and_report(self):
        run = _uid()
        task_id = "retention-%s" % run
        self.store.create(task_id, "org/repo", 1, {}, "tenant-a")
        self.store.save_task_payload(task_id, "diff")
        self.store.save_checkpoint(task_id, "planning", {"ok": True})
        self.store.record_agent_message(task_id, {
            "sender": "lead", "recipient": "security", "kind": "assignment",
            "content": {"objective": "review"},
        })
        self.store.succeed(task_id, _report(), _trace(1, TaskState.SUCCESS))

        pending_id = "retention-pending-%s" % run
        self.store.create(pending_id, "org/repo", 1, {}, "tenant-a")
        self.store.save_task_payload(pending_id, "pending diff")

        counts = self.store.purge_expired_task_data(
            "2999-01-01T00:00:00+00:00", limit=10,
        )
        self.assertEqual(1, counts["tasks"])
        self.assertEqual(1, counts["task_payloads"])
        self.assertEqual(1, counts["checkpoints"])
        self.assertEqual(1, counts["agent_messages"])
        task = self.store.get(task_id, "tenant-a")
        self.assertEqual("SUCCESS", task["state"])
        self.assertIsNotNone(task["report"])
        self.assertIsNone(self.store.get_task_payload(task_id))
        self.assertEqual({}, self.store.load_checkpoints(task_id))
        self.assertEqual([], task["collaboration"])
        self.assertEqual("pending diff", self.store.get_task_payload(pending_id))

    def test_purge_expired_metadata_keeps_unresolved_rows(self):
        run = _uid()
        tenant = "retention-%s" % run
        resolved_task = "resolved-%s" % run
        open_task = "open-%s" % run
        self.store.create(resolved_task, "org/repo", 1, {}, tenant)
        self.store.record_failure_case(
            resolved_task, "execution_error", {"error": "boom"},
        )
        resolved = self.store.list_task_failure_cases(resolved_task, tenant)
        self.store.resolve_failure_cases([resolved[0]["id"]])

        self.store.create(open_task, "org/repo", 1, {}, tenant)
        self.store.record_failure_case(
            open_task, "execution_error", {"error": "open"},
        )

        self.store.audit(tenant, "actor", "review", "org/repo")
        self.store.create_alert(tenant, "error-rate", "high", "too many")
        open_alert = self.store.list_alerts(tenant)[0]
        self.store.create_alert(tenant, "latency", "high", "slow")
        slow_alert = [
            item for item in self.store.list_alerts(tenant)
            if item["alert_key"] == "latency"
        ][0]
        self.assertTrue(self.store.resolve_alert(tenant, slow_alert["id"]))

        counts = self.store.purge_expired_metadata(
            "2999-01-01T00:00:00+00:00",
        )
        self.assertGreaterEqual(counts["failure_cases"], 1)
        self.assertGreaterEqual(counts["audit"], 1)
        self.assertGreaterEqual(counts["alerts"], 1)
        self.assertEqual(
            [], self.store.list_task_failure_cases(resolved_task, tenant),
        )
        self.assertEqual(
            1, len(self.store.list_task_failure_cases(open_task, tenant)),
        )
        self.assertEqual([], self.store.list_audit(tenant))
        remaining_alerts = self.store.list_alerts(tenant)
        self.assertEqual(
            [open_alert["id"]], [item["id"] for item in remaining_alerts],
        )

    def test_github_creation_receipts_are_fenced_and_tenant_scoped(self):
        key = ("org", "summary", "issue")
        self.assertTrue(self.store.reserve_github_creation(*key, "first"))
        self.assertFalse(self.store.reserve_github_creation(*key, "other"))
        self.assertFalse(self.store.settle_github_creation(*key, "other", 1))
        self.assertTrue(self.store.settle_github_creation(*key, "first", None))
        self.assertTrue(self.store.reserve_github_creation(*key, "second"))
        self.assertFalse(self.store.settle_github_creation(*key, "first", None))
        self.assertTrue(self.store.settle_github_creation(*key, "second", 7))
        self.assertTrue(self.store.settle_github_creation(*key, "second", 7))
        self.assertFalse(self.store.settle_github_creation(*key, "second", 8))
        self.assertFalse(self.store.settle_github_creation(*key, "second", None))
        self.assertEqual(7, self.store.get_github_creation(*key)["remote_id"])
        self.assertIsNone(self.store.get_github_creation("another", *key[1:]))

    def test_github_delivery_state_is_scoped_by_head_sha(self):
        self.assertIsNone(self.store.get_github_delivery_state(
            "tenant-a", "org/repo", 1, "sha-1",
        ))
        self.store.mark_github_inline_delivered(
            "tenant-a", "org/repo", 1, "sha-1",
        )
        self.store.set_github_check_run(
            "tenant-a", "org/repo", 1, "sha-1", 99,
        )
        state = self.store.get_github_delivery_state(
            "tenant-a", "org/repo", 1, "sha-1",
        )
        self.assertTrue(state["inline_delivered"])
        self.assertEqual(99, state["check_run_id"])
        self.assertIsNone(self.store.get_github_delivery_state(
            "tenant-a", "org/repo", 1, "sha-2",
        ))

    def test_tenant_quota_reservation_and_usage(self):
        day = "2026-01-01"
        self.store.set_tenant_quota("quota-tenant", 2, 100, 1.0)
        quota = self.store.get_tenant_quota("quota-tenant")
        self.assertEqual(2, quota["daily_reviews"])
        self.assertTrue(self.store.consume_tenant_quota(
            "quota-tenant", day, reviews=1, defaults={}, enforce=True,
        ))
        self.assertTrue(self.store.consume_tenant_quota(
            "quota-tenant", day, reviews=1, defaults={}, enforce=True,
        ))
        self.assertFalse(self.store.consume_tenant_quota(
            "quota-tenant", day, reviews=1, defaults={}, enforce=True,
        ))
        self.assertTrue(self.store.consume_tenant_quota(
            "quota-tenant", day, tokens=120, cost_usd=2.0,
            defaults={}, enforce=False,
        ))
        usage = self.store.get_tenant_usage("quota-tenant", day)
        self.assertEqual(2, usage["reviews"])
        self.assertEqual(120, usage["tokens"])
        self.assertEqual(2.0, usage["cost_usd"])
        self.assertFalse(self.store.consume_tenant_quota(
            "quota-tenant", day, tokens=1, defaults={}, enforce=True,
        ))

    def test_task_lifecycle_and_tenant_isolation(self):
        run = _uid()
        self.store.create(
            "t1-%s" % run, "demo/api", 1, {"mode": "agentic"}, tenant_id="tenant-a"
        )
        self.store.create(
            "t2-%s" % run, "demo/api", None, {"mode": "single"}, tenant_id="tenant-b"
        )
        task = self.store.get("t1-%s" % run, "tenant-a")
        self.assertEqual("PENDING", task["state"])
        self.assertEqual({"mode": "agentic"}, task["input"])
        self.assertIsNone(self.store.get("t1-%s" % run, "tenant-b"))
        self.assertIsNone(self.store.get("missing-%s" % run))

        self.store.transition(
            "t1-%s" % run, _trace(1, TaskState.EXECUTING)
        )
        self.store.fail("t1-%s" % run, "boom", _trace(2, TaskState.FAILED))
        failed = self.store.get("t1-%s" % run, "tenant-a")
        self.assertEqual("FAILED", failed["state"])
        self.assertEqual("boom", failed["error"])
        self.assertEqual(2, len(failed["trace"]))

        self.store.succeed(
            "t2-%s" % run, _report(), _trace(1, TaskState.SUCCESS)
        )
        ok = self.store.get("t2-%s" % run, "tenant-b")
        self.assertEqual("SUCCESS", ok["state"])
        self.assertEqual("demo/api", ok["report"]["repository"])

        self.assertEqual(
            {"t1-%s" % run, "t2-%s" % run},
            {item["id"] for item in self.store.list_tasks()},
        )
        self.assertEqual(
            {"t2-%s" % run},
            {item["id"] for item in self.store.list_tasks(tenant_id="tenant-b")},
        )

    def test_prompt_versions_samples_and_runs_are_tenant_scoped(self):
        run = _uid()
        skill = "tenant-prompt-" + run
        for tenant in ("a", "b"):
            version = self.store.save_skill_version(skill, tenant, .5, True, tenant)
            self.assertEqual(1, version["version"])
            self.store.save_evaluation_case("same-" + run, "validation", tenant, [], tenant_id=tenant)
        self.store.save_skill_version(skill, "a2", .6, False, "a")
        self.assertFalse(self.store.activate_skill_version(skill, 2, "b"))
        self.assertTrue(self.store.activate_skill_version(skill, 2, "a"))
        self.assertEqual("a2", self.store.get_active_skill_version(skill, "a")["prompt"])
        self.assertEqual("b", self.store.get_active_skill_version(skill, "b")["prompt"])
        self.assertIsNone(self.store.get_skill_version(skill, 2, "b"))
        self.assertEqual(["a"], [case["diff"] for case in self.store.list_evaluation_cases(tenant_id="a")])
        self.assertEqual(["b"], [case["diff"] for case in self.store.list_evaluation_cases(tenant_id="b")])
        self.store.save_evolution_run({
            "id": "scoped-" + run, "tenant_id": "b", "skill_name": skill,
            "candidate_version": 1, "decision": "deferred", "candidate_score": 0,
            "baseline_score": 0, "metrics": {"note": "b"}, "created_at": utc_now(),
        })
        self.assertEqual([], self.store.list_evolution_runs(tenant_id="a"))
        self.assertFalse(self.store.update_evolution_run("scoped-" + run, "activated", {}, "a"))
        self.assertEqual("deferred", self.store.list_evolution_runs(tenant_id="b")[0]["decision"])

    def test_webhook_failed_and_expired_claims_recover_with_owner_checks(self):
        delivery = "recover-" + _uid()
        self.assertTrue(self.store.claim_webhook(delivery, "a", "pull_request", "sha", "old", lease_seconds=-1))
        self.assertTrue(self.store.claim_webhook(delivery, "a", "pull_request", "sha", "current"))
        with self.assertRaises(RuntimeError):
            self.store.complete_webhook(delivery, "task", "old")
        self.store.bind_webhook_task(delivery, "same-task", "current")
        self.store.release_webhook(delivery, "current")
        self.assertTrue(self.store.claim_webhook(delivery, "a", "pull_request", "sha", "retry"))
        self.assertEqual("same-task", self.store.get_webhook(delivery)["task_id"])
        self.store.complete_webhook(delivery, "same-task", "retry")
        self.assertFalse(self.store.claim_webhook(delivery, "a", "pull_request", "sha", "duplicate"))

    def test_resume_is_atomic_scoped_and_clears_cancellation(self):
        task = "resume-" + _uid()
        self.store.create(task, "org/a", 1, {}, "a")
        self.store.request_cancel(task, "a")
        self.store.cancel(task, _trace(1, TaskState.CANCELLED))
        self.assertFalse(self.store.prepare_resume(task, "b"))
        self.assertTrue(self.store.prepare_resume(task, "a"))
        self.assertFalse(self.store.prepare_resume(task, "a"))
        self.assertFalse(self.store.is_cancelled(task))
        self.assertEqual("PENDING", self.store.get(task, "a")["state"])

    def _submit_keyed(self, tid, key="key", fingerprint="same"):
        return self.store.create_review_once(
            tid, "org/a", 1, {"source": "api"}, "a", diff="diff",
            key_hash=key, request_hash=fingerprint, quota_defaults={"daily_reviews": 1},
        )

    def test_concurrent_keyed_creation_returns_one_task_at_quota_limit(self):
        barrier = threading.Barrier(2, timeout=10)

        def submit(tid):
            barrier.wait()
            return self._submit_keyed(tid)

        ids = [_uid(), _uid()]
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(submit, ids))
        self.assertEqual(1, results.count(None))
        winner = ids[results.index(None)]
        self.assertIn({"task_id": winner, "state": "PENDING"}, results)
        self.assertEqual([winner], [t["id"] for t in self.store.list_tasks(tenant_id="a")])
        self.assertEqual("diff", self.store.get_task_payload(winner))
        with self.assertRaises(ReviewRequestConflict):
            self._submit_keyed(_uid(), fingerprint="different")
        with self.assertRaises(QuotaExceeded):
            self._submit_keyed(_uid(), key="another")
        self.store.set_tenant_quota("a", 2, 0, 0.0)
        self.assertIsNone(self._submit_keyed(_uid(), key="another"))

    def test_key_survives_payload_retention_and_preserves_result(self):
        tid = _uid()
        self.assertIsNone(self._submit_keyed(tid))
        self.store.succeed(tid, _report(), _trace(1, TaskState.SUCCESS))
        self.store.purge_expired_task_data("2999-01-01T00:00:00+00:00")
        self.assertIsNone(self.store.get_task_payload(tid))
        self.assertEqual({"task_id": tid, "state": "SUCCESS"}, self._submit_keyed(_uid()))
        self.assertIsNone(self.store.get_task_payload(tid))
        self.assertEqual(1, len(self.store.get(tid, "a")["trace"]))

    def test_legacy_adoption_keeps_tasks_and_their_request_keys_together(self):
        def submit(tenant, key):
            return self.store.create_review_once(
                _uid(), "org/a", 1, {}, tenant, diff="diff",
                key_hash=key, request_hash="same", quota_defaults={},
            )

        for tenant, key in (("default", "move"), ("default", "shared"), ("other", "shared")):
            self.assertIsNone(submit(tenant, key))
        moved = submit("default", "move")
        original = submit("default", "shared")
        existing = submit("other", "shared")
        self.assertNotEqual(original, existing)
        self.assertTrue(self.store.migrate_legacy_tenant("other"))
        self.assertEqual(moved, submit("other", "move"))
        self.assertEqual(existing, submit("other", "shared"))
        self.assertEqual(original, submit("default", "shared"))
        self.assertIsNone(self.store.get(original["task_id"], "other"))

    def test_keyed_creation_rolls_back_after_payload_write(self):
        tid = _uid()
        write = self.store._write_task_payload

        def abort(*args):
            write(*args)
            raise RuntimeError("interrupted")

        with patch.object(self.store, "_write_task_payload", side_effect=abort):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self._submit_keyed(tid)
        self.assertIsNone(self.store.get(tid, "a"))
        self.assertIsNone(self.store.get_task_payload(tid))
        self.assertIsNone(self._submit_keyed(_uid()))

    def _pending_delivery(self, tid="task", key=""):
        return self.store.create_review_once(
            tid, "org/a", 3, {"source": "api", "installation_id": 7}, "tenant",
            diff="diff", key_hash=key, request_hash="request", quota_defaults={},
            recover_delivery=True,
        )

    def _expire_deliveries(self):
        with self.store._transaction(write=True) as conn:
            conn.execute("UPDATE review_outbox SET due_at=0")

    def test_only_explicit_outbox_entries_become_due(self):
        self.store.create("legacy", "org/a", 3, {}, "tenant")
        self.store.save_task_payload("legacy", "diff")
        self._submit_keyed("other")
        self._pending_delivery("unkeyed")
        self._pending_delivery("keyed", "key")
        replay = self._pending_delivery("duplicate", "key")
        self.assertEqual("keyed", replay["task_id"])
        self.assertEqual([], self.store.lease_review_deliveries())
        self._expire_deliveries()
        items = self.store.lease_review_deliveries(limit=1)
        self.assertEqual(["keyed"], [t["id"] for t in items])
        self.assertEqual(7, items[0]["input"]["installation_id"])
        self.assertEqual(["unkeyed"], [t["id"] for t in self.store.lease_review_deliveries()])
        self.assertEqual([], self.store.lease_review_deliveries())

    def test_two_dispatchers_and_a_crash_before_confirmation(self):
        self._pending_delivery()
        self._expire_deliveries()
        barrier = threading.Barrier(2, timeout=10)

        def lease(_):
            barrier.wait()
            return self.store.lease_review_deliveries()

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lease, range(2)))
        self.assertEqual([0, 1], sorted(map(len, results)))
        self._expire_deliveries()
        self.assertEqual("task", self.store.lease_review_deliveries()[0]["id"])
        self.store.confirm_review_delivery("task", "task")
        self._expire_deliveries()
        self.assertEqual([], self.store.lease_review_deliveries())

    def test_claim_and_guarded_failure_retire_intents(self):
        self._pending_delivery("claimed")
        self._pending_delivery("failed")
        claim = self.store.claim_execution("claimed", "tenant", "token", expected_resume_id="")
        self.assertEqual(CLAIMED, claim.status)
        self.assertTrue(self.store.record_submission_failure("failed", "tenant", "", "offline"))
        self._expire_deliveries()
        self.assertEqual([], self.store.lease_review_deliveries())
        self.assertEqual("FAILED", self.store.get("failed")["state"])

    def test_old_receipt_cannot_remove_resumed_delivery_or_reapply_budget(self):
        self._pending_delivery()
        self.assertFalse(self.store.request_cancel("task", "other"))
        self.assertTrue(self.store.request_cancel("task", "tenant"))
        self.assertEqual("CANCELLED", self.store.get("task")["state"])
        self._expire_deliveries()
        self.assertEqual([], self.store.lease_review_deliveries())
        args = dict(expected_state="CANCELLED", resume_id="next", additional_tokens=500,
                    recover_delivery=True, quota_defaults={})
        self.assertTrue(self.store.prepare_resume("task", "tenant", **args))
        self.assertFalse(self.store.prepare_resume("task", "tenant", **args))
        self.store.confirm_review_delivery("task", "task")
        self.assertFalse(self.store.record_submission_failure("task", "tenant", "", "late"))
        self._expire_deliveries()
        item, = self.store.lease_review_deliveries()
        self.assertEqual("next", item["input"]["resume_id"])
        self.assertEqual(500, item["input"]["additional_budget_tokens"])
        self.assertEqual(2, self.store.get_tenant_usage("tenant", utc_now()[:10])["reviews"])

    def test_outbox_is_atomic_with_payload_budget_and_key(self):
        with patch.object(self.store, "_record_delivery", side_effect=RuntimeError("rollback")):
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                self._pending_delivery(key="key")
        self.assertIsNone(self.store.get("task"))
        self.assertIsNone(self.store.get_task_payload("task"))
        self.assertIsNone(self._pending_delivery(key="key"))
        self.store.request_cancel("task", "tenant")
        with patch.object(self.store, "_record_delivery", side_effect=RuntimeError("rollback")):
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                self.store.prepare_resume("task", "tenant", resume_id="new", additional_tokens=100,
                                          recover_delivery=True, quota_defaults={})
        task = self.store.get("task")
        self.assertEqual("CANCELLED", task["state"])
        self.assertNotIn("additional_budget_tokens", task["input"])
        self.assertEqual(1, self.store.get_tenant_usage("tenant", utc_now()[:10])["reviews"])

    def test_missing_payload_fails_closed_before_any_enqueue(self):
        self._pending_delivery()
        with self.store._transaction(write=True) as conn:
            conn.execute("DELETE FROM task_payloads")
        self._expire_deliveries()
        self.assertEqual([], self.store.lease_review_deliveries())
        self.assertEqual("FAILED", self.store.get("task")["state"])

    def test_submission_failure_checks_tenant_round_and_owner(self):
        task = "submit-" + _uid()
        self.store.create(task, "org/a", 1, {}, "a")
        record = self.store.record_submission_failure
        self.assertFalse(record(task, "b", "", "wrong tenant"))
        self.assertFalse(record(task, None, "", "missing tenant"))
        self.assertTrue(record(task, "a", "", "offline"))
        self.assertFalse(record(task, "a", "", "duplicate"))
        self.assertTrue(self.store.prepare_resume(
            task, "a", expected_state="FAILED", resume_id="first",
        ))
        self.assertFalse(record(task, "a", "", "late"))
        self.assertTrue(record(task, "a", "first", "retry failed"))
        self.assertTrue(self.store.prepare_resume(
            task, "a", expected_state="FAILED", previous_id="first", resume_id="second",
        ))
        self.assertFalse(record(task, "a", "first", "late retry"))
        self.assertEqual(CLAIMED, self.store.claim_execution(
            task, "a", "worker", expected_resume_id="second", generation=1,
        ).status)
        self.assertFalse(record(task, "a", "second", "already taken"))
        current = self.store.get(task, "a")
        self.assertEqual("PENDING", current["state"])
        self.assertIsNone(current["error"])
        self.assertEqual([1, 2], [e["step"] for e in current["trace"]])
        self.assertTrue(self.store.execution_owned(task, "worker"))

    def test_submission_error_finishes_unclaimed_cancellation(self):
        task = "cancel-" + _uid()
        self.store.create(task, "org/a", 1, {}, "a")
        self.assertTrue(self.store.request_cancel(task, "a"))
        self.assertTrue(self.store.record_submission_failure(task, "a", "", "offline"))
        self.assertFalse(self.store.record_submission_failure(task, "a", "", "duplicate"))
        current = self.store.get(task, "a")
        self.assertEqual("CANCELLED", current["state"])
        self.assertTrue(current["cancel_requested"])
        self.assertIsNone(current["error"])
        self.assertEqual(["CANCELLED"], [e["state"] for e in current["trace"]])

    def test_success_clears_error_without_erasing_prior_events(self):
        task = "retry-" + _uid()
        self.store.create(task, "org/a", 1, {}, "a")
        self.store.fail(task, "offline", _trace(1, TaskState.FAILED))
        self.store.succeed(task, _report(), _trace(2, TaskState.SUCCESS))
        current = self.store.get(task, "a")
        self.assertIsNone(current["error"])
        self.assertEqual(["FAILED", "SUCCESS"], [e["state"] for e in current["trace"]])

    def test_cancelling_paused_task_is_immediate_and_tenant_scoped(self):
        task = "paused-" + _uid()
        self.store.create(task, "org/a", 1, {}, "a")
        self.store.transition(task, _trace(1, TaskState.PAUSED_BUDGET))
        self.assertFalse(self.store.request_cancel(task, "b"))
        self.assertEqual("PAUSED_BUDGET", self.store.get(task)["state"])
        self.assertTrue(self.store.request_cancel(task, "a"))
        self.assertTrue(self.store.request_cancel(task, "a"))
        record = self.store.get(task)
        self.assertEqual("CANCELLED", record["state"])
        self.assertTrue(record["cancel_requested"])
        self.assertEqual(["PAUSED_BUDGET", "CANCELLED"], [e["state"] for e in record["trace"]])
        self.assertFalse(self.store.prepare_resume(task, "a", expected_state="PAUSED_BUDGET"))
        self.assertTrue(self.store.prepare_resume(task, "a", expected_state="CANCELLED"))
        self.assertFalse(self.store.is_cancelled(task))

    def test_stale_resume_cannot_charge_a_second_top_up(self):
        task = "grant-" + _uid()
        self.store.create(task, "org/a", 1, {"source": "test"}, "a")
        for step in (1, 2):
            self.store.transition(task, _trace(step, TaskState.PAUSED_BUDGET))
            applied = self.store.prepare_resume(
                task, "a", expected_state="PAUSED_BUDGET", previous_id="",
                resume_id=str(step), additional_tokens=200,
            )
            self.assertEqual(step == 1, applied)
        record = self.store.get(task)
        self.assertEqual("PAUSED_BUDGET", record["state"])
        self.assertEqual("test", record["input"]["source"])
        self.assertEqual("1", record["input"]["resume_id"])
        self.assertEqual(200, record["input"]["additional_budget_tokens"])

    def test_resume_quota_follows_the_round_without_a_redis_intent(self):
        task, tenant = _uid(), _uid()
        self.store.create(task, "org/a", 1, {}, tenant)
        self.store.save_task_payload(task, "diff")
        day = utc_now()[:10]

        def resume(previous, current):
            return self.store.prepare_resume(
                task, tenant, expected_state="PAUSED_BUDGET", previous_id=previous,
                resume_id=current, additional_tokens=100, quota_defaults={"daily_reviews": 2},
            )

        self.store.transition(task, _trace(1, TaskState.PAUSED_BUDGET))
        self.assertTrue(resume("", "first"))
        self.store.transition(task, _trace(2, TaskState.PAUSED_BUDGET))
        self.assertFalse(resume("", "stale"))
        self.assertEqual(1, self.store.get_tenant_usage(tenant, day)["reviews"])
        self.assertTrue(resume("first", "second"))
        self.store.transition(task, _trace(3, TaskState.PAUSED_BUDGET))
        with self.assertRaises(QuotaExceeded):
            resume("second", "third")
        row = self.store.get(task, tenant)
        self.assertEqual("PAUSED_BUDGET", row["state"])
        self.assertEqual("second", row["input"]["resume_id"])
        self.assertEqual(200, row["input"]["additional_budget_tokens"])
        self.assertEqual(2, self.store.get_tenant_usage(tenant, day)["reviews"])

    def test_resume_rollback_restores_quota_without_a_redis_intent(self):
        task, tenant = _uid(), _uid()
        self.store.create(task, "org/a", 1, {}, tenant)
        self.store.save_task_payload(task, "diff")
        self.store.transition(task, _trace(1, TaskState.PAUSED_BUDGET))
        before = self.store.get(task, tenant)
        consume = self.store._consume_tenant_quota

        def interrupt(*args, **kwargs):
            self.assertTrue(consume(*args, **kwargs))
            raise RuntimeError("interrupted after reservation")

        with patch.object(self.store, "_consume_tenant_quota", side_effect=interrupt):
            with self.assertRaisesRegex(RuntimeError, "interrupted after reservation"):
                self.store.prepare_resume(
                    task, tenant, expected_state="PAUSED_BUDGET", resume_id="next",
                    additional_tokens=100, quota_defaults={},
                )
        self.assertEqual(before, self.store.get(task, tenant))
        self.assertEqual(0, self.store.get_tenant_usage(tenant, utc_now()[:10])["reviews"])

    def test_cancellation_just_before_pause_wins(self):
        task = "race-" + _uid()
        self.store.create(task, "org/a", 1, {}, "a")
        self.store.transition(task, _trace(1, TaskState.EXECUTING))
        self.store.request_cancel(task, "a")
        self.store.transition(task, _trace(2, TaskState.PAUSED_BUDGET))
        record = self.store.get(task)
        self.assertEqual("CANCELLED", record["state"])
        self.assertEqual("CANCELLED", record["trace"][-1]["state"])

    def test_checkpoints_and_task_payload(self):
        run = _uid()
        self.store.create("t1-%s" % run, "demo/api", None, {})
        self.store.save_checkpoint("t1-%s" % run, "planning", {"plan": [1]})
        self.store.save_checkpoint(
            "t1-%s" % run, "planning", {"plan": [1, 2]}, attempt=2
        )
        self.store.save_checkpoint(
            "t1-%s" % run, "executing", {}, "failed", 1, "boom"
        )
        checkpoints = self.store.load_checkpoints("t1-%s" % run)
        self.assertEqual({"plan": [1, 2]}, checkpoints["planning"]["state"])
        self.assertEqual(2, checkpoints["planning"]["attempt"])
        self.assertEqual("failed", checkpoints["executing"]["status"])
        self.assertEqual("boom", checkpoints["executing"]["error"])

        self.store.save_task_payload("t1-%s" % run, "diff --git a/x b/x")
        self.assertEqual(
            "diff --git a/x b/x", self.store.get_task_payload("t1-%s" % run)
        )
        self.assertIsNone(self.store.get_task_payload("missing-%s" % run))

        self.store.update_task_input("t1-%s" % run, {"repository_root": "/tmp"})
        self.assertEqual(
            "/tmp", self.store.get("t1-%s" % run)["input"]["repository_root"]
        )
        with self.assertRaises(ValueError):
            self.store.update_task_input("missing-%s" % run, {})

    def test_cancellation(self):
        run = _uid()
        self.store.create("t1-%s" % run, "demo/api", None, {}, tenant_id="tenant-a")
        self.assertFalse(self.store.is_cancelled("t1-%s" % run))
        self.assertTrue(self.store.request_cancel("t1-%s" % run, "tenant-a"))
        self.assertFalse(self.store.request_cancel("t1-%s" % run, "other-tenant"))
        self.assertTrue(self.store.is_cancelled("t1-%s" % run))
        self.store.cancel(
            "t1-%s" % run, _trace(1, TaskState.CANCELLED)
        )
        self.assertEqual("CANCELLED", self.store.get("t1-%s" % run)["state"])

    def test_agent_messages_and_memory(self):
        run = _uid()
        self.store.create("t1-%s" % run, "demo/api", None, {})
        self.store.record_agent_message("t1-%s" % run, {
            "sender": "lead", "recipient": "security", "kind": "assignment",
            "correlation_id": "c1", "content": {"objective": "check"},
        })
        task = self.store.get("t1-%s" % run)
        self.assertEqual(1, len(task["collaboration"]))
        self.assertEqual(
            {"objective": "check"}, task["collaboration"][0]["content"]
        )

        self.store.save_agent_memory(_memory("m1-%s" % run, importance=0.9))
        self.store.save_agent_memory(_memory(
            "m2-%s" % run, scope="episode", expires_at=EXPIRED,
        ))
        rows = self.store.list_agent_memories(
            "default", "demo/api", ("working", "episode")
        )
        self.assertEqual(["m1-%s" % run], [row["id"] for row in rows])
        self.assertEqual(["alpha"], rows[0]["keywords"])
        self.assertEqual({"key": "value"}, rows[0]["metadata"])
        self.assertEqual(
            1, self.store.delete_agent_memories(task_id="t1", scope="episode")
        )
        self.assertEqual(0, self.store.purge_expired_agent_memories())
        with self.assertRaises(ValueError):
            self.store.delete_agent_memories()

    def test_failure_cases(self):
        run = _uid()
        self.store.create(
            "t1-%s" % run, "demo/api", None, {}, tenant_id="tenant-a"
        )
        self.store.record_failure_case(
            "t1-%s" % run, "execution_error", {"error": "boom"}
        )
        rows = self.store.list_task_failure_cases("t1-%s" % run, "tenant-a")
        self.assertEqual(1, len(rows))
        self.assertEqual({"error": "boom"}, rows[0]["payload"])

        unresolved = self.store.list_failure_cases(unresolved_only=True)
        self.assertEqual(1, len(unresolved))
        self.assertEqual(
            1, len(self.store.list_failure_cases(tenant_id="tenant-a"))
        )
        self.store.resolve_failure_cases([unresolved[0]["id"]])
        self.assertEqual(0, len(self.store.list_failure_cases(unresolved_only=True)))

    def test_skill_versions(self):
        run = _uid()
        name = "llm-review-%s" % run
        first = self.store.save_skill_version(name, "v1 prompt", 0.5, activate=True)
        self.assertEqual(1, first["version"])
        second = self.store.save_skill_version(name, "v2 prompt", 0.8)
        self.assertEqual(2, second["version"])
        self.assertEqual(1, self.store.get_active_skill_version(name)["version"])
        self.assertTrue(self.store.activate_skill_version(name, 2))
        self.assertFalse(self.store.activate_skill_version(name, 99))
        self.assertEqual(2, self.store.get_active_skill_version(name)["version"])
        self.assertEqual(2, len(self.store.list_skill_versions(name)))

    def test_skill_artifacts(self):
        run = _uid()
        name = "security-review-%s" % run
        saved = self.store.save_skill_artifact(
            name, {"rules": ["a"]}, 0.7, activate=True
        )
        self.assertEqual(1, saved["version"])
        self.assertEqual(64, len(saved["artifact_sha256"]))
        active = self.store.get_active_skill_artifact(name)
        self.assertEqual({"rules": ["a"]}, active["artifact"])
        self.assertTrue(active["active"])
        second = self.store.save_skill_artifact(name, {"rules": ["b"]}, 0.9)
        self.assertEqual(2, second["version"])
        self.assertIsNone(
            self.store.get_active_skill_artifact(name, tenant_id="other")
        )
        self.assertEqual(1, len(self.store.list_active_skill_artifacts("default")))
        prior = self.store.list_skill_artifact_versions(name, version=1)
        self.assertEqual([{"rules": ["a"]}], [row["artifact"] for row in prior])
        self.assertEqual([], self.store.list_skill_artifact_versions(name, "other", version=1))

        self.assertFalse(self.store.activate_skill_artifact(name, 2))
        self.store.save_skill_evolution_run({
            "id": "run-%s" % run, "skill_name": name, "candidate_version": 2,
            "baseline_version": 1, "decision": "activated",
            "candidate_score": 0.9, "baseline_score": 0.7,
            "metrics": {"f1": 0.9}, "created_at": utc_now(),
        })
        self.assertTrue(self.store.activate_skill_artifact(name, 2))
        self.assertFalse(self.store.activate_skill_artifact(name, 99))
        self.assertEqual(
            2, self.store.get_active_skill_artifact(name)["version"]
        )
        self.assertEqual(
            2, len(self.store.list_skill_artifact_versions(name))
        )
        self.assertEqual(
            1, len(self.store.list_skill_evolution_runs(tenant_id="default"))
        )

    def test_evolution_runs_and_evaluation_cases(self):
        run = _uid()
        self.store.save_evolution_run({
            "id": "e1-%s" % run, "skill_name": "llm-review",
            "candidate_version": 2, "baseline_version": 1,
            "decision": "pending", "candidate_score": 0.8,
            "baseline_score": 0.75, "metrics": {"f1": 0.8},
            "created_at": utc_now(),
        })
        self.assertTrue(
            self.store.update_evolution_run("e1-%s" % run, "activated", {"f1": 0.86})
        )
        self.assertFalse(self.store.update_evolution_run("missing", "x", {}))
        runs = self.store.list_evolution_runs()
        self.assertEqual("activated", runs[0]["decision"])
        self.assertEqual({"f1": 0.86}, runs[0]["metrics"])

        name = "case-%s" % run
        case = self.store.save_evaluation_case(
            name, "validation", "diff", [{"path": "a.py"}]
        )
        self.assertEqual([{"path": "a.py"}], case["expected"])
        self.assertTrue(case["active"])
        again = self.store.save_evaluation_case(
            name, "validation", "diff", [{"path": "a.py"}]
        )
        self.assertEqual(name, again["name"])
        with self.assertRaises(ValueError):
            self.store.save_evaluation_case(
                name, "holdout", "diff", [{"path": "a.py"}]
            )
        self.assertEqual(1, len(self.store.list_evaluation_cases()))
        self.assertEqual(0, len(self.store.list_evaluation_cases(split="holdout")))

    def test_webhook_claim_idempotency(self):
        run = _uid()
        self.assertTrue(
            self.store.claim_webhook("d-%s" % run, "default", "opened", "sha-a")
        )
        self.assertFalse(
            self.store.claim_webhook("d-%s" % run, "default", "opened", "sha-a")
        )
        with self.assertRaises(ValueError):
            self.store.claim_webhook(
                "d-%s" % run, "default", "opened", "sha-different"
            )
        with self.assertRaises(ValueError):
            self.store.claim_webhook("", "default", "opened", "sha")
        self.store.complete_webhook("d-%s" % run, "task-1")
        delivery = self.store.get_webhook("d-%s" % run)
        self.assertEqual("task-1", delivery["task_id"])
        self.assertIsNone(self.store.get_webhook("missing"))

    def test_users_repositories_and_audit(self):
        run = _uid()
        self.assertTrue(self.store.create_user(
            "u1-%s" % run, "alice-%s" % run, "hash", "tenant-a", "admin"
        ))
        # Reusing an existing username must be a no-op.  Attaching a second
        # membership here would let another tenant adopt this account and
        # reset its (global) password.
        self.assertFalse(self.store.create_user(
            "u1-%s" % run, "alice-%s" % run, "hash", "tenant-b", "viewer"
        ))
        user = self.store.get_user("alice-%s" % run)
        self.assertEqual("hash", user["password_hash"])
        self.assertEqual(
            {"tenant-a": "admin"},
            {item["tenant_id"]: item["role"] for item in user["memberships"]},
        )
        self.assertIsNone(self.store.get_user("bob-%s" % run))
        self.assertEqual(
            ["alice-%s" % run],
            [item["username"] for item in self.store.list_users("tenant-a")],
        )
        self.assertEqual(
            "admin", self.store.list_users("tenant-a")[0]["role"],
        )
        self.assertTrue(self.store.update_user_password(
            "alice-%s" % run, "tenant-a", "new-hash",
        ))
        self.assertEqual(
            "new-hash", self.store.get_user("alice-%s" % run)["password_hash"],
        )
        self.assertFalse(self.store.update_user_password(
            "alice-%s" % run, "tenant-c", "ignored",
        ))
        self.assertTrue(self.store.set_user_active(
            "alice-%s" % run, "tenant-a", False,
        ))
        self.assertFalse(self.store.get_user("alice-%s" % run)["active"])
        self.assertFalse(self.store.set_user_active(
            "alice-%s" % run, "tenant-c", True,
        ))
        self.assertTrue(self.store.set_platform_admin("alice-%s" % run, True))
        self.assertTrue(self.store.get_user("alice-%s" % run)["platform_admin"])
        self.assertTrue(self.store.set_platform_admin("alice-%s" % run, False))
        self.assertFalse(self.store.get_user("alice-%s" % run)["platform_admin"])

        self.assertTrue(self.store.create_tenant("tenant-new-%s" % run))
        self.assertFalse(self.store.create_tenant("tenant-new-%s" % run))
        self.assertTrue(self.store.tenant_exists("tenant-new-%s" % run))
        self.assertTrue(self.store.tenant_exists("tenant-a"))
        self.assertFalse(self.store.tenant_exists("tenant-missing-%s" % run))
        self.assertIn(
            "tenant-new-%s" % run,
            [item["tenant_id"] for item in self.store.list_tenants()],
        )

        # With no grants configured, legacy single-tenant behaviour keeps both
        # reviews and automatic repair open.
        self.assertTrue(
            self.store.repository_allowed(
                "tenant-a", "demo/api", require_auto_fix=True
            )
        )
        self.assertTrue(self.store.repository_allowed("tenant-a", "demo/api"))
        self.store.grant_repository("tenant-a", "demo/api")
        self.assertEqual(
            [{"repository": "demo/api", "auto_fix": False}],
            self.store.list_repository_grants("tenant-a"),
        )
        self.assertTrue(self.store.repository_allowed("tenant-a", "demo/api"))
        self.assertFalse(self.store.repository_allowed("tenant-a", "other/api"))
        self.assertFalse(
            self.store.repository_allowed(
                "tenant-a", "demo/api", require_auto_fix=True
            )
        )
        self.store.grant_repository("tenant-a", "demo/api", auto_fix=True)
        self.assertTrue(
            self.store.repository_allowed(
                "tenant-a", "demo/api", require_auto_fix=True
            )
        )
        self.assertTrue(self.store.revoke_repository("tenant-a", "demo/api"))
        self.assertFalse(self.store.revoke_repository("tenant-a", "demo/api"))
        self.assertEqual([], self.store.list_repository_grants("tenant-a"))

        self.store.audit("tenant-a", "actor", "review", "demo/api")
        self.store.audit(
            "tenant-a", "actor", "login", "session", {"ip": "127.0.0.1"}
        )
        entries = self.store.list_audit("tenant-a")
        self.assertEqual(2, len(entries))
        self.assertEqual({"ip": "127.0.0.1"}, entries[0]["detail"])

    def test_deployments_shadow_observations_and_rollback(self):
        run = _uid()
        name = "security-review-%s" % run
        self.store.save_deployment("default", name, {
            "stable_version": 1, "candidate_version": 2, "status": "running",
            "min_samples": 2, "max_error_rate": 0.5,
            "max_disagreement_rate": 0.5, "auto_promote": True,
            "shadow_percent": 100,
        })
        result = self.store.record_shadow_observation(
            "default", name, "task-1", "shadow",
            {"finding": "a"}, {"finding": "a"}, 0.0,
        )
        self.assertEqual("running", result["status"])
        self.assertEqual(1, result["shadow_samples"])
        result = self.store.record_shadow_observation(
            "default", name, "task-2", "shadow",
            {"finding": "b"}, None, 1.0,
        )
        self.assertEqual("promoted", result["status"])
        deployment = self.store.get_deployment("default", name)
        self.assertEqual("promoted", deployment["status"])
        self.assertEqual(2, deployment["stable_version"])

        observations = self.store.list_release_observations("default", name)
        self.assertEqual(2, len(observations))
        self.assertEqual({"finding": "b"}, observations[0]["primary"])
        self.assertIsNone(observations[0]["candidate"])
        self.assertEqual({"finding": "a"}, observations[1]["primary"])
        self.assertEqual([], self.store.list_release_observations("default", name + "-x"))

        other = "llm-review-%s" % run
        self.store.save_deployment("default", other, {
            "candidate_version": 3, "status": "running",
            "min_samples": 1, "max_error_rate": 0.0,
        })
        result = self.store.record_deployment_result("default", other, True)
        self.assertEqual("rolled_back", result["status"])
        self.assertIsNone(
            self.store.record_deployment_result("default", "missing", False)
        )

    def test_alerts_installations_and_dashboard(self):
        run = _uid()
        self.store.create(
            "t1-%s" % run, "demo/api", None, {}, tenant_id="tenant-a"
        )
        self.store.succeed(
            "t1-%s" % run, _report(), _trace(1, TaskState.SUCCESS)
        )
        self.assertTrue(self.store.create_alert(
            "tenant-a", "error-rate", "high", "too many failures",
        ))
        self.assertFalse(self.store.create_alert(
            "tenant-a", "error-rate", "high", "too many failures",
        ))
        self.assertEqual(1, len(self.store.list_alerts("tenant-a")))
        # One open alert per key: severity alone does not duplicate it.
        self.assertFalse(self.store.create_alert(
            "tenant-a", "error-rate", "critical", "worse",
        ))
        self.assertEqual(1, len(self.store.list_alerts("tenant-a")))

        alert_id = self.store.list_alerts("tenant-a")[0]["id"]
        self.assertTrue(self.store.resolve_alert("tenant-a", alert_id))
        self.assertFalse(self.store.resolve_alert("tenant-a", alert_id))
        self.assertFalse(self.store.resolve_alert("tenant-b", alert_id))
        self.store.create_alert("tenant-a", "error-rate", "high", "new incident")
        self.assertEqual(2, len(self.store.list_alerts("tenant-a")))

        self.store.save_installation(42, "demo-org", "tenant-a")
        self.assertEqual("tenant-a", self.store.installation_tenant(42))
        self.assertIsNone(self.store.installation_tenant(99))

        stats = self.store.dashboard_stats("tenant-a")
        self.assertEqual(1, stats["tasks_total"])
        self.assertEqual(1, stats["tasks_success"])
        self.assertEqual(1.0, stats["success_rate"])
        self.assertIn("active_skill_versions", stats)

    def test_dashboard_active_skill_count_is_tenant_scoped(self):
        self.store.save_skill_version("llm-review", "tenant-a prompt", .5, True, "tenant-a")
        self.store.save_skill_version("llm-review", "tenant-b prompt", .5, True, "tenant-b")
        self.assertEqual(
            1, self.store.dashboard_stats("tenant-a")["active_skill_versions"]
        )
        self.assertEqual(
            1, self.store.dashboard_stats("tenant-b")["active_skill_versions"]
        )
        self.assertEqual(
            2, self.store.dashboard_stats()["active_skill_versions"]
        )


    def test_github_setup_state_is_single_use_and_tenant_bound(self):
        self.store.save_github_setup_state("hash-one", "tenant-a", time.time() + 60)
        self.assertEqual("tenant-a", self.store.consume_github_setup_state("hash-one"))
        self.assertIsNone(self.store.consume_github_setup_state("hash-one"))

    def test_expired_github_setup_state_is_rejected(self):
        self.store.save_github_setup_state("hash-old", "tenant-a", time.time() - 60)
        self.assertIsNone(self.store.consume_github_setup_state("hash-old"))

    def test_execution_ownership_generation_and_required_unowned(self):
        run = _uid()
        tenant = "owner-tenant-%s" % run
        task = "owner-task-%s" % run
        self.store.create(task, "org/a", 1, {"review_engine": "batched-v1"}, tenant)
        self.assertEqual(
            CLAIMED, self.store.claim_execution(task, tenant, "gen-1", generation=1).status,
        )
        self.assertEqual(
            CLAIMED, self.store.claim_execution(task, tenant, "gen-2", generation=2).status,
        )
        self.assertEqual(
            GENERATION_CONFLICT,
            self.store.claim_execution(task, tenant, "stale-1", generation=1).status,
        )
        self.assertEqual(
            GENERATION_CONFLICT,
            self.store.claim_execution(task, tenant, "same-2", generation=2).status,
        )
        self.assertTrue(self.store.execution_owned(task, "gen-2"))
        self.assertFalse(self.store.execution_owned(task, "gen-1"))
        self.assertFalse(self.store.execution_owned(task, None))
        with self.assertRaises(ExecutionOwnershipLost):
            self.store.save_checkpoint(
                task, "stale-checkpoint", {"bad": True}, execution_token="gen-1",
            )
        with self.assertRaises(ExecutionOwnershipLost):
            self.store.fail(
                task, "unowned write", _trace(1, TaskState.FAILED),
                require_unowned=True,
            )
        self.assertEqual("PENDING", self.store.get(task, tenant)["state"])
        self.store.fail(
            task, "owned failure", _trace(2, TaskState.FAILED),
            execution_token="gen-2",
        )
        self.assertEqual("FAILED", self.store.get(task, tenant)["state"])
        self.assertTrue(self.store.execution_owned(task, "gen-2"))

        unowned = "unclaimed-task-%s" % run
        self.store.create(unowned, "org/a", 1, {}, tenant)
        self.assertTrue(self.store.execution_owned(unowned, None))
        self.store.fail(
            unowned, "never claimed failure", _trace(1, TaskState.FAILED),
            require_unowned=True,
        )
        self.assertEqual("FAILED", self.store.get(unowned, tenant)["state"])
        # token=None means "there is no current owner", which stays true after
        # the unowned failure write (no owner row was created).
        self.assertTrue(self.store.execution_owned(unowned, None))

    def test_queue_epoch_switches_execution_credentials(self):
        run = _uid()
        tenant = "epoch-tenant-%s" % run
        task = "epoch-task-%s" % run
        self.store.create(task, "org/a", 1, {}, tenant)
        self.assertEqual(0, self.store.queue_delivery_epoch())
        self.assertFalse(self.store.queue_delivery_epoch_initialized())
        self.assertEqual(0, self.store.initialize_queue_delivery_epoch())
        self.assertTrue(self.store.queue_delivery_epoch_initialized())
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, tenant, "old-A", generation=100, epoch=0,
            ).status,
        )
        self.assertEqual(1, self.store.advance_queue_delivery_epoch())
        self.assertEqual(1, self.store.queue_delivery_epoch())
        # The old token is unusable as soon as the epoch switches, even before
        # a new owner has claimed the task.
        with self.assertRaises(ExecutionOwnershipLost):
            self.store.save_checkpoint(
                task, "old-epoch", {"bad": True}, execution_token="old-A",
            )
        self.assertFalse(self.store.execution_owned(task, "old-A"))
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, tenant, "B", generation=1, epoch=1,
            ).status,
        )
        self.assertTrue(self.store.execution_owned(task, "B"))
        self.assertEqual(
            STALE_EPOCH,
            self.store.claim_execution(
                task, tenant, "old-A-late", generation=999, epoch=0,
            ).status,
        )
        self.assertEqual(
            GENERATION_CONFLICT,
            self.store.claim_execution(
                task, tenant, "B-equal", generation=1, epoch=1,
            ).status,
        )
        self.assertEqual(
            STALE_EPOCH,
            self.store.claim_execution(
                task, tenant, "missing-epoch", generation=1000,
            ).status,
        )
        # Repeated recovery advances again and invalidates the prior epoch's
        # token before the next owner claims.
        self.assertEqual(2, self.store.advance_queue_delivery_epoch())
        with self.assertRaises(ExecutionOwnershipLost):
            self.store.save_checkpoint(
                task, "old-epoch-1", {"bad": True}, execution_token="B",
            )
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, tenant, "B2", generation=1, epoch=2,
            ).status,
        )
        self.assertEqual(
            STALE_EPOCH,
            self.store.claim_execution(
                task, tenant, "late-epoch-1", generation=999, epoch=1,
            ).status,
        )


class InMemoryStoreTests(unittest.TestCase):
    def test_memory_database_survives_new_connections(self):
        store = TaskStore(":memory:")
        self.addCleanup(store.close)
        store.create("mem-1", "demo/api", 1, {"mode": "agentic"}, "default")
        self.assertIsNotNone(store.get("mem-1", "default"))
        self.assertEqual(1, store.dashboard_stats("default")["tasks_total"])


class WindowedStatsTests(unittest.TestCase):
    def test_window_excludes_older_tasks(self):
        handle, path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        self.addCleanup(os.unlink, path)
        store = TaskStore(path)
        store.create("new-task", "demo/api", 1, {}, "tenant-a")
        store.create("old-task", "demo/api", 1, {}, "tenant-a")
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "UPDATE tasks SET created_at=? WHERE id=?", (EXPIRED, "old-task")
            )
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(2, store.dashboard_stats("tenant-a")["tasks_total"])
        self.assertEqual(
            1,
            store.dashboard_stats("tenant-a", window_seconds=3600)["tasks_total"],
        )


class SqliteStoreContractTests(StoreContract, unittest.TestCase):
    def make_store(self):
        handle, path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        self.addCleanup(os.unlink, path)
        return TaskStore(path)


@unittest.skipUnless(
    DATABASE_URL,
    "set EVOAGENT_TEST_DATABASE_URL (e.g. postgresql://user:pass@host/db) "
    "to run the PostgreSQL contract",
)
class PostgresStoreContractTests(StoreContract, unittest.TestCase):
    def make_store(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        from evoagent.adapters.stores.postgres.store import PostgresTaskStore
        schema = "evo_test_" + uuid.uuid4().hex
        with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

        def cleanup():
            with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

        self.addCleanup(cleanup)
        return PostgresTaskStore(make_conninfo(DATABASE_URL, options="-c search_path=" + schema))


if __name__ == "__main__":
    unittest.main()
