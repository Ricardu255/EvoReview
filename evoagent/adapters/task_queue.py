"""Durable task delivery with leases, epoch/generation, retry and dead letters."""
from dataclasses import dataclass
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

from ..errors import ExecutionOwnershipLost, PermanentTaskError, TaskCancelled
from ..ports.execution import (
    OUTCOME_COMPLETED, OUTCOME_DEFERRED, OUTCOME_TERMINAL_NOOP,
    reset_delivery, set_delivery,
)


logger = logging.getLogger("evoagent")

# Delivery results are explicit; no caller relies on their truthiness.
RESULT_COMPLETED = "completed"
RESULT_DUPLICATE_DONE = "duplicate_done"
RESULT_DEFERRED = "deferred"
RESULT_LEASE_LOST = "lease_lost"
RESULT_RETRY_QUEUED = "retry_queued"
RESULT_DEAD_LETTERED = "dead_lettered"
RESULT_DEAD_LETTER_PENDING = "dead_letter_pending"
RESULT_COORDINATION_UNAVAILABLE = "coordination_unavailable"
RESULT_STALE_EPOCH = "stale_epoch"
RESULT_COUNTER_UNAVAILABLE = "counter_unavailable"


@dataclass(frozen=True)
class DeliveryResult:
    status: str
    reason: str = ""

    def __bool__(self):
        raise TypeError("DeliveryResult must be checked with its explicit status")


class DeliveryBusy(RuntimeError):
    """Another worker owns this logical delivery; leave the stream entry pending."""


class TaskQueue:
    STREAM = "evoagent:review:stream"
    DLQ = "evoagent:review:dlq"
    GROUP = "evoagent-workers"
    EPOCH_KEY = "evoagent:delivery:epoch"
    GENERATION = "evoagent:delivery:generation"

    RENEW_LOCK = "if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('pexpire',KEYS[1],ARGV[2]) else return 0 end"
    RELEASE_LOCK = "if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('del',KEYS[1]) else return 0 end"
    ACK_OWNED = (
        "if redis.call('get',KEYS[1]) ~= ARGV[1] then return 0 end "
        "if redis.call('get',KEYS[2]) ~= ARGV[2] then return 0 end "
        "if ARGV[4] == '' then return 1 end "
        "return redis.call('xack',KEYS[3],ARGV[3],ARGV[4])"
    )
    ACK_DONE_DUPLICATE = (
        "if redis.call('exists',KEYS[1]) == 1 then "
        "if ARGV[2] ~= '' then return redis.call('xack',KEYS[2],ARGV[1],ARGV[2]) end "
        "return 1 end return 0"
    )
    # Redis INCR accepts canonical signed integers. Check the decimal string
    # before taking the lease: a Lua error would not roll back SET NX.
    _COUNTER_CHECK = """
local function valid(v)
  return type(v) == 'string' and (v == '0' or v:match('^[1-9]%d*$'))
      and (#v < 19 or (#v == 19 and v < '9223372036854775807'))
end
"""
    INIT_EPOCH = _COUNTER_CHECK + """
local marker = redis.pcall('GET', KEYS[1])
local gen = redis.pcall('GET', KEYS[2])
local epoch = ARGV[1]
local fresh = ARGV[2] == '1'
if not valid(epoch) then return 'unavailable' end
if marker then
  if not valid(marker) then return 'unavailable' end
  if marker == epoch then
    if gen and valid(gen) then return 'ready' end
    return 'unavailable'
  end
  if #marker < #epoch or (#marker == #epoch and marker < epoch) then
    if gen and not valid(gen) then return 'unavailable' end
    if not gen then redis.call('SET', KEYS[2], '0') end
    redis.call('SET', KEYS[1], epoch)
    return 'initialized'
  end
  return 'stale_epoch'
end
if gen then
  if epoch == '0' and fresh and valid(gen) then
    redis.call('SET', KEYS[1], '0')
    return 'ready'
  end
  return 'unavailable'
end
if fresh and epoch == '0' then
  redis.call('SET', KEYS[1], epoch)
  redis.call('SET', KEYS[2], '0')
  return 'initialized'
end
return 'unavailable'
"""
    CLAIM_DELIVERY = _COUNTER_CHECK + """
if redis.call('exists', KEYS[2]) == 1 then return {'done'} end
local marker = redis.pcall('GET', KEYS[3])
if not valid(marker) then return {'counter_unavailable'} end
if marker ~= ARGV[3] then return {'stale_epoch'} end
if not valid(redis.pcall('GET', KEYS[4])) then return {'counter_unavailable'} end
if not redis.call('SET', KEYS[1], ARGV[1], 'NX', 'PX', ARGV[2]) then return {'busy'} end
redis.call('INCR', KEYS[4])
return {'claimed', redis.call('GET', KEYS[4])}
"""
    COMPLETE_ACK = (
        "if redis.call('get',KEYS[1]) ~= ARGV[1] then return 0 end "
        "if redis.call('get',KEYS[3]) ~= ARGV[2] then return 0 end "
        "redis.call('set',KEYS[2],'1','EX',ARGV[3]) "
        "if ARGV[5] ~= '' then redis.call('xack',KEYS[4],ARGV[4],ARGV[5]) end "
        "return 1"
    )
    REQUEUE_ACK = (
        "if redis.call('get',KEYS[1]) ~= ARGV[1] then return 0 end "
        "if redis.call('get',KEYS[2]) ~= ARGV[2] then return 0 end "
        "redis.call('xadd',KEYS[3],'*','envelope',ARGV[5]) "
        "if ARGV[4] ~= '' then redis.call('xack',KEYS[3],ARGV[3],ARGV[4]) end "
        "return 1"
    )
    DEADLETTER = (
        "if redis.call('get',KEYS[1]) ~= ARGV[1] then return 0 end "
        "if redis.call('get',KEYS[2]) ~= ARGV[2] then return 0 end "
        "redis.call('xadd',KEYS[4],'MAXLEN','~',ARGV[4],'*','envelope',ARGV[3]) "
        "return 1"
    )

    def __init__(
        self, handler: Callable[[Dict[str, Any]], None], workers: int = 2,
        redis_url: str = "", max_attempts: int = 3, lease_seconds: int = 60,
        on_dead_letter: Optional[Callable[[Dict[str, Any], str], None]] = None,
        stream_maxlen: int = 100_000, dlq_maxlen: int = 10_000,
        delivery_epoch: Optional[int] = None,
        bootstrap_delivery_epoch: bool = False,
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
        self.delivery_epoch = 0 if delivery_epoch is None else int(delivery_epoch)
        self.bootstrap_delivery_epoch = bool(bootstrap_delivery_epoch)
        self._coordination_ready = True
        self._coordination_error = ""
        self._prefix = self._delivery_prefix()
        self.EPOCH_KEY = self._prefix + ":epoch"
        self.GENERATION = self._prefix + ":generation"
        if redis_url:
            try:
                import redis
            except ImportError as exc:
                raise RuntimeError("Redis mode requires: pip install redis") from exc
            if delivery_epoch is None:
                raise ValueError("Redis task queue requires delivery_epoch")
            self._redis = redis.Redis.from_url(redis_url, decode_responses=True)
            self._redis.ping()
            try:
                self._redis.xgroup_create(self.STREAM, self.GROUP, id="0", mkstream=True)
            except redis.ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
            self._prepare_redis_epoch()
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

    @property
    def coordination_ready(self) -> bool:
        return self._coordination_ready

    @classmethod
    def _delivery_prefix(cls) -> str:
        if cls.STREAM == TaskQueue.STREAM:
            return "evoagent:delivery"
        return "evoagent:delivery:" + hashlib.sha256(cls.STREAM.encode()).hexdigest()[:16]

    @classmethod
    def recover_missing_epoch(cls, store, client, *, expected_epoch: int) -> int:
        """Offline only. Stop all producers and consumers before calling.

        Reserve a new DB epoch before creating Redis keys. If interrupted,
        read the DB epoch again and reserve a fresh one. Never reset a key.
        """
        if type(expected_epoch) is not int or not 0 <= expected_epoch < 2**63 - 2:
            raise ValueError("invalid expected epoch")
        prefix = cls._delivery_prefix()
        marker = prefix + ":epoch"
        sequence = prefix + ":generation:" + str(expected_epoch + 1)
        if client.exists(marker, sequence):
            raise ValueError("existing epoch marker or next sequence; refusing reset")
        if not any(g["name"] in (cls.GROUP, cls.GROUP.encode())
                   for g in client.xinfo_groups(cls.STREAM)):
            raise ValueError("restore the queue and consumer group first")
        epoch = store.advance_queue_delivery_epoch(expected_epoch=expected_epoch)
        # MSETNX checks both keys again atomically after the DB commit.
        if not client.msetnx({marker: str(epoch), sequence: "0"}):
            raise RuntimeError("coordination changed during recovery; keep workers stopped")
        return epoch

    def generation_key(self, epoch: int) -> str:
        if epoch == 0:
            return self.GENERATION
        return self.GENERATION + ":" + str(epoch)

    def _coordination_failed(self, reason) -> None:
        reason = str(reason)
        if self._coordination_ready or self._coordination_error != reason:
            logger.error("task queue delivery coordination unavailable: %s", reason)
        self._coordination_ready = False
        self._coordination_error = reason

    def _prepare_redis_epoch(self) -> None:
        key = self.generation_key(self.delivery_epoch)
        try:
            result = self._redis.eval(
                self.INIT_EPOCH, 2, self.EPOCH_KEY, key,
                str(self.delivery_epoch),
                "1" if self.bootstrap_delivery_epoch else "0",
            )
        except Exception as exc:
            self._coordination_failed(exc)
            return
        if isinstance(result, bytes):
            result = result.decode("utf-8", "replace")
        if result in ("ready", "initialized"):
            self._coordination_ready = True
            self._coordination_error = ""
        else:
            self._coordination_failed(result)

    def health_check(self) -> bool:
        """Readiness check for the queue backend."""
        if not self._coordination_ready:
            return False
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
            if cached:
                yield {"status": "done", "key": key}
                return
            try:
                yield {
                    "status": "claimed", "key": key, "token": None,
                    "epoch": 0, "generation": None,
                    "lost": threading.Event(), "redis_queue": False,
                }
            finally:
                with self._lock:
                    self._active.discard(key)
            return
        lock_key = self._prefix + ":lock:" + key
        done_key = self._prefix + ":done:" + key
        if not self._coordination_ready:
            yield {"status": "coordination_unavailable", "key": key}
            return
        token = uuid.uuid4().hex
        lease_ms = max(100, int(self.lease_seconds * 1000))
        try:
            result = self._redis.eval(
                self.CLAIM_DELIVERY, 4,
                lock_key, done_key, self.EPOCH_KEY,
                self.generation_key(self.delivery_epoch),
                token, str(lease_ms), str(self.delivery_epoch),
            )
        except Exception:
            raise
        if isinstance(result, bytes):
            result = result.decode("utf-8", "replace")
        if isinstance(result, (list, tuple)):
            status = str(result[0])
            generation = int(result[1]) if len(result) > 1 else None
        else:
            status, generation = str(result), None
        if status == "done":
            yield {"status": "done", "key": key, "done_key": done_key}
            return
        if status == "busy":
            raise DeliveryBusy("delivery is owned by another worker")
        if status in ("counter_unavailable", "stale_epoch"):
            self._coordination_failed(status)
            yield {"status": status, "key": key}
            return
        if status != "claimed" or generation is None:
            self._coordination_failed("unexpected claim result: %r" % (result,))
            yield {"status": "coordination_unavailable", "key": key}
            return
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
            yield {
                "status": "claimed", "key": key, "lock_key": lock_key,
                "done_key": done_key, "token": token,
                "epoch": self.delivery_epoch, "generation": generation,
                "lost": lost, "redis_queue": True,
            }
        finally:
            stopped.set()
            heartbeat.join(timeout=1)
            try:
                self._redis.eval(self.RELEASE_LOCK, 1, lock_key, token)
            except Exception:
                pass  # An abandoned lock expires; never delete a new owner's lock.

    def _claim_lost(self, claim) -> bool:
        lost = claim.get("lost") if isinstance(claim, dict) else None
        return bool(lost is not None and lost.is_set())

    def _mark_completed(self, claim):
        """Memory-cache completion helper (used by unit tests/embedding)."""
        if self._redis:
            raise RuntimeError("use _complete_delivery for Redis deliveries")
        with self._lock:
            self._completed[claim["key"]] = time.time() + 86400
            while len(self._completed) > 10000:
                self._completed.popitem(last=False)

    def _complete_delivery(self, claim, redis_id: str) -> bool:
        if self._claim_lost(claim):
            return False
        if not self._redis:
            self._mark_completed(claim)
            return True
        result = self._redis.eval(
            self.COMPLETE_ACK, 4, claim["lock_key"], claim["done_key"],
            self.EPOCH_KEY, self.STREAM, claim["token"],
            str(claim.get("epoch", self.delivery_epoch)), "86400",
            self.GROUP, redis_id,
        )
        return result == 1

    def _ack_owned(self, claim, redis_id: str) -> bool:
        if self._claim_lost(claim):
            return False
        if not self._redis:
            return True
        result = self._redis.eval(
            self.ACK_OWNED, 3, claim["lock_key"], self.EPOCH_KEY, self.STREAM,
            claim["token"], str(claim.get("epoch", self.delivery_epoch)),
            self.GROUP, redis_id,
        )
        return result == 1

    def _deliver(self, envelope: Dict[str, Any], redis_id: str = "") -> DeliveryResult:
        with self._delivery_claim(envelope, redis_id) as claim:
            status = claim.get("status")
            if status == "done":
                if self._redis:
                    self._redis.eval(
                        self.ACK_DONE_DUPLICATE, 2,
                        claim.get("done_key", ""), self.STREAM,
                        self.GROUP, redis_id,
                    )
                return DeliveryResult(RESULT_DUPLICATE_DONE)
            if status in ("counter_unavailable", "stale_epoch"):
                return DeliveryResult(status)
            if status != "claimed":
                return DeliveryResult(RESULT_COORDINATION_UNAVAILABLE, str(status))
            return self._deliver_owned(envelope, claim, redis_id)

    def _deliver_owned(self, envelope, claim, redis_id: str = "") -> DeliveryResult:
        envelope["attempt"] = int(envelope.get("attempt", 0)) + 1
        context = {
            "generation": claim.get("generation"),
            "queue_token": claim.get("token"),
            "epoch": claim.get("epoch"),
            "execution_token": None,
            "lost": claim.get("lost"),
            "outcome": None,
            "redis_queue": bool(claim.get("redis_queue", bool(self._redis))),
        }
        delivery_token = set_delivery(context)
        try:
            try:
                self.handler(envelope["payload"])
            except DeliveryBusy:
                raise
            except TaskCancelled:
                if not self._complete_delivery(claim, redis_id):
                    return DeliveryResult(RESULT_LEASE_LOST)
                return DeliveryResult(RESULT_COMPLETED)
            except ExecutionOwnershipLost:
                return DeliveryResult(RESULT_DEFERRED, "execution ownership lost")
            except PermanentTaskError as exc:
                if self._claim_lost(claim):
                    return DeliveryResult(RESULT_LEASE_LOST)
                return self._handle_dead_letter(claim, envelope, str(exc), redis_id)
            except Exception as exc:
                if self._claim_lost(claim):
                    return DeliveryResult(RESULT_LEASE_LOST)
                if envelope["attempt"] >= self.max_attempts:
                    return self._handle_dead_letter(claim, envelope, str(exc), redis_id)
                return self._handle_retry(claim, envelope, redis_id)
            if self._claim_lost(claim):
                return DeliveryResult(RESULT_LEASE_LOST)
            outcome = context.get("outcome") or OUTCOME_COMPLETED
            if outcome == OUTCOME_DEFERRED:
                return DeliveryResult(RESULT_DEFERRED, "handler deferred")
            if outcome not in {OUTCOME_COMPLETED, OUTCOME_TERMINAL_NOOP}:
                return DeliveryResult(RESULT_DEFERRED, "unknown handler outcome")
            if not self._complete_delivery(claim, redis_id):
                return DeliveryResult(RESULT_LEASE_LOST)
            return DeliveryResult(RESULT_COMPLETED)
        finally:
            reset_delivery(delivery_token)

    def _handle_retry(self, claim, envelope, redis_id: str) -> DeliveryResult:
        if self._claim_lost(claim):
            return DeliveryResult(RESULT_LEASE_LOST)
        envelope["retry_after"] = time.time() + self._retry_delay(envelope)
        if self._redis:
            result = self._redis.eval(
                self.REQUEUE_ACK, 3, claim["lock_key"], self.EPOCH_KEY,
                self.STREAM, claim["token"],
                str(claim.get("epoch", self.delivery_epoch)), self.GROUP,
                redis_id, json.dumps(envelope, ensure_ascii=False),
            )
            return DeliveryResult(
                RESULT_RETRY_QUEUED if result == 1 else RESULT_LEASE_LOST
            )
        timer = threading.Timer(
            self._retry_delay(envelope), self._submit_memory, args=(envelope,)
        )
        timer.daemon = True
        timer.start()
        return DeliveryResult(RESULT_RETRY_QUEUED)

    def _handle_dead_letter(self, claim, envelope, error: str, redis_id: str) -> DeliveryResult:
        if self._claim_lost(claim):
            return DeliveryResult(RESULT_LEASE_LOST)
        item = {**envelope, "error": error[:2000], "failed_at": time.time()}
        if self._redis:
            result = self._redis.eval(
                self.DEADLETTER, 4, claim["lock_key"], self.EPOCH_KEY,
                self.STREAM, self.DLQ, claim["token"],
                str(claim.get("epoch", self.delivery_epoch)),
                json.dumps(item, ensure_ascii=False), str(self.dlq_maxlen),
            )
            if result != 1:
                return DeliveryResult(RESULT_LEASE_LOST)
        else:
            with self._lock:
                self._memory_dlq.append(item)
                if len(self._memory_dlq) > self.dlq_maxlen:
                    del self._memory_dlq[:len(self._memory_dlq) - self.dlq_maxlen]
        if self.on_dead_letter:
            try:
                self.on_dead_letter(envelope.get("payload") or {}, item["error"])
            except Exception:
                logger.exception("dead-letter callback failed; delivery stays pending")
                return DeliveryResult(RESULT_DEAD_LETTER_PENDING, "callback failed")
        if self._redis:
            if not self._ack_owned(claim, redis_id):
                return DeliveryResult(RESULT_LEASE_LOST)
        return DeliveryResult(RESULT_DEAD_LETTERED)

    @staticmethod
    def _retry_delay(envelope: Dict[str, Any]) -> float:
        """Exponential backoff with jitter, capped to keep leases meaningful."""
        attempt = max(1, int(envelope.get("attempt", 1)))
        return min(2 ** (attempt - 1), 10) + random.uniform(0, .5)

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
            if not self._coordination_ready:
                self._stop.wait(1.0)
                continue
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
                self._maybe_trim()
        except Exception:
            logger.debug("pending delivery reclaim failed", exc_info=True)
        return cursor

    def _dead_letter(self, envelope: Dict[str, Any], error: str) -> None:
        """Direct/manual DLQ write used for malformed entries and replay APIs."""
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
