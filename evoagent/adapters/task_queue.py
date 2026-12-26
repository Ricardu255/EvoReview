"""Durable task delivery with ACK, leases, retry backoff and a dead-letter queue."""
import json
import hashlib
from collections import OrderedDict
from contextlib import contextmanager
import logging
import queue
import random
import socket
import threading
import time
import uuid
from typing import Any, Callable, Dict, Optional

from ..errors import PermanentTaskError, TaskCancelled


logger = logging.getLogger("evoagent")


class DeliveryBusy(RuntimeError):
    """Another worker owns this logical delivery; leave the stream entry pending."""


class TaskQueue:
    STREAM = "evoagent:review:stream"
    DLQ = "evoagent:review:dlq"
    GROUP = "evoagent-workers"
    RENEW_LOCK = "if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('pexpire',KEYS[1],ARGV[2]) else return 0 end"
    RELEASE_LOCK = "if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('del',KEYS[1]) else return 0 end"
    COMPLETE = "if redis.call('get',KEYS[1]) == ARGV[1] then redis.call('set',KEYS[2],'1','EX',ARGV[2]); return 1 else return 0 end"

    def __init__(
        self, handler: Callable[[Dict[str, Any]], None], workers: int = 2,
        redis_url: str = "", max_attempts: int = 3, lease_seconds: int = 60,
        on_dead_letter: Optional[Callable[[Dict[str, Any], str], None]] = None,
        stream_maxlen: int = 100_000, dlq_maxlen: int = 10_000,
    ):
        self.handler = handler
        self.redis_url = redis_url
        self.max_attempts = max(1, int(max_attempts))
        self.lease_seconds = lease_seconds
        self.stream_maxlen = max(1, int(stream_maxlen))
        self.dlq_maxlen = max(1, int(dlq_maxlen))
        self.on_dead_letter = on_dead_letter
        self.workers = max(1, int(workers))
        self._workers = []
        self._memory_workers = []
        self._workers_lock = threading.Lock()
        self._redis = None
        self._memory: queue.Queue = queue.Queue()
        self._memory_dlq = []
        self._active = set()
        self._completed = OrderedDict()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.consumer = "%s-%s" % (socket.gethostname(), uuid.uuid4().hex[:8])
        if redis_url:
            try:
                import redis
            except ImportError as exc:
                raise RuntimeError("Redis mode requires: pip install redis") from exc
            self._redis = redis.Redis.from_url(redis_url, decode_responses=True)
            self._redis.ping()
            try:
                self._redis.xgroup_create(self.STREAM, self.GROUP, id="0", mkstream=True)
            except redis.ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
            for _ in range(workers):
                # Daemon workers let a shutdown timer bound process exit while
                # a slow handler is still running.
                thread = threading.Thread(
                    target=self._redis_worker,
                    name="evoagent-worker-%d" % len(self._workers),
                    daemon=True,
                )
                thread.start()
                self._workers.append(thread)

    @property
    def backend(self) -> str:
        return "redis-streams" if self._redis else "memory-acked"

    def health_check(self) -> bool:
        """Readiness check for the queue backend."""
        if not self._redis:
            return True
        try:
            return bool(self._redis.ping())
        except Exception:
            return False

    def submit(self, payload: Dict[str, Any], message_id: str = "") -> str:
        envelope = {
            "message_id": message_id or str(payload.get("task_id") or uuid.uuid4()),
            "attempt": 0,
            "payload": payload,
            "submitted_at": time.time(),
        }
        if self._redis:
            # Do not use MAXLEN here: Redis can trim entries that are still in
            # the consumer group's pending list.  _maybe_trim() removes only
            # entries older than the oldest pending entry.
            self._redis.xadd(
                self.STREAM, {"envelope": json.dumps(envelope, ensure_ascii=False)},
            )
        else:
            self._submit_delivery(envelope)
        return envelope["message_id"]

    def _submit_delivery(self, envelope: Dict[str, Any]) -> None:
        if self._stop.is_set():
            return
        self._ensure_memory_workers()
        self._memory.put(envelope)

    def _ensure_memory_workers(self) -> None:
        with self._workers_lock:
            if self._memory_workers:
                return
            for _ in range(self.workers):
                thread = threading.Thread(
                    target=self._memory_worker,
                    name="evoagent-memory-worker-%d" % len(self._memory_workers),
                    daemon=True,
                )
                thread.start()
                self._memory_workers.append(thread)

    def _memory_worker(self) -> None:
        while True:
            try:
                envelope = self._memory.get(timeout=0.5)
            except queue.Empty:
                if self._stop.is_set():
                    return
                continue
            if self._stop.is_set():
                return
            try:
                self._deliver(envelope)
            except DeliveryBusy:
                # A duplicate physical delivery is already owned elsewhere.
                pass
            except Exception:
                logger.exception("unexpected memory queue delivery failure")
            finally:
                self._memory.task_done()

    @staticmethod
    def _delivery_key(envelope):
        payload = envelope.get("payload") or {}
        return hashlib.sha256(json.dumps([
            payload.get("tenant_id", "default"), envelope["message_id"],
        ], separators=(",", ":")).encode("utf-8")).hexdigest()

    @contextmanager
    def _delivery_claim(self, envelope, redis_id=""):
        key = self._delivery_key(envelope)
        if not self._redis:
            with self._lock:
                if self._completed.get(key, 0) > time.time():
                    cached = True
                else:
                    cached = False
                    if key in self._active:
                        raise DeliveryBusy("delivery is already running")
                    self._active.add(key)
            try:
                yield None if cached else {"key": key}
            finally:
                if not cached:
                    with self._lock:
                        self._active.discard(key)
            return
        lock_key, done_key = "evoagent:delivery:lock:" + key, "evoagent:delivery:done:" + key
        if self._redis.get(done_key):
            yield None
            return
        token = uuid.uuid4().hex
        lease_ms = max(100, int(self.lease_seconds * 1000))
        if not self._redis.set(lock_key, token, nx=True, px=lease_ms):
            raise DeliveryBusy("delivery is owned by another worker")
        stopped, lost = threading.Event(), threading.Event()

        def renew():
            while not stopped.wait(lease_ms / 3000):
                try:
                    if not self._redis.eval(self.RENEW_LOCK, 1, lock_key, token, lease_ms):
                        lost.set()
                        return
                    if redis_id:
                        self._redis.xclaim(self.STREAM, self.GROUP, self.consumer, 0, [redis_id], justid=True)
                except Exception:
                    lost.set()
                    return

        heartbeat = threading.Thread(target=renew, name="evoagent-lease", daemon=True)
        heartbeat.start()
        try:
            yield None if self._redis.get(done_key) else {
                "key": key, "lock_key": lock_key, "done_key": done_key,
                "token": token, "lost": lost,
            }
        finally:
            stopped.set()
            heartbeat.join(timeout=1)
            try:
                self._redis.eval(self.RELEASE_LOCK, 1, lock_key, token)
            except Exception:
                pass  # An abandoned lock expires; never delete a new owner's lock.

    def _mark_completed(self, claim):
        if self._redis:
            if claim["lost"].is_set() or not self._redis.eval(
                self.COMPLETE, 2, claim["lock_key"], claim["done_key"], claim["token"], 86400,
            ):
                raise DeliveryBusy("delivery lease was lost before completion")
        else:
            with self._lock:
                self._completed[claim["key"]] = time.time() + 86400
                while len(self._completed) > 10000:
                    self._completed.popitem(last=False)

    def _deliver(self, envelope: Dict[str, Any], redis_id: str = "") -> bool:
        with self._delivery_claim(envelope, redis_id) as claim:
            if claim is None:
                return True
            return self._deliver_owned(envelope, claim)

    def _deliver_owned(self, envelope, claim) -> bool:
        envelope["attempt"] = int(envelope.get("attempt", 0)) + 1
        try:
            self.handler(envelope["payload"])
        except DeliveryBusy:
            raise
        except TaskCancelled:
            # A cancelled task is a successful no-op for delivery: retrying
            # would only re-raise the cancellation, and a dead letter would
            # page an operator for something the user asked for.
            logger.info(
                "task %s was cancelled; delivery is complete",
                (envelope.get("payload") or {}).get("task_id", "unknown"),
            )
            self._mark_completed(claim)
            return True
        except PermanentTaskError as exc:
            self._dead_letter(envelope, str(exc))
            return False
        except Exception as exc:
            if envelope["attempt"] >= self.max_attempts:
                self._dead_letter(envelope, str(exc))
            elif self._redis:
                # Back off in the Redis path too; the worker honours
                # ``retry_after`` before delivering the requeued entry.
                envelope["retry_after"] = time.time() + self._retry_delay(envelope)
                self._redis.xadd(
                    self.STREAM, {"envelope": json.dumps(envelope, ensure_ascii=False)},
                )
            else:
                timer = threading.Timer(
                    self._retry_delay(envelope), self._submit_memory, args=(envelope,)
                )
                timer.daemon = True
                timer.start()
            return False
        self._mark_completed(claim)
        return True

    @staticmethod
    def _retry_delay(envelope: Dict[str, Any]) -> float:
        """Exponential backoff with jitter, capped to keep leases meaningful."""
        attempt = max(1, int(envelope.get("attempt", 1)))
        return min(2 ** (attempt - 1), 10) + random.uniform(0, 0.5)

    def _wait_for_retry(self, envelope: Dict[str, Any]) -> bool:
        """Sleep until ``retry_after``; return False when shutdown interrupts."""
        remaining = float(envelope.get("retry_after", 0) or 0) - time.time()
        if remaining <= 0:
            return not self._stop.is_set()
        return not self._stop.wait(min(remaining, 10.0))

    def _submit_memory(self, envelope: Dict[str, Any]) -> None:
        if not self._stop.is_set():
            self._submit_delivery(envelope)

    def _redis_worker(self) -> None:
        reclaim_cursor = "0-0"
        while not self._stop.is_set():
            try:
                reclaim_cursor = self._reclaim_stale(reclaim_cursor)
                messages = self._redis.xreadgroup(
                    self.GROUP, self.consumer, {self.STREAM: ">"}, count=1, block=1000
                )
            except Exception:
                self._stop.wait(1)
                continue
            for _stream, entries in messages:
                for redis_id, fields in entries:
                    try:
                        envelope = json.loads(fields["envelope"])
                    except Exception as exc:
                        envelope = {
                            "message_id": redis_id, "attempt": self.max_attempts,
                            "payload": {}, "submitted_at": time.time(),
                        }
                        self._dead_letter(envelope, "invalid queue envelope: %s" % exc)
                        self._redis.xack(self.STREAM, self.GROUP, redis_id)
                        continue
                    try:
                        if not self._wait_for_retry(envelope):
                            return
                        self._deliver(envelope, redis_id)
                        # ACK only after work completed or was safely requeued/DLQed.
                        self._redis.xack(self.STREAM, self.GROUP, redis_id)
                        self._maybe_trim()
                    except Exception:
                        # Infrastructure failure: leave pending for lease recovery.
                        continue

    def _maybe_trim(self) -> None:
        """Trim only entries older than the oldest pending delivery."""
        if not self._redis:
            return
        try:
            if int(self._redis.xlen(self.STREAM)) <= self.stream_maxlen:
                return
            pending = self._redis.xpending(self.STREAM, self.GROUP)
            threshold = ""
            if isinstance(pending, dict) and int(pending.get("pending") or 0) > 0:
                threshold = str(pending.get("min") or "")
            else:
                for group in self._redis.xinfo_groups(self.STREAM):
                    if str(group.get("name")) == self.GROUP:
                        threshold = str(group.get("last-delivered-id") or "")
                        break
            if threshold and threshold not in {"0-0", "0"}:
                self._redis.xtrim(self.STREAM, minid=threshold, approximate=True)
        except Exception:
            logger.debug("stream trim skipped", exc_info=True)

    def _reclaim_stale(self, cursor: str = "0-0") -> str:
        """Scan one page per poll so new deliveries still get a turn."""
        try:
            result = self._redis.xautoclaim(
                self.STREAM, self.GROUP, self.consumer,
                min_idle_time=int(self.lease_seconds * 1000), start_id=cursor, count=1,
            )
            # An empty page can have a continuation when earlier leases are live.
            # Redis returns 0-0 at the end, starting the next sweep from the head.
            cursor = result[0]
            entries = result[1] if len(result) > 1 else []
            for redis_id, fields in entries:
                try:
                    envelope = json.loads(fields["envelope"])
                except Exception as exc:
                    self._dead_letter({
                        "message_id": redis_id, "attempt": self.max_attempts,
                        "payload": {}, "submitted_at": time.time(),
                    }, "invalid replayed queue envelope: %s" % exc)
                    self._redis.xack(self.STREAM, self.GROUP, redis_id)
                    continue
                self._deliver(envelope, redis_id)
                self._redis.xack(self.STREAM, self.GROUP, redis_id)
                self._maybe_trim()
        except Exception:
            # A failed delivery stays pending. Keep polling for new work even
            # when the Redis server does not support XAUTOCLAIM.
            logger.debug("pending delivery reclaim failed", exc_info=True)
        return cursor

    def _dead_letter(self, envelope: Dict[str, Any], error: str) -> None:
        item = {**envelope, "error": error[:2000], "failed_at": time.time()}
        if self._redis:
            self._redis.xadd(
                self.DLQ, {"envelope": json.dumps(item, ensure_ascii=False)},
                maxlen=self.dlq_maxlen, approximate=True,
            )
        else:
            with self._lock:
                self._memory_dlq.append(item)
                if len(self._memory_dlq) > self.dlq_maxlen:
                    del self._memory_dlq[:len(self._memory_dlq) - self.dlq_maxlen]
        if self.on_dead_letter:
            self.on_dead_letter(envelope.get("payload") or {}, item["error"])

    def dead_letters(self, limit: int = 100, tenant_id: Optional[str] = None) -> list:
        limit = max(1, min(int(limit), 500))
        if self._redis:
            values = []
            cursor = "+"
            while len(values) < limit:
                rows = self._redis.xrevrange(self.DLQ, max=cursor, count=100)
                if not rows:
                    break
                for _id, fields in rows:
                    item = json.loads(fields["envelope"])
                    if tenant_id is None or (item.get("payload") or {}).get("tenant_id", "default") == tenant_id:
                        values.append(item)
                cursor = "(" + rows[-1][0]
            return values[:limit]
        with self._lock:
            return [item for item in reversed(self._memory_dlq)
                    if tenant_id is None or (item.get("payload") or {}).get("tenant_id", "default") == tenant_id][:limit]

    def _remove_dead_letter(self, message_id: str, tenant_id: Optional[str]) -> None:
        if self._redis:
            cursor = "+"
            while True:
                rows = self._redis.xrevrange(self.DLQ, max=cursor, count=100)
                if not rows:
                    return
                for redis_id, fields in rows:
                    item = json.loads(fields["envelope"])
                    if item.get("message_id") != message_id:
                        continue
                    if tenant_id is not None and (
                        (item.get("payload") or {}).get("tenant_id", "default")
                        != tenant_id
                    ):
                        continue
                    self._redis.xdel(self.DLQ, redis_id)
                    return
                cursor = "(" + rows[-1][0]
            return
        with self._lock:
            self._memory_dlq[:] = [
                item for item in self._memory_dlq
                if item.get("message_id") != message_id
                or (tenant_id is not None and (
                    (item.get("payload") or {}).get("tenant_id", "default")
                    != tenant_id
                ))
            ]

    def replay_dead_letter(self, message_id: str, tenant_id: Optional[str] = None) -> bool:
        for item in self.dead_letters(500, tenant_id):
            if item.get("message_id") == message_id:
                payload = item.get("payload") or {}
                self.submit(payload, message_id=message_id)
                try:
                    self._remove_dead_letter(message_id, tenant_id)
                except Exception:
                    # The replay has already been enqueued; a stale DLQ entry is
                    # preferable to reporting a failed replay.
                    logger.exception("failed to remove replayed dead letter %s", message_id)
                return True
        return False

    def close(self, wait: bool = True, timeout: Optional[float] = None) -> None:
        """Stop delivery.  By default, wait for in-flight work; queued items are dropped.

        Workers are daemon threads, so a timed-out shutdown never blocks
        interpreter exit.  Callers that shut the process down — or delete the
        store, like tests — must not race a worker thread that still holds an
        open connection; pass ``wait=False`` only when returning immediately
        matters more than a clean teardown.  ``timeout`` bounds the wait for
        embedders that cannot block on a long-running review.
        """
        self._stop.set()
        if not wait:
            return
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in list(self._workers) + list(self._memory_workers):
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            thread.join(remaining)
            if deadline is not None and time.monotonic() >= deadline:
                break
