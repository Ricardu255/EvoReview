"""Optional cleanup of task data, resolved feedback, audit rows and alerts."""
from ....domain.models import TaskState


class RetentionStoreMixin:
    def purge_expired_task_data(self, before: str, limit: int = 1000) -> dict:
        """Remove ephemeral data without deleting the task, report or trace."""
        limit = max(1, min(int(limit), 5000))
        tables = ("task_payloads", "checkpoints", "agent_messages")
        counts = {"tasks": 0, "task_payloads": 0, "checkpoints": 0, "agent_messages": 0}
        # The latest transition identifies the current round. Tasks may be
        # much older, and post-review edits can change updated_at. Keep
        # historical data when no matching terminal transition is available.
        eligible = (
            "SELECT t.id FROM tasks t "
            "JOIN trace_events e ON e.id=("
            "SELECT x.id FROM trace_events x WHERE x.task_id=t.id ORDER BY x.id DESC LIMIT 1"
            ") WHERE t.state IN (?,?,?) AND e.state=t.state AND e.created_at < ? "
            "AND (EXISTS (SELECT 1 FROM task_payloads p WHERE p.task_id=t.id) "
            "OR EXISTS (SELECT 1 FROM checkpoints c WHERE c.task_id=t.id) "
            "OR EXISTS (SELECT 1 FROM agent_messages m WHERE m.task_id=t.id)) "
        )
        params = (TaskState.SUCCESS.value, TaskState.FAILED.value, TaskState.CANCELLED.value, before)
        query = eligible + "ORDER BY e.created_at, t.id LIMIT ?"
        if self._postgres_sql:
            query += " FOR UPDATE OF t SKIP LOCKED"

        # Serialize selection and deletion with prepare_resume. SQLite takes
        # the writer lock before selection. PostgreSQL locks the task rows.
        with self._transaction(write=True) as conn:
            rows = conn.execute(self._sql(query), (*params, limit)).fetchall()
            if self._postgres_sql and rows:
                # A concurrent transaction may have committed between the
                # initial snapshot and the row locks. Recheck under the locks.
                rows = conn.execute(self._sql(eligible + "AND t.id=ANY(?)"), (
                    *params, [row["id"] for row in rows],
                )).fetchall()
            counts["tasks"] = len(rows)
            # Stay below the variable limit of older SQLite builds.
            for start in range(0, len(rows), 500):
                ids = [row["id"] for row in rows[start:start + 500]]
                clause, args = self._in_clause(ids)
                for table in tables:
                    sql = "DELETE FROM %s WHERE task_id %s" % (table, clause)
                    counts[table] += conn.execute(sql, args).rowcount
        return counts

    def purge_expired_metadata(
        self, before: str, failure_cases: bool = True,
        audit: bool = True, alerts: bool = True,
    ) -> dict:
        counts = {"failure_cases": 0, "audit": 0, "alerts": 0}
        with self._write() as conn:
            if failure_cases:
                cursor = conn.execute(self._sql(
                    "DELETE FROM failure_cases WHERE resolved=? AND created_at<?"
                ), (True, before))
                counts["failure_cases"] = max(0, cursor.rowcount)
            if audit:
                cursor = conn.execute(self._sql(
                    "DELETE FROM audit_log WHERE created_at<?"
                ), (before,))
                counts["audit"] = max(0, cursor.rowcount)
            if alerts:
                # Measure from resolution, not creation: an alert resolved
                # today should survive the full retention window.
                cursor = conn.execute(self._sql(
                    "DELETE FROM alerts WHERE status='resolved' AND updated_at<?"
                ), (before,))
                counts["alerts"] = max(0, cursor.rowcount)
        return counts
