"""Lease, duplicate-delivery and recovery behavior without external services."""
import copy
import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from evoagent.adapters.task_queue import DeliveryBusy, TaskQueue


class SimulatedRedis:
    def __init__(self):
        self.values = {}
        self.lock = threading.RLock()
        self.entries = []
        self.acks = []
        self.claims = []
        self.renewed = threading.Event()
        self.fail_renewal = False
        self.envelopes = []

    def get(self, key):
        with self.lock:
            value = self.values.get(key)
            if not value or value[1] <= time.monotonic():
                self.values.pop(key, None)
                return None
            return value[0]

    def set(self, key, value, nx=False, px=None, ex=None):
        with self.lock:
            if nx and self.get(key) is not None:
                return False
            self.values[key] = (value, time.monotonic() + (px / 1000 if px else ex or 86400))
            return True

    def eval(self, script, count, *args):
        with self.lock:
            keys, values = args[:count], args[count:]
            if script == TaskQueue.INIT_EPOCH:
                marker, gen = self.get(keys[0]), self.get(keys[1])
                if marker is not None:
                    if marker == values[0] and gen is not None:
                        return "ready"
                    return "unavailable"
                if gen is not None:
                    if values[0] == "0" and values[1] == "1":
                        self.set(keys[0], "0")
                        return "ready"
                    return "unavailable"
                if values[1] == "1":
                    self.set(keys[0], values[0])
                    self.set(keys[1], "0")
                    return "initialized"
                return "unavailable"
            if script == TaskQueue.CLAIM_DELIVERY:
                if self.get(keys[1]) is not None:
                    return ["done"]
                if self.get(keys[2]) is None:
                    return ["counter_unavailable"]
                if self.get(keys[2]) != values[2]:
                    return ["stale_epoch"]
                current = self.get(keys[3])
                if current is None:
                    return ["counter_unavailable"]
                if self.get(keys[0]) is not None:
                    return ["busy"]
                self.set(keys[0], values[0], nx=True, px=int(values[1]))
                number = int(current) + 1
                self.set(keys[3], str(number))
                return ["claimed", str(number)]
            if script == TaskQueue.RENEW_LOCK:
                if self.get(keys[0]) != values[0]:
                    return 0
                self.renewed.set()
                if self.fail_renewal:
                    return 0
                self.set(keys[0], values[0], px=int(values[1]))
            elif script == TaskQueue.RELEASE_LOCK:
                if self.get(keys[0]) != values[0]:
                    return 0
                self.values.pop(keys[0], None)
            elif script == TaskQueue.COMPLETE_ACK:
                if self.get(keys[0]) != values[0] or self.get(keys[2]) != values[1]:
                    return 0
                self.set(keys[1], "1", ex=int(values[2]))
                if values[4]:
                    self.xack(keys[3], values[3], values[4])
            elif script == TaskQueue.ACK_OWNED:
                if self.get(keys[0]) != values[0] or self.get(keys[1]) != values[1]:
                    return 0
                if values[3]:
                    self.xack(keys[2], values[2], values[3])
            elif script == TaskQueue.ACK_DONE_DUPLICATE:
                if self.get(keys[0]) is None:
                    return 0
                if values[1]:
                    self.xack(keys[1], values[0], values[1])
            elif script == TaskQueue.REQUEUE_ACK:
                if self.get(keys[0]) != values[0] or self.get(keys[1]) != values[1]:
                    return 0
                self.xadd(keys[2], {"envelope": values[4]})
                if values[3]:
                    self.xack(keys[2], values[2], values[3])
            elif script == TaskQueue.DEADLETTER:
                if self.get(keys[0]) != values[0] or self.get(keys[1]) != values[1]:
                    return 0
                self.envelopes.append(json.loads(values[2]))
            else:
                raise AssertionError("unexpected script")
            return 1

    def xclaim(self, *args, **kwargs):
        self.claims.append(args[4])
        return args[4]

    def xautoclaim(self, *args, **kwargs):
        with self.lock:
            entries, self.entries = self.entries[:1], self.entries[1:]
            return "0-0", entries, []

    def xack(self, *args):
        self.acks.append(args[-1])

    def xadd(self, stream, fields, **kwargs):
        self.envelopes.append(json.loads(fields["envelope"]))
        return "2-0"


def envelope(tenant="a"):
    return {"message_id": "same-task", "attempt": 0, "payload": {"task_id": "same-task", "tenant_id": tenant}}


class QueueDeliveryTests(unittest.TestCase):
    def queue(self, handler, redis=None, **options):
        queue = TaskQueue(handler, workers=1, lease_seconds=.12, **options)
        self.addCleanup(queue.close)
        queue._redis = redis
        if redis is not None:
            queue.bootstrap_delivery_epoch = True
            queue._prepare_redis_epoch()
        return queue

    def test_active_delivery_is_renewed_and_reclaimer_cannot_duplicate_it(self):
        redis = SimulatedRedis()
        started, finish = threading.Event(), threading.Event()
        calls = []

        def handler(payload):
            calls.append(payload)
            started.set()
            finish.wait(3)

        first, second = self.queue(handler, redis), self.queue(handler, redis)
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(first._deliver, envelope(), "1-0")
            try:
                self.assertTrue(started.wait(1))
                self.assertTrue(redis.renewed.wait(1))
                redis.entries = [("1-0", {"envelope": json.dumps(envelope())})]
                second._reclaim_stale()
                self.assertEqual(1, len(calls))
                self.assertEqual([], redis.acks)
                # Cross several lease periods; healthy renewal keeps ownership.
                time.sleep(.28)
                with self.assertRaises(DeliveryBusy):
                    second._deliver(envelope(), "2-0")
            finally:
                finish.set()
            self.assertEqual("completed", running.result(timeout=2).status)
        self.assertTrue(redis.claims)
        self.assertEqual("duplicate_done", second._deliver(envelope(), "2-0").status)
        self.assertEqual(1, len(calls))

    def test_lost_lease_is_neither_completed_nor_acknowledged(self):
        redis = SimulatedRedis()
        redis.fail_renewal = True

        def handler(_payload):
            self.assertTrue(redis.renewed.wait(1))

        queue = self.queue(handler, redis)
        redis.entries = [("1-0", {"envelope": json.dumps(envelope())})]
        queue._reclaim_stale()
        self.assertEqual([], redis.acks)
        key = queue._delivery_key(envelope())
        self.assertIsNone(redis.get("evoagent:delivery:done:" + key))

    def test_completed_delivery_is_deduplicated_but_another_tenant_is_independent(self):
        calls = []
        for redis in (None, SimulatedRedis()):
            queue = self.queue(lambda payload: calls.append(payload["tenant_id"]), redis)
            self.assertEqual("completed", queue._deliver(envelope("a")).status)
            self.assertEqual("duplicate_done", queue._deliver(envelope("a")).status)
            self.assertEqual("completed", queue._deliver(envelope("b")).status)
        self.assertEqual(["a", "b", "a", "b"], calls)

    def test_failed_attempt_requeues_and_does_not_mark_completion(self):
        redis = SimulatedRedis()
        attempts = []

        def handler(_payload):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("transient")

        queue = self.queue(handler, redis)
        self.assertEqual("retry_queued", queue._deliver(envelope()).status)
        self.assertEqual(1, redis.envelopes[0]["attempt"])
        self.assertEqual("completed", queue._deliver(redis.envelopes[0]).status)
        self.assertEqual("duplicate_done", queue._deliver(envelope()).status)
        self.assertEqual(2, len(attempts))

    def test_done_duplicate_acks_without_running_handler_or_rewriting_done(self):
        redis = SimulatedRedis()
        calls = []
        queue = self.queue(lambda payload: calls.append(payload), redis)
        item = envelope()
        done_key = "evoagent:delivery:done:" + queue._delivery_key(item)
        redis.values[done_key] = ("1", time.monotonic() + 100)
        result = queue._deliver(item, "7-0")
        self.assertEqual("duplicate_done", result.status)
        self.assertEqual([], calls)
        self.assertEqual(["7-0"], redis.acks)
        self.assertEqual("1", redis.get(done_key))

    def test_claim_reports_missing_generation_without_handler_ack_or_done(self):
        redis = SimulatedRedis()
        calls = []
        queue = self.queue(lambda payload: calls.append(payload), redis)
        redis.values.pop(queue.GENERATION, None)
        result = queue._deliver(envelope(), "8-0")
        self.assertEqual("counter_unavailable", result.status)
        self.assertEqual([], calls)
        self.assertEqual([], redis.acks)
        self.assertFalse(queue.coordination_ready)
        self.assertIsNone(redis.get(
            "evoagent:delivery:done:" + queue._delivery_key(envelope())
        ))

    def test_stale_owner_cannot_write_retry_dead_letter_or_completion(self):
        for mode, expected in (
            ("retry", "lease_lost"),
            ("dead", "lease_lost"),
            ("complete", "lease_lost"),
        ):
            with self.subTest(mode=mode):
                redis = SimulatedRedis()
                callbacks = []
                queue = self.queue(
                    None, redis, max_attempts=2 if mode == "retry" else 1,
                    on_dead_letter=lambda payload, error: callbacks.append(error),
                )
                item = envelope()
                lock_key = "evoagent:delivery:lock:" + queue._delivery_key(item)

                def handler(_payload):
                    # Simulate another worker taking the lease while this
                    # handler is still running (the secured write must fail).
                    redis.values[lock_key] = (
                        "other-owner", time.monotonic() + 100,
                    )
                    if mode != "complete":
                        raise RuntimeError("boom")

                queue.handler = handler
                result = queue._deliver(item, "9-0")
                self.assertEqual(expected, result.status)
                self.assertEqual([], redis.envelopes)
                self.assertEqual([], redis.acks)
                self.assertEqual([], callbacks)

    def test_epoch_switch_blocks_old_lease_completion(self):
        redis = SimulatedRedis()
        queue = self.queue(lambda payload: None, redis)
        item = envelope()
        original = queue.handler

        def handler(payload):
            redis.values[queue.EPOCH_KEY] = ("1", time.monotonic() + 100)
            return original(payload)

        queue.handler = handler
        result = queue._deliver(item, "10-0")
        self.assertEqual("lease_lost", result.status)
        self.assertEqual([], redis.acks)
        self.assertIsNone(redis.get(
            "evoagent:delivery:done:" + queue._delivery_key(item)
        ))

    def test_dead_letter_callback_failure_keeps_pending_then_recovers(self):
        redis = SimulatedRedis()
        queue = self.queue(None, redis, max_attempts=1)
        queue.handler = lambda payload: (_ for _ in ()).throw(
            RuntimeError("boom")
        )

        def failing_callback(payload, error):
            raise RuntimeError("callback failed")

        queue.on_dead_letter = failing_callback
        first = queue._deliver(envelope(), "1-0")
        self.assertEqual("dead_letter_pending", first.status)
        self.assertEqual([], redis.acks)
        self.assertEqual(1, len(redis.envelopes))
        callbacks = []
        queue.on_dead_letter = lambda payload, error: callbacks.append(error)
        second = queue._deliver(envelope(), "1-0")
        self.assertEqual("dead_lettered", second.status)
        self.assertEqual(["boom"], callbacks)
        self.assertEqual(["1-0"], redis.acks)

    def test_dead_letter_ack_failure_keeps_pending_and_can_confirm_later(self):
        redis = SimulatedRedis()
        callbacks = []
        queue = self.queue(
            None, redis, max_attempts=1,
            on_dead_letter=lambda payload, error: callbacks.append(error),
        )
        queue.handler = lambda payload: (_ for _ in ()).throw(
            RuntimeError("boom")
        )
        original_eval = redis.eval
        failed = []

        def eval_hook(script, count, *args):
            if script == TaskQueue.ACK_OWNED and not failed:
                failed.append(1)
                raise RuntimeError("simulated ack failure")
            return original_eval(script, count, *args)

        redis.eval = eval_hook
        with self.assertRaises(RuntimeError):
            queue._deliver(envelope(), "1-0")
        self.assertEqual([], redis.acks)
        self.assertEqual(["boom"], callbacks)
        self.assertIsNone(redis.get(
            "evoagent:delivery:done:" + queue._delivery_key(envelope())
        ))
        second = queue._deliver(envelope(), "1-0")
        self.assertEqual("dead_lettered", second.status)
        self.assertEqual(["1-0"], redis.acks)

    def test_redis_worker_recovers_after_temporary_connection_failure(self):
        redis = SimulatedRedis()
        queue = self.queue(lambda _payload: None, redis)
        reads = []

        def read(*args, **kwargs):
            reads.append(1)
            if len(reads) == 1:
                raise ConnectionError("temporary disconnect")
            queue._stop.set()
            return []

        redis.xreadgroup = read
        queue._redis_worker()
        self.assertEqual(2, len(reads))

    def test_redis_dead_letter_filter_paginates_past_other_tenants(self):
        redis = SimulatedRedis()
        queue = self.queue(lambda _payload: None, redis)
        pages = [
            [("2-0", {"envelope": json.dumps(envelope("b"))})],
            [("1-0", {"envelope": json.dumps(envelope("a"))})],
        ]
        redis.xrevrange = lambda *args, **kwargs: pages.pop(0) if pages else []
        self.assertEqual("a", queue.dead_letters(1, "a")[0]["payload"]["tenant_id"])


class MemoryQueueShutdownTests(unittest.TestCase):
    def test_memory_workers_are_daemon_and_close_is_bounded(self):
        started, release = threading.Event(), threading.Event()

        def handler(_payload):
            started.set()
            release.wait(5)

        queue = TaskQueue(handler, workers=1)
        try:
            queue.submit({"task_id": "blocked", "tenant_id": "default"})
            self.assertTrue(started.wait(2))
            self.assertTrue(queue._memory_workers)
            self.assertTrue(all(thread.daemon for thread in queue._memory_workers))
            begin = time.monotonic()
            queue.close(timeout=.2)
            self.assertLess(time.monotonic() - begin, 2)
            self.assertTrue(queue._memory_workers[0].is_alive())
        finally:
            release.set()
            queue.close(timeout=2)
        self.assertFalse(queue._memory_workers[0].is_alive())

    def test_memory_mode_runs_deliveries_once_and_deduplicates(self):
        calls = []
        queue = TaskQueue(lambda payload: calls.append(payload["task_id"]), workers=2)
        self.addCleanup(queue.close)
        queue.submit({"task_id": "same", "tenant_id": "default"}, message_id="same")
        deadline = time.monotonic() + 2
        while not calls and time.monotonic() < deadline:
            time.sleep(.01)
        queue.submit({"task_id": "same", "tenant_id": "default"}, message_id="same")
        time.sleep(.1)
        queue.close(timeout=3)
        self.assertEqual(["same"], calls)

    def test_memory_mode_swallows_duplicate_claims(self):
        release = threading.Event()
        calls = []

        def handler(payload):
            calls.append(payload["task_id"])
            release.wait(3)

        queue = TaskQueue(handler, workers=2)
        try:
            queue.submit({"task_id": "same", "tenant_id": "default"}, message_id="same")
            deadline = time.monotonic() + 2
            while not calls and time.monotonic() < deadline:
                time.sleep(.01)
            queue.submit({"task_id": "same", "tenant_id": "default"}, message_id="same")
            time.sleep(.1)
            self.assertEqual(["same"], calls)
        finally:
            release.set()
            queue.close(timeout=3)


class CancelledDeliveryTests(unittest.TestCase):
    def test_cancelled_task_is_not_retried_or_dead_lettered(self):
        from evoagent.agent.runtime import RuntimeCancelled

        calls, dead = [], []

        def handler(payload):
            calls.append(payload["task_id"])
            raise RuntimeCancelled("Task was cancelled")

        queue = TaskQueue(
            handler, workers=1, max_attempts=3,
            on_dead_letter=lambda payload, error: dead.append(error),
        )
        self.addCleanup(queue.close)
        queue.submit({"task_id": "cancelled", "tenant_id": "default"}, message_id="cancelled")
        deadline = time.monotonic() + 2
        while not calls and time.monotonic() < deadline:
            time.sleep(.01)
        queue.close(timeout=2)
        self.assertEqual(["cancelled"], calls)
        self.assertEqual([], dead)
        self.assertEqual([], queue.dead_letters())

    def test_retry_delay_backs_off_and_is_capped(self):
        queue = TaskQueue(lambda payload: None, workers=1)
        self.addCleanup(queue.close)
        self.assertLess(queue._retry_delay({"attempt": 1}), 1.5)
        self.assertLessEqual(queue._retry_delay({"attempt": 20}), 10.5)
