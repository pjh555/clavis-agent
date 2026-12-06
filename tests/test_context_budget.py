from __future__ import annotations

import unittest
import json

from aif.cognitive.context import ContextBudget, TokenBudget, estimate_tokens
from aif.cognitive.long_task import WireLimitError


class ContextBudgetTests(unittest.TestCase):
    def test_short_history_is_unchanged(self):
        budget = ContextBudget(max_chars=10_000, keep_recent=4)
        messages = [{"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello"}]
        fitted, info = budget.fit(messages)
        self.assertEqual(fitted, messages)
        self.assertFalse(info["compacted"])

    def test_long_history_is_compacted_and_bounded(self):
        budget = ContextBudget(max_chars=900, keep_recent=2, summary_chars=200)
        messages = []
        for index in range(8):
            messages.append({"role": "user", "content": f"question {index} " + "x" * 200})
            messages.append({"role": "assistant", "content": f"answer {index} " + "y" * 200})
        fitted, info = budget.fit(messages)
        self.assertTrue(info["compacted"])
        self.assertLessEqual(sum(len(str(item.get("content") or "")) for item in fitted), 900)
        self.assertEqual(fitted[-1], messages[-1])
        self.assertIn("Earlier conversation summary", str(fitted[0].get("content")))

    def test_config_values_are_clamped(self):
        budget = ContextBudget.from_config({"context": {"max_chars": 1,
                                                         "keep_recent": 1000,
                                                         "summary_chars": 1}})
        self.assertEqual(budget.max_chars, 2000)
        self.assertEqual(budget.keep_recent, 40)
        self.assertEqual(budget.summary_chars, 200)

    def test_live_trim_keeps_goal_latest_receipts_and_message_pairing(self):
        budget = ContextBudget(max_chars=2000, keep_recent=2)
        goal = {"role": "user", "content": "compare the sources", "_aif_goal": True}
        messages = [goal, {"role": "assistant", "_output_items": [
            {"type": "function_call", "call_id": "a"},
            {"type": "function_call", "call_id": "b"}]},
            {"role": "tool", "tool_call_id": "a", "content": '{"ok":true,"output":"' + "x" * 5000 + '"}'},
            {"role": "tool", "tool_call_id": "b", "content": '{"ok":false}'},
            {"role": "user", "content": "continue"}]
        fitted, info = budget.fit_wire(messages)
        self.assertEqual(fitted[0], goal)
        self.assertEqual([m["tool_call_id"] for m in fitted if m["role"] == "tool"], ["a", "b"])
        receipt = json.loads(fitted[2]["content"])
        self.assertTrue(receipt["context_truncated"])
        self.assertTrue(receipt["ok"])
        self.assertLessEqual(info["chars"], budget.max_chars)

    def test_token_estimate_counts_cjk_conservatively(self):
        self.assertGreater(estimate_tokens("中文内容"), estimate_tokens("abcd"))
        self.assertGreater(estimate_tokens("x" * 100), 10)

    def test_structured_summary_keeps_goal_checklist_and_failures(self):
        budget = ContextBudget(max_chars=600, keep_recent=2, summary_chars=500)
        messages = [
            {"role": "user", "content": "goal " + "x" * 300},
            {"role": "tool", "content": json.dumps({"ok": False, "error": "timeout"})},
            {"role": "assistant", "content": "answer " + "y" * 300},
            {"role": "user", "content": "recent"},
        ]
        fitted, info = budget.fit(messages, state={
            "goal": "do the long task",
            "checklist": [{"goal": "read", "status": "done"},
                          {"goal": "write", "status": "pending"}],
            "evidence_ids": ["node-1"],
            "failures": ["timeout"],
        })
        self.assertTrue(info["compacted"])
        text = str(fitted[0]["content"])
        self.assertIn("do the long task", text)
        self.assertIn("[done] read", text)
        self.assertIn("node-1", text)
        self.assertIn("timeout", text)

    def test_compaction_hooks_and_summarizer(self):
        calls = []
        budget = ContextBudget(max_chars=400, keep_recent=1, summary_chars=200)
        messages = [{"role": "user", "content": "old " + "x" * 500},
                    {"role": "assistant", "content": "new"}]
        fitted, info = budget.fit(
            messages,
            hooks={"pre_compact": [lambda m, s: calls.append("pre")],
                   "post_compact": [lambda m, s: calls.append("post")]},
            summarizer=lambda old, state: "MODEL SUMMARY")
        self.assertEqual(calls, ["pre", "post"])
        self.assertIn("MODEL SUMMARY", str(fitted[0]["content"]))
        self.assertTrue(info["compacted"])

    def test_token_budget_admits_records_and_caps_output(self):
        budget = TokenBudget(max_input_tokens=100, max_output_tokens=50,
                             max_total_tokens=200)
        ok, reason = budget.admit(120, 20)
        self.assertFalse(ok)
        self.assertIn("input tokens", reason)
        ok, _ = budget.admit(80, 20)
        self.assertTrue(ok)
        budget.record({"prompt_tokens": 80, "completion_tokens": 20}, 80)
        self.assertEqual(budget.used_input_tokens, 80)
        self.assertEqual(budget.used_output_tokens, 20)
        self.assertLessEqual(budget.remaining_output(100), 50)

    def test_oversized_arguments_do_not_send_an_unpaired_exchange(self):
        messages = [{"role": "user", "content": "goal", "_aif_goal": True},
                    {"role": "assistant", "tool_calls": [{
                        "id": "a", "function": {"arguments": "x" * 2500}}]},
                    {"role": "tool", "tool_call_id": "a", "content": "{}"}]
        with self.assertRaises(WireLimitError):
            ContextBudget(max_chars=2000).fit_wire(messages)


if __name__ == "__main__":
    unittest.main()
