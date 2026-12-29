"""Delivery recovery across queue, execution service and persistent store."""
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import uuid
from unittest.mock import patch

from evoagent.adapters.task_queue import TaskQueue
from test_f02_execution_ownership import ISSUE_URL, TaggedClient, enqueue, make_service


class DeliveryBoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app, captured, self.obs = make_service(Path(tmp.name) / "tasks.db", TaggedClient("A"))
        self.addCleanup(self.app.close)
        self.task, self.payload = enqueue(self.app, captured)
        self.execution = self.app._reviews_app.execution
        self.q = TaskQueue(self.app._process_queued, workers=0, max_attempts=1,
                           on_dead_letter=self.app._on_dead_letter)
        self.addCleanup(self.q.close)

    def attempt(self, payload, generation=1, lost=None):
        claim = dict(epoch=0, generation=generation, redis_queue=True,
                     key=self.task, lost=lost or threading.Event())
        return self.q._deliver_owned({"payload": payload}, claim).status

    def test_bad_messages_cannot_fail_a_pending_task(self):
        missing = dict(self.payload)
        del missing["repository"]
        for bad in (missing, dict(self.payload, repository="org/other", claim_attempted=True),
                    dict(self.payload, tenant_id="other")):
            with self.subTest(bad=bad):
                self.assertEqual("dead_lettered", self.attempt(bad))
                self.assertEqual("PENDING", self.app.store.get(self.task)["state"])
                self.assertEqual([], self.app.store.list_alerts(self.payload["tenant_id"]))
        self.assertEqual(3, len(self.q.dead_letters()))
        self.assertEqual("completed", self.attempt(self.payload, 2))
        self.assertEqual("SUCCESS", self.app.store.get(self.task)["state"])
        self.assertEqual(1, len(self.obs.comments))

    def lose_after_commit(self):
        lost = threading.Event()
        succeed = self.app.store.succeed

        def interrupt(*args, **kwargs):
            result = succeed(*args, **kwargs)
            lost.set()
            return result

        with patch.object(self.app.store, "succeed", side_effect=interrupt):
            self.assertEqual("lease_lost", self.attempt(self.payload, lost=lost))
        self.assertEqual("SUCCESS", self.app.store.get(self.task)["state"])
        self.assertEqual([], self.obs.comments)

    def test_redelivery_only_posts_missing_comment_from_stored_report(self):
        self.lose_after_commit()
        calls = len(self.app.chat_client.calls)
        self.attempt(dict(self.payload, resume_id="stale"), 2)
        self.assertEqual([], self.obs.comments)
        replay = dict(self.payload, github_issue_url="https://wrong.example/issue")
        self.assertEqual("completed", self.attempt(replay, 3))
        self.assertEqual(1, len(self.obs.comments))
        self.assertEqual(ISSUE_URL, self.obs.comments[0][0])
        self.assertEqual("completed", self.attempt(self.payload, 4))
        self.assertEqual(1, len(self.obs.comments))
        self.assertEqual(calls, len(self.app.chat_client.calls))

    def test_manual_recovery_also_suppresses_automatic_replay(self):
        self.lose_after_commit()
        self.execution.redeliver_comment(self.task)
        self.attempt(self.payload, 2)
        self.assertEqual(1, len(self.obs.comments))

    def test_resumed_round_survives_another_lease_loss_before_posting(self):
        self.app.store.update_task_input(self.task, {"resume_id": "r1"})
        self.payload["resume_id"] = "r1"
        self.lose_after_commit()
        self.attempt(dict(self.payload, resume_id=""), 2)
        lost = threading.Event()
        comments = self.execution.comments
        get_client = comments.github_client_for_installation

        def lose_during_setup(installation):
            lost.set()
            return get_client(installation)

        with patch.object(comments, "github_client_for_installation", lose_during_setup):
            self.assertEqual("lease_lost", self.attempt(self.payload, 3, lost))
        self.assertEqual([], self.obs.comments)
        self.assertEqual("completed", self.attempt(self.payload, 4))
        self.assertEqual(1, len(self.obs.comments))

    def test_disabled_during_reclaim_does_not_publish(self):
        self.lose_after_commit()
        self.execution.settings = replace(self.execution.settings, auto_post_review=False)
        self.assertEqual("completed", self.attempt(self.payload, 2))
        self.assertEqual([], self.obs.comments)

    def test_recovery_outage_keeps_success_and_manual_delivery(self):
        self.lose_after_commit()
        calls = len(self.app.chat_client.calls)
        comments = self.execution.comments
        comments.BACKOFF_SECONDS = 0
        with patch.object(comments, "github_client_for_installation", side_effect=TimeoutError) as client:
            self.assertEqual("completed", self.attempt(self.payload, 2))
        self.assertEqual(comments.ATTEMPTS, client.call_count)
        self.assertEqual("SUCCESS", self.app.store.get(self.task)["state"])
        self.assertEqual(calls, len(self.app.chat_client.calls))
        self.assertTrue(self.execution.redeliver_comment(self.task)["delivered"])
        self.assertEqual(1, len(self.obs.comments))

    def test_disabled_auto_post_does_not_create_replay_work(self):
        settings = self.execution.settings
        self.execution.settings = replace(settings, auto_post_review=False)
        self.lose_after_commit()
        self.execution.settings = settings
        self.attempt(self.payload, 2)
        self.assertEqual([], self.obs.comments)

    def test_no_target_cannot_be_supplied_by_redelivery(self):
        self.app.store.update_task_input(self.task, {"github_issue_url": ""})
        self.payload.pop("github_issue_url")
        self.lose_after_commit()
        self.attempt(dict(self.payload, github_issue_url=ISSUE_URL), 2)
        self.assertEqual([], self.obs.comments)


class DeliveryLossTest(unittest.TestCase):
    def test_known_lease_loss_stops_writes_before_takeover(self):
        lost = threading.Event()

        class Interrupted(TaggedClient):
            def complete_json(self, *args, **kwargs):
                result = super().complete_json(*args, **kwargs)
                lost.set()
                return result

        with tempfile.TemporaryDirectory() as tmp:
            app, captured, obs = make_service(Path(tmp) / "tasks.db", Interrupted("A"))
            try:
                task_id, payload = enqueue(app, captured)
                q = TaskQueue(app._process_queued, workers=0)
                claim = dict(epoch=0, generation=1, redis_queue=True, lost=lost)
                outcome = q._deliver_owned({"payload": payload}, claim)
                self.assertTrue(lost.is_set())
                self.assertEqual("lease_lost", outcome.status)
                self.assertNotIn(app.store.get(task_id)["state"], ("SUCCESS", "FAILED"))
                self.assertEqual([], obs.comments)
                self.assertEqual([], obs.releases)
                # The next attempt must still be able to finish.
                app.chat_client = TaggedClient("B")
                app._process_queued(payload)
                self.assertEqual("SUCCESS", app.store.get(task_id)["state"])
                self.assertEqual(1, len(obs.comments))
            finally:
                app.close()


@unittest.skipUnless(os.getenv("EVOAGENT_TEST_REDIS_URL"), "requires isolated Redis")
class RedisRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app, self.captured, _ = make_service(Path(tmp.name) / "tasks.db", TaggedClient("A"))
        self.addCleanup(self.app.close)
        self.store = self.app.store
        self.store.initialize_queue_delivery_epoch()
        self.Queue = self.queue_type()

    @staticmethod
    def queue_type():
        class Isolated(TaskQueue):
            STREAM = "recovery-test:" + uuid.uuid4().hex
            DLQ = STREAM + ":dlq"
        return Isolated

    def queue(self, handler=None, *, epoch=0, fresh=False, cls=None):
        q = (cls or self.Queue)(
            handler or self.app._process_queued, workers=0,
            redis_url=os.environ["EVOAGENT_TEST_REDIS_URL"],
            on_dead_letter=self.app._on_dead_letter,
            delivery_epoch=epoch, bootstrap_delivery_epoch=fresh,
        )
        c = q._redis
        self.addCleanup(c.close)
        self.addCleanup(c.delete, q.STREAM, q.DLQ, q.EPOCH_KEY, q.GENERATION,
                        q.generation_key(1), q.generation_key(2))
        self.addCleanup(q.close)
        return q

    def read(self, q):
        stream, = q._redis.xreadgroup(q.GROUP, q.consumer, {q.STREAM: ">"}, count=1)
        (entry, fields), = stream[1]
        item = json.loads(fields["envelope"])
        key = q._delivery_key(item)
        prefix = q._prefix
        self.addCleanup(q._redis.delete, prefix + ":lock:" + key, prefix + ":done:" + key)
        return item, entry

    def test_unclaimed_failure_uses_original_epoch_after_recovery(self):
        self.queue(fresh=True)
        self.store.advance_queue_delivery_epoch()
        q = self.queue(epoch=1)
        task, payload = enqueue(self.app, self.captured)
        q.submit(payload)
        with patch.object(self.store, "claim_execution", side_effect=TimeoutError) as claim:
            for _ in range(q.max_attempts):
                result = q._deliver(*self.read(q))
        self.assertEqual(3, claim.call_count)
        self.assertEqual("dead_lettered", result.status)
        self.assertEqual("FAILED", self.store.get(task)["state"])
        self.assertEqual(1, len(self.store.list_alerts(payload["tenant_id"])))
        self.assertEqual(1, q._redis.xlen(q.DLQ))
        self.assertEqual(0, q._redis.xpending(q.STREAM, q.GROUP)["pending"])

    def test_offline_recovery_preserves_done_pending_and_stream(self):
        seen = []
        q = self.queue(seen.append, fresh=True)
        c = q._redis
        q.submit({"task_id": "finished"})
        q._deliver(*self.read(q))
        q.submit({"task_id": "pending"})
        self.read(q)
        c.delete(q.EPOCH_KEY, q.GENERATION)
        self.assertFalse(self.queue().health_check())
        self.assertEqual(1, self.Queue.recover_missing_epoch(self.store, c, expected_epoch=0))
        self.assertEqual(2, c.xlen(q.STREAM))
        self.assertEqual(1, c.xpending(q.STREAM, q.GROUP)["pending"])
        new = self.queue(seen.append, epoch=1)
        new.lease_seconds = 0
        new._reclaim_stale()
        new.submit({"task_id": "finished"})
        self.assertEqual("duplicate_done", new._deliver(*self.read(new)).status)
        self.assertEqual([{"task_id": "finished"}, {"task_id": "pending"}], seen)
        self.assertEqual(0, c.xpending(q.STREAM, q.GROUP)["pending"])
        with self.assertRaises(ValueError):
            self.Queue.recover_missing_epoch(self.store, c, expected_epoch=1)
        self.assertEqual("1", c.get(new.generation_key(1)))
        self.assertEqual(1, self.store.queue_delivery_epoch())

    def test_recovery_after_db_commit_never_reuses_a_generation(self):
        q = self.queue(fresh=True)
        c = q._redis
        c.delete(q.EPOCH_KEY)
        self.store.advance_queue_delivery_epoch()  # interruption before Redis init
        with self.assertRaises(ValueError):
            self.Queue.recover_missing_epoch(self.store, c, expected_epoch=0)
        self.assertFalse(self.queue(epoch=1).health_check())
        self.assertEqual(2, self.Queue.recover_missing_epoch(self.store, c, expected_epoch=1))
        self.assertTrue(self.queue(epoch=2).health_check())

    def test_never_overwrites_sequence_created_during_recovery(self):
        q = self.queue(fresh=True)
        c = q._redis
        c.delete(q.EPOCH_KEY)
        write = c.msetnx

        def interleave(values):
            c.set(q.generation_key(1), "42")
            return write(values)

        with patch.object(c, "msetnx", side_effect=interleave):
            with self.assertRaises(RuntimeError):
                self.Queue.recover_missing_epoch(self.store, c, expected_epoch=0)
        self.assertEqual(1, self.store.queue_delivery_epoch())
        self.assertIsNone(c.get(q.EPOCH_KEY))
        self.assertEqual("42", c.get(q.generation_key(1)))
        self.assertFalse(self.queue(epoch=1).health_check())

    def test_streams_do_not_share_completion_or_locks(self):
        seen = []
        a = self.queue(seen.append, fresh=True)
        b = self.queue(seen.append, fresh=True, cls=self.queue_type())
        item = {"message_id": uuid.uuid4().hex, "payload": {"tenant_id": "x"}}
        with a._delivery_claim(item):
            self.assertEqual("completed", b._deliver(item).status)
        self.assertEqual("completed", a._deliver(item).status)
        self.assertEqual("duplicate_done", a._deliver(item).status)
        self.assertEqual(2, len(seen))
        for q in (a, b):
            q._redis.delete(q._prefix + ":done:" + q._delivery_key(item))

    def test_invalid_or_exhausted_counter_never_locks(self):
        for value in ("01", "1.0", "9223372036854775807"):
            with self.subTest(value=value):
                q = self.queue(fresh=True, cls=self.queue_type())
                q._redis.set(q.GENERATION, value)
                item = {"message_id": uuid.uuid4().hex, "payload": {}}
                with q._delivery_claim(item) as claim:
                    self.assertEqual("counter_unavailable", claim["status"])
                self.assertFalse(q.health_check())
                self.assertFalse(self.queue(cls=type(q)).health_check())
                lock = q._prefix + ":lock:" + q._delivery_key(item)
                self.assertFalse(q._redis.exists(lock))

    def test_large_sequence_remains_exact(self):
        q = self.queue(fresh=True)
        q._redis.set(q.GENERATION, "9007199254740992")
        with q._delivery_claim({"message_id": uuid.uuid4().hex, "payload": {}}) as claim:
            self.assertEqual(9007199254740993, claim["generation"])
