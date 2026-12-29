"""GitHub review-comment delivery with bounded retries and manual replay."""
import hashlib
import logging
import time
from typing import Any, Callable, Dict, Optional

from .github_publication import publish_check, publish_inline, publish_summary
from ..domain.report import to_inline_markdown, to_markdown
from ..ports.execution import delivery_lost
from ..ports.stores.ownership import OwnedStore


logger = logging.getLogger("evoagent")


def review_comment_marker(tenant_id: str, issue_url: str, task_id: str) -> str:
    """Return a stable marker for one PR, not for one delivery.

    A new delivery (for example ``synchronize``) creates a new task, but it
    should update the same PR comment instead of adding another one.  The
    tenant is part of the key so two tenants reviewing the same upstream PR do
    not overwrite each other's comment.
    """
    if not issue_url:
        return "<!-- evoagent-review:%s -->" % task_id
    key = hashlib.sha256(
        ("%s\0%s" % (tenant_id or "default", issue_url.rstrip("/"))).encode("utf-8")
    ).hexdigest()[:24]
    return "<!-- evoagent-review:%s -->" % key


class ReviewCommentService:
    """Deliver review comments independently from review success.

    GitHub availability must not fail (and re-run) an otherwise successful
    review, but a transient outage should not lose the comment either.  The
    tenant/PR HTML marker lets a retry update the same summary.
    """

    ATTEMPTS = 3
    BACKOFF_SECONDS = 1.0

    def __init__(
        self,
        settings: Any,
        store: Any,
        metrics: Any,
        github_client_for_installation: Callable[[Optional[int]], Any],
    ):
        self.settings = settings
        self.store = store
        self.metrics = metrics
        self.github_client_for_installation = github_client_for_installation

    def deliver(
        self, issue_url: str, installation_id: Optional[int], task_id: str,
        tenant_id: str, report: Any, repository: str = "",
        pull_request: Optional[int] = None, head_sha: str = "",
        task_input: Optional[Dict[str, Any]] = None,
    ) -> bool:
        value = report.to_dict() if hasattr(report, "to_dict") else report
        if task_input is None:
            task_input = {}
        error = None
        for attempt in range(1, self.ATTEMPTS + 1):
            if delivery_lost():
                return False
            try:
                client = self.github_client_for_installation(installation_id)
                if delivery_lost():
                    return False
                publish_summary(
                    self.store, client, tenant_id, issue_url,
                    to_markdown(value, self.settings.report_max_findings),
                    review_comment_marker(tenant_id, issue_url, task_id),
                )
                self.metrics.inc("comment_delivered_total")
                if delivery_lost():
                    return True
                if task_input.get("pending_comment_round") is not None:
                    self._remember_delivery(task_id, {"pending_comment_round": None})
                self._deliver_inline(
                    client, task_id, tenant_id, repository, pull_request, value,
                    task_input, head_sha,
                )
                self._deliver_check_run(
                    client, task_id, tenant_id, repository, pull_request,
                    head_sha, value, task_input,
                )
                return True
            except Exception as exc:
                error = exc
                if attempt < self.ATTEMPTS:
                    time.sleep(self.BACKOFF_SECONDS * (2 ** (attempt - 1)))
        logger.warning(
            "failed to deliver review comment for task %s after %d attempts",
            task_id, self.ATTEMPTS, exc_info=error,
        )
        self.metrics.inc("comment_delivery_failed_total")
        try:
            self.store.audit(
                tenant_id, "service", "comment.delivery_failed", task_id,
                {"issue_url": issue_url, "error": str(error)[:500]},
            )
        except Exception:
            # Delivery failure must never turn a successful review into a
            # failed/retried task, even if the audit store is unavailable.
            logger.exception("failed to audit comment delivery failure")
        return False

    def _deliver_inline(
        self, client: Any, task_id: str, tenant_id: str, repository: str,
        pull_request: Optional[int], value: Dict[str, Any],
        task_input: Dict[str, Any], head_sha: str,
    ) -> None:
        if not getattr(self.settings, "inline_review_comments", False):
            return
        if not repository or pull_request is None:
            return
        if task_input.get("inline_review_delivered") or delivery_lost():
            return
        try:
            state = self._delivery_state(tenant_id, repository, pull_request, head_sha)
            if state and state.get("inline_delivered"):
                return
            comments = []
            for finding in value.get("findings", [])[:20]:
                if not finding.get("path") or not finding.get("line"):
                    continue
                if str(finding.get("line_side") or "new") != "new":
                    # Removed-side findings have no anchor in the new file.
                    continue
                comments.append({
                    "path": str(finding["path"]),
                    "line": int(finding["line"]),
                    "side": "RIGHT",
                    "body": to_inline_markdown(finding),
                })
            if not comments:
                return
            publish_inline(
                self.store, client, tenant_id, repository, int(pull_request), head_sha, task_id,
                "EvoReview found %d actionable issue(s) in this change."
                % len(comments),
                comments,
            )
            self.metrics.inc("inline_comments_delivered_total", len(comments))
            task_input["inline_review_delivered"] = True
            self._remember_delivery(task_id, {"inline_review_delivered": True})
            marker = getattr(self.store, "mark_github_inline_delivered", None)
            if head_sha and callable(marker):
                marker(tenant_id, repository, pull_request, head_sha)
        except Exception as exc:
            # The summary comment is already delivered.  Inline comments are a
            # best-effort enhancement and must not trigger a full redelivery.
            logger.warning(
                "failed to deliver inline review for task %s: %s", task_id, exc,
            )
            self.metrics.inc("inline_comments_failed_total")
            try:
                self.store.audit(
                    tenant_id, "service", "comment.inline_failed", task_id,
                    {"repository": repository, "pull_request": pull_request,
                     "error": str(exc)[:500]},
                )
            except Exception:
                logger.exception("failed to audit inline comment failure")

    def _deliver_check_run(
        self, client: Any, task_id: str, tenant_id: str, repository: str,
        pull_request: Optional[int], head_sha: str, value: Dict[str, Any],
        task_input: Dict[str, Any],
    ) -> None:
        if not getattr(self.settings, "auto_post_checks", False):
            return
        if not repository or not head_sha:
            return
        findings = value.get("findings", [])
        severities = {
            str(item.get("severity", "")).lower() for item in findings
        }
        if severities.intersection({"critical", "high"}):
            conclusion = "failure"
        elif findings:
            conclusion = "neutral"
        else:
            conclusion = "success"
        title = "EvoReview: %d finding(s), risk %s" % (
            len(findings), value.get("risk", "unknown"),
        )
        summary = str(value.get("summary", ""))[:65000]
        try:
            state = self._delivery_state(tenant_id, repository, pull_request, head_sha)
            if delivery_lost():
                return
            if state and state.get("check_run_id"):
                task_input["check_run_id"] = state["check_run_id"]
            check_run_id = task_input.get("check_run_id")
            if check_run_id:
                client.update_check_run(
                    repository, int(check_run_id), conclusion, title, summary,
                )
            else:
                result = publish_check(
                    self.store, client, tenant_id, repository, pull_request,
                    head_sha, task_id, conclusion, title, summary,
                )
                if isinstance(result, dict) and result.get("id"):
                    task_input["check_run_id"] = result["id"]
                    self._remember_delivery(
                        task_id, {"check_run_id": result["id"]},
                    )
                    setter = getattr(self.store, "set_github_check_run", None)
                    if pull_request is not None and callable(setter):
                        setter(
                            tenant_id, repository, pull_request,
                            head_sha, result["id"],
                        )
            self.metrics.inc("check_runs_delivered_total")
        except Exception as exc:
            logger.warning(
                "failed to deliver check run for task %s: %s", task_id, exc,
            )
            self.metrics.inc("check_runs_failed_total")
            try:
                self.store.audit(
                    tenant_id, "service", "check_run.failed", task_id,
                    {"repository": repository, "head_sha": head_sha,
                     "error": str(exc)[:500]},
                )
            except Exception:
                logger.exception("failed to audit check-run failure")

    def _delivery_state(
        self, tenant_id: str, repository: str, pull_request: Optional[int],
        head_sha: str,
    ) -> Optional[Dict[str, Any]]:
        if not repository or pull_request is None or not head_sha:
            return None
        getter = getattr(self.store, "get_github_delivery_state", None)
        if not callable(getter):
            return None
        # An unreadable legacy receipt is not proof that a create is safe.
        return getter(tenant_id, repository, int(pull_request), head_sha)

    def _remember_delivery(self, task_id: str, values: Dict[str, Any]) -> None:
        try:
            self.store.update_task_input(task_id, values)
        except Exception:
            logger.exception("failed to persist GitHub delivery state")

    def prepare_pending(
        self, task_id: str, task_input: dict, execution_token: str, pending: Optional[str],
    ) -> None:
        """Save intent before either engine commits SUCCESS. The first round is ''."""
        if not task_input.get("github_issue_url"):
            pending = None
        if task_input.get("pending_comment_round") != pending:
            updates = {"pending_comment_round": pending}
            OwnedStore(self.store, task_id, execution_token).update_task_input(task_id, updates)
            task_input.update(updates)

    def recover_pending(self, task_id: str, tenant_id: str, resume_id: str) -> None:
        # The snapshot before claim may predate the previous worker's commit.
        task = self.store.get(task_id, tenant_id)
        if not task or task["state"] != "SUCCESS" or not task.get("report"):
            return
        task_input = task.get("input") or {}
        if (task_input.get("pending_comment_round") == resume_id
                and task_input.get("github_issue_url") and not delivery_lost()):
            self._deliver_stored(task_id, tenant_id, task)

    def redeliver(self, task_id: str, tenant_id: Optional[str] = None) -> dict:
        """Re-post a stored review comment after a transient GitHub outage."""
        task = self.store.get(task_id, tenant_id)
        if not task:
            raise ValueError("task not found")
        if task.get("state") != "SUCCESS" or not task.get("report"):
            raise ValueError("only successful tasks with a report can be re-posted")
        if not (task.get("input") or {}).get("github_issue_url"):
            raise ValueError("task has no GitHub comment target")
        return self._deliver_stored(task_id, tenant_id, task)

    def _deliver_stored(self, task_id: str, tenant_id: Optional[str], task: dict) -> dict:
        task_input = task["input"]
        delivered = self.deliver(
            task_input["github_issue_url"], task_input.get("installation_id"), task_id,
            task.get("tenant_id") or tenant_id or "default", task["report"],
            task.get("repository", ""), task.get("pull_request"),
            task_input.get("head_sha", ""), task_input,
        )
        return {"task_id": task_id, "delivered": delivered}
