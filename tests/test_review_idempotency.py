"""Client retries reuse a durable review identity across service instances."""
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from evoagent.adapters.auth import Principal
from test_api_routes import Handler
from test_f02_execution_ownership import DIFF, TaggedClient, make_service


class AsyncReviewRequestTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "review.db"
        self.a, self.qa, _ = make_service(db, TaggedClient("A"))
        self.addCleanup(self.a.close)
        self.b, self.qb, _ = make_service(db, TaggedClient("B"))
        self.addCleanup(self.b.close)

    def post(self, app, key="retry-1", actor="alice", tenant="org", **changes):
        body = dict(repository="org/repo", diff=DIFF, pull_request=7)
        body.update(changes)
        handler = Handler(app, app.settings, "/v1/reviews?async=true", body=json.dumps(body).encode())
        handler.headers = Message()
        if key is not None:
            for value in key if isinstance(key, list) else [key]:
                handler.headers["idempotency-key"] = value
        principal = Principal(actor, "user", tenant, "admin")
        with patch.object(handler, "_principal", return_value=principal):
            handler.do_POST()
        return handler.status, handler.body

    def usage(self):
        return self.a.quota.status("org")["usage"]["reviews"]

    def test_retry_after_completion_with_last_quota_slot(self):
        self.a.quota.set_limits("org", daily_reviews=1)
        status, receipt = self.post(self.a)
        self.assertEqual(202, status)
        tid = receipt["task_id"]
        self.a._process_queued(self.qa.messages[0]["payload"])
        before = self.b.store.get(tid, "org")
        self.assertEqual("SUCCESS", before["state"])
        self.assertEqual((200, {"task_id": tid, "state": "SUCCESS", "replayed": True}), self.post(self.b))
        self.assertEqual(429, self.post(self.b, key="another")[0])
        self.assertEqual(before, self.b.store.get(tid, "org"))
        self.assertEqual(1, self.usage())
        self.assertEqual([], self.qb.messages)

    def test_key_conflict_does_not_consume_or_reveal_a_task(self):
        _, receipt = self.post(self.a)
        for change in (dict(diff=DIFF + " "), dict(repository="org/other"), dict(pull_request=9),
                       dict(enabled_agents=["lead", "critic"])):
            with self.subTest(change=list(change)):
                status, response = self.post(self.b, **change)
                self.assertEqual(409, status)
                self.assertNotIn(receipt["task_id"], str(response))
        self.assertEqual(1, self.usage())
        self.assertEqual([], self.qb.messages)

    def test_concurrent_services_share_one_submission(self):
        barrier = threading.Barrier(2, timeout=10)

        def send(app):
            barrier.wait()
            return self.post(app)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(send, (self.a, self.b)))
        self.assertEqual([200, 202], sorted(status for status, _ in results))
        self.assertEqual(1, len({body["task_id"] for _, body in results}))
        self.assertEqual(1, self.usage())
        self.assertEqual(1, len(self.qa.messages + self.qb.messages))

    def test_identity_is_scoped_to_user_and_tenant(self):
        first = self.post(self.a)[1]["task_id"]
        second = self.post(self.a, actor="bob")[1]["task_id"]
        third = self.post(self.b, tenant="other")[1]["task_id"]
        self.assertEqual(3, len({first, second, third}))
        self.assertEqual(first, self.post(self.b)[1]["task_id"])
        self.assertEqual(second, self.post(self.b, actor="bob")[1]["task_id"])
        self.assertEqual(third, self.post(self.a, tenant="other")[1]["task_id"])
        self.assertEqual(2, self.usage())

    def test_invalid_or_ambiguous_key_is_rejected(self):
        for key in ("", "two words", "x" * 129, ["first", "second"]):
            with self.subTest(key=key):
                self.assertEqual(400, self.post(self.a, key=key)[0])
        self.assertEqual(0, self.usage())
        self.assertEqual([], self.qa.messages)

    def test_missing_or_different_keys_allow_intentional_repeats(self):
        results = [self.post(self.a, key=k) for k in (None, None, "x", "X")]
        self.assertTrue(all(status == 202 for status, _ in results))
        self.assertEqual(4, len({body["task_id"] for _, body in results}))
        self.assertEqual(4, self.usage())

    def test_pending_replay_does_not_wait_for_queue_response(self):
        sent = threading.Event()
        release = threading.Event()
        submit = self.qa.submit

        def hold(*args, **kwargs):
            mid = submit(*args, **kwargs)
            sent.set()
            self.assertTrue(release.wait(10))
            return mid

        with patch.object(self.qa, "submit", side_effect=hold), ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.post, self.a)
            try:
                self.assertTrue(sent.wait(10))
                status, body = self.post(self.b)
                self.assertEqual(200, status)
                self.assertEqual("PENDING", body["state"])
                self.assertEqual(self.qa.messages[0]["message_id"], body["task_id"])
                self.assertEqual([], self.qb.messages)
                self.assertEqual(1, self.usage())
            finally:
                release.set()
            self.assertEqual(202, future.result()[0])

    def test_key_stays_out_of_task_and_queue_payload(self):
        key = "opaque-client-key-do-not-copy"
        _, result = self.post(self.a, key)
        task = self.a.store.get(result["task_id"], "org")
        self.assertNotIn(key, json.dumps([task, self.qa.messages, result]))

    def test_replay_requires_current_repository_access(self):
        self.post(self.a)
        with patch.object(self.b.store, "repository_allowed", return_value=False):
            self.assertEqual(403, self.post(self.b)[0])
        self.assertEqual(1, self.usage())
        self.assertEqual([], self.qb.messages)

    def test_failure_before_submission_rolls_back_key_quota_and_payload(self):
        with patch.object(self.a.store, "_write_task_payload", side_effect=RuntimeError("storage error")):
            with self.assertLogs("evoagent", level="ERROR"):
                self.assertEqual(500, self.post(self.a)[0])
        self.assertEqual([], self.b.store.list_tasks(tenant_id="org"))
        self.assertEqual(0, self.usage())
        self.assertEqual(202, self.post(self.b)[0])
        self.assertEqual(1, self.usage())

    def test_retry_after_submit_error_returns_failed_task_without_resubmitting(self):
        with patch.object(self.qa, "submit", side_effect=TimeoutError("reply lost")):
            with self.assertLogs("evoagent", level="ERROR"):
                self.assertEqual(500, self.post(self.a)[0])
        failed, = self.a.store.list_tasks(tenant_id="org")
        self.assertEqual((200, {"task_id": failed["id"], "state": "FAILED", "replayed": True}),
                         self.post(self.b))
        self.assertEqual(1, self.usage())
        self.assertEqual([], self.qb.messages)
