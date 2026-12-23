"""Task transitions shared by the SQLite and PostgreSQL stores."""
import json
from typing import Optional

from ....domain.models import TaskState, TraceEvent
from ....time_utils import utc_now
from .rows import decode_json
from .sql import SqlStoreMixin


class TaskLifecycleMixin(SqlStoreMixin):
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

    def _transition(self, conn, task_id, event):
        conn.execute(self._sql(
            "UPDATE tasks SET state=?,updated_at=? WHERE id=?"
        ), (event.state.value, event.created_at, task_id))
        conn.execute(self._sql(
            "INSERT INTO trace_events(task_id,step,state,message,created_at) VALUES (?,?,?,?,?)"
        ), (task_id, event.step, event.state.value, event.message, event.created_at))

    def transition(self, task_id: str, event: TraceEvent) -> None:
        with self._transaction(write=True) as conn:
            if event.state == TaskState.PAUSED_BUDGET:
                row = self._locked_task(conn, task_id)
                if row and row["cancel_requested"]:
                    event = TraceEvent(event.step, TaskState.CANCELLED, "Review cancelled", event.created_at)
            self._transition(conn, task_id, event)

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
            # Paused tasks have no worker left to consume a cancellation.
            if row["state"] == TaskState.PAUSED_BUDGET.value:
                step = conn.execute(self._sql(
                    "SELECT COALESCE(MAX(step),0)+1 AS next_step FROM trace_events WHERE task_id=?"
                ), (task_id,)).fetchone()["next_step"]
                self._transition(conn, task_id, TraceEvent(
                    step, TaskState.CANCELLED, "Cancelled while waiting for budget", now,
                ))
            return True

    def prepare_resume(
        self, task_id: str, tenant_id: str, *, expected_state: Optional[str] = None,
        previous_id: str = "", resume_id: str = "", additional_tokens: int = 0,
    ) -> bool:
        with self._transaction(write=True) as conn:
            row = self._locked_task(conn, task_id, tenant_id)
            if not row or row["state"] not in {
                TaskState.FAILED.value, TaskState.CANCELLED.value, TaskState.PAUSED_BUDGET.value,
            }:
                return False
            value = decode_json(row["input_json"])
            if expected_state is not None and (
                row["state"] != expected_state or value.get("resume_id", "") != previous_id
            ):
                return False
            if resume_id:
                value["resume_id"] = resume_id
            if additional_tokens:
                total = int(value.get("additional_budget_tokens") or 0)
                value["additional_budget_tokens"] = total + additional_tokens
            conn.execute(self._sql(
                "UPDATE tasks SET cancel_requested=?,state=?,error=NULL,updated_at=?,"
                "input_json=?::jsonb WHERE id=?"
            ), (False, TaskState.PENDING.value, utc_now(), json.dumps(value, ensure_ascii=False), task_id))
            return True
