"""Postgres tasks persistence mixin."""
import json
from typing import Any, Dict, Optional

from ....domain.models import ReviewReport, TaskState, TraceEvent
from ....time_utils import utc_now
from ..shared.tasks import TaskLifecycleMixin


class PostgresTaskStoreMixin(TaskLifecycleMixin):
    def create(
        self, task_id: str, repository: str, pull_request: Optional[int],
        payload: Dict[str, Any], tenant_id: str = "default",
    ) -> None:
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO tasks(id,state,repository,pull_request,input_json,report_json,error,"
                "created_at,updated_at,tenant_id,cancel_requested) "
                "VALUES (%s,%s,%s,%s,%s::jsonb,NULL,NULL,%s,%s,%s,FALSE)",
                (task_id, TaskState.PENDING.value, repository, pull_request,
                 json.dumps(payload), now, now, tenant_id),
            )

    @staticmethod
    def _write_succeed(conn, task_id, report, event):
        conn.execute(
            "UPDATE tasks SET state=%s,error=NULL,report_json=%s::jsonb,updated_at=%s WHERE id=%s",
            (TaskState.SUCCESS.value, json.dumps(report.to_dict(), ensure_ascii=False), event.created_at, task_id),
        )
        conn.execute(
            "INSERT INTO trace_events(task_id,step,state,message,created_at) VALUES (%s,%s,%s,%s,%s)",
            (task_id, event.step, event.state.value, event.message, event.created_at),
        )

    def succeed(
        self, task_id: str, report: ReviewReport, event: TraceEvent,
        execution_token: Optional[str] = None,
    ) -> None:
        if execution_token is None:
            with self._connect() as conn:
                self._write_succeed(conn, task_id, report, event)
            return
        with self._transaction(write=True) as conn:
            self._require_execution_owner(conn, task_id, execution_token)
            self._write_succeed(conn, task_id, report, event)

    @staticmethod
    def _write_fail(conn, task_id, error, event):
        conn.execute(
            "UPDATE tasks SET state=%s,error=%s,updated_at=%s WHERE id=%s",
            (TaskState.FAILED.value, error[:2000], event.created_at, task_id),
        )
        conn.execute(
            "INSERT INTO trace_events(task_id,step,state,message,created_at) VALUES (%s,%s,%s,%s,%s)",
            (task_id, event.step, event.state.value, event.message, event.created_at),
        )

    def fail(
        self, task_id: str, error: str, event: TraceEvent,
        execution_token: Optional[str] = None, require_unowned: bool = False,
    ) -> None:
        if execution_token is None and not require_unowned:
            with self._connect() as conn:
                self._write_fail(conn, task_id, error, event)
            return
        with self._transaction(write=True) as conn:
            if execution_token is not None:
                self._require_execution_owner(conn, task_id, execution_token)
            else:
                self._require_no_execution_owner(conn, task_id)
            self._write_fail(conn, task_id, error, event)

    def get(self, task_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            query = "SELECT * FROM tasks WHERE id=%s"
            params = [task_id]
            if tenant_id is not None:
                query += " AND tenant_id=%s"
                params.append(tenant_id)
            row = conn.execute(query, params).fetchone()
            if not row:
                return None
            events = conn.execute(
                "SELECT step,state,message,created_at FROM trace_events WHERE task_id=%s ORDER BY id", (task_id,)
            ).fetchall()
            messages = conn.execute(
                "SELECT sender,recipient,kind,correlation_id,content_json,created_at "
                "FROM agent_messages WHERE task_id=%s ORDER BY id", (task_id,)
            ).fetchall()
        value = dict(row)
        value["input"] = value.pop("input_json")
        value["report"] = value.pop("report_json")
        value["trace"] = [dict(item) for item in events]
        value["collaboration"] = []
        for message in messages:
            item = dict(message)
            item["content"] = item.pop("content_json")
            item["created_at"] = item["created_at"].isoformat()
            value["collaboration"].append(item)
        for key in ("created_at", "updated_at"):
            value[key] = value[key].isoformat()
        for item in value["trace"]:
            item["created_at"] = item["created_at"].isoformat()
        return value

    def list_tasks(
        self, limit: int = 50, tenant_id: Optional[str] = None,
        state: str = "", repository: str = "",
    ) -> list:
        clauses, params = [], []
        if tenant_id is not None:
            clauses.append("tenant_id=%s")
            params.append(tenant_id)
        if state:
            clauses.append("state=%s")
            params.append(state)
        if repository:
            clauses.append("repository=%s")
            params.append(repository)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(limit, 200)))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id,state,repository,pull_request,error,created_at,updated_at,tenant_id "
                "FROM tasks" + where + " ORDER BY created_at DESC LIMIT %s", params
            ).fetchall()
        values = [dict(row) for row in rows]
        for value in values:
            value["created_at"] = value["created_at"].isoformat()
            value["updated_at"] = value["updated_at"].isoformat()
        return values

    def record_agent_message(self, task_id: str, message: Dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO agent_messages(task_id,sender,recipient,kind,correlation_id,"
                "content_json,created_at) VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s)",
                (task_id, message["sender"], message["recipient"], message["kind"],
                 message.get("correlation_id", ""),
                 json.dumps(message.get("content", {}), ensure_ascii=False), utc_now()),
            )

    @staticmethod
    def _write_checkpoint(task_id, node, state, status, attempt, error, conn):
        conn.execute(
            "INSERT INTO checkpoints(task_id,node,status,attempt,state_json,error,updated_at) "
            "VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT(task_id,node) DO UPDATE SET "
            "status=EXCLUDED.status,attempt=EXCLUDED.attempt,state_json=EXCLUDED.state_json,"
            "error=EXCLUDED.error,updated_at=EXCLUDED.updated_at",
            (task_id, node, status, attempt, json.dumps(state, ensure_ascii=False),
             error[:2000] or None, utc_now()),
        )

    def save_checkpoint(
        self, task_id: str, node: str, state: Dict[str, Any], status: str = "completed",
        attempt: int = 1, error: str = "", execution_token: Optional[str] = None,
    ) -> None:
        if execution_token is None:
            with self._connect() as conn:
                self._write_checkpoint(
                    task_id, node, state, status, attempt, error, conn,
                )
            return
        with self._transaction(write=True) as conn:
            self._require_execution_owner(conn, task_id, execution_token)
            self._write_checkpoint(
                task_id, node, state, status, attempt, error, conn,
            )

    def load_checkpoints(self, task_id: str) -> Dict[str, Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT node,status,attempt,state_json,error,updated_at FROM checkpoints "
                "WHERE task_id=%s ORDER BY updated_at", (task_id,)
            ).fetchall()
        result = {}
        for row in rows:
            item = dict(row)
            item["state"] = item.pop("state_json")
            item["updated_at"] = item["updated_at"].isoformat()
            result[item.pop("node")] = item
        return result

    def save_task_payload(
        self, task_id: str, diff: str, execution_token: Optional[str] = None,
    ) -> None:
        if execution_token is None:
            with self._connect() as conn:
                self._write_task_payload(conn, task_id, diff)
            return
        with self._transaction(write=True) as conn:
            self._require_execution_owner(conn, task_id, execution_token)
            self._write_task_payload(conn, task_id, diff)

    @staticmethod
    def _write_task_payload(conn, task_id, diff):
        conn.execute(
            "INSERT INTO task_payloads(task_id,diff,created_at) VALUES (%s,%s,%s) "
            "ON CONFLICT(task_id) DO UPDATE SET diff=EXCLUDED.diff,created_at=EXCLUDED.created_at",
            (task_id, diff, utc_now()),
        )

    def update_task_input(
        self, task_id: str, updates: Dict[str, Any],
        execution_token: Optional[str] = None,
    ) -> None:
        if execution_token is None:
            with self._connect() as conn:
                self._write_task_input(conn, task_id, updates)
            return
        with self._transaction(write=True) as conn:
            self._require_execution_owner(conn, task_id, execution_token)
            self._write_task_input(conn, task_id, updates)

    @staticmethod
    def _write_task_input(conn, task_id, updates):
        row = conn.execute(
            "SELECT input_json FROM tasks WHERE id=%s", (task_id,)
        ).fetchone()
        if not row:
            raise ValueError("task not found")
        value = dict(row["input_json"])
        value.update(updates)
        conn.execute(
            "UPDATE tasks SET input_json=%s::jsonb,updated_at=%s WHERE id=%s",
            (json.dumps(value, ensure_ascii=False), utc_now(), task_id),
        )

    def get_task_payload(self, task_id: str) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT diff FROM task_payloads WHERE task_id=%s", (task_id,)).fetchone()
        return row["diff"] if row else None

    def is_cancelled(self, task_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT cancel_requested FROM tasks WHERE id=%s", (task_id,)
            ).fetchone()
        return bool(row and row["cancel_requested"])

    def interrupted_tasks(self) -> list:
        """Batched-engine tasks stuck in a non-terminal state after a restart.

        Budget-paused tasks are excluded: resuming them needs an explicit
        additional token grant, not an automatic redelivery.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE state IN (%s,%s,%s,%s) "
                "AND input_json->'review_engine' IS NOT NULL ORDER BY created_at",
                (
                    TaskState.PENDING.value, TaskState.PLANNING.value,
                    TaskState.EXECUTING.value, TaskState.REVIEWING.value,
                ),
            ).fetchall()
        return [row["id"] for row in rows]

    def cancel(
        self, task_id: str, event: TraceEvent,
        execution_token: Optional[str] = None,
    ) -> None:
        if execution_token is None:
            with self._connect() as conn:
                self._write_cancel(conn, task_id, event)
            return
        with self._transaction(write=True) as conn:
            self._require_execution_owner(conn, task_id, execution_token)
            self._write_cancel(conn, task_id, event)

    @staticmethod
    def _write_cancel(conn, task_id, event):
        conn.execute(
            "UPDATE tasks SET state=%s,updated_at=%s WHERE id=%s",
            (TaskState.CANCELLED.value, event.created_at, task_id),
        )
        conn.execute(
            "INSERT INTO trace_events(task_id,step,state,message,created_at) "
            "VALUES (%s,%s,%s,%s,%s)",
            (task_id, event.step, event.state.value, event.message, event.created_at),
        )

    def purge_expired_task_data(self, before: str, limit: int = 1000) -> Dict[str, int]:
        limit = max(1, min(int(limit), 5000))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE state IN (%s,%s,%s) "
                "AND created_at<%s::timestamptz ORDER BY created_at LIMIT %s",
                (
                    TaskState.SUCCESS.value, TaskState.FAILED.value,
                    TaskState.CANCELLED.value, before, limit,
                ),
            ).fetchall()
            task_ids = [row["id"] for row in rows]
            if not task_ids:
                return {
                    "tasks": 0, "task_payloads": 0,
                    "checkpoints": 0, "agent_messages": 0,
                }
            counts = {"tasks": len(task_ids)}
            for table in ("task_payloads", "checkpoints", "agent_messages"):
                cursor = conn.execute(
                    "DELETE FROM %s WHERE task_id=ANY(%%s)" % table,
                    (task_ids,),
                )
                counts[table] = max(0, cursor.rowcount)
        return counts
