import io
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from evoagent.adapters.llm import JsonChatClient
from evoagent.agent.bounded_role import BoundedRole
from evoagent.agent.runtime import (
    AgentRuntime, AgentTool, RuntimeBudgetExceeded, RuntimeNode, ToolRegistry,
)
from evoagent.agent.telemetry import ExecutionLedger
from test_llm_client import anthropic_response, chat_response, http_error

CONTEXT = json.dumps({"task": "x"})
FINAL = json.dumps({"action": "final", "content": "done"})


class BoundedRoleBudgetTests(unittest.TestCase):
    def make_client(self, api_style="openai"):
        return JsonChatClient(
            "https://llm.test/v1", "test", "test", "test",
            api_style=api_style, retries=1, backoff_seconds=0,
        )

    def make_role(self, client, budget):
        return BoundedRole("worker", "system", client, budget, 30, max_steps=1)

    def test_invalid_json_exhausted_budget_blocks_internal_retry(self):
        ledger = ExecutionLedger("test")
        role = self.make_role(self.make_client(), 15)
        responses = [
            chat_response("", finish_reason="length"),
            chat_response(FINAL),
        ]
        with patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            with self.assertRaises(RuntimeBudgetExceeded):
                role.run(CONTEXT, ToolRegistry(), ledger)
            self.assertEqual(urlopen.call_count, 1)
        summary = ledger.summary()
        self.assertEqual(summary["total_tokens"], 15)
        self.assertEqual(summary["llm_calls"], 1)
        self.assertEqual(summary["failed_model_calls"], 1)

    def test_anthropic_truncation_retry_meters_failed_call(self):
        ledger = ExecutionLedger("test")
        role = self.make_role(self.make_client("anthropic"), 100)
        responses = [
            anthropic_response("", stop_reason="max_tokens"),
            anthropic_response(FINAL),
        ]
        with patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            result = role.run(CONTEXT, ToolRegistry(), ledger)
        self.assertEqual(result["action"], "final")
        self.assertEqual(urlopen.call_count, 2)
        summary = ledger.summary()
        self.assertEqual(summary["total_tokens"], 30)
        self.assertEqual(summary["failed_model_calls"], 1)

    def test_openai_truncation_retry_meters_failed_call(self):
        ledger = ExecutionLedger("test")
        role = self.make_role(self.make_client(), 100)
        responses = [
            chat_response("", finish_reason="length"),
            chat_response(FINAL),
        ]
        with patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            result = role.run(CONTEXT, ToolRegistry(), ledger)
        self.assertEqual(result["action"], "final")
        self.assertEqual(urlopen.call_count, 2)
        summary = ledger.summary()
        self.assertEqual(summary["total_tokens"], 30)
        self.assertEqual(summary["failed_model_calls"], 1)

    def test_malformed_completion_at_limit_cannot_restart_the_execution_node(self):
        ledger = ExecutionLedger("test")
        role = self.make_role(self.make_client(), 15)
        runtime = AgentRuntime(max_steps=4, timeout_seconds=10, node_retries=2)
        node = RuntimeNode("review", lambda _: role.run(CONTEXT, ToolRegistry(), ledger))
        responses = [chat_response("not json"), chat_response(FINAL)]
        with patch("urllib.request.urlopen", side_effect=responses) as send:
            with self.assertRaises(RuntimeBudgetExceeded):
                runtime.execute({}, [node])
        self.assertEqual(1, send.call_count)
        self.assertEqual(15, ledger.summary()["total_tokens"])

    def test_unusable_response_shape_cannot_bypass_accounting(self):
        for choice in (None, {"message": 1}, {"message": {"content": []}}):
            with self.subTest(choice=choice):
                ledger = ExecutionLedger("test")
                role = self.make_role(self.make_client(), 15)
                payload = {
                    "choices": [choice],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }
                response = io.BytesIO(json.dumps(payload).encode())
                with patch("urllib.request.urlopen", return_value=response) as send:
                    with self.assertRaises(RuntimeBudgetExceeded):
                        role.run(CONTEXT, ToolRegistry(), ledger)
                self.assertEqual(1, send.call_count)
                self.assertEqual(15, ledger.summary()["total_tokens"])
                self.assertEqual(1, ledger.summary()["failed_model_calls"])

    def test_transport_failure_does_not_reuse_the_last_attempts_usage(self):
        ledger = ExecutionLedger("test")
        role = self.make_role(self.make_client(), 100)
        responses = [chat_response("", finish_reason="length"), http_error(503)]
        with patch("urllib.request.urlopen", side_effect=responses):
            with self.assertRaisesRegex(RuntimeError, "503"):
                role.run(CONTEXT, ToolRegistry(), ledger)
        self.assertEqual([15, 0], [
            c.input_tokens + c.output_tokens for c in ledger.model_calls
        ])

    def test_exact_budget_valid_final_is_allowed(self):
        ledger = ExecutionLedger("test")
        role = self.make_role(self.make_client(), 15)
        with patch("urllib.request.urlopen", side_effect=[chat_response(FINAL)]) as urlopen:
            result = role.run(CONTEXT, ToolRegistry(), ledger)
        self.assertEqual(result["action"], "final")
        self.assertEqual(urlopen.call_count, 1)
        summary = ledger.summary()
        self.assertEqual(summary["total_tokens"], 15)
        self.assertEqual(summary["llm_calls"], 1)
        self.assertEqual(summary["failed_model_calls"], 0)
        self.assertNotIn("token_budget_exceeded", [e["event"] for e in ledger.agent_traces["worker"]])

    def test_over_budget_valid_final_is_marked_and_restored_usage_is_not_recharged(self):
        previous = ExecutionLedger("test")
        previous.record_model("worker", "test", "test", {"input_tokens": 20}, 1)
        ledger = ExecutionLedger("test")
        ledger.restore(previous.summary())
        role = self.make_role(self.make_client(), 10)
        with patch("urllib.request.urlopen", return_value=chat_response(FINAL)) as send:
            result = role.run(CONTEXT, ToolRegistry(), ledger)
        self.assertEqual("final", result["action"])
        self.assertEqual(1, send.call_count)
        self.assertEqual(35, ledger.summary()["total_tokens"])
        events = [e for e in ledger.agent_traces["worker"] if e["event"] == "token_budget_exceeded"]
        self.assertEqual([(10, 15, 5)], [
            (e["token_budget"], e["tokens_used"], e["over_by"]) for e in events
        ])

    def test_exhausted_tool_request_stops_before_execution(self):
        for budget in (14, 15):
            with self.subTest(budget=budget):
                ledger = ExecutionLedger("test")
                tools = ToolRegistry()
                role = self.make_role(self.make_client(), budget)
                action = json.dumps({"action": "tool", "tool": "echo", "arguments": {}})
                with patch("urllib.request.urlopen", return_value=chat_response(action)), \
                        patch.object(tools, "invoke") as invoke:
                    with self.assertRaises(RuntimeBudgetExceeded):
                        role.run(CONTEXT, tools, ledger)
                invoke.assert_not_called()
                self.assertEqual(15, ledger.summary()["total_tokens"])

    def test_other_assignment_with_same_role_does_not_spend_my_budget(self):
        ledger = ExecutionLedger("test")
        entered = threading.Event()
        charged = threading.Event()

        class Client:
            def __init__(self, large):
                self.large = large
                self.calls = 0

            def complete_json(self, role, system, user, ledger=None, max_tokens=None):
                self.calls += 1
                if self.large:
                    if not entered.wait(5):
                        raise AssertionError("small assignment did not start")
                    ledger.record_model(role, "test", "test", {"input_tokens": 100}, 1)
                    charged.set()
                else:
                    entered.set()
                    if not charged.wait(5):
                        raise AssertionError("large assignment did not finish accounting")
                    ledger.record_model(role, "test", "test", {"input_tokens": 10}, 1)
                    if self.calls == 1:
                        return {"action": "tool", "tool": "echo", "arguments": {}}
                return {"action": "final"}

        tools = ToolRegistry([AgentTool("echo", "Echo", {"type": "object"}, lambda: "ok")])
        large, small = Client(True), Client(False)
        with ThreadPoolExecutor(max_workers=2) as pool:
            roles = [BoundedRole("worker", "system", c, 100, 30) for c in (large, small)]
            futures = [pool.submit(r.run, CONTEXT, tools, ledger) for r in roles]
            self.assertEqual(["final", "final"], [f.result()["action"] for f in futures])
        self.assertEqual((1, 2), (large.calls, small.calls))
        self.assertEqual(120, ledger.summary()["total_tokens"])


if __name__ == "__main__":
    unittest.main()
