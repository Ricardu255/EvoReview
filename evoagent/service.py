"""Compatibility facade for the review application services."""
import hashlib
import logging
from threading import Event, Timer
from typing import Any, Dict, Optional

from .agent.batch_review import BatchReview, ReviewConflict
from .agent.context_manager import ContextManager
from .agent.reviewer import AgenticReviewer
from .domain.models import TaskState
from .app.evolution import EvolutionApplicationService
from .app.feedback import FeedbackApplicationService
from .app.fixes import FixesApplicationService
from .app.github import GitHubApplicationService
from .app.maintenance import DataRetention
from .app.policies import ReviewPolicy
from .app.quotas import TenantQuotaService
from .app.review_delivery import ReviewDeliveryRecovery
from .app.reviews import ReviewsApplicationService
from .app.skills import SkillApplicationService
from .bootstrap import (
    active_agent_skills, pinned_agent_skills, build_agentic_reviewer, build_container,
    build_llm_reviewer,
)
from .config import Settings
from .evaluation.evolution import EvolutionEngine
from .adapters.github import GitHubAppAuthenticator, GitHubClient
from .agent.harness import ReviewHarness
from .adapters.metrics import metrics
from .agent.reviewers import OpenAICompatibleReviewer
from .time_utils import utc_now


logger = logging.getLogger("evoagent")


class ReviewService:
    def __init__(self, settings: Settings):
        container = build_container(settings)
        self.settings = container.settings
        self.repository_roots = container.repository_roots
        self._reload_lock = container.reload_lock
        self.llm_config = container.llm_config
        self.store = container.store
        self.memory = container.memory
        self.context_manager = container.context_manager
        self.observability = container.observability
        self.registry = container.registry
        self.chat_client = container.chat_client
        self.reviewer = container.reviewer
        self.harness = container.harness
        self.github = container.github
        self.fixer = container.fixer
        self.auth = container.auth
        self.releases = container.releases
        self.alerts = container.alerts
        self.evolution = container.evolution
        self.skill_evolution = container.skill_evolution
        self._tenant_evolutions = container.tenant_evolutions

        self._policy = ReviewPolicy(
            self.settings, self.store, self.repository_roots,
            self._active_agent_skills,
        )
        self.quota = TenantQuotaService(self.store, self.settings)
        self._batch_review = BatchReview(
            self.store, self._batch_reviewer_factory,
            self.settings.review_task_token_budget,
            snapshot_factory=self._batch_snapshot,
            quota_recorder=(
                self._record_batch_usage if self.quota is not None else None
            ),
        )
        self._feedback_app = FeedbackApplicationService(
            self.store, self.memory, metrics,
        )
        self._evolution_app = EvolutionApplicationService(
            self.evolution, self._reload_lock, self._tenant_evolutions,
        )
        self._skills_app = SkillApplicationService(
            self.settings, self.store, self.registry, self.llm_config,
            self._reload_lock,
            lambda prompt: build_llm_reviewer(
                self.settings, self.llm_config, prompt,
            ),
            self._build_agentic_reviewer,
            self._active_agent_skills,
            lambda reviewer: ReviewHarness(
                self.store, reviewer, self.settings.max_steps,
                self.settings.timeout_seconds,
                observability=self.observability,
            ),
        )

        # A Redis stream can already contain work during a cold restart.
        self._reviews_ready = Event()
        self.queue = container.build_queue(
            self._process_queued, self._on_dead_letter
        )
        self._reviews_app = ReviewsApplicationService(
            self.settings, self.store, self.queue, self._policy,
            self.observability, self.releases, self.alerts, metrics,
            self._build_agentic_reviewer,
            lambda reviewer: ReviewHarness(
                self.store, reviewer, self.settings.max_steps,
                self.settings.timeout_seconds,
                observability=self.observability,
            ),
            lambda installation_id: self._github_app.github_client_for_installation(
                installation_id
            ),
            lambda: self.chat_client,
            self.alerts.notifier,
            self.quota,
            batch_runner=self._run_batch_review,
            batch_details=lambda task, may_review: self._batch_review.details(
                task, may_review,
            ),
            batch_accept=self._accept_review,
        )
        self._github_app = GitHubApplicationService(
            self.settings, self.store, self.queue, self._policy,
            lambda: self.chat_client, self.github, self._make_installation_client,
            self._reviews_app.create_deferred_task, metrics,
        )
        self._fixes_app = FixesApplicationService(
            self.store, self.fixer,
            self._github_app.github_client_for_installation, metrics,
            self._policy,
        )
        self._retention = DataRetention(
            self.store, self.settings.task_data_retention_days,
            failure_case_days=self.settings.failure_case_retention_days,
            audit_days=self.settings.audit_retention_days,
            alert_days=self.settings.alert_retention_days,
        )
        self._reviews_ready.set()
        self._retention.start()
        self._delivery_recovery = None
        if self.settings.redis_url:
            self._delivery_recovery = ReviewDeliveryRecovery(
                self.store, self.queue, lambda: self.chat_client is not None,
            )
            self._delivery_recovery.start()
        if not self.settings.redis_url and self.chat_client is not None:
            self._recover_local_tasks()

    def close(self, timeout: float = 5.0) -> None:
        """Stop background maintenance and delivery threads."""
        if self._delivery_recovery is not None:
            self._delivery_recovery.close(timeout)
        self._retention.stop()
        if getattr(self, "_recover_timer", None) is not None:
            self._recover_timer.cancel()
        self.queue.close(timeout=timeout)

    # ------------------------------------------------------------------
    # Batched review engine wiring.

    def _batch_snapshot(self, task: Dict[str, Any]) -> Dict[str, Any]:
        """Pin the model identity, budgets and context sizing at first run."""
        client = self.chat_client
        if client is None:
            raise ValueError("batched review requires a configured model")
        context = self.context_manager
        task_input = task.get("input") or {}
        prompt_version = task_input.get("prompt_version")
        tenant_id = task.get("tenant_id") or self.settings.default_tenant_id
        catalog = self._active_agent_skills(tenant_id)
        return {
            "provider": getattr(client, "provider", None),
            "model": getattr(client, "model", None),
            "base_url": getattr(client, "base_url", None),
            "prompt_version": prompt_version,
            "tenant_id": tenant_id,
            "agent_skills": {
                skill.name: {"source": skill.source, "version": skill.version,
                             "digest": skill.content_sha256}
                for skill in catalog
            },
            "task_budget": self.settings.review_task_token_budget,
            "context": {
                key: getattr(context, key) for key in (
                    "context_window_tokens", "input_token_budget",
                    "diff_token_budget", "observation_token_budget",
                    "recent_observations", "map_chunk_tokens",
                )
            },
            "batch_tokens": max(128, min(
                context.diff_token_budget,
                context.input_token_budget // 4,
                context.context_window_tokens // 4,
                self.settings.agent_token_budget // 5,
                1600,
            )),
            "skill_versions": {
                **{skill.name: skill.version for skill in catalog},
                **({"llm-review": prompt_version} if prompt_version else {}),
            },
        }

    def _batch_reviewer_factory(self, scoped_store, snapshot):
        client = self.chat_client
        if (
            getattr(client, "provider", None), getattr(client, "model", None),
            getattr(client, "base_url", None),
        ) != (snapshot["provider"], snapshot["model"], snapshot["base_url"]):
            raise ReviewConflict(
                "The pinned model is unavailable. Restore its configuration and resume."
            )
        context = ContextManager(**snapshot["context"])
        reviewer = build_agentic_reviewer(
            self.settings, self.store, client, self.registry, self.memory,
            context, lambda tenant: pinned_agent_skills(
                self.store, self.registry, tenant, snapshot.get("agent_skills"),
            ),
            snapshot.get("tenant_id"), snapshot.get("prompt_version"),
        )
        # Version lookups above intentionally use the parent store; engine
        # checkpoints (lead session, summary) belong to this batch's scope.
        reviewer.store = scoped_store
        reviewer.runtime.store = scoped_store
        reviewer.persist_review_memory = False
        return reviewer

    def _record_batch_usage(self, tenant_id: str, tokens: int, cost_usd: float) -> None:
        self.quota.record_usage(tenant_id, tokens, cost_usd)

    def _run_batch_review(self, task, diff, execution_token=None):
        return self._batch_review.run(
            task, diff, execution_token=execution_token,
        )

    def _accept_review(self, task_id, tenant_id, actor, revision):
        task = self.store.get(task_id, tenant_id)
        if not task:
            raise ValueError("task not found")
        task = self._batch_review.details(task, True)
        if not revision or revision != task.get("report_revision"):
            raise ReviewConflict("Open the latest completed report before confirming")
        if task.get("confirmation"):
            return task["confirmation"]
        if not task.get("actions", {}).get("accept"):
            raise ReviewConflict(
                "Only completed reports with full text coverage can be confirmed"
            )
        confirmation = {
            "report_revision": revision, "actor": actor,
            "accepted_at": utc_now(),
        }
        self.store.save_checkpoint(task_id, "review-v2-confirmation", confirmation)
        self.store.audit(
            tenant_id, actor, "review.accept", task_id,
            {"report_revision": revision},
        )
        return confirmation

    # ------------------------------------------------------------------
    # Startup recovery for tasks orphaned by a crash of the local worker.

    def _recover_local_tasks(self):
        pending = dict.fromkeys(self.store.interrupted_tasks())
        if not pending:
            return

        def recover():
            for task_id, expected_id in list(pending.items()):
                try:
                    task = self.store.get(task_id)
                except Exception:
                    continue
                if not task or task["state"] not in {
                    TaskState.PENDING.value, TaskState.PLANNING.value,
                    TaskState.EXECUTING.value, TaskState.REVIEWING.value,
                }:
                    continue
                task_input = task.get("input") or {}
                message_id = task_input.get("resume_id") or task_id
                if expected_id is not None and message_id != expected_id:
                    continue
                pending[task_id] = message_id
                single_pass = not task_input.get("review_engine")
                try:
                    if single_pass and not self._has_original_diff(task_id, task_input):
                        continue
                    self.queue.submit({
                        "task_id": task_id,
                        "repository": task["repository"],
                        "pull_request": task.get("pull_request"),
                        "github_issue_url": task_input.get("github_issue_url", ""),
                        "installation_id": task_input.get("installation_id"),
                        "tenant_id": task.get("tenant_id") or "default",
                        "resume_id": task_input.get("resume_id"),
                    }, message_id=message_id)
                    if single_pass:
                        del pending[task_id]
                except Exception:
                    logger.exception("failed to resubmit interrupted task %s", task_id)

        recover()
        if not pending:
            return
        # A crashed worker's last delivery claim may still look alive at
        # startup; try once more after the claim lease has certainly expired.
        self._recover_timer = Timer(31, recover)
        self._recover_timer.daemon = True
        self._recover_timer.start()

    def _has_original_diff(self, task_id, task_input):
        diff = self.store.get_task_payload(task_id)
        if not diff:
            return False
        raw = diff.encode("utf-8")
        if task_input.get("diff_bytes", len(raw)) != len(raw):
            return False
        digest = task_input.get("diff_sha256")
        return digest is None or hashlib.sha256(raw).hexdigest() == digest

    @property
    def repository_roots(self):
        return self._repository_roots

    @repository_roots.setter
    def repository_roots(self, value):
        self._repository_roots = value
        if hasattr(self, "_policy"):
            self._policy.repository_roots = value

    def _build_llm_reviewer(self, prompt: str = "") -> OpenAICompatibleReviewer:
        return build_llm_reviewer(self.settings, self.llm_config, prompt)

    def evolution_for(self, tenant_id: str) -> EvolutionEngine:
        return self._evolution_app.evolution_for(tenant_id)

    def _build_agentic_reviewer(
        self, tenant_id: Optional[str] = None, prompt_version: Optional[int] = None,
        shadow: bool = False,
    ) -> AgenticReviewer:
        return build_agentic_reviewer(
            self.settings, self.store, self.chat_client, self.registry,
            self.memory, self.context_manager, self._active_agent_skills,
            tenant_id, prompt_version, shadow,
        )

    def reload_skills(self) -> list:
        reloaded = self._skills_app.reload()
        self.reviewer = reloaded.reviewer
        self.harness = reloaded.harness
        return reloaded.skills

    def _active_agent_skills(self, tenant_id: str) -> list:
        return active_agent_skills(self.store, self.registry, tenant_id)

    def list_skills(self, tenant_id: str) -> list:
        return self._skills_app.list_skills(tenant_id)

    def _validate_review(self, repository: str, diff: str) -> None:
        self._policy.validate_review(repository, diff)

    def _require_agentic_model(self) -> None:
        self._policy.require_agentic_model(self.chat_client)

    def _authorize_repository(self, tenant_id: str, repository: str) -> None:
        self._policy.authorize_repository(tenant_id, repository)

    def _resolve_repository_root(
        self, repository: str, requested: str, tenant_id: str,
    ) -> str:
        return self._policy.resolve_repository_root(repository, requested, tenant_id)

    def _validate_enabled_agents(self, enabled_agents: Optional[list]) -> None:
        self._policy.validate_enabled_agents(enabled_agents)

    def _validate_enabled_skills(
        self, enabled_skills: Optional[list], tenant_id: str,
    ) -> None:
        self._policy.validate_enabled_skills(enabled_skills, tenant_id)

    def _run_review(
        self, task_id: str, repository: str, pull_request: Optional[int],
        diff: str, tenant_id: str,
    ):
        return self._reviews_app.run_review(
            task_id, repository, pull_request, diff, tenant_id,
        )

    def _execution_assignment(self, tenant_id: str, task_id: str) -> dict:
        return self._reviews_app._execution_assignment(tenant_id, task_id)

    def _release_result(self, report) -> dict:
        return self._reviews_app._release_result(report)

    def _run_shadow(
        self, task_id, repository, pull_request, diff, tenant_id,
        task_input, primary,
    ):
        return self._reviews_app._run_shadow(
            task_id, repository, pull_request, diff, tenant_id,
            task_input, primary,
        )

    def _create_task(
        self, repository: str, diff: str, pull_request: Optional[int], source: str,
        tenant_id: str = "default", repository_root: str = "",
        enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None,
        mode: str = "agentic",
    ) -> str:
        return self._reviews_app.create_task(
            repository, diff, pull_request, source, tenant_id,
            repository_root, enabled_agents, enabled_skills, mode,
        )

    def _create_deferred_task(
        self, repository: str, pull_request: Optional[int], source: str,
        tenant_id: str, payload: Dict[str, Any], task_id: Optional[str] = None,
    ) -> str:
        return self._reviews_app.create_deferred_task(
            repository, pull_request, source, tenant_id, payload, task_id,
        )

    def create_review(
        self, repository: str, diff: str, pull_request: Optional[int] = None,
        source: str = "api", tenant_id: str = "default", mode: str = "",
        repository_root: str = "", enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None,
    ) -> Dict[str, Any]:
        return self._reviews_app.create_review(
            repository, diff, pull_request, source, tenant_id, mode,
            repository_root, enabled_agents, enabled_skills,
        )

    def enqueue_review(
        self, repository: str, diff: str, pull_request: Optional[int] = None,
        source: str = "api", github_issue_url: str = "",
        installation_id: Optional[int] = None,
        tenant_id: str = "default", mode: str = "", repository_root: str = "",
        enabled_agents: Optional[list] = None,
        enabled_skills: Optional[list] = None, *, request_key_hash: str = "",
    ) -> Dict[str, Any]:
        return self._reviews_app.enqueue_review(
            repository, diff, pull_request, source, github_issue_url,
            installation_id, tenant_id, mode, repository_root,
            enabled_agents, enabled_skills, request_key_hash=request_key_hash,
        )

    def _process_queued(self, payload: Dict[str, Any]) -> None:
        if not self._reviews_ready.wait(timeout=5):
            raise RuntimeError("review service is still starting")
        return self._reviews_app.process_queued(payload)

    def _on_dead_letter(self, payload: Dict[str, Any], error: str) -> None:
        if hasattr(self, "_reviews_app"):
            return self._reviews_app.on_dead_letter(payload, error)
        # Compatibility for callers that construct the facade with only a store.
        from .app.reviews import mark_dead_letter
        return mark_dead_letter(
            self.store, metrics, payload, error,
            getattr(getattr(self, "alerts", None), "notifier", None),
        )

    def handle_github_pull_request(
        self, payload: Dict[str, Any], delivery_id: str,
        payload_sha256: str, tenant_id: str = "",
    ) -> Dict[str, Any]:
        return self._github_app.handle_github_pull_request(
            payload, delivery_id, payload_sha256, tenant_id,
        )

    def _make_installation_client(self, installation_id: int) -> GitHubClient:
        if not self.settings.github_app_id or not self.settings.github_private_key_path:
            raise ValueError("GitHub App credentials are not configured")
        token = GitHubAppAuthenticator(
            self.settings.github_app_id, self.settings.github_private_key_path
        ).installation_token(installation_id)
        return GitHubClient(token)

    def github_client_for_installation(
        self, installation_id: Optional[int] = None,
    ) -> GitHubClient:
        return self._github_app.github_client_for_installation(installation_id)

    def create_fix(
        self, task_id: str, installation_id: Optional[int] = None,
        tenant_id: Optional[str] = None,
    ) -> dict:
        return self._fixes_app.create_fix(task_id, installation_id, tenant_id)

    def record_feedback(
        self, task_id: str, category: str, finding: Optional[dict], note: str,
        tenant_id: Optional[str] = None,
    ) -> dict:
        return self._feedback_app.record_feedback(
            task_id, category, finding, note, tenant_id,
        )

    def resume_task(
        self, task_id: str, tenant_id: Optional[str] = None,
        additional_tokens: int = 0,
    ) -> dict:
        return self._reviews_app.resume_task(task_id, tenant_id, additional_tokens)

    def review_details(
        self, task_id: str, tenant_id: Optional[str] = None,
        may_review: bool = True,
    ) -> Dict[str, Any]:
        return self._reviews_app.review_details(task_id, tenant_id, may_review)

    def accept_review(
        self, task_id: str, report_revision: str,
        tenant_id: Optional[str] = None, actor: str = "",
    ) -> Dict[str, Any]:
        return self._reviews_app.accept_review(
            task_id, report_revision, tenant_id, actor,
        )

    def redeliver_comment(
        self, task_id: str, tenant_id: Optional[str] = None,
    ) -> dict:
        return self._reviews_app.redeliver_comment(task_id, tenant_id)

    def cancel_task(self, task_id: str, tenant_id: Optional[str] = None) -> bool:
        return self._reviews_app.cancel_task(task_id, tenant_id)
