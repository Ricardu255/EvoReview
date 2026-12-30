"""Execute reviews, shadow candidates and queued deliveries."""
import json
import logging
import uuid
from typing import Any, Callable, Dict, Optional

from ..errors import ExecutionOwnershipLost, PermanentTaskError, TaskCancelled
from ..domain.finding_identity import canonical_identity
from ..domain.models import TaskState
from ..domain.modes import BATCHED_ENGINE
from ..ports.execution import (
    OUTCOME_DEFERRED, OUTCOME_TERMINAL_NOOP, STALE_ROUND,
    TASK_NOT_FOUND, TERMINAL_DUPLICATE, current_delivery, delivery_lost,
)
from ..ports.stores import StoreProtocol
from ..ports.stores.ownership import OwnedStore
from .comments import ReviewCommentService
from .policies import ReviewPolicy
from .review_failures import mark_dead_letter
from .review_ownership import claim_queued_execution, load_queued_diff, load_queued_task


logger = logging.getLogger("evoagent")


def _set_delivery_outcome(outcome):
    delivery = current_delivery()
    if delivery is not None:
        delivery["outcome"] = outcome


class ReviewExecutionService:
    def __init__(
        self,
        settings: Any,
        store: StoreProtocol,
        policy: ReviewPolicy,
        observability: Any,
        releases: Any,
        alerts: Any,
        metrics: Any,
        build_agentic_reviewer: Callable[..., Any],
        harness_factory: Callable[[Any], Any],
        github_client_for_installation: Callable[[Optional[int]], Any],
        alert_notifier=None,
        quota=None,
        batch_runner: Optional[Callable[[Dict[str, Any], str], Any]] = None,
    ):
        self.settings = settings
        self.store = store
        self.policy = policy
        self.observability = observability
        self.releases = releases
        self.alerts = alerts
        self.metrics = metrics
        self.build_agentic_reviewer = build_agentic_reviewer
        self.harness_factory = harness_factory
        self.github_client_for_installation = github_client_for_installation
        self.alert_notifier = alert_notifier
        self.quota = quota
        self.batch_runner = batch_runner
        self.comments = ReviewCommentService(
            settings, store, metrics, github_client_for_installation,
        )

    def _execution_assignment(self, tenant_id: str, task_id: str) -> dict:
        assignment = self.releases.assignment(tenant_id, "llm-review", task_id)
        active = self.store.get_active_skill_version("llm-review", tenant_id)
        return {
            "release_lane": assignment["lane"], "shadow": assignment["shadow"],
            "prompt_version": assignment.get(
                "prompt_version", active["version"] if active else 0
            ),
            "shadow_version": assignment.get("shadow_version"),
        }

    @staticmethod
    def _release_result(report) -> dict:
        return {
            "prompt_version": report.execution.get("prompt_version"),
            "finding_keys": sorted({
                json.dumps([
                    canonical_identity(item.rule_id, item.cwe), item.path, item.line,
                ])
                for item in report.findings
            }),
        }

    def _run_shadow(
        self, task_id, repository, pull_request, diff, tenant_id, task_input, primary,
    ):
        shadow_id = str(uuid.uuid5(
            uuid.NAMESPACE_URL, "evoagent:shadow:" + task_id,
        ))
        if self.store.load_checkpoints(task_id).get(
            "shadow-observed", {}
        ).get("status") == "completed":
            return
        candidate, failed = None, False
        if not self.store.get(shadow_id, tenant_id):
            self.store.create(shadow_id, repository, pull_request, {
                **task_input, "source": "shadow", "shadow": False,
                "primary_task_id": task_id,
                "prompt_version": task_input["shadow_version"],
            }, tenant_id)
            self.store.save_task_payload(shadow_id, diff)
        try:
            reviewer = self.build_agentic_reviewer(
                tenant_id, task_input["shadow_version"], shadow=True,
            )
            report = self.harness_factory(reviewer).run(
                shadow_id, repository, pull_request, diff, tenant_id,
            )
            candidate = self._release_result(report)
        except Exception:
            failed = True
        self.releases.observe_shadow(
            tenant_id, "llm-review", task_id, task_input["release_lane"],
            self._release_result(primary), candidate, failed,
        )
        self.store.save_checkpoint(
            task_id, "shadow-observed", {"task_id": shadow_id, "failed": failed},
        )

    def run_review(
        self, task_id: str, repository: str, pull_request: Optional[int],
        diff: str, tenant_id: str, execution_token: Optional[str] = None,
    ):
        task = self.store.get(task_id, tenant_id)
        if not task:
            raise ValueError("task not found")
        task_input = task.get("input") or {}
        owned_store = (
            OwnedStore(self.store, task_id, execution_token)
            if execution_token is not None else self.store
        )
        if "prompt_version" not in task_input:
            task_input.update(self._execution_assignment(tenant_id, task_id))
            owned_store.update_task_input(task_id, task_input)
        if (
            task_input.get("review_engine") == BATCHED_ENGINE
            and self.batch_runner is not None
            and not task_input.get("shadow")
        ):
            # The batched engine meters its own budget per batch, pauses via
            # PAUSED_BUDGET instead of failing, and returns None for a paused
            # or cancelled run.  Per-batch usage already reached the quota
            # recorder, so no final accounting is needed here.
            if execution_token is not None:
                return self.batch_runner(task, diff, execution_token=execution_token)
            return self.batch_runner(task, diff)
        reviewer = self.build_agentic_reviewer(
            tenant_id, task_input["prompt_version"],
        )
        if execution_token is not None:
            reviewer.store = owned_store
            reviewer.runtime.store = owned_store
        harness = self.harness_factory(reviewer)
        if execution_token is not None:
            harness.store = owned_store
        report = harness.run(task_id, repository, pull_request, diff, tenant_id)
        if self.quota is not None:
            execution = report.execution or {}
            self.quota.record_usage(
                tenant_id, int(execution.get("total_tokens", 0) or 0),
                float(execution.get("cost_usd", 0) or 0.0),
            )
        if task_input.get("shadow"):
            try:
                self._run_shadow(
                    task_id, repository, pull_request, diff, tenant_id,
                    task_input, report,
                )
            except Exception:
                # Shadow infrastructure must not change a successful primary result.
                self.metrics.inc("shadow_observation_errors_total")
        return report

    def process_queued(self, payload: Dict[str, Any]) -> None:
        task_id = payload["task_id"]
        task, tenant_id = load_queued_task(self.store, payload)
        # The epoch/generation orders attempts; the Store decides round/state.
        resume_id = payload.get("resume_id") or ""
        execution_token, claim = claim_queued_execution(
            self.store, task_id, tenant_id, resume_id,
        )
        redis_delivery = (current_delivery() or {}).get("redis_queue")
        if execution_token is None:
            if claim.status == TASK_NOT_FOUND:
                raise PermanentTaskError("task record no longer exists")
            if (claim.status == TERMINAL_DUPLICATE and redis_delivery
                    and self.settings.auto_post_review):
                self.comments.recover_pending(task_id, tenant_id, resume_id)
            terminal = claim.status in {TERMINAL_DUPLICATE, STALE_ROUND}
            _set_delivery_outcome(OUTCOME_TERMINAL_NOOP if terminal else OUTCOME_DEFERRED)
            return
        try:
            diff = load_queued_diff(
                self.store, payload, task_id, tenant_id, execution_token,
                self.github_client_for_installation, self.policy.validate_review,
            )
        except ExecutionOwnershipLost:
            _set_delivery_outcome(OUTCOME_DEFERRED)
            return
        # A paused or cancelled task must not be re-run by a redelivered queue
        # message; only an explicit resume (with additional tokens for a
        # budget pause) puts it back into the queue.
        if task["state"] in {TaskState.PAUSED_BUDGET.value, TaskState.CANCELLED.value}:
            _set_delivery_outcome(OUTCOME_TERMINAL_NOOP)
            return
        task_input = task.get("input") or {}
        engine = task_input.get("review_engine")
        lane = task_input.get("release_lane", "stable")
        issue_url = task_input.get("github_issue_url", payload.get("github_issue_url"))
        post_comment = self.settings.auto_post_review and bool(issue_url)
        try:
            if redis_delivery:
                self.comments.prepare_pending(
                    task_id, task_input, execution_token, resume_id if post_comment else None,
                )
            with self.observability.span(
                "review.async", task_id, task_id=task_id, tenant_id=tenant_id,
            ), self.metrics.timer("review_duration"):
                report = self.run_review(
                    task_id, payload["repository"], payload.get("pull_request"),
                    diff, tenant_id, execution_token=execution_token,
                )
            if report is None:
                # PAUSED_BUDGET or cancelled inside the batched engine; the
                # task state records why and no completion side effects run.
                _set_delivery_outcome(OUTCOME_TERMINAL_NOOP)
                return
            if delivery_lost() or not self.store.execution_owned(task_id, execution_token):
                _set_delivery_outcome(OUTCOME_DEFERRED)
                return
            if task["state"] != TaskState.SUCCESS.value:
                self.metrics.inc("reviews_total")
            if task["state"] != TaskState.SUCCESS.value or engine == BATCHED_ENGINE:
                try:
                    self.releases.observe(tenant_id, "llm-review", False, lane)
                except Exception:
                    logger.exception("failed to record successful review release result")
        except ExecutionOwnershipLost:
            _set_delivery_outcome(OUTCOME_DEFERRED)
            return
        except TaskCancelled:
            # The queue acknowledges cancellation without failure alerts.
            raise
        except Exception as exc:
            if delivery_lost() or not self.store.execution_owned(task_id, execution_token):
                _set_delivery_outcome(OUTCOME_DEFERRED)
                return
            self.metrics.inc("reviews_failed_total")
            if task["state"] != TaskState.SUCCESS.value:
                try:
                    self.releases.observe(tenant_id, "llm-review", True, lane)
                except Exception:
                    logger.exception("failed to record failed review release result")
            try:
                self.alerts.evaluate(tenant_id)
            except Exception:
                logger.exception("failed to evaluate review failure alert")
            raise
        # Comment delivery is a separate side effect: a GitHub outage must not
        # fail (and re-run) an otherwise successful review.
        if not delivery_lost() and post_comment:
            self.comments.deliver(
                issue_url, task_input.get("installation_id", payload.get("installation_id")),
                task_id, tenant_id, report,
                task["repository"], task.get("pull_request"),
                task_input.get("head_sha", payload.get("head_sha", "")), task_input,
            )

    def redeliver_comment(
        self, task_id: str, tenant_id: Optional[str] = None,
    ) -> dict:
        return self.comments.redeliver(task_id, tenant_id)

    def on_dead_letter(self, payload: Dict[str, Any], error: str) -> None:
        delivery = current_delivery() or {}
        if not delivery.get("claim_attempted"):
            # Invalid messages belong in the DLQ, not in a task's history.
            return
        mark_dead_letter(
            self.store, self.metrics, payload, error, self.alert_notifier,
            execution_token=delivery.get("execution_token"),
            # The delivery already has an epoch even if DB claim failed.
            execution_epoch=delivery.get("epoch"),
        )
