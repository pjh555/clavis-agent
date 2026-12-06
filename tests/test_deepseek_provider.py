import unittest

from aif.cognitive.base import ModelRequest
from aif.cognitive.deepseek import DeepSeekProvider
from aif.cognitive.openai_compat import OpenAICompatibleProvider


def deepseek(style="chat", **extensions):
    base = {"server_tools": ["deepseek_web_search", "deepseek_read_url"],
            "thinking": "auto", "reasoning_effort": "high", "safety_check": "high",
            "title": True, "latest_reminder": False}
    base.update(extensions)
    return DeepSeekProvider(base_url="https://api.deepseek.com/v1", api_key="k",
                            model="deepseek-flash", style=style, extensions=base)


class EndpointTests(unittest.TestCase):
    def test_deepseek_endpoints(self):
        provider = deepseek()
        self.assertEqual(provider.chat_endpoint(), "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(provider.responses_endpoint(), "https://api.deepseek.com/responses")
        self.assertEqual(provider.messages_endpoint(),
                         "https://api.deepseek.com/anthropic/v1/messages")

    def test_messages_base_url(self):
        provider = DeepSeekProvider(base_url="https://api.deepseek.com/anthropic",
                                    api_key="k", model="deepseek-flash", style="messages")
        self.assertEqual(provider.messages_endpoint(),
                         "https://api.deepseek.com/anthropic/v1/messages")

    def test_openai_style(self):
        provider = OpenAICompatibleProvider(base_url="https://api.openai.com/v1",
                                            api_key="k", model="gpt")
        self.assertEqual(provider.chat_endpoint(), "https://api.openai.com/v1/chat/completions")
        self.assertEqual(provider.responses_endpoint(), "https://api.openai.com/v1/responses")


class BodyTests(unittest.TestCase):
    def test_chat_body_has_server_tools_and_extensions(self):
        body = deepseek()._chat_body(ModelRequest(
            messages=[{"role": "user", "content": "hi"}],
            system="sys",
            tools=[{"type": "function", "function": {"name": "list_windows",
                                                     "description": "d", "parameters": {}}}],
            options={"latest_reminder": "2026-11-14,星期六,本地,Web,中文"},
        ))
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["thinking"], {"type": "enabled"})
        self.assertEqual(body["reasoning_effort"], "high")
        self.assertEqual(body["safety_check"], {"level": "high"})
        self.assertEqual(body["title"], {"enabled": True})
        types = [tool.get("type") for tool in body["tools"]]
        self.assertIn("function", types)
        self.assertIn("deepseek_web_search", types)
        self.assertIn("deepseek_read_url", types)
        roles = [message["role"] for message in body["messages"]]
        self.assertEqual(roles[-2], "latest_reminder")
        self.assertEqual(roles[-1], "user")

    def test_messages_body_uses_input_schema_and_thinking(self):
        body = deepseek(style="messages")._messages_body(ModelRequest(
            messages=[{"role": "user", "content": "hi"}],
            system="sys",
            tools=[{"type": "function", "function": {"name": "f", "description": "d",
                                                     "parameters": {"type": "object"}}}],
        ))
        self.assertEqual(body["system"], "sys")
        self.assertEqual(body["thinking"], {"type": "enabled"})
        self.assertEqual(body["output_config"], {"effort": "high"})
        self.assertEqual(body["tools"][0]["input_schema"], {"type": "object"})
        self.assertEqual(body["tools"][1]["type"], "deepseek_web_search")

    def test_thinking_disabled_drops_server_tools_with_client_tools(self):
        provider = deepseek(thinking="disabled")
        body = provider._chat_body(ModelRequest(
            messages=[{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "f", "description": "d",
                                                     "parameters": {}}}],
        ))
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual([tool.get("type") for tool in body["tools"]], ["function"])
        self.assertNotIn("safety_check", body)
        self.assertNotIn("title", body)

    def test_responses_body_no_previous_id(self):
        body = deepseek(style="responses", thinking="disabled")._responses_body(ModelRequest(
            messages=[{"role": "user", "content": "hi"}],
            system="sys",
            tools=[],
        ))
        self.assertNotIn("previous_response_id", body)
        self.assertEqual(body["reasoning"], {"effort": "none"})
        self.assertEqual(body["instructions"], "sys")
        self.assertIn("deepseek_web_search", [tool["type"] for tool in body["tools"]])


class ParseTests(unittest.TestCase):
    def test_parse_chat_server_calls_and_citations(self):
        provider = deepseek()
        reply = provider._parse_chat({
            "choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": "答案",
                "reasoning_content": "想过",
                "server_tool_calls": [{"index": 0, "reasoning_content": "",
                                       "calls": [{"index": 0, "id": "s1",
                                                  "type": "deepseek_read_url",
                                                  "kind": "read_link",
                                                  "action": {"type": "read_link",
                                                             "url": "https://x"},
                                                  "status": "completed",
                                                  "page": {"url": "https://x", "title": "X"},
                                                  "signature": "sig"}]}],
                "annotations": [{"type": "url_citation", "url_citation": {
                    "url": "https://x", "title": "X", "start_index": 0, "end_index": 2}}],
                "title": "标题",
            }}],
            "usage": {"total_tokens": 3},
        })
        self.assertEqual(reply.text, "答案")
        self.assertEqual(reply.reasoning_content, "想过")
        self.assertEqual(reply.server_tool_calls[0]["signature"], "sig")
        self.assertEqual(reply.citations[0]["url"], "https://x")
        self.assertEqual(reply.title, "标题")
        self.assertEqual(reply.raw_assistant["server_tool_calls"][0]["calls"][0]["signature"],
                         "sig")

    def test_parse_messages_blocks(self):
        provider = deepseek(style="messages")
        reply = provider._parse_messages({
            "id": "m", "model": "deepseek-flash", "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "考虑"},
                {"type": "server_tool_use", "id": "s1", "name": "deepseek_web_search",
                 "input": {"action": "search", "queries": ["q"]}, "kind": "search"},
                {"type": "web_search_tool_result", "tool_use_id": "s1",
                 "content": [{"type": "web_search_result", "url": "https://x",
                              "title": "X"}], "kind": "search"},
                {"type": "text", "text": "回答",
                 "citations": [{"type": "web_search_result_location", "url": "https://x",
                                "title": "X", "cited_text": "回答"}]},
            ],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })
        self.assertEqual(reply.text, "回答")
        self.assertEqual(reply.reasoning_content, "考虑")
        self.assertEqual(reply.server_tool_calls[0]["sources"][0]["url"], "https://x")
        self.assertEqual(reply.citations[0]["url"], "https://x")
        self.assertTrue(reply.raw_assistant["_messages_content"])

    def test_parse_responses_items(self):
        provider = deepseek(style="responses")
        reply = provider._parse_responses({
            "status": "completed",
            "output": [
                {"type": "function_call", "call_id": "c1", "name": "f",
                 "arguments": "{\"a\":1}"},
                {"type": "web_search_call", "id": "s1", "status": "completed",
                 "kind": "search", "action": {"type": "search", "queries": ["q"],
                                              "sources": [{"url": "https://x"}]}},
                {"type": "message", "content": [{"type": "output_text", "text": "答案",
                                                 "annotations": [{"type": "url_citation",
                                                                  "url_citation": {
                                                                      "url": "https://x",
                                                                      "title": "X"}}]}]},
            ],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })
        self.assertEqual(reply.text, "答案")
        self.assertEqual(reply.tool_calls[0].arguments, {"a": 1})
        self.assertEqual(reply.server_tool_calls[0]["sources"][0]["url"], "https://x")
        self.assertEqual(reply.citations[0]["url"], "https://x")
        self.assertIn("_output_items", reply.raw_assistant)

    def test_responses_input_preserves_output_items(self):
        provider = deepseek(style="responses")
        items = [{"type": "message", "role": "assistant", "content": []}]
        converted = provider._responses_input([
            {"role": "assistant", "content": "old", "_output_items": items},
            {"role": "tool", "tool_call_id": "c1", "content": "{}"},
        ])
        self.assertEqual(converted[0], items[0])
        self.assertEqual(converted[1]["type"], "function_call_output")
        self.assertEqual(converted[1]["call_id"], "c1")

    def test_messages_tool_results_grouped(self):
        provider = deepseek(style="messages")
        converted = provider._messages_messages([
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{}"}},
                            {"id": "c2", "function": {"name": "g", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "a"},
            {"role": "tool", "tool_call_id": "c2", "content": "b"},
        ])
        self.assertEqual(converted[0]["role"], "assistant")
        self.assertEqual(len(converted[0]["content"]), 2)
        self.assertEqual(converted[1]["role"], "user")
        self.assertEqual([block["tool_use_id"] for block in converted[1]["content"]],
                         ["c1", "c2"])


if __name__ == "__main__":
    unittest.main()
