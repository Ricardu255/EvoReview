import unittest
from unittest.mock import patch

from evoagent.adapters.llm import JsonChatClient
from evoagent.agent.bounded_role import BoundedRole
from evoagent.agent.runtime import AgentRuntime, RuntimeBudgetExceeded, RuntimeNode, ToolRegistry
from evoagent.agent.telemetry import ExecutionLedger
from test_llm_client import chat_response, http_error


class RoleTimeBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        clock = patch("time.monotonic", new=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.ledger = ExecutionLedger("test")
        client = JsonChatClient(
            "https://llm.test/v1", "test", "test", retries=1, backoff_seconds=0,
        )
        self.role = BoundedRole("worker", "system", client, 8000, 5)

    def run_role(self):
        return self.role.run("{}", ToolRegistry(), self.ledger)

    def final_after(self, seconds):
        def send(request, timeout):
            self.now += seconds
            return chat_response('{"action":"final","findings":[]}')
        return send

    def test_waking_up_at_deadline_blocks_retry_after_short_backoff(self):
        def oversleep(delay):
            self.assertEqual(1, delay)
            self.now += 5

        responses = [
            http_error(503, headers={"Retry-After": "1"}),
            chat_response('{"action":"final"}'),
        ]
        with patch("time.sleep", side_effect=oversleep) as sleep, \
                patch("urllib.request.urlopen", side_effect=responses) as send:
            with self.assertRaises(RuntimeBudgetExceeded):
                self.run_role()
        self.assertEqual(1, send.call_count)
        self.assertEqual(1, sleep.call_count)
        self.assertEqual(1, self.ledger.summary()["failed_model_calls"])

    def test_failed_completion_at_deadline_does_not_restart_node(self):
        def malformed(request, timeout):
            self.now += 5
            return chat_response("not json")

        runtime = AgentRuntime(max_steps=4, timeout_seconds=30, node_retries=2)
        node = RuntimeNode("review", lambda _: self.run_role())
        with patch("urllib.request.urlopen", side_effect=malformed) as send:
            with self.assertRaises(RuntimeBudgetExceeded):
                runtime.execute({}, [node])
        self.assertEqual(1, send.call_count)
        self.assertEqual(15, self.ledger.summary()["total_tokens"])

    def test_retry_inside_budget_still_completes(self):
        def sleep(delay):
            self.now += delay

        responses = [
            http_error(503, headers={"Retry-After": "1"}),
            chat_response('{"action":"final"}'),
        ]
        with patch("time.sleep", side_effect=sleep), \
                patch("urllib.request.urlopen", side_effect=responses) as send:
            self.assertEqual("final", self.run_role()["action"])
        self.assertEqual(2, send.call_count)
        self.assertEqual(15, self.ledger.summary()["total_tokens"])

    def test_repeat_and_restore_have_separate_time_allowances(self):
        with patch("urllib.request.urlopen", side_effect=self.final_after(4)) as send:
            for _ in range(2):
                self.assertEqual("final", self.run_role()["action"])
            snapshot = self.ledger.summary()
            self.now += 3600
            self.ledger = ExecutionLedger("test")
            self.ledger.restore(snapshot)
            self.assertEqual("final", self.run_role()["action"])
        self.assertEqual(3, send.call_count)
        self.assertEqual(45, self.ledger.summary()["total_tokens"])

    def test_valid_final_at_deadline_and_after_deadline(self):
        for seconds in (5, 6):
            with patch("urllib.request.urlopen", side_effect=self.final_after(seconds)):
                self.assertEqual("final", self.run_role()["action"])
        events = [
            e for e in self.ledger.agent_traces["worker"]
            if e["event"] == "time_budget_exceeded"
        ]
        self.assertEqual([(5, 6000, 1000)], [
            (e["time_budget_seconds"], e["duration_ms"], e["over_by_ms"]) for e in events
        ])
        self.assertEqual(30, self.ledger.summary()["total_tokens"])

    def test_transport_timeout_at_deadline_is_counted_without_retry(self):
        def timeout(request, timeout):
            self.now += 5
            raise TimeoutError("connection timed out")

        with patch("urllib.request.urlopen", side_effect=timeout) as send:
            with self.assertRaises(RuntimeBudgetExceeded):
                self.run_role()
        self.assertEqual(1, send.call_count)
        self.assertEqual(1, self.ledger.summary()["failed_model_calls"])
        self.assertEqual(0, self.ledger.summary()["total_tokens"])

    def test_empty_length_response_at_budget_boundary(self):
        def side_effect(*args, **kwargs):
            self.now = 105.0
            return chat_response("", finish_reason="length")

        with patch("urllib.request.urlopen", side_effect=side_effect) as send:
            with self.assertRaises(RuntimeBudgetExceeded):
                self.run_role()

        self.assertEqual(send.call_count, 1)
        self.assertEqual(self.ledger.summary()["total_tokens"], 15)

    def test_tool_action_at_budget_boundary_is_not_invoked(self):
        content = '{"action":"tool","tool":"echo","arguments":{}}'

        def side_effect(*args, **kwargs):
            self.now = 105.0
            return chat_response(content)

        with patch("urllib.request.urlopen", side_effect=side_effect) as send:
            with patch.object(ToolRegistry, "invoke") as invoke:
                with self.assertRaises(RuntimeBudgetExceeded):
                    self.run_role()

        self.assertEqual(send.call_count, 1)
        invoke.assert_not_called()

    def test_supplier_time_consumed_before_request(self):
        def supplier(*args, **kwargs):
            self.now = 105.0
            return "working memory"

        self.role.working_memory_supplier = supplier

        response = chat_response('{"action":"final"}')
        with patch("urllib.request.urlopen", return_value=response) as send:
            with self.assertRaises(RuntimeBudgetExceeded):
                self.run_role()

        send.assert_not_called()

    def test_retry_after_reaches_deadline_does_not_sleep_or_retry(self):
        def side_effect(*args, **kwargs):
            self.now = 101.0
            raise http_error(503, headers={"Retry-After": "4"})

        with patch("urllib.request.urlopen", side_effect=side_effect) as send:
            with patch("time.sleep") as sleep:
                with self.assertRaises(RuntimeBudgetExceeded):
                    self.run_role()

        self.assertEqual(send.call_count, 1)
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
