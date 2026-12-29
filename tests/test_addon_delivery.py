"""Stored receipts for optional GitHub publications, independent of the summary."""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from evoagent.adapters.github import GitHubClient
from evoagent.adapters.stores.sqlite.store import TaskStore
from evoagent.app.comments import ReviewCommentService
from evoagent.errors import GitHubCreateRejected

ISSUE = "https://api.github.com/repos/org/a/issues/7"
HEAD = "a" * 40
REPORT = {
    "repository": "org/a", "pull_request": 7, "risk": "high", "summary": "first",
    "findings": [{"rule_id": "demo", "severity": "high", "title": "issue",
                  "path": "a.py", "line": 7, "explanation": "test",
                  "evidence": "line", "fix": "fix", "test": "test"}],
}


class AddonTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "db")
        self.client = GitHubClient("", max_attempts=1)
        self.client._json = self.request
        self.rows = {"review": [], "check": []}
        self.errors = {}
        self.hidden = False
        self.updated = []
        self.posts = []

    def request(self, method, url, payload=None, **kwargs):
        if "/issues/" in url:
            return [] if method == "GET" else {"id": 10}
        kind = "review" if "/pulls/" in url else "check"
        rows = self.rows[kind]
        if method == "GET":
            batch = [] if self.hidden else rows[:]
            return batch if kind == "review" else {"check_runs": batch}
        if method == "PATCH":
            self.updated.append((int(url.split("/")[-1]), payload["output"]["summary"]))
            return {}
        self.posts.append((kind, kwargs.get("idempotent")))
        error = self.errors.pop(kind, None)
        if isinstance(error, GitHubCreateRejected):
            raise error
        item = dict(payload, id=len(rows) + 1)
        if kind == "review":
            item["state"] = "COMMENTED"
        rows.append(item)
        if error:
            raise error
        return item

    def send(self, task="t", tenant="one", head=HEAD, pr=7, summary="first"):
        store = TaskStore(self.path)
        if not store.get(task, tenant):
            store.create(task, "org/a", pr, {"head_sha": head}, tenant)
        svc = ReviewCommentService(
            SimpleNamespace(report_max_findings=10, inline_review_comments=True,
                            auto_post_checks=True),
            store, SimpleNamespace(inc=lambda *args: None), lambda _: self.client,
        )
        svc.BACKOFF_SECONDS = 0
        flags = {}
        self.assertTrue(svc.deliver(
            ISSUE if pr is None else ISSUE[:-1] + str(pr), None, task, tenant,
            dict(REPORT, summary=summary, pull_request=pr), "org/a", pr, head, flags,
        ))
        return flags

    def test_confirm_only_visible_receipts_after_restart(self):
        self.errors = {"review": TimeoutError(), "check": TimeoutError()}
        self.assertEqual({}, self.send())
        self.hidden = True
        self.assertEqual({}, self.send(task="next"))
        self.hidden = False
        flags = self.send(task="third", summary="latest")
        self.assertEqual({"inline_review_delivered": True, "check_run_id": 1}, flags)
        self.assertEqual([("review", False), ("check", False)], self.posts)
        self.assertEqual([(1, "latest")], self.updated)
        self.assertEqual(HEAD, self.rows["review"][0]["commit_id"])
        self.assertTrue(self.rows["check"][0]["external_id"])

    def test_process_exit_during_create_and_again_during_lookup(self):
        self.errors["review"] = SystemExit()
        with self.assertRaises(SystemExit):
            self.send()

        def interrupted(method, url, *args, **kw):
            if "/reviews" in url and method == "GET":
                raise SystemExit()
            return self.request(method, url, *args, **kw)

        with patch.object(self.client, "_json", side_effect=interrupted):
            with self.assertRaises(SystemExit):
                self.send()
        self.errors["check"] = SystemExit()
        with self.assertRaises(SystemExit):
            self.send()
        self.assertEqual(1, self.send()["check_run_id"])
        self.assertEqual(2, len(self.posts))

    def test_wrong_head_state_or_attempt_cannot_satisfy_lookup(self):
        self.errors = {"review": TimeoutError(), "check": TimeoutError()}
        self.send()
        review, check = self.rows["review"][0], self.rows["check"][0]
        self.rows["review"] = [dict(review, id=3, state="PENDING"),
                               dict(review, id=4, commit_id="other"),
                               dict(review, id=5, body="other")]
        self.rows["check"] = [dict(check, id=6, external_id="other"),
                              dict(check, id=7, head_sha="other"),
                              dict(check, id=8, name="other")]
        self.assertEqual({}, self.send())
        self.assertEqual([], self.updated)
        self.assertEqual(2, len(self.posts))
        self.rows["review"].append(review)
        self.rows["check"].append(check)
        self.assertEqual({"inline_review_delivered": True, "check_run_id": 1}, self.send())

    def test_scope_separates_tenants_heads_and_prs(self):
        self.send()
        self.send(task="again")
        self.send(task="other-tenant", tenant="two")
        self.send(task="other-head", head="b" * 40)
        self.send(task="other-pr", pr=8)
        self.assertEqual([4, 4], [len(rows) for rows in self.rows.values()])
        self.assertEqual(4, len({r["external_id"] for r in self.rows["check"]}))

    def test_no_head_scopes_review_to_task(self):
        self.send(head="")
        self.send(head="")
        self.send(head="", task="later")
        self.assertEqual([("review", False)] * 2, self.posts)
        self.assertNotIn("commit_id", self.rows["review"][0])

    def test_skip_only_the_channel_whose_state_is_unreadable(self):
        with patch.object(TaskStore, "get_github_delivery_state",
                          side_effect=[OSError(), None]):
            self.assertEqual({"check_run_id": 1}, self.send())
        with patch.object(TaskStore, "get_github_delivery_state",
                          side_effect=[None, OSError()]):
            self.assertEqual({"inline_review_delivered": True}, self.send())
        self.assertEqual([("check", False), ("review", False)], self.posts)

    def test_lost_legacy_writes_do_not_allow_duplicate_creation(self):
        with patch.object(TaskStore, "mark_github_inline_delivered", side_effect=OSError()), \
                patch.object(TaskStore, "set_github_check_run", side_effect=OSError()):
            self.send()
        self.send(task="again", summary="new")
        self.assertEqual(2, len(self.posts))
        self.assertEqual([(1, "new")], self.updated)

    def test_legacy_ids_are_respected(self):
        store = TaskStore(self.path)
        store.mark_github_inline_delivered("one", "org/a", 7, HEAD)
        store.set_github_check_run("one", "org/a", 7, HEAD, 101)
        self.send()
        self.assertEqual([], self.posts)
        self.assertEqual([(101, "first")], self.updated)

    def test_only_explicit_rejection_releases_reservation(self):
        self.errors = {"review": GitHubCreateRejected("422"), "check": TimeoutError()}
        self.send()
        self.hidden = True
        self.assertEqual({"inline_review_delivered": True}, self.send())
        self.assertEqual([("review", False), ("check", False), ("review", False)], self.posts)

    def test_two_services_during_inflight_review(self):
        entered, release = threading.Event(), threading.Event()

        def blocked(method, url, *args, **kw):
            if method == "POST" and "/reviews" in url and not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise TimeoutError()
            return self.request(method, url, *args, **kw)

        with patch.object(self.client, "_json", side_effect=blocked), ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.send)
            try:
                self.assertTrue(entered.wait(10))
                self.assertEqual({"check_run_id": 1}, self.send(task="second"))
            finally:
                release.set()
            self.assertTrue(future.result()["inline_review_delivered"])
        self.assertEqual([("check", False), ("review", False)], self.posts)
        self.assertEqual([(1, "first")], self.updated)

    def test_ambiguous_check_creation_with_no_remote_record(self):
        with patch.object(self.client, "create_check_run", side_effect=TimeoutError()):
            self.assertEqual({"inline_review_delivered": True}, self.send())
        self.assertEqual({}, self.send(task="again"))
        self.assertEqual([("review", False)], self.posts)
        self.assertEqual([], self.updated)

    def test_two_services_during_inflight_check(self):
        entered, release = threading.Event(), threading.Event()

        def blocked(method, url, *args, **kw):
            if method == "POST" and "/check-runs" in url and not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise TimeoutError()
            return self.request(method, url, *args, **kw)

        with patch.object(self.client, "_json", side_effect=blocked), ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.send)
            try:
                self.assertTrue(entered.wait(10))
                self.assertEqual({}, self.send(task="second"))
            finally:
                release.set()
            self.assertEqual(1, future.result()["check_run_id"])
        self.assertEqual([("review", False), ("check", False)], self.posts)
        self.assertEqual([], self.updated)

    def test_reconcile_on_later_pages(self):
        self.errors = {"review": TimeoutError(), "check": TimeoutError()}
        self.send()
        urls = []

        def paged(method, url, *args, **kw):
            if method == "GET" and "/issues/" not in url:
                urls.append(url)
                if "page=2" not in url:
                    rows = [{"id": i} for i in range(100)]
                    return rows if "/reviews" in url else {"check_runs": rows}
            return self.request(method, url, *args, **kw)

        with patch.object(self.client, "_json", side_effect=paged):
            self.assertEqual({"inline_review_delivered": True, "check_run_id": 1}, self.send())
        self.assertEqual(4, len(urls))
        self.assertIn("/commits/" + HEAD + "/check-runs?", urls[-1])
        self.assertIn("filter=all", urls[-1])
        self.assertIn("&page=2", urls[-1])
