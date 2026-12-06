from __future__ import annotations

import json
import unittest
from unittest import mock

from aif.cognitive.base import ModelReply, ModelRequest, ProviderError
from aif.cognitive.openai_compat import OpenAICompatibleProvider
from aif.cognitive.router import ModelRouter
from aif import transport


class StreamingTests(unittest.TestCase):
    def test_openai_chat_stream_aggregates_text_and_tools(self):
        lines = [
            'data: ' + json.dumps({"choices": [{"delta": {"content": "Hel"}}]}),
            'data: ' + json.dumps({"choices": [{"delta": {"content": "lo"}}]}),
            'data: ' + json.dumps({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "c1",
                "function": {"name": "echo", "arguments": "{\"x\":"}}]}}]}),
            'data: ' + json.dumps({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "function": {"arguments": "1}"}}]}}]}),
            'data: [DONE]',
        ]
        provider = OpenAICompatibleProvider(
            base_url="http://127.0.0.1:1/v1", model="test", api_key="")
        with mock.patch.object(transport, "stream_lines",
                               return_value=iter(lines)):
            events = list(provider.stream(ModelRequest(messages=[])))
        text = "".join(item.get("text", "") for item in events
                       if item["type"] == "delta")
        self.assertEqual(text, "Hello")
        done = events[-1]
        self.assertEqual(done["type"], "done")
        self.assertEqual(done["reply"].text, "Hello")
        self.assertEqual(done["reply"].tool_calls[0].name, "echo")
        self.assertEqual(done["reply"].tool_calls[0].arguments, {"x": 1})

    def test_responses_stream_yields_deltas(self):
        events = [
            {"type": "response.output_text.delta", "delta": "Hi "},
            {"type": "response.completed", "response": {
                "id": "resp_1", "status": "completed",
                "output": [{"type": "message", "content": [
                    {"type": "output_text", "text": "Hi there"}]}],
                "usage": {"input_tokens": 10, "output_tokens": 2}}},
        ]
        lines = ["data: " + json.dumps(item) for item in events]
        provider = OpenAICompatibleProvider(
            base_url="http://127.0.0.1:1/v1", model="test", api_key="")
        with mock.patch.object(transport, "stream_lines",
                               return_value=iter(lines)):
            stream = list(provider.stream(ModelRequest(
                messages=[], style="responses")))
        self.assertEqual([item["text"] for item in stream
                          if item["type"] == "delta"], ["Hi "])
        self.assertEqual(stream[-1]["reply"].text, "Hi there")

    def test_anthropic_stream_builds_tool_use(self):
        events = [
            {"type": "message_start", "message": {
                "usage": {"input_tokens": 8}}},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "Hello"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1,
             "content_block": {"type": "tool_use", "id": "toolu_1",
                               "name": "echo", "input": {}}},
            {"type": "content_block_delta", "index": 1,
             "delta": {"type": "input_json_delta",
                       "partial_json": "{\"x\":1}"}},
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta",
             "delta": {"stop_reason": "tool_use"},
             "usage": {"output_tokens": 4}},
            {"type": "message_stop"},
        ]
        lines = ["data: " + json.dumps(item) for item in events]
        provider = OpenAICompatibleProvider(
            base_url="http://127.0.0.1:1/v1", model="test", api_key="")
        with mock.patch.object(transport, "stream_lines",
                               return_value=iter(lines)):
            stream = list(provider.stream(ModelRequest(
                messages=[], style="messages")))
        reply = stream[-1]["reply"]
        self.assertEqual(reply.text, "Hello")
        self.assertEqual(reply.tool_calls[0].name, "echo")
        self.assertEqual(reply.tool_calls[0].arguments, {"x": 1})
        self.assertEqual(reply.usage.get("input_tokens"), 8)

    def test_request_model_overrides_provider_default(self):
        provider = OpenAICompatibleProvider(
            base_url="http://127.0.0.1:1/v1", model="default", api_key="")
        body = provider._chat_body(ModelRequest(
            messages=[], model="special-model"))
        self.assertEqual(body["model"], "special-model")

    def test_router_stream_falls_back_before_first_event(self):
        class Bad:
            def complete(self, request):
                raise ProviderError("down", status=503, retryable=True)
            def stream(self, request):
                raise ProviderError("down", status=503, retryable=True)
            def capabilities(self):
                return type("C", (), {"to_dict": lambda self: {}})()

        class Good:
            def complete(self, request):
                return ModelReply(text="ok")
            def stream(self, request):
                yield {"type": "delta", "text": "o"}
                yield {"type": "done", "reply": ModelReply(text="ok")}
            def capabilities(self):
                return type("C", (), {"to_dict": lambda self: {}})()

        router = ModelRouter(failure_threshold=5, clock=lambda: 0.0)
        router.add("bad", Bad(), primary=True)
        router.add("good", Good())
        events = list(router.stream(ModelRequest(messages=[])))
        self.assertEqual(events[0], {"type": "delta", "text": "o"})
        self.assertEqual(events[-1]["reply"].text, "ok")


if __name__ == "__main__":
    unittest.main()
