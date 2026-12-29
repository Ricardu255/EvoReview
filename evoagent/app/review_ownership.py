"""Execution-ownership claim and guarded diff loading for queued reviews."""
import hashlib
import uuid
from typing import Any, Callable, Dict, Optional

from ..errors import ExecutionOwnershipLost, PermanentTaskError
from ..ports.execution import (
    CLAIMED, ClaimResult, STATE_UNAVAILABLE, current_delivery, delivery_lost,
)
from ..ports.stores.ownership import OwnedStore
from .diff_fetch import fetch_initial_diff


def load_queued_task(store, payload: Dict[str, Any]) -> tuple:
    """Reject invalid deliveries before granting any claim or failure rights."""
    task = store.get(payload["task_id"])
    if not task:
        raise PermanentTaskError("task record no longer exists")
    tenant_id = task.get("tenant_id") or "default"
    if (
        payload.get("tenant_id", tenant_id) != tenant_id
        or payload.get("repository") != task["repository"]
    ):
        raise PermanentTaskError(
            "queue payload does not match the task's tenant and repository"
        )
    return task, tenant_id


def claim_queued_execution(
    store, task_id: str, tenant_id: str, expected_resume_id: str,
) -> tuple:
    """Claim task ownership; return (token|None, structured ClaimResult)."""
    delivery = current_delivery()
    if delivery_lost():
        return None, ClaimResult(STATE_UNAVAILABLE)
    epoch = generation = None
    if delivery is not None and delivery.get("redis_queue"):
        epoch = delivery.get("epoch")
        generation = delivery.get("generation")
        if epoch is None or generation is None:
            return None, ClaimResult(STATE_UNAVAILABLE)
    elif delivery is not None:
        generation = delivery.get("generation")
    token = uuid.uuid4().hex
    if delivery is not None:
        # Only a validated message reaching this point may fail an unowned task.
        delivery["claim_attempted"] = True
    result = store.claim_execution(
        task_id, tenant_id, token,
        expected_resume_id=expected_resume_id, generation=generation, epoch=epoch,
    )
    if result.status == CLAIMED:
        if delivery is None:
            return token, result
        delivery["execution_token"] = token
        return token, result
    return None, result


def load_queued_diff(
    store, payload: Dict[str, Any], task_id: str, tenant_id: str,
    execution_token: str, client_for_installation: Callable,
    validate_review: Callable,
) -> Optional[str]:
    """Read or fetch the diff; a lost owner never writes payload/input."""
    owned = OwnedStore(store, task_id, execution_token)
    diff = store.get_task_payload(task_id)
    try:
        if diff is None and (
            payload.get("diff_url") or payload.get("pull_request") is not None
        ):
            client = client_for_installation(payload.get("installation_id"))
            diff = fetch_initial_diff(client, payload)
            validate_review(payload["repository"], diff)
            encoded = diff.encode("utf-8")
            owned.save_task_payload(task_id, diff)
            owned.update_task_input(task_id, {
                "diff_pending": False, "diff_bytes": len(encoded),
                "diff_sha256": hashlib.sha256(encoded).hexdigest(),
            })
    except ExecutionOwnershipLost:
        raise
    except Exception:
        if not store.execution_owned(task_id, execution_token):
            raise ExecutionOwnershipLost("execution ownership was lost during diff fetch")
        raise
    if diff is None:
        if not store.execution_owned(task_id, execution_token):
            raise ExecutionOwnershipLost("execution ownership was lost during diff fetch")
        raise PermanentTaskError("task payload no longer exists")
    return diff
