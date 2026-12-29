"""Dead-letter failure handling bound to the originating delivery attempt."""
from typing import Any, Dict, Optional

from ..ports.execution import (
    DEAD_LETTER_ALREADY_FAILED, DEAD_LETTER_APPLIED,
)


def mark_dead_letter(
    store, metrics, payload: Dict[str, Any], error: str, notifier=None,
    execution_token: Optional[str] = None, execution_epoch: Optional[int] = None,
) -> None:
    """Resolve the callback in one Store transaction, then notify/count once.

    The Store validates logical round, queue epoch, state and attempt identity
    and writes the failure, event and deduplicated alert row together.  Only
    a newly written failure or newly created alert is counted; a duplicate
    stale/terminal callback does nothing.
    """
    task_id = payload.get("task_id", "")
    tenant_id = payload.get("tenant_id", "default")
    if not task_id:
        return
    result = store.resolve_dead_letter(
        task_id, tenant_id, payload.get("resume_id"), error,
        execution_token=execution_token, execution_epoch=execution_epoch,
    )
    if result.status not in {DEAD_LETTER_APPLIED, DEAD_LETTER_ALREADY_FAILED}:
        return
    if result.alert_created and notifier is not None:
        notifier.notify(
            tenant_id, "dlq:%s" % task_id, "critical",
            "Task %s entered the dead-letter queue: %s" % (task_id, error),
        )
    if result.state_written or result.alert_created:
        metrics.inc("dead_letters_total")
