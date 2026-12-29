"""Create, enqueue, resume and cancel review tasks."""
import hashlib
import json
import logging
import uuid
from typing import Any, Callable, Dict, Optional

from ..domain.modes import BATCHED_ENGINE, RunMode
from ..domain.models import TaskState
from ..ports.stores import StoreProtocol
from .policies import ReviewPolicy
from .review_execution import ReviewExecutionService


logger = logging.getLogger("evoagent")


class ReviewLifecycleService:
    def __init__(
        self,
        store: StoreProtocol,
        queue: Any,
        policy: ReviewPolicy,
        observability: Any,
        releases: Any,
        alerts: Any,
        metrics: Any,
        chat_client_provider: Callable[[], Any],
        execution: ReviewExecutionService,
        quota=None,
        settings=None,
    ):
        self.store = store
        self.queue = queue
        self.policy = policy
        self.observability = observability
        self.releases = releases
        self.alerts = alerts
        self.metrics = metrics
        self.chat_client_provider = chat_client_provider
        self.execution = execution
        self.quota = quota
        self.settings = settings

    def _engine_pin(self) -> Dict[str, Any]:
        """Pin the review engine at creation time; existing tasks keep theirs."""
        if self.settings is not None and self.settings.review_batching_enabled:
            return {"review_engine": BATCHED_ENGINE}
        return {}

    def create_task(
        self, repository: str, diff: str, pull_request: Optional[int], source: str,
        tenant_id: str = "default", repository_root: str = "",
        enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None,
        mode: str = RunMode.AGENTIC.value,
    ) -> str:
        if self.quota is not None:
            self.quota.reserve_review(tenant_id)
        task_id = str(uuid.uuid4())
        payload = self._review_input(
            diff, source, mode, repository_root, enabled_agents, enabled_skills,
        )
        self.store.create(task_id, repository, pull_request, {
            **payload, **self.execution._execution_assignment(tenant_id, task_id), **self._engine_pin(),
        }, tenant_id)
        self.store.save_task_payload(task_id, diff)
        return task_id

    @staticmethod
    def _review_input(diff, source, mode, repository_root, enabled_agents, enabled_skills):
        encoded = diff.encode("utf-8")
        return {
            "source": source, "diff_bytes": len(encoded),
            "diff_sha256": hashlib.sha256(encoded).hexdigest(),
            "mode": mode, "repository_root": repository_root,
            "enabled_agents": enabled_agents or [], "enabled_skills": enabled_skills or [],
        }

    def create_deferred_task(
        self, repository: str, pull_request: Optional[int], source: str,
        tenant_id: str, payload: Dict[str, Any], task_id: Optional[str] = None,
    ) -> str:
        if self.quota is not None:
            self.quota.reserve_review(tenant_id)
        task_id = task_id or str(uuid.uuid4())
        assignment = self.execution._execution_assignment(tenant_id, task_id)
        self.store.create(task_id, repository, pull_request, {
            "source": source, "diff_pending": True,
            "repository_root": self.policy.resolve_repository_root(
                repository, "", tenant_id,
            ),
            **assignment,
            **payload,
            "mode": RunMode.AGENTIC.value,
            **self._engine_pin(),
        }, tenant_id)
        return task_id

    def create_review(
        self, repository: str, diff: str, pull_request: Optional[int] = None,
        source: str = "api", tenant_id: str = "default", mode: str = "",
        repository_root: str = "", enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None,
    ) -> Dict[str, Any]:
        selected_mode, repository_root = self.policy.validate_submission(
            repository, diff, tenant_id, mode, repository_root,
            enabled_agents, enabled_skills, self.chat_client_provider,
        )
        task_id = self.create_task(
            repository, diff, pull_request, source, tenant_id,
            repository_root, enabled_agents, enabled_skills, selected_mode.value,
        )
        try:
            with self.observability.span(
                "review", task_id, task_id=task_id, tenant_id=tenant_id,
                repository=repository,
            ), self.metrics.timer("review_duration"):
                report = self.execution.run_review(
                    task_id, repository, pull_request, diff, tenant_id,
                )
            if report is None:
                # The batched engine paused the task (PAUSED_BUDGET) or it was
                # cancelled mid-run; the stored task state records why.
                return {
                    "task_id": task_id,
                    "state": (self.store.get(task_id, tenant_id) or {}).get("state"),
                }
            self.metrics.inc("reviews_total")
            lane = (self.store.get(task_id, tenant_id).get("input") or {}).get(
                "release_lane", "stable"
            )
            try:
                self.releases.observe(tenant_id, "llm-review", False, lane)
            except Exception:
                logger.exception("failed to record successful review release result")
            return {
                "task_id": task_id, "state": "SUCCESS",
                "report": report.to_dict(),
            }
        except Exception:
            task = self.store.get(task_id, tenant_id) or {}
            lane = (task.get("input") or {}).get("release_lane", "stable")
            try:
                self.releases.observe(tenant_id, "llm-review", True, lane)
            except Exception:
                logger.exception("failed to record failed review release result")
            try:
                self.alerts.evaluate(tenant_id)
            except Exception:
                logger.exception("failed to evaluate review failure alert")
            raise

    def _submit(self, payload: Dict[str, Any]) -> None:
        task_id, tenant_id = payload["task_id"], payload["tenant_id"]
        resume_id = payload.get("resume_id", "")
        try:
            self.queue.submit(payload, message_id=resume_id or task_id)
        except Exception as exc:
            # The queue may have accepted the message before the response was lost.
            try:
                self.store.record_submission_failure(task_id, tenant_id, resume_id, str(exc))
            except Exception:
                logger.exception("failed to record queue submission error for %s", task_id)
            raise

    def enqueue_review(
        self, repository: str, diff: str, pull_request: Optional[int] = None,
        source: str = "api", github_issue_url: str = "",
        installation_id: Optional[int] = None,
        tenant_id: str = "default", mode: str = "",
        repository_root: str = "", enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None, *, request_key_hash: str = "",
    ) -> Dict[str, Any]:
        selected_mode, repository_root = self.policy.validate_submission(
            repository, diff, tenant_id, mode, repository_root,
            enabled_agents, enabled_skills, self.chat_client_provider,
        )
        target = {"github_issue_url": github_issue_url, "installation_id": installation_id}
        if request_key_hash:
            task_id = str(uuid.uuid4())
            payload = self._review_input(
                diff, source, selected_mode.value, repository_root, enabled_agents, enabled_skills,
            )
            payload.update(target)
            # Deployment choices belong to the original task, not the client's request.
            identity = json.dumps([repository, pull_request, payload], sort_keys=True)
            existing = self.store.create_review_once(
                task_id, repository, pull_request, {
                    **payload, **self.execution._execution_assignment(tenant_id, task_id), **self._engine_pin(),
                }, tenant_id, diff=diff, key_hash=request_key_hash,
                request_hash=hashlib.sha256(identity.encode("utf-8")).hexdigest(),
                quota_defaults=self.quota.defaults if self.quota is not None else {},
            )
            if existing is not None:
                return {**existing, "replayed": True}
        else:
            task_id = self.create_task(
                repository, diff, pull_request, source, tenant_id,
                repository_root, enabled_agents, enabled_skills, selected_mode.value,
            )
            self.store.update_task_input(task_id, target)
        self._submit({
            "task_id": task_id, "repository": repository,
            "pull_request": pull_request,
            **target, "tenant_id": tenant_id,
        })
        self.metrics.inc("reviews_enqueued_total")
        return {
            "task_id": task_id, "state": "PENDING",
            "queue": self.queue.backend,
        }

    def resume_task(
        self, task_id: str, tenant_id: Optional[str] = None,
        additional_tokens: int = 0,
    ) -> dict:
        task = self.store.get(task_id, tenant_id)
        if not task:
            raise ValueError("task not found")
        if task["state"] == TaskState.SUCCESS.value:
            return {"task_id": task_id, "state": "SUCCESS", "report": task["report"]}
        if task["state"] not in {
            TaskState.FAILED.value, TaskState.CANCELLED.value,
            TaskState.PAUSED_BUDGET.value,
        }:
            raise ValueError(
                "only failed, cancelled or budget-paused tasks can be resumed"
            )
        additional = additional_tokens
        if type(additional) is not int or not 0 <= additional <= 1000000:
            raise ValueError("additional_tokens must be an integer between 0 and 1000000")
        if task["state"] == TaskState.PAUSED_BUDGET.value and not additional:
            raise ValueError(
                "additional_tokens is required to resume a budget-paused review"
            )
        diff = self.store.get_task_payload(task_id)
        if diff is None:
            raise ValueError("task payload is no longer available")
        if self.quota is not None:
            self.quota.reserve_review(task.get("tenant_id", "default"))
        # Checkpoints belong to the task. Each explicit resume is a distinct
        # delivery, while automatic retries keep the same message ID.
        task_input = task.get("input") or {}
        resume_id = uuid.uuid4().hex
        if not self.store.prepare_resume(
            task_id, task.get("tenant_id", "default"), expected_state=task["state"],
            previous_id=task_input.get("resume_id", ""), resume_id=resume_id,
            additional_tokens=additional,
        ):
            raise ValueError("task state changed; resume was not applied")
        self._submit({
            "task_id": task_id, "repository": task["repository"], "resume_id": resume_id,
            "pull_request": task.get("pull_request"),
            "github_issue_url": task_input.get("github_issue_url", ""),
            "head_sha": task_input.get("head_sha", ""),
            "installation_id": task_input.get("installation_id"),
            "diff_url": task_input.get("diff_url", ""),
            "tenant_id": task.get("tenant_id", "default"),
        })
        return {"task_id": task_id, "state": "PENDING", "resumed": True}

    def cancel_task(self, task_id: str, tenant_id: Optional[str] = None) -> bool:
        return self.store.request_cancel(task_id, tenant_id)
