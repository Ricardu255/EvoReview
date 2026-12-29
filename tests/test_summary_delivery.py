"""Exercise the real GitHub client and two services sharing a durable store."""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from evoagent.adapters.github import GitHubClient
from evoagent.adapters.stores.sqlite.store import TaskStore
from evoagent.app.comments import ReviewCommentService, review_comment_marker

ISSUE = "https://api.github.com/repos/org/a/issues/7"
REPORT = {"risk": "low", "summary": "new report", "findings": []}


class SummaryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "db")
        self.store = TaskStore(self.path)
        self.rows, self.calls = [], []
        self.injected_error = None
        self.hidden = 0
        self.client = GitHubClient("", max_attempts=1)
        self.client._json = self.request

    def request(self, method, url, payload=None, **kw):
        self.calls.append(method)
        if method == "GET":
            if self.hidden:
                self.hidden -= 1
                return []
            return self.rows.copy()
        if method == "POST":
            self.assertFalse(kw["idempotent"])
            rid = len(self.rows) + 1
            row = dict(payload, id=rid, url=ISSUE.rsplit("/", 1)[0] + "/comments/" + str(rid))
            self.rows.append(row)
            if self.injected_error:
                error, self.injected_error = self.injected_error, None
                self.hidden = 1
                raise error
            return row
        self.assertEqual("PATCH", method)
        row, = [r for r in self.rows if r["url"] == url]
        row.update(payload)
        return row

    def service(self):
        service = ReviewCommentService(
            SimpleNamespace(report_max_findings=5), TaskStore(self.path),
            SimpleNamespace(inc=lambda *args: None), lambda _: self.client,
        )
        service.BACKOFF_SECONDS = 0
        return service

    def send(self, task="t", tenant="t1", issue=ISSUE):
        return self.service().deliver(issue, None, task, tenant, REPORT)

    def test_delayed_visibility_after_lost_response(self):
        self.injected_error = TimeoutError()
        self.assertTrue(self.send())
        self.assertEqual(1, len(self.rows))
        self.assertEqual(1, self.calls.count("POST"))
        self.assertTrue(self.send("next", issue=ISSUE + "/"))
        self.assertEqual("PATCH", self.calls[-1])

    def test_restart_and_another_exit_during_reconciliation(self):
        self.injected_error = SystemExit()
        with self.assertRaises(SystemExit):
            self.send()
        with patch.object(self.client, "_json", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.send()
        self.hidden = 12
        self.assertFalse(self.send())
        self.hidden = 0
        self.assertTrue(self.send())
        self.assertEqual(1, len(self.rows))

    def test_two_workers_observing_an_empty_list_cannot_both_create(self):
        barrier = threading.Barrier(2, timeout=10)
        local = threading.local()

        def sync(method, *args, **kwargs):
            result = self.request(method, *args, **kwargs)
            if method == "GET" and not getattr(local, "seen", False):
                local.seen = True
                barrier.wait()
            return result

        self.client._json = sync
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.send, ["a", "b"]))
        self.assertIn(True, results)
        self.assertEqual(1, self.calls.count("POST"))
        self.assertTrue(self.send("c"))
        self.assertEqual(1, len(self.rows))

    def test_legacy_marker_and_tenant_isolation(self):
        self.rows.append(dict(id=1, url="https://api.github.com/repos/org/a/issues/comments/1",
                              body=review_comment_marker("t1", ISSUE, "old") + "\nold"))
        self.assertTrue(self.send())
        self.assertIn("new report", self.rows[0]["body"])
        self.assertTrue(self.send(tenant="t2"))
        self.assertEqual(2, len(self.rows))

    def test_unavailable_database_cannot_trigger_untracked_creation(self):
        svc = self.service()
        with patch.object(svc.store, "_connect", side_effect=OSError):
            self.assertFalse(svc.deliver(ISSUE, None, "t", "t1", REPORT))
        self.assertNotIn("POST", self.calls)

    def test_crash_before_network_requires_reconciliation_across_tasks(self):
        with patch.object(self.client, "create_issue_comment", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.send()
        self.assertFalse(self.send("another"))
        self.assertNotIn("POST", self.calls)
        self.assertTrue(self.send("another", issue=ISSUE[:-1] + "9"))
        self.assertEqual(1, self.calls.count("POST"))

    def test_lost_db_confirmation_can_recover_a_committed_comment(self):
        with patch.object(TaskStore, "settle_github_creation", side_effect=OSError):
            self.assertFalse(self.send())
        self.assertTrue(self.send("again"))
        self.assertEqual(1, self.calls.count("POST"))

    def test_slow_legacy_lookup_cannot_erase_an_inflight_receipt(self):
        original = self.client.find_issue_comment
        raced = []

        def slow(issue, prefix):
            if not raced:
                raced.append(True)
                self.injected_error = SystemExit()
                with self.assertRaises(SystemExit):
                    self.send("peer")
                self.hidden = 0
            return original(issue, prefix)

        with patch.object(self.client, "find_issue_comment", side_effect=slow):
            self.assertTrue(self.send())
        self.assertIn("evoagent-post:", self.rows[0]["body"])
        self.assertTrue(self.send("retry"))
        self.assertEqual(1, self.calls.count("POST"))

    def test_legacy_id_survives_a_later_empty_listing(self):
        self.rows.append(dict(id=1, url="https://api.github.com/repos/org/a/issues/comments/1",
                              body=review_comment_marker("t1", ISSUE, "old") + "\nold"))
        self.assertTrue(self.send())
        self.hidden = 1
        self.assertTrue(self.send("retry"))
        self.assertEqual(1, len(self.rows))

    def test_truncated_or_invalid_lists_cannot_prove_absence(self):
        for page in ({"error": "missing"}, [{"body": "other"}] * 100):
            def invalid(method, *args, **kw):
                self.calls.append(method)
                return page
            self.client._json = invalid
            self.assertFalse(self.send())
            self.assertNotIn("POST", self.calls)
