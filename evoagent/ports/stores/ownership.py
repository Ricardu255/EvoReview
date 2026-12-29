"""Store view that fences task mutations to one execution owner.

The queue lease protects delivery acknowledgement; this view protects the
task's persisted state, checkpoints and failure samples.  Each mutating call
is forwarded with the owner token so the store can compare it with the current
owner inside the same write transaction.
"""
from ...errors import ExecutionOwnershipLost
from ..execution import current_delivery


class OwnedStore:
    """Delegate reads, and tag every task mutation with an execution token."""

    _READ_METHODS = frozenset({
        "get", "load_checkpoints", "get_task_payload", "is_cancelled",
        "execution_owned",
    })

    def __init__(self, store, task_id: str, execution_token: str):
        self._store = store
        self._task_id = str(task_id)
        self._execution_token = str(execution_token)
        # Capture the signal here so child threads without a ContextVar
        # still stop at the next write after a failed heartbeat.
        self._lost = (current_delivery() or {}).get("lost")

    def __getattr__(self, name):
        if name in self._READ_METHODS:
            return getattr(self._store, name)
        raise AttributeError(
            "OwnedStore does not expose %r; task mutations must be explicitly "
            "fenced with the owner token" % name
        )

    def _fenced(self, method, *args, **kwargs):
        if self._lost is not None and self._lost.is_set():
            raise ExecutionOwnershipLost("delivery lease lost")
        task_id = args[0] if args else kwargs.get("task_id")
        if str(task_id) != self._task_id:
            raise ExecutionOwnershipLost(
                "execution owner for task %s cannot write task %s"
                % (self._task_id, task_id)
            )
        kwargs["execution_token"] = self._execution_token
        return getattr(self._store, method)(*args, **kwargs)

    def transition(self, *args, **kwargs):
        return self._fenced("transition", *args, **kwargs)

    def succeed(self, *args, **kwargs):
        return self._fenced("succeed", *args, **kwargs)

    def fail(self, *args, **kwargs):
        return self._fenced("fail", *args, **kwargs)

    def cancel(self, *args, **kwargs):
        return self._fenced("cancel", *args, **kwargs)

    def save_checkpoint(self, *args, **kwargs):
        return self._fenced("save_checkpoint", *args, **kwargs)

    def save_task_payload(self, *args, **kwargs):
        return self._fenced("save_task_payload", *args, **kwargs)

    def update_task_input(self, *args, **kwargs):
        return self._fenced("update_task_input", *args, **kwargs)

    def record_failure_case(self, *args, **kwargs):
        return self._fenced("record_failure_case", *args, **kwargs)
