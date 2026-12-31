"""Task transitions shared by the SQLite and PostgreSQL stores."""
import json
from typing import Any, Dict, Optional

from ....domain.models import TaskState, TraceEvent
from ....domain.modes import BATCHED_ENGINE
from ....errors import ExecutionOwnershipLost, QuotaExceeded, ReviewRequestConflict, TaskCancelled
from ....ports.execution import (
    CLAIMED, DeadLetterResult, DEAD_LETTER_ALREADY_FAILED,
    DEAD_LETTER_APPLIED, DEAD_LETTER_NOT_FOUND, DEAD_LETTER_OWNED_CONFLICT,
    DEAD_LETTER_STALE_TOKEN, DEAD_LETTER_STATE_CONFLICT,
    DEAD_LETTER_TERMINAL_CANCELLED, DEAD_LETTER_TERMINAL_PAUSED,
    DEAD_LETTER_TERMINAL_SUCCESS, GENERATION_CONFLICT, STALE_EPOCH,
    STALE_ROUND, STATE_UNAVAILABLE, TASK_NOT_FOUND, TERMINAL_DUPLICATE,
    ClaimResult,
)
from ....time_utils import utc_now
from .delivery import ReviewOutboxMixin
from .rows import decode_json


EXECUTION_OWNER_NODE = "review-v2-execution-owner"
QUEUE_DELIVERY_EPOCH_KEY = "queue_delivery_epoch"
CLAIMABLE_STATES = {
    TaskState.PENDING.value, TaskState.PLANNING.value,
    TaskState.EXECUTING.value, TaskState.REVIEWING.value,
    TaskState.FAILED.value,
}
TERMINAL_STATES = {
    TaskState.SUCCESS.value, TaskState.CANCELLED.value,
    TaskState.PAUSED_BUDGET.value,
}


class TaskLifecycleMixin(ReviewOutboxMixin):
    def interrupted_tasks(self) -> list:
        """Find active local reviews without treating synchronous work as queued."""
        query = self._sql(
            "SELECT t.id, t.input_json, "
            "EXISTS (SELECT 1 FROM task_payloads p WHERE p.task_id=t.id) AS has_payload, "
            "EXISTS (SELECT 1 FROM checkpoints c WHERE c.task_id=t.id AND c.node=?) AS has_owner "
            "FROM tasks t WHERE t.state IN (?,?,?,?) ORDER BY t.created_at"
        )
        with self._connect() as conn:
            rows = conn.execute(query, (
                EXECUTION_OWNER_NODE,
                TaskState.PENDING.value, TaskState.PLANNING.value,
                TaskState.EXECUTING.value, TaskState.REVIEWING.value,
            )).fetchall()

        interrupted = []
        for row in rows:
            try:
                data = decode_json(row["input_json"])
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            # A shadow copy inherits its parent's delivery metadata.
            if data.get("source") == "shadow" or data.get("primary_task_id"):
                continue
            engine = data.get("review_engine")
            if engine == BATCHED_ENGINE:
                interrupted.append(row["id"])
                continue
            if engine not in (None, "") or not row["has_payload"] or data.get("diff_pending"):
                continue
            # Enqueue persists both target keys even for a local API request
            # with no GitHub destination. Older workers may only leave a claim.
            if (("github_issue_url" in data and "installation_id" in data)
                    or data.get("resume_id") or row["has_owner"]):
                interrupted.append(row["id"])
        return interrupted

    def create(
        self, task_id: str, repository: str, pull_request: Optional[int],
        payload: Dict[str, Any], tenant_id: str = "default",
    ) -> None:
        with self._write() as conn:
            self._insert_task(conn, task_id, repository, pull_request, payload, tenant_id, utc_now())

    def _insert_task(self, conn, task_id, repository, pull_request, payload, tenant_id, now):
        conn.execute(self._sql(
            "INSERT INTO tasks(id,state,repository,pull_request,input_json,report_json,error,"
            "created_at,updated_at,tenant_id,cancel_requested) "
            "VALUES (?,?,?,?,?::jsonb,NULL,NULL,?,?,?,?)"
        ), (
            task_id, TaskState.PENDING.value, repository, pull_request,
            json.dumps(payload, ensure_ascii=False), now, now, tenant_id, False,
        ))

    def create_review_once(
        self, task_id: str, repository: str, pull_request: Optional[int],
        payload: Dict[str, Any], tenant_id: str, *, diff: str,
        key_hash: str, request_hash: str, quota_defaults: Dict[str, Any],
        recover_delivery: bool = False,
    ) -> Optional[Dict[str, str]]:
        # Lock even the first use of the key. A replay must bypass quota
        # admission, including when the original request used the last slot.
        lock = "review:%s:%s" % (tenant_id, key_hash) if key_hash else ""
        with self._transaction(write=True, key=lock) as conn:
            row = key_hash and conn.execute(self._sql(
                "SELECT r.task_id, r.request_hash, t.state FROM review_requests r "
                "JOIN tasks t ON t.id=r.task_id AND t.tenant_id=r.tenant_id "
                "WHERE r.tenant_id=? AND r.key_hash=?"
            ), (tenant_id, key_hash)).fetchone()
            if row:
                if row["request_hash"] != request_hash:
                    raise ReviewRequestConflict("Idempotency-Key already used for a different review")
                return {"task_id": row["task_id"], "state": row["state"]}

            now = utc_now()
            if not self._consume_tenant_quota(
                conn, tenant_id, now[:10], reviews=1, defaults=quota_defaults,
            ):
                raise QuotaExceeded("tenant daily review, token or cost quota is exhausted")
            self._insert_task(conn, task_id, repository, pull_request, payload, tenant_id, now)
            self._write_task_payload(conn, task_id, diff)
            if recover_delivery:
                self._record_delivery(conn, task_id, task_id)
            if key_hash:
                conn.execute(self._sql(
                    "INSERT INTO review_requests(tenant_id,key_hash,request_hash,task_id) VALUES (?,?,?,?)"
                ), (tenant_id, key_hash, request_hash, task_id))
            return None

    def _locked_task(self, conn, task_id, tenant_id=None):
        # SQLite's write transaction already holds the writer lock.
        query = "SELECT state,cancel_requested,input_json FROM tasks WHERE id=?"
        params = [task_id]
        if tenant_id is not None:
            query += " AND tenant_id=?"
            params.append(tenant_id)
        if self._postgres_sql:
            query += " FOR UPDATE"
        return conn.execute(self._sql(query), params).fetchone()

    def _lock_execution_owner(self, conn, task_id):
        query = "SELECT state_json FROM checkpoints WHERE task_id=? AND node=?"
        if self._postgres_sql:
            query += " FOR UPDATE"
        return conn.execute(
            self._sql(query), (task_id, EXECUTION_OWNER_NODE),
        ).fetchone()

    def _execution_owner_state(self, conn, task_id, lock=False):
        row = (
            self._lock_execution_owner(conn, task_id) if lock else
            conn.execute(self._sql(
                "SELECT state_json FROM checkpoints WHERE task_id=? AND node=?"
            ), (task_id, EXECUTION_OWNER_NODE)).fetchone()
        )
        if not row:
            return {}
        state = decode_json(row["state_json"])
        return state if isinstance(state, dict) else {}

    def _execution_owner_token(self, conn, task_id, lock=False):
        return str(
            self._execution_owner_state(conn, task_id, lock).get("token") or ""
        )

    def _queue_epoch_value(self, conn):
        row = conn.execute(self._sql(
            "SELECT value FROM schema_meta WHERE key=?"
        ), (QUEUE_DELIVERY_EPOCH_KEY,)).fetchone()
        if not row:
            return 0
        try:
            return int(row["value"])
        except (TypeError, ValueError):
            return None

    def _require_execution_owner(self, conn, task_id, execution_token):
        # Every fenced write locks the stable task row before the owner row.
        task = self._locked_task(conn, task_id)
        owner = self._execution_owner_state(conn, task_id, lock=True)
        durable_epoch = self._queue_epoch_value(conn)
        owner_epoch = int(owner.get("epoch") or 0)
        if (
            durable_epoch is None
            or owner.get("token") != str(execution_token)
            or owner_epoch != durable_epoch
        ):
            raise ExecutionOwnershipLost(
                "execution ownership was lost for task %s" % task_id
            )
        return task

    def _succeed_owned(self, conn, task_id, report, event, execution_token):
        task = self._require_execution_owner(conn, task_id, execution_token)
        # A fully checkpointed draft skips the runtime's per-node cancellation
        # checks. Serialize its publication with request_cancel on the task row.
        if task["cancel_requested"] and not decode_json(task["input_json"]).get("review_engine"):
            raise TaskCancelled("Task was cancelled")
        self._write_succeed(conn, task_id, report, event)

    def _require_no_execution_owner(self, conn, task_id):
        self._locked_task(conn, task_id)
        if self._execution_owner_token(conn, task_id, lock=True):
            raise ExecutionOwnershipLost(
                "task %s already has an execution owner" % task_id
            )

    def claim_execution(
        self, task_id: str, tenant_id: str, token: str,
        expected_resume_id: Optional[str] = None,
        generation: Optional[int] = None,
        epoch: Optional[int] = None,
    ) -> ClaimResult:
        if not token:
            return ClaimResult(STATE_UNAVAILABLE)
        try:
            requested_epoch = 0 if epoch is None else int(epoch)
        except (TypeError, ValueError):
            return ClaimResult(STATE_UNAVAILABLE)
        with self._transaction(write=True) as conn:
            # Lock the stable task row first; an empty owner row cannot be
            # locked, so the task row serializes first claims and takeovers.
            row = self._locked_task(conn, task_id, tenant_id)
            if not row:
                return ClaimResult(TASK_NOT_FOUND)
            durable_epoch = self._queue_epoch_value(conn)
            if durable_epoch is None:
                return ClaimResult(STATE_UNAVAILABLE)
            if requested_epoch != durable_epoch:
                return ClaimResult(STALE_EPOCH)
            if expected_resume_id is not None:
                value = decode_json(row["input_json"])
                if (value.get("resume_id") or "") != str(expected_resume_id):
                    return ClaimResult(STALE_ROUND)
            state = row["state"]
            if state in TERMINAL_STATES:
                return ClaimResult(TERMINAL_DUPLICATE)
            if state not in CLAIMABLE_STATES:
                return ClaimResult(STATE_UNAVAILABLE)
            owner = self._execution_owner_state(conn, task_id, lock=True)
            owner_exists = bool(owner.get("token"))
            owner_epoch = int(owner.get("epoch") or 0)
            owner_generation = int(owner.get("generation") or 0)
            if generation is None:
                # Only direct/local callers may use this legacy arrival-order
                # fallback. Production Redis always supplies epoch+generation.
                if durable_epoch != 0 or requested_epoch != 0:
                    return ClaimResult(STATE_UNAVAILABLE)
                next_generation = owner_generation + 1
            else:
                try:
                    next_generation = int(generation)
                except (TypeError, ValueError):
                    return ClaimResult(STATE_UNAVAILABLE)
                if next_generation <= 0:
                    return ClaimResult(STATE_UNAVAILABLE)
                if owner_exists:
                    if requested_epoch < owner_epoch:
                        return ClaimResult(STALE_EPOCH)
                    if requested_epoch == owner_epoch and next_generation <= owner_generation:
                        return ClaimResult(GENERATION_CONFLICT)
                    # A newer durable epoch can take over an old-epoch owner
                    # even when its sequence is smaller (e.g. (1,1) over (0,100)).
            conn.execute(self._sql(
                "INSERT INTO checkpoints(task_id,node,status,attempt,state_json,error,updated_at) "
                "VALUES (?,?,?,?,?::jsonb,?,?) ON CONFLICT(task_id,node) DO UPDATE SET "
                "status=excluded.status,attempt=excluded.attempt,state_json=excluded.state_json,"
                "error=excluded.error,updated_at=excluded.updated_at"
            ), (
                task_id, EXECUTION_OWNER_NODE, "running", 1,
                json.dumps({
                    "token": str(token), "epoch": requested_epoch,
                    "generation": next_generation,
                }, ensure_ascii=False), None, utc_now(),
            ))
            if expected_resume_id is not None:
                self._clear_delivery(conn, task_id, expected_resume_id or task_id)
            return ClaimResult(CLAIMED, requested_epoch, next_generation)

    def execution_owned(self, task_id: str, token: Optional[str]) -> bool:
        with self._connect() as conn:
            durable_epoch = self._queue_epoch_value(conn)
            if durable_epoch is None:
                return False
            owner = self._execution_owner_state(conn, task_id)
            current = str(owner.get("token") or "")
            if token is None:
                return not current
            owner_epoch = int(owner.get("epoch") or 0)
            return bool(token) and current == str(token) and owner_epoch == durable_epoch

    def _transition(self, conn, task_id, event):
        conn.execute(self._sql(
            "UPDATE tasks SET state=?,updated_at=? WHERE id=?"
        ), (event.state.value, event.created_at, task_id))
        conn.execute(self._sql(
            "INSERT INTO trace_events(task_id,step,state,message,created_at) VALUES (?,?,?,?,?)"
        ), (task_id, event.step, event.state.value, event.message, event.created_at))

    def transition(
        self, task_id: str, event: TraceEvent, execution_token: Optional[str] = None,
    ) -> None:
        with self._transaction(write=True) as conn:
            if execution_token is not None:
                self._require_execution_owner(conn, task_id, execution_token)
            if event.state == TaskState.PAUSED_BUDGET:
                row = self._locked_task(conn, task_id)
                if row and row["cancel_requested"]:
                    event = TraceEvent(event.step, TaskState.CANCELLED, "Review cancelled", event.created_at)
            self._transition(conn, task_id, event)

    def _next_trace_step(self, conn, task_id):
        return conn.execute(self._sql(
            "SELECT COALESCE(MAX(step),0)+1 AS next_step FROM trace_events WHERE task_id=?"
        ), (task_id,)).fetchone()["next_step"]

    def record_submission_failure(
        self, task_id: str, tenant_id: str, expected_resume_id: str, error: str,
        *, require_intent: bool = False,
    ) -> bool:
        """Resolve a producer error only while its own round is still unclaimed."""
        if not tenant_id:
            return False
        with self._transaction(write=True) as conn:
            # Serialize with claim_execution and prepare_resume, even before
            # the first owner exists. The initial round has the empty ID.
            row = self._locked_task(conn, task_id, tenant_id)
            if not row or row["state"] != TaskState.PENDING.value:
                return False
            value = decode_json(row["input_json"])
            if (value.get("resume_id") or "") != expected_resume_id:
                return False
            if self._lock_execution_owner(conn, task_id) is not None:
                return False

            # A slow producer may time out after a dispatcher confirmed XADD
            # but before a worker claimed it. Do not fail a confirmed round.
            removed = self._clear_delivery(conn, task_id, expected_resume_id or task_id)
            if require_intent and not removed:
                return False
            step = self._next_trace_step(conn, task_id)
            if row["cancel_requested"]:
                self._write_cancel(conn, task_id, TraceEvent(
                    step, TaskState.CANCELLED, "Cancelled during queue submission", utc_now(),
                ))
            else:
                action = "Resume" if expected_resume_id else "Queue"
                self._write_fail(conn, task_id, error, TraceEvent(
                    step, TaskState.FAILED, "%s delivery failed: %s" % (action, error), utc_now(),
                ))
            return True

    def request_cancel(self, task_id: str, tenant_id: Optional[str] = None) -> bool:
        with self._transaction(write=True) as conn:
            row = self._locked_task(conn, task_id, tenant_id)
            if not row:
                return False
            if row["state"] == TaskState.CANCELLED.value:
                return True
            now = utc_now()
            conn.execute(self._sql(
                "UPDATE tasks SET cancel_requested=?,updated_at=? WHERE id=?"
            ), (True, now, task_id))
            # An interrupted handoff may have no worker to consume a cancellation.
            if row["state"] == TaskState.PENDING.value:
                message_id = decode_json(row["input_json"]).get("resume_id") or task_id
                if (self._lock_execution_owner(conn, task_id) is None
                        and self._clear_delivery(conn, task_id, message_id)):
                    self._write_cancel(conn, task_id, TraceEvent(
                        self._next_trace_step(conn, task_id), TaskState.CANCELLED,
                        "Cancelled before delivery", now,
                    ))
            # Paused tasks have no worker left to consume a cancellation.
            if row["state"] == TaskState.PAUSED_BUDGET.value:
                step = self._next_trace_step(conn, task_id)
                self._transition(conn, task_id, TraceEvent(
                    step, TaskState.CANCELLED, "Cancelled while waiting for budget", now,
                ))
            return True

    def prepare_resume(
        self, task_id: str, tenant_id: str, *, expected_state: Optional[str] = None,
        previous_id: str = "", resume_id: str = "", additional_tokens: int = 0,
        recover_delivery: bool = False, quota_defaults: Optional[Dict[str, Any]] = None,
        require_payload: bool = False,
    ) -> bool:
        with self._transaction(write=True) as conn:
            # Lock order task-row -> owner-row, matching claims and fenced writes.
            row = self._locked_task(conn, task_id, tenant_id)
            if not row or row["state"] not in {
                TaskState.FAILED.value, TaskState.CANCELLED.value, TaskState.PAUSED_BUDGET.value,
            }:
                return False
            self._lock_execution_owner(conn, task_id)
            value = decode_json(row["input_json"])
            if expected_state is not None and (
                row["state"] != expected_state or value.get("resume_id", "") != previous_id
            ):
                return False
            if recover_delivery and not resume_id:
                raise ValueError("a delivery requires a new resume ID")
            # Both queues must still have input when admitting a new round.
            # Retention takes the same task lock before deleting the payload.
            if require_payload or recover_delivery:
                if not conn.execute(self._sql(
                    "SELECT 1 FROM task_payloads WHERE task_id=?"
                ), (task_id,)).fetchone():
                    raise ValueError("task payload is no longer available")
            # Charge the accepted round in this transaction for either queue.
            # A stale caller above never competes for the tenant's last slot.
            if quota_defaults is not None and not self._consume_tenant_quota(
                conn, tenant_id, utc_now()[:10], reviews=1, defaults=quota_defaults,
            ):
                raise QuotaExceeded("tenant daily review, token or cost quota is exhausted")
            if recover_delivery:
                self._record_delivery(conn, task_id, resume_id)
            if resume_id:
                value["resume_id"] = resume_id
            if additional_tokens:
                total = int(value.get("additional_budget_tokens") or 0)
                value["additional_budget_tokens"] = total + additional_tokens
            conn.execute(self._sql(
                "UPDATE tasks SET cancel_requested=?,state=?,error=NULL,updated_at=?,"
                "input_json=?::jsonb WHERE id=?"
            ), (False, TaskState.PENDING.value, utc_now(), json.dumps(value, ensure_ascii=False), task_id))
            conn.execute(self._sql(
                "DELETE FROM checkpoints WHERE task_id=? AND node=?"
            ), (task_id, EXECUTION_OWNER_NODE))
            return True

    # ------------------------------------------------------------------
    # Queue delivery epoch and atomic dead-letter callback.

    def queue_delivery_epoch_initialized(self) -> bool:
        with self._connect() as conn:
            row = conn.execute(self._sql(
                "SELECT 1 AS present FROM schema_meta WHERE key=?"
            ), (QUEUE_DELIVERY_EPOCH_KEY,)).fetchone()
        return bool(row)

    def queue_delivery_epoch(self) -> int:
        with self._connect() as conn:
            value = self._queue_epoch_value(conn)
        if value is None:
            raise ValueError("invalid queue_delivery_epoch in schema_meta")
        return value

    def initialize_queue_delivery_epoch(self) -> int:
        with self._transaction(write=True) as conn:
            conn.execute(self._sql(
                "INSERT INTO schema_meta(key,value) VALUES (?,?) "
                "ON CONFLICT(key) DO NOTHING"
            ), (QUEUE_DELIVERY_EPOCH_KEY, "0"))
            value = self._queue_epoch_value(conn)
        if value is None:
            raise ValueError("invalid queue_delivery_epoch in schema_meta")
        return value

    def advance_queue_delivery_epoch(self, *, expected_epoch: Optional[int] = None) -> int:
        with self._transaction(write=True) as conn:
            query = "SELECT value FROM schema_meta WHERE key=?"
            if self._postgres_sql:
                query += " FOR UPDATE"
            row = conn.execute(
                self._sql(query), (QUEUE_DELIVERY_EPOCH_KEY,),
            ).fetchone()
            if row:
                try:
                    current = int(row["value"])
                except (TypeError, ValueError) as exc:
                    raise ValueError("invalid queue_delivery_epoch in schema_meta") from exc
                if expected_epoch is not None and expected_epoch != current:
                    raise ValueError("queue delivery epoch changed")
                next_epoch = current + 1
                conn.execute(self._sql(
                    "UPDATE schema_meta SET value=? WHERE key=?"
                ), (str(next_epoch), QUEUE_DELIVERY_EPOCH_KEY))
            else:
                if expected_epoch is not None:
                    raise ValueError("queue delivery epoch is not initialized")
                next_epoch = 1
                conn.execute(self._sql(
                    "INSERT INTO schema_meta(key,value) VALUES (?,?)"
                ), (QUEUE_DELIVERY_EPOCH_KEY, str(next_epoch)))
            return next_epoch

    def _dead_letter_alert(self, conn, tenant_id, task_id, error):
        now = utc_now()
        cursor = conn.execute(self._sql(
            "INSERT INTO alerts(tenant_id,alert_key,severity,message,status,created_at,updated_at) "
            "VALUES (?,?,?,?, 'open',?,?) "
            "ON CONFLICT(tenant_id,alert_key,status) DO NOTHING"
        ), (
            tenant_id, "dlq:%s" % task_id, "critical",
            ("Task %s entered the dead-letter queue: %s" % (task_id, error))[:1000],
            now, now,
        ))
        return cursor.rowcount > 0

    def _write_dead_letter_failure(self, conn, task_id, error):
        step = self._next_trace_step(conn, task_id)
        event = TraceEvent(
            step, TaskState.FAILED,
            "Task entered the dead-letter queue: %s" % error, utc_now(),
        )
        self._write_fail(conn, task_id, error, event)

    def resolve_dead_letter(
        self, task_id: str, tenant_id: str, expected_resume_id: Optional[str],
        error: str, execution_token: Optional[str] = None,
        execution_epoch: Optional[int] = None,
    ) -> DeadLetterResult:
        """Validate round/epoch/state/identity and write failure+alert atomically."""
        try:
            requested_epoch = 0 if execution_epoch is None else int(execution_epoch)
        except (TypeError, ValueError):
            return DeadLetterResult(STALE_EPOCH)
        with self._transaction(write=True) as conn:
            row = self._locked_task(conn, task_id, tenant_id)
            if not row:
                return DeadLetterResult(DEAD_LETTER_NOT_FOUND)
            durable_epoch = self._queue_epoch_value(conn)
            if durable_epoch is None or requested_epoch != durable_epoch:
                return DeadLetterResult(STALE_EPOCH)
            value = decode_json(row["input_json"]) or {}
            if str(value.get("resume_id") or "") != str(expected_resume_id or ""):
                return DeadLetterResult(STALE_ROUND)
            state = row["state"]
            if state == TaskState.SUCCESS.value:
                return DeadLetterResult(DEAD_LETTER_TERMINAL_SUCCESS)
            if state == TaskState.CANCELLED.value:
                return DeadLetterResult(DEAD_LETTER_TERMINAL_CANCELLED)
            if state == TaskState.PAUSED_BUDGET.value:
                return DeadLetterResult(DEAD_LETTER_TERMINAL_PAUSED)
            owner = self._execution_owner_state(conn, task_id, lock=True)
            owner_token = str(owner.get("token") or "")
            owner_epoch = int(owner.get("epoch") or 0)
            if execution_token:
                if (
                    not owner_token or owner_token != str(execution_token)
                    or owner_epoch != durable_epoch
                ):
                    return DeadLetterResult(DEAD_LETTER_STALE_TOKEN)
                if state == TaskState.FAILED.value:
                    alert_created = self._dead_letter_alert(
                        conn, tenant_id, task_id, error,
                    )
                    return DeadLetterResult(
                        DEAD_LETTER_ALREADY_FAILED, alert_created, False,
                    )
                if state not in CLAIMABLE_STATES:
                    return DeadLetterResult(DEAD_LETTER_STATE_CONFLICT)
                self._write_dead_letter_failure(conn, task_id, error)
                alert_created = self._dead_letter_alert(
                    conn, tenant_id, task_id, error,
                )
                return DeadLetterResult(DEAD_LETTER_APPLIED, alert_created, True)
            # No execution token: only the real, same-round, unowned
            # PENDING/PLANNING failure is allowed.
            if owner_token:
                return DeadLetterResult(DEAD_LETTER_OWNED_CONFLICT)
            if state not in {TaskState.PENDING.value, TaskState.PLANNING.value}:
                return DeadLetterResult(DEAD_LETTER_STATE_CONFLICT)
            self._write_dead_letter_failure(conn, task_id, error)
            alert_created = self._dead_letter_alert(
                conn, tenant_id, task_id, error,
            )
            return DeadLetterResult(DEAD_LETTER_APPLIED, alert_created, True)
