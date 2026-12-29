"""Redis review handoff, independent of worker retries and explicit resumes."""
import logging
import threading

logger = logging.getLogger("evoagent")


def review_message(task_id, tenant_id, repository, pull_request, data):
    payload = {
        "task_id": task_id, "repository": repository, "pull_request": pull_request,
        "tenant_id": tenant_id, "github_issue_url": data.get("github_issue_url", ""),
        "installation_id": data.get("installation_id"),
    }
    if data.get("resume_id"):
        payload.update(
            resume_id=data["resume_id"], head_sha=data.get("head_sha", ""),
            diff_url=data.get("diff_url", ""),
        )
    return payload


def submit_review(store, queue, payload, *, recovering=False):
    task_id = payload["task_id"]
    resume_id = payload.get("resume_id", "")
    message_id = resume_id or task_id
    try:
        queue.submit(payload, message_id=message_id)
    except Exception as exc:
        if recovering:
            # No client is waiting. The lease expires even if this process dies.
            raise
        try:
            options = {"require_intent": True} if queue.backend == "redis-streams" else {}
            store.record_submission_failure(task_id, payload["tenant_id"], resume_id, str(exc), **options)
        except Exception:
            logger.exception("failed to record queue submission error for %s", task_id)
        raise
    if queue.backend == "redis-streams":
        try:
            store.confirm_review_delivery(task_id, message_id)
        except Exception:
            # Redis accepted the message. A worker claim also retires the intent.
            logger.exception("could not confirm review delivery for %s", task_id)


class ReviewDeliveryRecovery:
    """One bounded poller per Redis service. Never hold a DB lock across XADD."""

    def __init__(self, store, queue, model_available):
        self.store = store
        self.queue = queue
        self.model_available = model_available
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="review-outbox", daemon=True)

    def start(self):
        self.thread.start()

    def close(self, timeout):
        self.stop.set()
        self.thread.join(timeout)

    def _run(self):
        while not self.stop.wait(1):
            try:
                self.dispatch_due()
            except Exception:
                logger.exception("review delivery scan failed")

    def dispatch_due(self):
        if not self.model_available() or not self.queue.coordination_ready:
            return
        for task in self.store.lease_review_deliveries():
            if self.stop.is_set():
                return
            payload = review_message(
                task["id"], task["tenant_id"], task["repository"], task["pull_request"], task["input"],
            )
            try:
                submit_review(self.store, self.queue, payload, recovering=True)
            except Exception:
                logger.exception("review delivery retry failed for %s", task["id"])
