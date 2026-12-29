"""Durable Redis handoff for complete asynchronous review rounds."""
import time

from ....domain.models import TaskState, TraceEvent
from ....time_utils import utc_now
from .rows import decode_json
from .sql import SqlStoreMixin


RETRY_SECONDS = 10


class ReviewOutboxMixin(SqlStoreMixin):
    def _record_delivery(self, conn, task_id, message_id):
        # Give the synchronous submitter the first attempt. Any process can
        # recover a crashed producer or dispatcher once this deadline passes.
        conn.execute(self._sql(
            "INSERT INTO review_outbox(task_id,message_id,due_at) VALUES (?,?,?) "
            "ON CONFLICT(task_id) DO UPDATE SET message_id=excluded.message_id,due_at=excluded.due_at"
        ), (task_id, message_id, int(time.time()) + RETRY_SECONDS))

    def _clear_delivery(self, conn, task_id, message_id):
        return conn.execute(self._sql(
            "DELETE FROM review_outbox WHERE task_id=? AND message_id=?"
        ), (task_id, message_id)).rowcount == 1

    def confirm_review_delivery(self, task_id: str, message_id: str) -> None:
        with self._transaction(write=True) as conn:
            self._clear_delivery(conn, task_id, message_id)

    def lease_review_deliveries(self, limit: int = 16) -> list:
        """Lease only recorded rounds. Network calls happen after commit."""
        now = int(time.time())
        query = (
            "SELECT t.id,t.tenant_id,t.repository,t.pull_request,t.input_json,t.state,"
            "t.cancel_requested,o.message_id,"
            "EXISTS (SELECT 1 FROM task_payloads p WHERE p.task_id=t.id) AS has_payload "
            "FROM review_outbox o JOIN tasks t ON o.task_id=t.id "
            "WHERE o.due_at<=? ORDER BY o.due_at,o.task_id LIMIT ?"
        )
        if self._postgres_sql:
            # Lock tasks first, just like claims, cancellations and resumes.
            query += " FOR UPDATE OF t SKIP LOCKED"
        batch = []
        with self._transaction(write=True) as conn:
            rows = conn.execute(self._sql(query), (now, max(1, min(100, limit)))).fetchall()
            for row in rows:
                task_id, message_id = row["id"], row["message_id"]
                data = decode_json(row["input_json"])
                if (row["state"] != TaskState.PENDING.value
                        or (data.get("resume_id") or task_id) != message_id
                        or self._lock_execution_owner(conn, task_id) is not None):
                    self._clear_delivery(conn, task_id, message_id)
                    continue
                # A concurrent receipt may already have deleted the row.
                leased = conn.execute(self._sql(
                    "UPDATE review_outbox SET due_at=? WHERE task_id=? AND message_id=? AND due_at<=?"
                ), (now + RETRY_SECONDS, task_id, message_id, now))
                if not leased.rowcount:
                    continue
                if row["cancel_requested"] or not row["has_payload"] or data.get("diff_pending"):
                    self._clear_delivery(conn, task_id, message_id)
                    step = self._next_trace_step(conn, task_id)
                    if row["cancel_requested"]:
                        self._write_cancel(conn, task_id, TraceEvent(
                            step, TaskState.CANCELLED, "Cancelled before delivery", utc_now(),
                        ))
                    else:
                        error = "Review input unavailable during delivery recovery"
                        self._write_fail(conn, task_id, error, TraceEvent(step, TaskState.FAILED, error, utc_now()))
                    continue
                batch.append({
                    "id": task_id, "tenant_id": row["tenant_id"], "repository": row["repository"],
                    "pull_request": row["pull_request"], "input": data,
                })
        return batch
