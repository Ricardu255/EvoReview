"""Round-3 F02 regressions: epoch fencing and atomic dead-letter resolution."""
import tempfile
import unittest
from pathlib import Path

from evoagent.adapters.stores.sqlite.store import TaskStore
from evoagent.app.review_failures import mark_dead_letter
from evoagent.domain.models import TaskState, TraceEvent
from evoagent.errors import ExecutionOwnershipLost
from evoagent.ports.execution import (
    CLAIMED, DEAD_LETTER_ALREADY_FAILED, DEAD_LETTER_APPLIED,
    DEAD_LETTER_OWNED_CONFLICT, DEAD_LETTER_TERMINAL_CANCELLED, GENERATION_CONFLICT,
    STALE_EPOCH, STALE_ROUND, DEAD_LETTER_STALE_TOKEN,
)
from evoagent.time_utils import utc_now


class Metrics:
    def __init__(self):
        self.names = []

    def inc(self, name, value=1.0):
        self.names.append(name)


class Round3OwnershipStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = TaskStore(str(Path(self._tmp.name) / "round3.db"))
        self.addCleanup(self.store.close)
        self.addCleanup(self._tmp.cleanup)

    def task(self, task_id="t", payload=None):
        self.store.create(task_id, "org/a", 1, payload or {}, "tenant")
        return task_id

    def test_epoch_switch_rejects_old_owner_and_token_then_new_owner_takes_over(self):
        task = self.task()
        self.store.initialize_queue_delivery_epoch()
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, "tenant", "old-A", generation=100, epoch=0,
            ).status,
        )
        self.assertEqual(1, self.store.advance_queue_delivery_epoch())
        with self.assertRaises(ExecutionOwnershipLost):
            self.store.save_checkpoint(
                task, "stale", {"bad": True}, execution_token="old-A",
            )
        self.assertFalse(self.store.execution_owned(task, "old-A"))
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, "tenant", "B", generation=1, epoch=1,
            ).status,
        )
        self.assertTrue(self.store.execution_owned(task, "B"))
        self.assertEqual(
            STALE_EPOCH,
            self.store.claim_execution(
                task, "tenant", "old-A-late", generation=999, epoch=0,
            ).status,
        )
        self.assertEqual(
            GENERATION_CONFLICT,
            self.store.claim_execution(
                task, "tenant", "B-equal", generation=1, epoch=1,
            ).status,
        )
        self.assertEqual(
            STALE_EPOCH,
            self.store.claim_execution(
                task, "tenant", "missing-epoch", generation=1000,
            ).status,
        )
        self.store.save_checkpoint(
            task, "new-epoch", {"ok": True}, execution_token="B",
        )

    def test_unowned_dead_letter_is_inert_after_b_first_claim(self):
        task = self.task()
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, "tenant", "B", generation=2, epoch=0,
            ).status,
        )
        self.store.transition(
            task, TraceEvent(1, TaskState.EXECUTING, "B runs", utc_now()),
            execution_token="B",
        )
        metrics = Metrics()
        mark_dead_letter(
            self.store, metrics, {"task_id": task, "tenant_id": "tenant"},
            "old unowned callback",
        )
        current = self.store.get(task, "tenant")
        self.assertEqual("EXECUTING", current["state"])
        self.assertIsNone(current["error"])
        self.assertEqual(1, len(current["trace"]))
        self.assertEqual([], self.store.list_alerts("tenant"))
        self.assertEqual([], metrics.names)

    def test_unowned_dead_letter_across_resume_does_not_touch_new_round(self):
        task = self.task()
        metrics = Metrics()
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, "tenant", "B", generation=2, epoch=0,
            ).status,
        )
        self.store.fail(
            task, "B failed",
            TraceEvent(1, TaskState.FAILED, "B failed", utc_now()),
            execution_token="B",
        )
        self.assertTrue(self.store.prepare_resume(
            task, "tenant", expected_state="FAILED", previous_id="",
            resume_id="new-round",
        ))
        mark_dead_letter(
            self.store, metrics, {"task_id": task, "tenant_id": "tenant"},
            "old unowned callback",
        )
        current = self.store.get(task, "tenant")
        self.assertEqual("PENDING", current["state"])
        self.assertEqual("new-round", current["input"]["resume_id"])
        self.assertIsNone(current["error"])
        self.assertEqual([], self.store.list_alerts("tenant"))
        self.assertEqual([], metrics.names)

    def test_unowned_first_legal_failure_then_b_takeover_keeps_history(self):
        task = self.task()
        metrics = Metrics()
        mark_dead_letter(
            self.store, metrics, {"task_id": task, "tenant_id": "tenant"},
            "legitimate pre-claim failure",
        )
        current = self.store.get(task, "tenant")
        self.assertEqual("FAILED", current["state"])
        self.assertEqual("legitimate pre-claim failure", current["error"])
        self.assertEqual(1, len(self.store.list_alerts("tenant")))
        self.assertEqual(["dead_letters_total"], metrics.names)
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, "tenant", "B", generation=2, epoch=0,
            ).status,
        )
        self.store.transition(
            task, TraceEvent(2, TaskState.EXECUTING, "B retry", utc_now()),
            execution_token="B",
        )
        current = self.store.get(task, "tenant")
        self.assertEqual("EXECUTING", current["state"])
        self.assertTrue(self.store.execution_owned(task, "B"))
        self.assertEqual(
            "legitimate pre-claim failure", current["error"],
        )
        self.assertEqual(
            ["FAILED", "EXECUTING"], [item["state"] for item in current["trace"]],
        )

    def test_duplicate_owner_dead_letter_does_not_duplicate_event_or_alert(self):
        task = self.task()
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, "tenant", "A", generation=1, epoch=0,
            ).status,
        )
        metrics = Metrics()
        mark_dead_letter(
            self.store, metrics, {"task_id": task, "tenant_id": "tenant"},
            "owner failure", execution_token="A",
        )
        first = self.store.get(task, "tenant")
        self.assertEqual("FAILED", first["state"])
        self.assertEqual(1, len(self.store.list_alerts("tenant")))
        self.assertEqual(["dead_letters_total"], metrics.names)
        mark_dead_letter(
            self.store, metrics, {"task_id": task, "tenant_id": "tenant"},
            "owner failure", execution_token="A",
        )
        second = self.store.get(task, "tenant")
        self.assertEqual(len(first["trace"]), len(second["trace"]))
        self.assertEqual(1, len(self.store.list_alerts("tenant")))
        self.assertEqual(["dead_letters_total"], metrics.names)
        result = self.store.resolve_dead_letter(
            task, "tenant", None, "owner failure",
            execution_token="A", execution_epoch=0,
        )
        self.assertEqual(DEAD_LETTER_ALREADY_FAILED, result.status)
        self.assertFalse(result.alert_created)
        self.assertFalse(result.state_written)

    def test_terminal_cancel_and_old_epoch_dead_letter_are_noops(self):
        task = self.task()
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, "tenant", "A", generation=1, epoch=0,
            ).status,
        )
        self.store.cancel(
            task, TraceEvent(1, TaskState.CANCELLED, "cancelled", utc_now()),
            execution_token="A",
        )
        result = self.store.resolve_dead_letter(
            task, "tenant", None, "old failure", execution_token="A",
            execution_epoch=0,
        )
        self.assertEqual(DEAD_LETTER_TERMINAL_CANCELLED, result.status)
        self.assertFalse(result.state_written)
        self.assertFalse(result.alert_created)
        self.assertEqual([], self.store.list_alerts("tenant"))
        self.assertEqual(
            "CANCELLED", self.store.get(task, "tenant")["state"],
        )

        other = self.task("epoch-dead-letter")
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                other, "tenant", "old-A", generation=1, epoch=0,
            ).status,
        )
        self.assertEqual(1, self.store.advance_queue_delivery_epoch())
        metrics = Metrics()
        mark_dead_letter(
            self.store, metrics, {"task_id": other, "tenant_id": "tenant"},
            "old epoch failure", execution_token="old-A", execution_epoch=0,
        )
        self.assertEqual(
            "EXECUTING" if self.store.get(other, "tenant")["state"] == "EXECUTING"
            else "PENDING",
            self.store.get(other, "tenant")["state"],
        )
        self.assertEqual([], metrics.names)

    def test_resolve_dead_letter_reports_explicit_refusal_reasons(self):
        task = self.task()
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, "tenant", "B", generation=2, epoch=0,
            ).status,
        )
        self.assertEqual(
            DEAD_LETTER_OWNED_CONFLICT,
            self.store.resolve_dead_letter(
                task, "tenant", None, "unowned", execution_epoch=0,
            ).status,
        )
        self.store.fail(
            task, "B failed",
            TraceEvent(1, TaskState.FAILED, "B failed", utc_now()),
            execution_token="B",
        )
        self.assertEqual(
            DEAD_LETTER_STALE_TOKEN,
            self.store.resolve_dead_letter(
                task, "tenant", None, "stale token",
                execution_token="A", execution_epoch=0,
            ).status,
        )
        self.assertEqual(
            STALE_ROUND,
            self.store.resolve_dead_letter(
                task, "tenant", "other-round", "old round",
                execution_token="B", execution_epoch=0,
            ).status,
        )

    def test_cross_round_open_alert_is_merged_but_new_failure_is_recorded(self):
        task = self.task()
        metrics = Metrics()
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, "tenant", "A", generation=1, epoch=0,
            ).status,
        )
        first = self.store.resolve_dead_letter(
            task, "tenant", None, "first failure",
            execution_token="A", execution_epoch=0,
        )
        self.assertEqual(DEAD_LETTER_APPLIED, first.status)
        self.assertTrue(first.alert_created)
        self.assertTrue(self.store.prepare_resume(
            task, "tenant", expected_state="FAILED", previous_id="",
            resume_id="round-2",
        ))
        self.assertEqual(
            CLAIMED,
            self.store.claim_execution(
                task, "tenant", "B", generation=2, epoch=0,
                expected_resume_id="round-2",
            ).status,
        )
        self.store.fail(
            task, "B second failure",
            TraceEvent(1, TaskState.FAILED, "B failed", utc_now()),
            execution_token="B",
        )
        second = self.store.resolve_dead_letter(
            task, "tenant", "round-2", "second failure",
            execution_token="B", execution_epoch=0,
        )
        self.assertEqual(DEAD_LETTER_ALREADY_FAILED, second.status)
        self.assertFalse(second.alert_created)
        self.assertEqual(1, len(self.store.list_alerts("tenant")))
        self.assertIn("second failure", self.store.get(task, "tenant")["error"])


class BootstrapEpochWiringTests(unittest.TestCase):
    def container(self, store, redis_url="redis://queue"):
        from types import SimpleNamespace
        from evoagent.bootstrap import ServiceContainer

        container = ServiceContainer.__new__(ServiceContainer)
        container.settings = SimpleNamespace(
            async_workers=1, redis_url=redis_url, queue_max_attempts=3,
            queue_lease_seconds=1, queue_stream_maxlen=100, queue_dlq_maxlen=10,
        )
        container.store = store
        return container

    def test_first_init_creates_epoch_row_only_after_queue_keys_are_ready(self):
        from unittest.mock import patch

        class Store:
            def __init__(self, ready):
                self.ready = ready
                self.calls = []

            def queue_delivery_epoch_initialized(self):
                self.calls.append("initialized")
                return False

            def queue_delivery_epoch(self):
                self.calls.append("epoch")
                return 0

            def initialize_queue_delivery_epoch(self):
                self.calls.append(("initialize", self.ready))
                return 0

        class Queue:
            coordination_ready = True

            def __init__(self, *args, **kwargs):
                self.args, self.kwargs = args, kwargs

        events = {}
        with patch("evoagent.bootstrap.TaskQueue", Queue):
            store = Store(True)
            queue = self.container(store).build_queue(lambda p: None, lambda p, e: None)
            self.assertTrue(queue.kwargs["bootstrap_delivery_epoch"])
            self.assertEqual(0, queue.kwargs["delivery_epoch"])
            self.assertEqual(["initialized", "epoch", ("initialize", True)], store.calls)
            Queue.coordination_ready = False
            store = Store(False)
            queue = self.container(store).build_queue(lambda p: None, lambda p, e: None)
            self.assertFalse("initialize" in [str(item) for item in store.calls])
            self.assertEqual(["initialized", "epoch"], store.calls)
            self.assertEqual(0, queue.kwargs["delivery_epoch"])

    def test_initialized_database_uses_current_epoch_without_reinitializing(self):
        from unittest.mock import patch

        class Store:
            def __init__(self):
                self.calls = []

            def queue_delivery_epoch_initialized(self):
                self.calls.append("initialized")
                return True

            def queue_delivery_epoch(self):
                self.calls.append("epoch")
                return 3

            def initialize_queue_delivery_epoch(self):
                raise AssertionError("must not reinitialize")

        class Queue:
            coordination_ready = False

            def __init__(self, *args, **kwargs):
                self.kwargs = kwargs

        with patch("evoagent.bootstrap.TaskQueue", Queue):
            store = Store()
            queue = self.container(store).build_queue(lambda p: None, lambda p, e: None)
            self.assertEqual(3, queue.kwargs["delivery_epoch"])
            self.assertFalse(queue.kwargs["bootstrap_delivery_epoch"])
            self.assertEqual(["initialized", "epoch"], store.calls)


if __name__ == "__main__":
    unittest.main()
