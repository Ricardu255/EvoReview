"""F02: a worker that lost execution ownership cannot write task state.

These tests use the real ReviewService + batched engine with the configured
queue replaced by a deterministic capture queue.  Two independent service
instances share one SQLite database.  A is blocked inside the model call and
B processes the same task and the same round delivery.  Only the model client
is fake; queue acknowledgement is covered separately by the Redis control.
"""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from agentic_fake import FakeAgenticClient
from evoagent.config import Settings
from evoagent.domain.models import ReviewReport, TaskState, TraceEvent
from evoagent.ports.execution import CLAIMED, GENERATION_CONFLICT
from evoagent.service import ReviewService
from evoagent.time_utils import utc_now

TENANT = "tenant-f02"
ISSUE_URL = "https://api.github.com/repos/org/a/issues/1"
DIFF = (
    "--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n"
    " context\n+# TODO finish validation\n"
)


class CaptureQueue:
    """Deterministic delivery capture in place of the real queue."""

    backend = "simulated"

    def __init__(self):
        self.messages = []

    def submit(self, payload, message_id=""):
        self.messages.append({
            "payload": dict(payload), "message_id": message_id,
        })
        return message_id

    def close(self, **kwargs):
        pass


class TaggedClient(FakeAgenticClient):
    """Deterministic model that returns a result tagged with this worker."""

    def __init__(
        self, tag, block_role="", started=None, release=None,
        fail_role="", error="model failure",
    ):
        self.tag = tag
        self.block_role = block_role
        self.started = started
        self.release = release
        self.fail_role = fail_role
        self.error = error
        self.blocked = False
        self.calls = []

    def _finding(self):
        return {
            "rule_id": "SEC-AUTHORIZATION", "severity": "medium",
            "title": "stale-A" if self.tag == "A" else "fresh-" + self.tag,
            "explanation": "Missing authorization boundary.",
            "path": "a.py", "line": 2,
            "evidence": "# TODO finish validation",
            "fix": "Check authorization.", "test": "Add a regression test.",
            "confidence": 0.8,
        }

    def complete_json(self, role, system, user, ledger=None, max_tokens=None):
        self.calls.append(role)
        if (
            role == self.block_role and not self.blocked
            and self.started is not None and self.release is not None
        ):
            self.blocked = True
            self.started.set()
            self.release.wait(timeout=30)
        if role == self.fail_role:
            raise RuntimeError(self.error)
        result = super().complete_json(role, system, user, ledger, max_tokens)
        if (
            role in {"security", "correctness-reliability"}
            and isinstance(result, dict)
            and isinstance(result.get("findings"), list)
        ):
            result = dict(result)
            result["findings"] = [self._finding()] if role == "security" else []
        return result


class Observations:
    def __init__(self):
        self.comments = []
        self.releases = []
        self.alerts = []


def make_service(db_path, client, tenant=TENANT, **options):
    values = dict(
        host="127.0.0.1", port=8080, db_path=str(db_path),
        max_diff_bytes=100000, max_steps=8, timeout_seconds=10,
        llm_base_url="", llm_api_key="", llm_model="",
        github_webhook_secret="", github_token="", auto_post_review=True,
    )
    values.update(options)
    service = ReviewService(Settings(**values))
    service.chat_client = client
    queue = CaptureQueue()
    service.queue = queue
    service._reviews_app.lifecycle.queue = queue
    observations = Observations()

    def deliver(*args, **kwargs):
        observations.comments.append(args)

    def observe(*args, **kwargs):
        observations.releases.append(args)

    def evaluate(*args, **kwargs):
        observations.alerts.append(args)

    # Exercise the delivery bookkeeping, replacing only the external call.
    service._reviews_app.execution.comments.github_client_for_installation = (
        lambda _: SimpleNamespace(upsert_comment=deliver)
    )
    service.releases.observe = observe
    service.alerts.evaluate = evaluate
    service._f02_tenant = tenant
    return service, queue, observations


def snapshot(store, task_id, tenant=TENANT):
    task = store.get(task_id, tenant)
    checkpoints = store.load_checkpoints(task_id)
    result = (checkpoints.get("review-v2-result-1") or {}).get("state") or {}
    title_key = "title"
    return {
        "state": task["state"],
        "error": task["error"],
        "report_titles": [
            item.get(title_key) for item in (task.get("report") or {}).get("findings", [])
        ],
        "batch_result_titles": [
            item.get(title_key) for item in result.get("findings", [])
        ],
        "success_events": sum(
            item.get("state") == "SUCCESS" for item in task.get("trace") or []
        ),
        "trace_events": len(task.get("trace") or []),
        "failure_cases": len(store.list_task_failure_cases(task_id, tenant)),
    }


def enqueue(service, queue, tenant=TENANT):
    result = service.enqueue_review(
        "org/a", DIFF, 1, tenant_id=tenant, github_issue_url=ISSUE_URL,
    )
    return result["task_id"], queue.messages[-1]["payload"]


class ExecutionOwnershipTests(unittest.TestCase):
    def test_late_success_cannot_overwrite_completed_winner(self):
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "race.db"
            started, release = threading.Event(), threading.Event()
            a, qa, obs_a = make_service(
                db, TaggedClient("A", "security", started, release))
            b, qb, obs_b = make_service(db, TaggedClient("B"))
            try:
                task_id, payload = enqueue(a, qa)
                with ThreadPoolExecutor(1) as pool:
                    future = pool.submit(a._process_queued, dict(payload))
                    try:
                        self.assertTrue(started.wait(10))
                        b._process_queued(dict(payload))
                        winner = snapshot(b.store, task_id)
                        self.assertEqual("SUCCESS", winner["state"])
                        self.assertEqual(["fresh-B"], winner["report_titles"])
                        self.assertEqual(["fresh-B"], winner["batch_result_titles"])
                        self.assertEqual(1, winner["success_events"])
                    finally:
                        release.set()
                    future.result(timeout=20)
                after = snapshot(b.store, task_id)
                self.assertEqual(winner, after)
                self.assertEqual([], obs_a.comments)
                self.assertEqual(1, len(obs_b.comments))
                self.assertEqual([], obs_a.releases)
                self.assertEqual(1, len(obs_b.releases))
                self.assertEqual([], obs_a.alerts + obs_b.alerts)
            finally:
                release.set()
                a.close()
                b.close()

    def test_late_model_exception_cannot_mark_winner_failed(self):
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "late-error.db"
            started, release = threading.Event(), threading.Event()
            a, qa, obs_a = make_service(
                db, TaggedClient(
                    "A", "security", started, release,
                    fail_role="security", error="late model failure",
                ))
            b, qb, obs_b = make_service(db, TaggedClient("B"))
            try:
                task_id, payload = enqueue(a, qa)
                with ThreadPoolExecutor(1) as pool:
                    future = pool.submit(a._process_queued, dict(payload))
                    try:
                        self.assertTrue(started.wait(10))
                        b._process_queued(dict(payload))
                        winner = snapshot(b.store, task_id)
                        self.assertEqual("SUCCESS", winner["state"])
                        self.assertEqual(["fresh-B"], winner["report_titles"])
                        self.assertEqual(1, winner["success_events"])
                    finally:
                        release.set()
                    self.assertIsNone(future.result(timeout=20))
                after = snapshot(b.store, task_id)
                self.assertEqual(winner, after)
                self.assertIsNone(after["error"])
                self.assertEqual(0, after["failure_cases"])
                self.assertEqual([], obs_a.comments)
                self.assertEqual(1, len(obs_b.comments))
                self.assertEqual([], obs_a.releases)
                self.assertEqual(1, len(obs_b.releases))
                self.assertEqual([], obs_a.alerts + obs_b.alerts)
            finally:
                release.set()
                a.close()
                b.close()

    def test_released_old_worker_cannot_write_while_new_owner_is_running(self):
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "interleaved.db"
            started_a, release_a = threading.Event(), threading.Event()
            started_b, release_b = threading.Event(), threading.Event()
            a, qa, obs_a = make_service(
                db, TaggedClient("A", "security", started_a, release_a))
            b, qb, obs_b = make_service(
                db, TaggedClient("B", "security", started_b, release_b))
            try:
                task_id, payload = enqueue(a, qa)
                with ThreadPoolExecutor(2) as pool:
                    future_a = pool.submit(a._process_queued, dict(payload))
                    self.assertTrue(started_a.wait(10))
                    future_b = pool.submit(b._process_queued, dict(payload))
                    try:
                        self.assertTrue(started_b.wait(10))
                        before = snapshot(b.store, task_id)
                        self.assertEqual("EXECUTING", before["state"])
                        self.assertEqual([], before["report_titles"])
                        self.assertEqual([], before["batch_result_titles"])
                        self.assertEqual(0, before["success_events"])
                        release_a.set()
                        self.assertIsNone(future_a.result(timeout=20))
                        after_a = snapshot(b.store, task_id)
                        self.assertEqual(before, after_a)
                    finally:
                        release_b.set()
                    future_b.result(timeout=20)
                final = snapshot(b.store, task_id)
                self.assertEqual("SUCCESS", final["state"])
                self.assertEqual(["fresh-B"], final["report_titles"])
                self.assertEqual(["fresh-B"], final["batch_result_titles"])
                self.assertEqual(1, final["success_events"])
                self.assertEqual([], obs_a.comments)
                self.assertEqual(1, len(obs_b.comments))
                self.assertEqual([], obs_a.releases)
                self.assertEqual(1, len(obs_b.releases))
            finally:
                release_a.set()
                release_b.set()
                a.close()
                b.close()

    def test_sequential_duplicate_delivery_after_success_is_noop(self):
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "duplicate.db"
            client = TaggedClient("B")
            b, qb, obs_b = make_service(db, client)
            try:
                task_id, payload = enqueue(b, qb)
                b._process_queued(dict(payload))
                winner = snapshot(b.store, task_id)
                calls = len(client.calls)
                b._process_queued(dict(payload))
                after = snapshot(b.store, task_id)
                self.assertEqual(winner, after)
                self.assertEqual(1, after["success_events"])
                self.assertEqual(calls, len(client.calls))
                self.assertEqual(1, len(obs_b.comments))
                self.assertEqual(1, len(obs_b.releases))
            finally:
                b.close()

    def test_successor_failure_is_kept_and_retry_is_allowed(self):
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "successor-failure.db"
            started, release = threading.Event(), threading.Event()
            a, qa, obs_a = make_service(
                db, TaggedClient("A", "security", started, release))
            failing, qf, obs_f = make_service(
                db, TaggedClient("B", fail_role="security", error="successor B failed"))
            retry, qr, obs_r = make_service(db, TaggedClient("C"))
            try:
                task_id, payload = enqueue(a, qa)
                del qf  # service B still has its own capture queue attribute
                with ThreadPoolExecutor(1) as pool:
                    future = pool.submit(a._process_queued, dict(payload))
                    try:
                        self.assertTrue(started.wait(10))
                        with self.assertRaisesRegex(RuntimeError, "successor B failed"):
                            failing._process_queued(dict(payload))
                        failed = snapshot(failing.store, task_id)
                        self.assertEqual("FAILED", failed["state"])
                        self.assertEqual("successor B failed", failed["error"])
                        self.assertEqual([], failed["report_titles"])
                        self.assertEqual(0, failed["success_events"])
                        self.assertEqual(1, failed["failure_cases"])
                        release.set()
                        self.assertIsNone(future.result(timeout=20))
                    finally:
                        release.set()
                    stable = snapshot(failing.store, task_id)
                    self.assertEqual(failed, stable)
                    self.assertEqual([], obs_a.comments + obs_a.releases)
                    retry._process_queued(dict(payload))
                    done = snapshot(retry.store, task_id)
                    self.assertEqual("SUCCESS", done["state"])
                    self.assertEqual(["fresh-C"], done["report_titles"])
                    self.assertEqual(["fresh-C"], done["batch_result_titles"])
                    self.assertEqual(1, done["success_events"])
                    self.assertEqual(1, done["failure_cases"])
            finally:
                release.set()
                a.close()
                failing.close()
                retry.close()

    def test_explicit_resume_starts_new_round_and_old_delivery_is_ignored(self):
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "resume.db"
            a, qa, obs_a = make_service(
                db, TaggedClient("A"), review_task_token_budget=1)
            b, qb, obs_b = make_service(db, TaggedClient("C"))
            try:
                task_id, old_payload = enqueue(a, qa)
                a._process_queued(dict(old_payload))
                self.assertEqual("PAUSED_BUDGET", a.store.get(task_id, TENANT)["state"])
                resumed = a.resume_task(task_id, TENANT, 40000)
                self.assertEqual("PENDING", resumed["state"])
                new_message = qa.messages[-1]
                self.assertEqual(
                    a.store.get(task_id, TENANT)["input"]["resume_id"],
                    new_message["message_id"],
                )
                calls = len(a.chat_client.calls)
                a._process_queued(dict(old_payload))
                self.assertEqual("PENDING", a.store.get(task_id, TENANT)["state"])
                self.assertEqual(calls, len(a.chat_client.calls))
                b._process_queued(dict(new_message["payload"]))
                final = snapshot(b.store, task_id)
                self.assertEqual("SUCCESS", final["state"])
                self.assertEqual(["fresh-C"], final["report_titles"])
                self.assertEqual(["fresh-C"], final["batch_result_titles"])
                self.assertEqual(1, final["success_events"])
                self.assertEqual(
                    40000,
                    b.store.get(task_id, TENANT)["input"]["additional_budget_tokens"],
                )
                self.assertEqual([], obs_a.comments + obs_a.releases)
                self.assertEqual(1, len(obs_b.comments))
            finally:
                a.close()
                b.close()


class ExecutionOwnershipStoreTests(unittest.TestCase):
    def test_claim_and_fenced_writes(self):
        from evoagent.adapters.stores.sqlite.store import TaskStore
        from evoagent.errors import ExecutionOwnershipLost

        with TemporaryDirectory() as tmp:
            store = TaskStore(str(Path(tmp) / "store.db"))
            try:
                task_id = "store-ownership"
                store.create(
                    task_id, "org/a", 1, {"review_engine": "batched-v1"}, TENANT,
                )
                store.save_task_payload(task_id, DIFF)
                token_a, token_b = "token-a", "token-b"
                self.assertEqual(
                    CLAIMED, store.claim_execution(task_id, TENANT, token_a).status,
                )
                self.assertTrue(store.execution_owned(task_id, token_a))
                store.save_checkpoint(
                    task_id, "planning", {"ok": True},
                    execution_token=token_a,
                )
                store.transition(
                    task_id,
                    TraceEvent(1, TaskState.EXECUTING, "working", utc_now()),
                    execution_token=token_a,
                )
                self.assertEqual(
                    CLAIMED, store.claim_execution(task_id, TENANT, token_b).status,
                )
                self.assertFalse(store.execution_owned(task_id, token_a))
                with self.assertRaises(ExecutionOwnershipLost):
                    store.save_checkpoint(
                        task_id, "stale", {"bad": True},
                        execution_token=token_a,
                    )
                with self.assertRaises(ExecutionOwnershipLost):
                    store.transition(
                        task_id,
                        TraceEvent(2, TaskState.FAILED, "stale", utc_now()),
                        execution_token=token_a,
                    )
                with self.assertRaises(ExecutionOwnershipLost):
                    store.fail(
                        task_id, "stale failure",
                        TraceEvent(2, TaskState.FAILED, "stale", utc_now()),
                        execution_token=token_a,
                    )
                with self.assertRaises(ExecutionOwnershipLost):
                    store.record_failure_case(
                        task_id, "execution_error", {"error": "stale"},
                        execution_token=token_a,
                    )
                with self.assertRaises(ExecutionOwnershipLost):
                    store.update_task_input(
                        task_id, {"stale": True}, execution_token=token_a,
                    )
                with self.assertRaises(ExecutionOwnershipLost):
                    store.save_task_payload(task_id, "stale diff", execution_token=token_a)
                with self.assertRaises(ExecutionOwnershipLost):
                    store.cancel(
                        task_id,
                        TraceEvent(2, TaskState.CANCELLED, "stale", utc_now()),
                        execution_token=token_a,
                    )
                self.assertEqual("EXECUTING", store.get(task_id, TENANT)["state"])
                self.assertEqual([], store.list_task_failure_cases(task_id, TENANT))
                store.transition(
                    task_id,
                    TraceEvent(2, TaskState.REVIEWING, "valid", utc_now()),
                    execution_token=token_b,
                )
                store.succeed(
                    task_id, ReviewReport(
                        repository="org/a", pull_request=1,
                        summary="ok", risk="low",
                    ),
                    TraceEvent(3, TaskState.SUCCESS, "Review completed", utc_now()),
                    execution_token=token_b,
                )
                task = store.get(task_id, TENANT)
                self.assertEqual("SUCCESS", task["state"])
                self.assertEqual(["SUCCESS"], [item["state"] for item in task["trace"]
                                               if item["state"] == "SUCCESS"])
            finally:
                store.close()

    def test_generation_orders_claims_and_rejects_stale_preclaim_attempt(self):
        from evoagent.adapters.stores.sqlite.store import TaskStore
        from evoagent.errors import ExecutionOwnershipLost

        with TemporaryDirectory() as tmp:
            store = TaskStore(str(Path(tmp) / "generation.db"))
            try:
                task_id = "generation-ownership"
                store.create(
                    task_id, "org/a", 1, {"review_engine": "batched-v1"}, TENANT,
                )
                store.save_task_payload(task_id, DIFF)
                self.assertEqual(CLAIMED, store.claim_execution(
                    task_id, TENANT, "generation-1", generation=1,
                ).status)
                self.assertEqual(CLAIMED, store.claim_execution(
                    task_id, TENANT, "generation-2", generation=2,
                ).status)
                self.assertEqual(GENERATION_CONFLICT, store.claim_execution(
                    task_id, TENANT, "stale-generation-1", generation=1,
                ).status)
                self.assertEqual(GENERATION_CONFLICT, store.claim_execution(
                    task_id, TENANT, "duplicate-generation-2", generation=2,
                ).status)
                self.assertTrue(store.execution_owned(task_id, "generation-2"))
                self.assertFalse(store.execution_owned(task_id, "generation-1"))
                with self.assertRaises(ExecutionOwnershipLost):
                    store.save_checkpoint(
                        task_id, "stale", {"bad": True},
                        execution_token="stale-generation-1",
                    )
                self.assertEqual(CLAIMED, store.claim_execution(
                    task_id, TENANT, "generation-3", generation=3,
                ).status)
                self.assertTrue(store.execution_owned(task_id, "generation-3"))
                # Callers without queue context retain deterministic arrival order.
                self.assertEqual(CLAIMED, store.claim_execution(
                    task_id, TENANT, "fallback-4",
                ).status)
                self.assertTrue(store.execution_owned(task_id, "fallback-4"))
            finally:
                store.close()

    def test_mark_dead_letter_is_bound_to_attempt_or_unclaimed_task(self):
        from evoagent.adapters.stores.sqlite.store import TaskStore
        from evoagent.app.review_failures import mark_dead_letter

        class Metrics:
            def __init__(self):
                self.names = []

            def inc(self, name, value=1.0):
                self.names.append(name)

        with TemporaryDirectory() as tmp:
            store = TaskStore(str(Path(tmp) / "dlq.db"))
            try:
                # Stale callback token cannot fail an EXECUTING task owned by B.
                task_stale = "dlq-stale"
                store.create(
                    task_stale, "org/a", 1, {"review_engine": "batched-v1"}, TENANT,
                )
                self.assertEqual(CLAIMED, store.claim_execution(
                    task_stale, TENANT, "owner-B", generation=2,
                ).status)
                store.transition(
                    task_stale,
                    TraceEvent(1, TaskState.EXECUTING, "working", utc_now()),
                    execution_token="owner-B",
                )
                metrics = Metrics()
                mark_dead_letter(
                    store, metrics,
                    {"task_id": task_stale, "tenant_id": TENANT},
                    "old callback", execution_token="owner-A",
                )
                self.assertEqual(
                    "EXECUTING", store.get(task_stale, TENANT)["state"],
                )
                self.assertEqual([], store.list_alerts(TENANT))
                self.assertEqual([], metrics.names)
                # Stale callback after B succeeded leaves SUCCESS untouched.
                task_success = "dlq-success"
                store.create(
                    task_success, "org/a", 1, {"review_engine": "batched-v1"}, TENANT,
                )
                self.assertEqual(CLAIMED, store.claim_execution(
                    task_success, TENANT, "owner-B", generation=3,
                ).status)
                store.succeed(
                    task_success, ReviewReport(
                        repository="org/a", pull_request=1, summary="ok", risk="low",
                    ),
                    TraceEvent(1, TaskState.SUCCESS, "Review completed", utc_now()),
                    execution_token="owner-B",
                )
                mark_dead_letter(
                    store, metrics,
                    {"task_id": task_success, "tenant_id": TENANT},
                    "old callback", execution_token="owner-A",
                )
                self.assertEqual(
                    "SUCCESS", store.get(task_success, TENANT)["state"],
                )
                self.assertEqual([], store.list_alerts(TENANT))
                # Genuine current owner failure still fails and alerts.
                task_owner = "dlq-owner"
                store.create(
                    task_owner, "org/a", 1, {"review_engine": "batched-v1"}, TENANT,
                )
                self.assertEqual(CLAIMED, store.claim_execution(
                    task_owner, TENANT, "owner-A", generation=4,
                ).status)
                mark_dead_letter(
                    store, metrics,
                    {"task_id": task_owner, "tenant_id": TENANT},
                    "owner failure", execution_token="owner-A",
                )
                self.assertEqual("FAILED", store.get(task_owner, TENANT)["state"])
                self.assertEqual(
                    "owner failure", store.get(task_owner, TENANT)["error"],
                )
                alerts = store.list_alerts(TENANT)
                self.assertEqual(1, len(alerts))
                self.assertEqual("dlq:" + task_owner, alerts[0]["alert_key"])
                self.assertEqual(["dead_letters_total"], metrics.names)
                # A delivery that never claimed execution may still fail an
                # unowned task; it must not fail one with a current owner.
                other_tenant = TENANT + "-unclaimed"
                task_unclaimed = "dlq-unclaimed"
                store.create(
                    task_unclaimed, "org/a", 1, {"review_engine": "batched-v1"},
                    other_tenant,
                )
                mark_dead_letter(
                    store, metrics,
                    {"task_id": task_unclaimed, "tenant_id": other_tenant},
                    "pre-claim failure",
                )
                self.assertEqual(
                    "FAILED", store.get(task_unclaimed, other_tenant)["state"],
                )
                self.assertEqual(
                    "pre-claim failure", store.get(task_unclaimed, other_tenant)["error"],
                )
                self.assertEqual(1, len(store.list_alerts(other_tenant)))
                # A no-owner callback must not overwrite an owned task.
                other_tenant2 = TENANT + "-owned"
                task_owned = "dlq-owned"
                store.create(
                    task_owned, "org/a", 1, {"review_engine": "batched-v1"},
                    other_tenant2,
                )
                self.assertEqual(CLAIMED, store.claim_execution(
                    task_owned, other_tenant2, "owner-run", generation=5,
                ).status)
                store.transition(
                    task_owned,
                    TraceEvent(1, TaskState.EXECUTING, "working", utc_now()),
                    execution_token="owner-run",
                )
                mark_dead_letter(
                    store, metrics,
                    {"task_id": task_owned, "tenant_id": other_tenant2},
                    "unowned callback",
                )
                self.assertEqual(
                    "EXECUTING", store.get(task_owned, other_tenant2)["state"],
                )
                self.assertEqual([], store.list_alerts(other_tenant2))
            finally:
                store.close()

    def test_owned_store_fails_closed_for_unwrapped_mutations(self):
        from evoagent.adapters.stores.sqlite.store import TaskStore
        from evoagent.ports.stores.ownership import OwnedStore

        with TemporaryDirectory() as tmp:
            store = TaskStore(str(Path(tmp) / "owned.db"))
            try:
                task_id = "owned-store"
                store.create(
                    task_id, "org/a", 1, {"review_engine": "batched-v1"}, TENANT,
                )
                owned = OwnedStore(store, task_id, "owner-token")
                self.assertEqual(
                    "PENDING", owned.get(task_id, TENANT)["state"],
                )
                self.assertEqual({}, owned.load_checkpoints(task_id))
                self.assertFalse(owned.is_cancelled(task_id))
                with self.assertRaises(AttributeError):
                    owned.save_agent_memory({
                        "id": "m1", "tenant_id": TENANT, "repository": "org/a",
                        "task_id": task_id, "agent": "lead", "scope": "working",
                        "kind": "observation", "content": "x", "created_at": utc_now(),
                    })
                with self.assertRaises(AttributeError):
                    owned.record_agent_message(task_id, {
                        "sender": "lead", "recipient": "security",
                        "kind": "assignment", "content": {},
                    })
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
