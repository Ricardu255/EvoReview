"""Task lifecycle, checkpoints, payloads and cancellation."""
from typing import Any, Dict, Optional, Protocol, runtime_checkable

from ...domain.models import ReviewReport, TraceEvent
from ..execution import ClaimResult, DeadLetterResult
from .review import ReviewStore


@runtime_checkable
class TaskStorePort(ReviewStore, Protocol):
    """Task state machine plus the payload/checkpoint data it needs."""

    def create(
        self, task_id: str, repository: str, pull_request: Optional[int],
        payload: Dict[str, Any], tenant_id: str = "default",
    ) -> None:
        ...

    def create_review_once(
        self, task_id: str, repository: str, pull_request: Optional[int],
        payload: Dict[str, Any], tenant_id: str, *, diff: str,
        key_hash: str, request_hash: str, quota_defaults: Dict[str, Any],
        recover_delivery: bool = False,
    ) -> Optional[Dict[str, str]]:
        """Reserve once and create atomically. Return an existing task on replay."""
        ...

    def lease_review_deliveries(self, limit: int = 16) -> list:
        """Reserve a bounded batch of due Redis deliveries for retry."""
        ...

    def confirm_review_delivery(self, task_id: str, message_id: str) -> None:
        """Retire only the confirmed round."""
        ...

    def transition(
        self, task_id: str, event: TraceEvent,
        execution_token: Optional[str] = None,
    ) -> None:
        ...

    def succeed(
        self, task_id: str, report: ReviewReport, event: TraceEvent,
        execution_token: Optional[str] = None,
    ) -> None:
        ...

    def fail(
        self, task_id: str, error: str, event: TraceEvent,
        execution_token: Optional[str] = None, require_unowned: bool = False,
    ) -> None:
        ...

    def record_submission_failure(
        self, task_id: str, tenant_id: str, expected_resume_id: str, error: str,
        *, require_intent: bool = False,
    ) -> bool:
        """Return whether the pending round was failed or cancelled."""
        ...

    def list_tasks(
        self, limit: int = 50, tenant_id: Optional[str] = None,
        state: str = "", repository: str = "",
    ) -> list:
        ...

    def save_task_payload(
        self, task_id: str, diff: str, execution_token: Optional[str] = None,
    ) -> None:
        ...

    def update_task_input(
        self, task_id: str, updates: Dict[str, Any],
        execution_token: Optional[str] = None,
    ) -> None:
        ...

    def get_task_payload(self, task_id: str) -> Optional[str]:
        ...

    def request_cancel(
        self, task_id: str, tenant_id: Optional[str] = None,
    ) -> bool:
        ...

    def is_cancelled(self, task_id: str) -> bool:
        ...

    def prepare_resume(
        self, task_id: str, tenant_id: str, *, expected_state: Optional[str] = None,
        previous_id: str = "", resume_id: str = "", additional_tokens: int = 0,
        recover_delivery: bool = False, quota_defaults: Optional[Dict[str, Any]] = None,
        require_payload: bool = False,
    ) -> bool:
        ...

    def cancel(
        self, task_id: str, event: TraceEvent,
        execution_token: Optional[str] = None,
    ) -> None:
        ...

    def claim_execution(
        self, task_id: str, tenant_id: str, token: str,
        expected_resume_id: Optional[str] = None,
        generation: Optional[int] = None,
        epoch: Optional[int] = None,
    ) -> ClaimResult:
        ...

    def execution_owned(self, task_id: str, token: Optional[str]) -> bool:
        ...

    def queue_delivery_epoch_initialized(self) -> bool:
        ...

    def queue_delivery_epoch(self) -> int:
        ...

    def initialize_queue_delivery_epoch(self) -> int:
        ...

    def advance_queue_delivery_epoch(self, *, expected_epoch: Optional[int] = None) -> int:
        ...

    def resolve_dead_letter(
        self, task_id: str, tenant_id: str, expected_resume_id: Optional[str],
        error: str, execution_token: Optional[str] = None,
        execution_epoch: Optional[int] = None,
    ) -> DeadLetterResult:
        ...

    def record_agent_message(
        self, task_id: str, message: Dict[str, Any],
    ) -> None:
        ...

    def interrupted_tasks(self) -> list:
        """IDs eligible for local startup recovery, including queued single-pass reviews."""
        ...

    def purge_expired_task_data(self, before: str, limit: int = 1000) -> Dict[str, int]:
        ...
