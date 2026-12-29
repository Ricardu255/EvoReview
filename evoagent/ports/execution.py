"""Delivery-attempt context and explicit execution outcome types.

The queue assigns a monotonic generation when it acquires the delivery lock;
the application claims task execution ownership with that epoch/generation and
records its execution token here so a later dead-letter callback in the same
delivery can identify which attempt it belongs to.
"""
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Dict, Optional

_DELIVERY: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "evoagent_delivery_context", default=None,
)


def current_delivery() -> Optional[Dict[str, Any]]:
    return _DELIVERY.get()


def delivery_lost() -> bool:
    delivery = current_delivery()
    lost = delivery.get("lost") if delivery else None
    return lost is not None and lost.is_set()


def set_delivery(value: Dict[str, Any]):
    return _DELIVERY.set(value)


def reset_delivery(token) -> None:
    _DELIVERY.reset(token)


# Database claim/refusal reasons.  Callers must compare ``status`` or a
# concrete reason; these objects deliberately reject implicit truthiness.
CLAIMED = "claimed"
TERMINAL_DUPLICATE = "terminal_duplicate"
STALE_ROUND = "stale_round"
GENERATION_CONFLICT = "generation_conflict"
STALE_EPOCH = "stale_epoch"
STATE_UNAVAILABLE = "state_unavailable"
TASK_NOT_FOUND = "task_not_found"

DEAD_LETTER_APPLIED = "applied"
DEAD_LETTER_ALREADY_FAILED = "already_failed_owned"
DEAD_LETTER_STALE_TOKEN = "stale_token"
DEAD_LETTER_OWNED_CONFLICT = "owned_conflict"
DEAD_LETTER_STATE_CONFLICT = "state_conflict"
DEAD_LETTER_TERMINAL_SUCCESS = "terminal_success"
DEAD_LETTER_TERMINAL_CANCELLED = "terminal_cancelled"
DEAD_LETTER_TERMINAL_PAUSED = "terminal_paused"
DEAD_LETTER_NOT_FOUND = "not_found"


@dataclass(frozen=True)
class ClaimResult:
    status: str
    epoch: int = 0
    generation: int = 0

    def __bool__(self):
        raise TypeError("ClaimResult must be checked with its explicit status")


@dataclass(frozen=True)
class DeadLetterResult:
    status: str
    alert_created: bool = False
    state_written: bool = False

    def __bool__(self):
        raise TypeError("DeadLetterResult must be checked with its explicit status/fields")


# Internal queue outcomes.  A normal handler return defaults to COMPLETED for
# lightweight handlers, while ReviewService sets an explicit outcome.
OUTCOME_COMPLETED = "completed"
OUTCOME_TERMINAL_NOOP = "terminal_noop"
OUTCOME_DEFERRED = "deferred"
