"""Coordinate GitHub creates across API instances and process restarts."""
import json
import uuid

from ..errors import GitHubCreateRejected
from ..ports.execution import delivery_lost


def _remote_id(value):
    if type(value) is not int or value <= 0:
        raise RuntimeError("GitHub creation has no confirmed ID")
    return value


def publish_once(store, key, *, create, find, update, legacy=None):
    """Only the durable insert winner can POST. Unknown outcomes stay reserved."""
    row = store.get_github_creation(*key)
    if row is None:
        # A slow legacy lookup can race another creator. Only adopt an old
        # ID if this insert wins, preserving the winning marker otherwise.
        existing = legacy() if legacy is not None else None
        if existing is not None:
            existing = _remote_id(existing)
        token = uuid.uuid4().hex
        if delivery_lost():
            raise RuntimeError("delivery ownership lost")
        if store.reserve_github_creation(*key, token, remote_id=existing):
            if existing is not None:
                if delivery_lost():
                    raise RuntimeError("delivery ownership lost")
                update(existing, token)
                return existing
            try:
                if delivery_lost():
                    raise GitHubCreateRejected("delivery ownership lost before POST")
                remote_id = _remote_id(create(token).get("id"))
            except GitHubCreateRejected:
                store.settle_github_creation(*key, token, None)
                raise
            if not store.settle_github_creation(*key, token, remote_id):
                raise RuntimeError("GitHub receipt no longer matches its reservation")
            return remote_id
        row = store.get_github_creation(*key)
        if not row:
            raise RuntimeError("GitHub creation changed during reconciliation")

    token, remote_id = row["token"], row["remote_id"]
    if remote_id is None:
        remote_id = find(token)
        if remote_id is None:
            raise RuntimeError("GitHub creation unconfirmed; reconcile before creating again")
        if not store.settle_github_creation(*key, token, _remote_id(remote_id)):
            raise RuntimeError("GitHub reconciliation conflicted with another receipt")
    if delivery_lost():
        raise RuntimeError("delivery ownership lost")
    update(_remote_id(remote_id), token)
    return remote_id


def publish_summary(store, client, tenant, issue_url, markdown, marker):
    if not callable(getattr(client, "find_issue_comment", None)):
        # Compatibility for clients that own their entire upsert operation.
        return client.upsert_comment(issue_url, markdown, marker)
    issue = issue_url.rstrip("/")

    def prefix(token):
        return marker + ("\n<!-- evoagent-post:%s -->" % token if token else "")

    def body(token):
        return prefix(token) + "\n" + markdown

    return publish_once(
        store, (tenant, "summary", issue),
        legacy=lambda: client.find_issue_comment(issue, marker),
        create=lambda token: client.create_issue_comment(issue, body(token)),
        find=lambda token: client.find_issue_comment(issue, prefix(token)),
        update=lambda rid, token: client.update_issue_comment(issue, rid, body(token)),
    )


def _addon_key(tenant, kind, repository, number, head, task_id):
    # Unversioned deliveries cannot be shared safely across tasks.
    number = int(number) if number is not None else None
    scope = task_id if not head or number is None else ""
    target = json.dumps([repository.lower(), number, head, scope], separators=(",", ":"))
    return tenant, kind, target


def publish_inline(store, client, tenant, repository, number, head, task_id, body, comments):
    if not callable(getattr(client, "find_inline_review", None)):
        return client.post_review(repository, number, body, comments)

    def marker(token):
        return "<!-- evoagent-inline:%s -->" % token

    return publish_once(
        store, _addon_key(tenant, "review", repository, number, head, task_id),
        create=lambda token: client.post_review(
            repository, number, marker(token) + "\n" + body, comments, commit_id=head,
        ),
        find=lambda token: client.find_inline_review(repository, number, head, marker(token)),
        # The submitted review already contains the inline comments.
        update=lambda rid, token: None,
    )


def publish_check(store, client, tenant, repository, number, head, task_id,
                  conclusion, title, summary):
    if not callable(getattr(client, "find_check_run", None)):
        return client.create_check_run(repository, head, conclusion, title, summary)

    def external_id(token):
        return "evoreview-" + token

    rid = publish_once(
        store, _addon_key(tenant, "check", repository, number, head, task_id),
        create=lambda token: client.create_check_run(
            repository, head, conclusion, title, summary, external_id=external_id(token),
        ),
        find=lambda token: client.find_check_run(repository, head, external_id(token)),
        update=lambda check_id, token: client.update_check_run(
            repository, check_id, conclusion, title, summary,
        ),
    )
    return {"id": rid}
