"""OpenAI-compatible Chat Completions / Responses / Anthropic Messages client.

The provider is transport-only: it builds a request, parses the response and
returns a normalized ``ModelReply``.  Tool execution belongs to L3, which keeps
model vendors replaceable.
"""
from __future__ import annotations

import json
import os
from typing import Any, Iterable, Mapping

from .. import transport
from ..protocol import new_id
from .base import (
    ModelReply, ModelRequest, ProviderCapabilities, ProviderError, ToolCall,
    extract_text, parse_arguments,
)


def _bool(value, default=False) -> bool:
    if value is None:
        return default
    return bool(value)


class OpenAICompatibleProvider:
    name = "openai-compatible"

    def __init__(self, *, base_url: str, api_key: str = "", model: str,
                 style: str = "chat", timeout: int = 120, kind: str = "openai",
                 extensions: Mapping[str, Any] | None = None):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip()
        self.style = (style or "chat").strip().lower()
        self.timeout = max(10, min(600, int(timeout or 120)))
        self.kind = kind
        self.extensions = dict(extensions or {})

    # -- endpoints -------------------------------------------------------
    def _root(self) -> str:
        base = self.base_url
        for suffix in ("/chat/completions", "/responses", "/anthropic/v1/messages"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
        if base.endswith("/anthropic"):
            base = base[: -len("/anthropic")]
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        return base.rstrip("/")

    def chat_endpoint(self) -> str:
        base = self.base_url
        if base.endswith("/chat/completions"):
            return base
        if base.endswith("/anthropic"):
            base = base[: -len("/anthropic")]
        if base.endswith("/responses") or base.endswith("/anthropic/v1/messages"):
            base = self._root()
        if base.endswith("/v1"):
            return base + "/chat/completions"
        return self._root() + "/chat/completions"

    def responses_endpoint(self) -> str:
        base = self.base_url
        if base.endswith("/responses"):
            return base
        if self.kind == "deepseek":
            return self._root() + "/responses"
        if base.endswith("/v1"):
            return base + "/responses"
        return self._root() + "/responses"

    def messages_endpoint(self) -> str:
        base = self.base_url
        if base.endswith("/anthropic/v1/messages"):
            return base
        return self._root() + "/anthropic/v1/messages"

    def endpoint(self) -> str:
        if self.style == "responses":
            return self.responses_endpoint()
        if self.style == "messages":
            return self.messages_endpoint()
        return self.chat_endpoint()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.style == "messages":
            if self.api_key:
                headers["x-api-key"] = self.api_key
                headers["Authorization"] = "Bearer " + self.api_key
            headers["anthropic-version"] = "2023-06-01"
        elif self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        return headers

    def bind_model(self, model: str):
        """Return a provider bound to ``model`` without mutating this one."""
        model = str(model or "").strip()
        if not model or model == self.model:
            return self
        if self.kind == "deepseek":
            from .deepseek import DeepSeekProvider
            return DeepSeekProvider(
                base_url=self.base_url, api_key=self.api_key, model=model,
                style=self.style, timeout=self.timeout,
                extensions=self.extensions)
        return type(self)(
            base_url=self.base_url, api_key=self.api_key, model=model,
            style=self.style, timeout=self.timeout, kind=self.kind,
            extensions=self.extensions)

    # -- public API ------------------------------------------------------
    def capabilities(self) -> ProviderCapabilities:
        styles = ["chat"]
        if self.kind in ("deepseek", "openai"):
            styles.append("responses")
        if self.kind == "deepseek":
            styles.append("messages")
        caps = ProviderCapabilities(
            styles=styles, tool_calling=True,
            vision=self.kind in ("deepseek", "openai"),
            reasoning=self.kind in ("deepseek", "openai"),
            responses_previous_id=self.kind == "openai",
        )
        if self.kind == "deepseek":
            caps.server_tools = ["deepseek_web_search", "deepseek_read_url"]
            caps.files = True
            caps.ocr = True
            caps.asr = True
            caps.tts = True
        return caps

    def complete(self, request: ModelRequest) -> ModelReply:
        style = (request.style or self.style or "chat").lower()
        model = str(request.model or self.model).strip()
        if not model:
            raise ProviderError("请先在设置中填写模型名称")
        if not self.api_key and not any(token in self.base_url for token in
                                        ("127.0.0.1", "localhost", "[::1]")):
            raise ProviderError("请先在设置中填写 API Key")
        if style == "responses":
            body = self._responses_body(request)
        elif style == "messages":
            body = self._messages_body(request)
        else:
            style = "chat"
            body = self._chat_body(request)
        try:
            payload = transport.post_json(self.endpoint(), body, headers=self._headers(),
                                          timeout=self.timeout)
        except transport.TransportError as error:
            detail = (error.detail or "").strip()
            message = f"上游 HTTP {error.status}" if error.status else str(error)
            if detail:
                message += "：" + detail[:800]
            raise ProviderError(message, status=error.status, body=detail,
                                retryable=error.retryable) from error
        if not isinstance(payload, dict):
            raise ProviderError("上游返回的不是 JSON 对象")
        if payload.get("error"):
            err = payload["error"]
            message = err.get("message") if isinstance(err, dict) else str(err)
            raise ProviderError(str(message or "上游返回错误"),
                                status=int(payload.get("status") or 0),
                                body=json.dumps(payload, ensure_ascii=False)[:800])
        if style == "responses":
            reply = self._parse_responses(payload)
        elif style == "messages":
            reply = self._parse_messages(payload)
        else:
            reply = self._parse_chat(payload)
        reply.style = style
        reply.model = model
        return reply

    def stream(self, request: ModelRequest):
        """Yield SSE deltas and a final ``done`` event carrying ModelReply."""
        style = (request.style or self.style or "chat").lower()
        if style == "responses":
            yield from self._stream_responses(request)
            return
        if style == "messages":
            yield from self._stream_messages(request)
            return
        if style != "chat":
            yield {"type": "done", "reply": self.complete(request)}
            return
        model = str(request.model or self.model).strip()
        if not model:
            raise ProviderError("请先在设置中填写模型名称")
        if not self.api_key and not any(token in self.base_url for token in
                                        ("127.0.0.1", "localhost", "[::1]")):
            raise ProviderError("请先在设置中填写 API Key")
        body = self._chat_body(request)
        body["stream"] = True
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_parts: dict[int, dict[str, str]] = {}
        finish_reason = ""
        usage: dict[str, Any] = {}
        raw_last: dict[str, Any] = {}
        try:
            for line in transport.stream_lines(
                    self.endpoint(), body, headers=self._headers(),
                    timeout=self.timeout):
                line = line.strip()
                if not line:
                    continue
                data = line[5:].strip() if line.startswith("data:") else line
                if data == "[DONE]":
                    break
                try:
                    payload = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(payload, dict):
                    continue
                raw_last = payload
                if payload.get("error"):
                    error = payload["error"]
                    message = error.get("message") if isinstance(error, dict) else str(error)
                    raise ProviderError(str(message or "stream error"),
                                        body=json.dumps(payload, ensure_ascii=False)[:800])
                usage = payload.get("usage") or usage
                choices = payload.get("choices") or []
                if not choices or not isinstance(choices[0], dict):
                    continue
                choice = choices[0]
                finish_reason = str(choice.get("finish_reason") or finish_reason)
                delta = choice.get("delta") or choice.get("message") or {}
                if not isinstance(delta, dict):
                    continue
                text = extract_text(delta.get("content"))
                if text:
                    text_parts.append(text)
                    yield {"type": "delta", "text": text}
                reasoning = str(delta.get("reasoning_content") or "")
                if reasoning:
                    reasoning_parts.append(reasoning)
                    yield {"type": "reasoning", "text": reasoning}
                for raw in delta.get("tool_calls") or []:
                    if not isinstance(raw, dict):
                        continue
                    index = int(raw.get("index") or 0)
                    part = tool_parts.setdefault(index, {
                        "id": "", "name": "", "arguments": ""})
                    if raw.get("id"):
                        part["id"] = str(raw["id"])
                    function = raw.get("function") or {}
                    if not isinstance(function, dict):
                        continue
                    if function.get("name"):
                        part["name"] = str(function["name"])
                    argument = function.get("arguments")
                    if isinstance(argument, str):
                        part["arguments"] += argument
                    elif argument is not None:
                        part["arguments"] += json.dumps(argument, ensure_ascii=False)
                    yield {"type": "tool_delta", "index": index,
                           "id": part["id"], "name": part["name"],
                           "arguments": part["arguments"]}
        except transport.TransportError as error:
            raise ProviderError(str(error), status=error.status,
                                body=error.detail, retryable=error.retryable) from error
        calls = []
        for index in sorted(tool_parts):
            part = tool_parts[index]
            if not part["name"]:
                continue
            calls.append(ToolCall(
                id=part["id"] or new_id("call"),
                name=part["name"],
                arguments=parse_arguments(part["arguments"]),
                raw_arguments=part["arguments"]))
        text = "".join(text_parts).strip()
        reasoning = "".join(reasoning_parts)
        raw_assistant: dict[str, Any] = {
            "role": "assistant", "content": text or None,
            "reasoning_content": reasoning,
        }
        if calls:
            raw_assistant["tool_calls"] = [
                {"id": call.id, "type": "function",
                 "function": {"name": call.name,
                              "arguments": call.raw_arguments}}
                for call in calls]
        reply = ModelReply(
            text=text, reasoning_content=reasoning, tool_calls=calls,
            usage=usage, raw=raw_last, raw_assistant=raw_assistant,
            finish_reason=finish_reason, model=model, style="chat")
        yield {"type": "done", "reply": reply}

    @staticmethod
    def _sse_payloads(lines):
        for line in lines:
            line = line.strip()
            if not line or line.startswith("event:"):
                continue
            data = line[5:].strip() if line.startswith("data:") else line
            if not data or data == "[DONE]":
                if data == "[DONE]":
                    return
                continue
            try:
                payload = json.loads(data)
            except ValueError:
                continue
            if isinstance(payload, dict):
                yield payload

    def _stream_responses(self, request: ModelRequest):
        body = self._responses_body(request)
        body["stream"] = True
        text_parts: list[str] = []
        tool_parts: dict[str, dict[str, str]] = {}
        final: ModelReply | None = None
        try:
            for payload in self._sse_payloads(transport.stream_lines(
                    self.endpoint(), body, headers=self._headers(),
                    timeout=self.timeout)):
                kind = str(payload.get("type") or "")
                if kind == "response.output_text.delta":
                    text = str(payload.get("delta") or "")
                    if text:
                        text_parts.append(text)
                        yield {"type": "delta", "text": text}
                elif kind == "response.function_call_arguments.delta":
                    item_id = str(payload.get("item_id") or payload.get("output_index") or "")
                    delta = str(payload.get("delta") or "")
                    part = tool_parts.setdefault(item_id, {"arguments": ""})
                    part["arguments"] += delta
                    yield {"type": "tool_delta", "id": item_id,
                           "arguments": part["arguments"]}
                elif kind == "response.output_item.added":
                    item = payload.get("item") or {}
                    if isinstance(item, Mapping) and item.get("type") == "function_call":
                        item_id = str(item.get("id") or item.get("call_id") or "")
                        part = tool_parts.setdefault(item_id, {"arguments": ""})
                        part["name"] = str(item.get("name") or "")
                elif kind == "response.completed":
                    response = payload.get("response") or {}
                    if isinstance(response, Mapping):
                        final = self._parse_responses(dict(response))
                    break
                elif kind in ("response.failed", "error"):
                    raise ProviderError(str(payload.get("message") or "stream failed"),
                                        body=json.dumps(payload, ensure_ascii=False)[:800])
        except transport.TransportError as error:
            raise ProviderError(str(error), status=error.status,
                                body=error.detail, retryable=error.retryable) from error
        if final is None:
            text = "".join(text_parts).strip()
            if not text and not tool_parts:
                final = self.complete(request)
            else:
                calls = []
                for item_id, part in tool_parts.items():
                    if part.get("name"):
                        calls.append(ToolCall(
                            item_id or new_id("call"), part["name"],
                            parse_arguments(part.get("arguments") or ""),
                            part.get("arguments") or ""))
                final = ModelReply(
                    text=text, tool_calls=calls, style="responses",
                    model=str(request.model or self.model), raw_assistant={
                        "role": "assistant", "content": text or None})
        yield {"type": "done", "reply": final}

    def _stream_messages(self, request: ModelRequest):
        body = self._messages_body(request)
        body["stream"] = True
        blocks: dict[int, dict] = {}
        usage: dict[str, Any] = {}
        stop_reason = ""
        try:
            for payload in self._sse_payloads(transport.stream_lines(
                    self.endpoint(), body, headers=self._headers(),
                    timeout=self.timeout)):
                kind = str(payload.get("type") or "")
                if kind == "message_start":
                    message = payload.get("message") or {}
                    if isinstance(message, Mapping):
                        usage.update(message.get("usage") or {})
                elif kind == "content_block_start":
                    index = int(payload.get("index") or 0)
                    block = payload.get("content_block") or {}
                    if isinstance(block, Mapping):
                        blocks[index] = dict(block)
                        if block.get("type") == "text":
                            blocks[index]["text"] = ""
                        elif block.get("type") == "thinking":
                            blocks[index]["thinking"] = ""
                        elif block.get("type") == "tool_use":
                            blocks[index]["input"] = {}
                            blocks[index]["_arguments"] = ""
                elif kind == "content_block_delta":
                    index = int(payload.get("index") or 0)
                    block = blocks.setdefault(index, {})
                    delta = payload.get("delta") or {}
                    if not isinstance(delta, Mapping):
                        continue
                    if delta.get("type") == "text_delta":
                        text = str(delta.get("text") or "")
                        block["text"] = str(block.get("text") or "") + text
                        if text:
                            yield {"type": "delta", "text": text}
                    elif delta.get("type") == "thinking_delta":
                        text = str(delta.get("thinking") or "")
                        block["thinking"] = str(block.get("thinking") or "") + text
                        if text:
                            yield {"type": "reasoning", "text": text}
                    elif delta.get("type") == "input_json_delta":
                        partial = str(delta.get("partial_json") or "")
                        block["_arguments"] = str(block.get("_arguments") or "") + partial
                        yield {"type": "tool_delta", "index": index,
                               "id": str(block.get("id") or ""),
                               "name": str(block.get("name") or ""),
                               "arguments": block["_arguments"]}
                elif kind == "content_block_stop":
                    index = int(payload.get("index") or 0)
                    block = blocks.get(index) or {}
                    if block.get("type") == "tool_use":
                        block["input"] = parse_arguments(
                            block.pop("_arguments", ""))
                elif kind == "message_delta":
                    delta = payload.get("delta") or {}
                    if isinstance(delta, Mapping):
                        stop_reason = str(delta.get("stop_reason") or stop_reason)
                    usage.update(payload.get("usage") or {})
                elif kind == "message_stop":
                    break
                elif kind == "error":
                    error = payload.get("error") or payload
                    raise ProviderError(str(error)[:800],
                                        body=json.dumps(payload, ensure_ascii=False)[:800])
        except transport.TransportError as error:
            raise ProviderError(str(error), status=error.status,
                                body=error.detail, retryable=error.retryable) from error
        content = []
        for index in sorted(blocks):
            block = blocks[index]
            block.pop("_arguments", None)
            content.append(block)
        reply = self._parse_messages({
            "content": content, "stop_reason": stop_reason, "usage": usage})
        reply.style = "messages"
        reply.model = str(request.model or self.model)
        yield {"type": "done", "reply": reply}

    # -- Chat Completions ------------------------------------------------
    def _chat_body(self, request: ModelRequest) -> dict:
        tools = self._chat_tools(request.tools, request.options)
        body: dict[str, Any] = {
            "model": str(request.model or self.model),
            "messages": self._chat_messages(request.messages, request.system),
            "max_tokens": int(request.max_tokens or 2048),
            "temperature": float(request.temperature if request.temperature is not None else 0.3),
        }
        if tools:
            body["tools"] = tools
            if request.options.get("tool_choice"):
                body["tool_choice"] = request.options["tool_choice"]
            if request.options.get("parallel_tool_calls") is not None:
                body["parallel_tool_calls"] = request.options["parallel_tool_calls"]
        if self.kind == "deepseek":
            thinking = request.options.get("thinking", self.extensions.get("thinking", "auto"))
            if thinking in (True, "enabled", "auto"):
                body["thinking"] = {"type": "enabled"}
            elif thinking in (False, "disabled"):
                body["thinking"] = {"type": "disabled"}
            effort = request.options.get("reasoning_effort", self.extensions.get("reasoning_effort"))
            if effort:
                body["reasoning_effort"] = str(effort)
            extensions_allowed = self._app_extensions_allowed(
                request.options, bool(request.tools))
            if extensions_allowed and request.options.get(
                    "safety_check", self.extensions.get("safety_check")):
                level = request.options.get("safety_check", self.extensions.get("safety_check"))
                body["safety_check"] = {"level": level if level in ("low", "high") else "high"}
            if extensions_allowed and request.options.get("title", self.extensions.get("title")):
                body["title"] = {"enabled": True}
            reminder = request.options.get("latest_reminder")
            if reminder:
                body["messages"] = self._insert_reminder(body["messages"], str(reminder))
        body.update({k: v for k, v in (request.options.get("chat_body") or {}).items()})
        return body

    def _insert_reminder(self, messages: list[dict], reminder: str) -> list[dict]:
        if not reminder:
            return messages
        out = list(messages)
        insert_at = len(out)
        for index in range(len(out) - 1, -1, -1):
            if out[index].get("role") == "user":
                insert_at = index
                break
        out.insert(insert_at, {"role": "latest_reminder", "content": reminder})
        return out

    def _thinking_enabled(self, options: Mapping[str, Any]) -> bool:
        thinking = options.get("thinking", self.extensions.get("thinking", "auto"))
        return thinking not in (False, "disabled")

    def _app_extensions_allowed(self, options: Mapping[str, Any],
                                has_client_tools: bool) -> bool:
        """DeepSeek only permits client tools + app extensions in thinking mode."""
        return not (has_client_tools and not self._thinking_enabled(options))

    def _chat_tools(self, tools: Iterable[Mapping[str, Any]], options: Mapping[str, Any]) -> list[dict]:
        result = [dict(tool) for tool in tools]
        if self.kind == "deepseek":
            for tool in self._server_tool_declarations(options, has_client_tools=bool(result)):
                if tool not in result:
                    result.append(tool)
        return result

    def _server_tool_declarations(self, options: Mapping[str, Any],
                                  has_client_tools: bool = False) -> list[dict]:
        # DeepSeek currently only allows client tools together with server-side
        # web tools/safety/title in thinking mode.  If the user explicitly
        # disabled thinking, drop the server tools instead of failing the turn.
        if has_client_tools and not self._thinking_enabled(options):
            return []
        enabled = options.get("server_tools", self.extensions.get("server_tools", []))
        if isinstance(enabled, Mapping):
            enabled = [key for key, value in enabled.items() if value]
        declarations = []
        for name in enabled or []:
            if name in ("deepseek_web_search", "deepseek_read_url"):
                declarations.append({"type": name, "name": name})
        return declarations

    def _chat_messages(self, messages: Iterable[Mapping[str, Any]], system: str = "") -> list[dict]:
        result: list[dict] = []
        if system:
            result.append({"role": "system", "content": system})
        for message in messages:
            role = str(message.get("role") or "user")
            if role in ("system", "developer"):
                if not system:
                    result.append({"role": "system", "content": message.get("content", "")})
                continue
            item: dict[str, Any] = {"role": role}
            content = message.get("content")
            item["content"] = content if content is not None else ""
            if role == "assistant":
                if self.kind == "deepseek":
                    if message.get("reasoning_content"):
                        item["reasoning_content"] = message["reasoning_content"]
                    if message.get("server_tool_calls"):
                        item["server_tool_calls"] = message["server_tool_calls"]
                    if message.get("annotations"):
                        item["annotations"] = message["annotations"]
                if message.get("tool_calls"):
                    item["tool_calls"] = message["tool_calls"]
            if role == "tool":
                if message.get("tool_call_id"):
                    item["tool_call_id"] = message["tool_call_id"]
                if message.get("name"):
                    item["name"] = message["name"]
            result.append(item)
        return result

    def _parse_chat(self, payload: dict) -> ModelReply:
        choices = payload.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise ProviderError("上游没有返回对话内容",
                                body=json.dumps(payload, ensure_ascii=False)[:800])
        choice = choices[0]
        message = choice.get("message") or {}
        text = extract_text(message.get("content"))
        reasoning = str(message.get("reasoning_content") or "")
        calls: list[ToolCall] = []
        for raw in message.get("tool_calls") or []:
            function = raw.get("function") or {}
            arguments = function.get("arguments")
            calls.append(ToolCall(
                id=str(raw.get("id") or new_id("call")),
                name=str(function.get("name") or ""),
                arguments=parse_arguments(arguments),
                raw_arguments=(json.dumps(arguments, ensure_ascii=False)
                               if isinstance(arguments, dict) else str(arguments or "")),
            ))
        server_calls = self._flatten_chat_server_calls(message.get("server_tool_calls") or [])
        citations = self._chat_citations(message.get("annotations") or [])
        raw_assistant: dict[str, Any] = {"role": "assistant", "content": message.get("content")}
        for key in ("reasoning_content", "server_tool_calls", "annotations", "refusal"):
            if message.get(key) is not None:
                raw_assistant[key] = message[key]
        if message.get("tool_calls"):
            raw_assistant["tool_calls"] = message["tool_calls"]
        finish = str(choice.get("finish_reason") or "")
        return ModelReply(
            text=text, reasoning_content=reasoning, tool_calls=calls,
            usage=payload.get("usage") or {}, raw=payload,
            raw_assistant=raw_assistant, finish_reason=finish,
            server_tool_calls=server_calls, citations=citations,
            annotations=list(message.get("annotations") or []),
            refused=finish == "content_filter" or bool(message.get("refusal")),
            title=str(message.get("title") or ""),
        )

    @staticmethod
    def _flatten_chat_server_calls(steps: Iterable[Mapping[str, Any]]) -> list[dict]:
        out: list[dict] = []
        for step in steps:
            for call in step.get("calls") or []:
                out.append({
                    "id": call.get("id", ""),
                    "type": call.get("type", ""),
                    "kind": call.get("kind", ""),
                    "action": call.get("action") or {},
                    "status": call.get("status", ""),
                    "sources": call.get("sources") or [],
                    "page": call.get("page") or {},
                    "signature": call.get("signature", ""),
                    "error": call.get("error") or {},
                    "step_index": step.get("index", 0),
                    "step_reasoning": step.get("reasoning_content", ""),
                })
        return out

    @staticmethod
    def _chat_citations(annotations: Iterable[Mapping[str, Any]]) -> list[dict]:
        out = []
        for item in annotations:
            if item.get("type") != "url_citation":
                continue
            citation = item.get("url_citation") or {}
            out.append({"url": citation.get("url", ""), "title": citation.get("title", ""),
                        "snippet": "", "cited_text": "",
                        "start_index": citation.get("start_index"),
                        "end_index": citation.get("end_index")})
        return out

    # -- Responses -------------------------------------------------------
    def _responses_body(self, request: ModelRequest) -> dict:
        body: dict[str, Any] = {
            "model": str(request.model or self.model),
            "input": self._responses_input(request.messages, request.system),
            "max_output_tokens": int(request.max_tokens or 2048),
        }
        tools = self._responses_tools(request.tools, request.options)
        if tools:
            body["tools"] = tools
            if request.options.get("tool_choice"):
                body["tool_choice"] = request.options["tool_choice"]
        if request.system:
            body["instructions"] = request.system
        if self.kind == "deepseek":
            thinking = request.options.get("thinking", self.extensions.get("thinking", "auto"))
            if thinking in (False, "disabled"):
                body["reasoning"] = {"effort": "none"}
            else:
                effort = request.options.get("reasoning_effort", self.extensions.get("reasoning_effort"))
                if effort:
                    body["reasoning"] = {"effort": str(effort)}
            extensions_allowed = self._app_extensions_allowed(
                request.options, bool(request.tools))
            safety = request.options.get("safety_check", self.extensions.get("safety_check"))
            if extensions_allowed and safety:
                body["safety_check"] = {"level": safety if safety in ("low", "high") else "high"}
            if extensions_allowed and request.options.get("title", self.extensions.get("title")):
                body["title"] = {"enabled": True}
        body.update({k: v for k, v in (request.options.get("responses_body") or {}).items()})
        return body

    def _responses_tools(self, tools: Iterable[Mapping[str, Any]],
                         options: Mapping[str, Any]) -> list[dict]:
        result = []
        for tool in tools:
            function = tool.get("function") if isinstance(tool, Mapping) else None
            if isinstance(function, Mapping):
                result.append({"type": "function", "name": function.get("name", ""),
                               "description": function.get("description", ""),
                               "parameters": function.get("parameters") or {}})
        if self.kind == "deepseek":
            for declaration in self._server_tool_declarations(options, has_client_tools=bool(result)):
                result.append({"type": declaration["type"]})
        return result

    def _responses_input(self, messages: Iterable[Mapping[str, Any]], system: str = "") -> list[dict]:
        out: list[dict] = []
        for message in messages:
            role = str(message.get("role") or "user")
            if role in ("system", "developer"):
                continue
            output_items = message.get("_output_items")
            if output_items:
                out.extend(output_items)
                continue
            if role == "tool":
                out.append({"type": "function_call_output",
                            "call_id": message.get("tool_call_id", ""),
                            "output": str(message.get("content") or "")})
                continue
            content = message.get("content")
            if isinstance(content, list):
                converted = []
                for part in content:
                    if not isinstance(part, Mapping):
                        continue
                    if part.get("type") in ("text", "input_text", "output_text"):
                        converted.append({"type": "input_text", "text": part.get("text", "")})
                    elif part.get("type") == "image_url":
                        image = part.get("image_url") or {}
                        converted.append({"type": "input_image",
                                          "image_url": image.get("url", ""),
                                          "detail": image.get("detail", "auto")})
                    elif part.get("type") == "input_image":
                        converted.append(dict(part))
                out.append({"role": role, "content": converted})
            else:
                out.append({"role": role, "content": str(content or "")})
        return out

    def _parse_responses(self, payload: dict) -> ModelReply:
        output = payload.get("output") or []
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        calls: list[ToolCall] = []
        server_calls: list[dict] = []
        citations: list[dict] = []
        refused = False
        for item in output:
            if not isinstance(item, Mapping):
                continue
            item_type = item.get("type")
            if item_type == "function_call":
                calls.append(ToolCall(
                    id=str(item.get("call_id") or item.get("id") or new_id("call")),
                    name=str(item.get("name") or ""),
                    arguments=parse_arguments(item.get("arguments")),
                    raw_arguments=(json.dumps(item["arguments"], ensure_ascii=False)
                                   if isinstance(item.get("arguments"), dict)
                                   else str(item.get("arguments") or "")),
                ))
            elif item_type in ("web_search_call", "web_fetch_call"):
                server_calls.append({
                    "id": item.get("id", ""), "type": item_type,
                    "kind": item.get("kind", ""), "action": item.get("action") or {},
                    "status": item.get("status", ""),
                    "sources": (item.get("action") or {}).get("sources") or [],
                    "page": item.get("page") or {}, "signature": item.get("signature", ""),
                    "error": item.get("error") or {},
                })
            elif item_type == "reasoning":
                for part in item.get("content") or []:
                    if isinstance(part, Mapping) and part.get("type") == "reasoning_text":
                        reasoning_parts.append(str(part.get("text") or ""))
            elif item_type == "message":
                for part in item.get("content") or []:
                    if not isinstance(part, Mapping):
                        continue
                    if part.get("type") == "refusal":
                        refused = True
                    if part.get("type") in ("output_text", "text"):
                        text_parts.append(str(part.get("text") or ""))
                        for annotation in part.get("annotations") or []:
                            if annotation.get("type") == "url_citation":
                                citation = annotation.get("url_citation") or {}
                                citations.append({"url": citation.get("url", ""),
                                                  "title": citation.get("title", ""),
                                                  "snippet": "", "cited_text": "",
                                                  "start_index": citation.get("start_index"),
                                                  "end_index": citation.get("end_index")})
        status = str(payload.get("status") or "")
        if status in ("failed", "incomplete") and (payload.get("error") or
                                                   (payload.get("incomplete_details") or {}).get("reason") == "content_filter"):
            refused = True
        text = "".join(text_parts).strip() or str(payload.get("output_text") or "").strip()
        return ModelReply(
            text=text, reasoning_content="".join(reasoning_parts), tool_calls=calls,
            usage=payload.get("usage") or {}, raw=payload,
            raw_assistant={"role": "assistant", "content": text, "_output_items": output,
                           "_provider": "responses"},
            finish_reason=str((payload.get("incomplete_details") or {}).get("reason") or status),
            server_tool_calls=server_calls, citations=citations, refused=refused,
            title=str(payload.get("title") or ""),
        )

    # -- Anthropic Messages ---------------------------------------------
    def _messages_body(self, request: ModelRequest) -> dict:
        body: dict[str, Any] = {
            "model": str(request.model or self.model),
            "max_tokens": int(request.max_tokens or 2048),
            "messages": self._messages_messages(request.messages, request.system),
            "stream": False,
        }
        if request.system:
            body["system"] = request.system
        if request.temperature is not None:
            body["temperature"] = float(request.temperature)
        tools = self._messages_tools(request.tools, request.options)
        if tools:
            body["tools"] = tools
            if request.options.get("tool_choice"):
                body["tool_choice"] = request.options["tool_choice"]
        if self.kind == "deepseek":
            thinking = request.options.get("thinking", self.extensions.get("thinking", "auto"))
            if thinking in (False, "disabled"):
                body["thinking"] = {"type": "disabled"}
            else:
                body["thinking"] = {"type": "enabled"}
                effort = request.options.get("reasoning_effort", self.extensions.get("reasoning_effort"))
                if effort:
                    body["output_config"] = {"effort": str(effort)}
            extensions_allowed = self._app_extensions_allowed(
                request.options, bool(request.tools))
            safety = request.options.get("safety_check", self.extensions.get("safety_check"))
            if extensions_allowed and safety:
                body["safety_check"] = {"level": safety if safety in ("low", "high") else "high"}
            if extensions_allowed and request.options.get("title", self.extensions.get("title")):
                body["title"] = {"enabled": True}
        body.update({k: v for k, v in (request.options.get("messages_body") or {}).items()})
        return body

    def _messages_tools(self, tools: Iterable[Mapping[str, Any]],
                        options: Mapping[str, Any]) -> list[dict]:
        result = []
        for tool in tools:
            function = tool.get("function") if isinstance(tool, Mapping) else None
            if isinstance(function, Mapping):
                result.append({"name": function.get("name", ""),
                               "description": function.get("description", ""),
                               "input_schema": function.get("parameters") or {}})
        if self.kind == "deepseek":
            for declaration in self._server_tool_declarations(options, has_client_tools=bool(result)):
                result.append({"type": declaration["type"], "name": declaration["name"]})
        return result

    def _messages_messages(self, messages: Iterable[Mapping[str, Any]], system: str = "") -> list[dict]:
        out: list[dict] = []
        pending_tool_results: list[dict] = []

        def flush_tools() -> None:
            nonlocal pending_tool_results
            if pending_tool_results:
                out.append({"role": "user", "content": pending_tool_results})
                pending_tool_results = []

        for message in messages:
            role = str(message.get("role") or "user")
            if role in ("system", "developer"):
                continue
            if role == "tool":
                content = message.get("content")
                pending_tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": message.get("tool_call_id", ""),
                    "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
                })
                continue
            flush_tools()
            if role == "assistant":
                raw_content = message.get("_messages_content")
                if isinstance(raw_content, list):
                    out.append({"role": "assistant", "content": raw_content})
                    continue
                blocks: list[dict] = []
                content = message.get("content")
                if isinstance(content, str) and content:
                    blocks.append({"type": "text", "text": content})
                for call in message.get("tool_calls") or []:
                    function = call.get("function") or {}
                    blocks.append({"type": "tool_use", "id": call.get("id", ""),
                                   "name": function.get("name", ""),
                                   "input": parse_arguments(function.get("arguments"))})
                out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
                continue
            content = message.get("content")
            if isinstance(content, str):
                blocks = [{"type": "text", "text": content}] if content else [{"type": "text", "text": ""}]
            elif isinstance(content, list):
                blocks = []
                for part in content:
                    if not isinstance(part, Mapping):
                        continue
                    part_type = part.get("type")
                    if part_type in ("text", "input_text"):
                        blocks.append({"type": "text", "text": part.get("text", "")})
                    elif part_type == "image_url":
                        image = part.get("image_url") or {}
                        url = str(image.get("url") or "")
                        if url.startswith("data:") and ";base64," in url:
                            header, data = url.split(",", 1)
                            mime = header[5:].split(";")[0] or "image/png"
                            blocks.append({"type": "image", "source": {
                                "type": "base64", "media_type": mime, "data": data}})
                        else:
                            blocks.append({"type": "image", "source": {"type": "url", "url": url}})
                    elif part_type == "input_image":
                        blocks.append({"type": "image", "source": {
                            "type": "base64" if str(part.get("image_url", "")).startswith("data:")
                            else "url",
                            "url": part.get("image_url", "")}})
                blocks = blocks or [{"type": "text", "text": ""}]
            else:
                blocks = [{"type": "text", "text": str(content or "")}]
            out.append({"role": "user", "content": blocks})
        flush_tools()
        return out

    def _parse_messages(self, payload: dict) -> ModelReply:
        blocks = payload.get("content") or []
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        calls: list[ToolCall] = []
        citations: list[dict] = []
        server_calls: list[dict] = []
        server_by_id: dict[str, dict] = {}
        for block in blocks:
            if not isinstance(block, Mapping):
                continue
            block_type = block.get("type")
            if block_type == "text":
                text_parts.append(str(block.get("text") or ""))
                for citation in block.get("citations") or []:
                    if citation.get("type") == "web_search_result_location":
                        citations.append({"url": citation.get("url", ""),
                                          "title": citation.get("title", ""),
                                          "snippet": "", "cited_text": citation.get("cited_text", "")})
            elif block_type == "thinking":
                thinking_parts.append(str(block.get("thinking") or ""))
            elif block_type == "tool_use":
                calls.append(ToolCall(id=str(block.get("id") or new_id("call")),
                                      name=str(block.get("name") or ""),
                                      arguments=block.get("input") if isinstance(block.get("input"), dict)
                                      else {}))
            elif block_type == "server_tool_use":
                action = block.get("input") or {}
                entry = {"id": block.get("id", ""), "type": block.get("name", ""),
                         "kind": block.get("kind", ""), "action": action,
                         "status": "completed", "sources": [], "page": {},
                         "signature": "", "error": {}}
                server_calls.append(entry)
                server_by_id[entry["id"]] = entry
            elif block_type in ("web_search_tool_result", "web_fetch_tool_result"):
                entry = server_by_id.get(str(block.get("tool_use_id") or ""))
                if entry is None:
                    entry = {"id": block.get("tool_use_id", ""), "type": block_type,
                             "kind": block.get("kind", ""), "action": {}, "status": "completed",
                             "sources": [], "page": {}, "signature": "", "error": {}}
                    server_calls.append(entry)
                content = block.get("content")
                if isinstance(content, list):
                    entry["sources"] = content
                elif isinstance(content, Mapping):
                    if content.get("type") == "web_fetch_result":
                        entry["page"] = {"url": content.get("url", ""),
                                         "title": (content.get("content") or {}).get("title", "")
                                         if isinstance(content.get("content"), Mapping) else "",
                                         "published_at": content.get("published_at")}
                        entry["signature"] = block.get("signature", "")
                    elif content.get("type", "").endswith("_error"):
                        entry["error"] = content
        stop_reason = str(payload.get("stop_reason") or "")
        usage = payload.get("usage") or {}
        return ModelReply(
            text="".join(text_parts).strip(), reasoning_content="".join(thinking_parts),
            tool_calls=calls, usage=usage, raw=payload,
            raw_assistant={"role": "assistant", "content": blocks,
                           "_messages_content": blocks, "_provider": "messages"},
            finish_reason=stop_reason, server_tool_calls=server_calls,
            citations=citations, refused=stop_reason == "refusal",
            title=str(payload.get("title") or ""),
        )
