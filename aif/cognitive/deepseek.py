"""DeepSeek provider: OpenAI / Responses / Anthropic Messages + 2026 app APIs.

Adds the DeepSeek-specific pieces that are not part of the generic OpenAI
contract:

* server-side tools ``deepseek_web_search`` / ``deepseek_read_url``
* ``safety_check``, ``title`` and ``latest_reminder`` extensions
* thinking / reasoning_effort, with reasoning_content passthrough
* Search, Fetch, OCR, ASR, TTS and Files APIs

The provider never executes a server-side tool and never fabricates a citation:
it preserves the returned blocks (including ``signature``) so the next turn can
send them back verbatim.
"""
from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path
from typing import Any, Mapping

from .. import transport
from ..protocol import new_id
from .base import ModelReply, ModelRequest, ProviderCapabilities, ProviderError
from .openai_compat import OpenAICompatibleProvider


class DeepSeekProvider(OpenAICompatibleProvider):
    name = "deepseek"

    def __init__(self, *, base_url: str = "https://api.deepseek.com", api_key: str = "",
                 model: str = "deepseek-flash", style: str = "chat", timeout: int = 120,
                 extensions: Mapping[str, Any] | None = None):
        super().__init__(base_url=base_url, api_key=api_key, model=model, style=style,
                         timeout=timeout, kind="deepseek", extensions=extensions)

    def capabilities(self) -> ProviderCapabilities:
        caps = super().capabilities()
        caps.styles = ["chat", "responses", "messages"]
        caps.server_tools = ["deepseek_web_search", "deepseek_read_url"]
        caps.files = True
        caps.ocr = True
        caps.asr = True
        caps.tts = True
        caps.responses_previous_id = False
        return caps

    # -- helpers ---------------------------------------------------------
    def _auth_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        return headers

    def _tool_root(self) -> str:
        return self._root()

    def _post_tool(self, path: str, body: Mapping[str, Any] | None = None,
                   *, timeout: int | None = None) -> Any:
        url = self._tool_root() + path
        try:
            if body is None:
                response = transport.request("POST", url, headers=self._auth_headers(),
                                             timeout=timeout or self.timeout)
            else:
                response = transport.request("POST", url, headers=self._auth_headers(),
                                             json_body=dict(body), timeout=timeout or self.timeout)
        except transport.TransportError as error:
            raise self._provider_error(error) from error
        if response.status >= 400:
            raise ProviderError(f"DeepSeek API HTTP {response.status}",
                                status=response.status,
                                body=response.body[:800].decode("utf-8", "replace"))
        try:
            return response.json()
        except transport.TransportError as error:
            raise ProviderError("DeepSeek API 返回的不是 JSON", body=str(error)) from error

    @staticmethod
    def _provider_error(error: transport.TransportError) -> ProviderError:
        message = f"DeepSeek API HTTP {error.status}" if error.status else str(error)
        if error.detail:
            message += "：" + error.detail[:800]
        return ProviderError(message, status=error.status, body=error.detail,
                             retryable=error.retryable)

    # -- Search / Fetch --------------------------------------------------
    def search(self, query: str, *, count: int = 10, need_content: bool = False,
               ori_question: str = "", localization: str = "") -> dict:
        if not (query or "").strip():
            raise ProviderError("搜索词不能为空")
        body = {
            "query": str(query)[:128],
            "count": max(1, min(50, int(count or 10))),
            "need_content": bool(need_content),
        }
        if ori_question:
            body["ori_question"] = str(ori_question)[:128]
        if localization:
            body["localization"] = str(localization)
        payload = self._post_tool("/v1/tools/search", body, timeout=max(30, self.timeout))
        results = payload.get("results") if isinstance(payload, dict) else None
        return {"ok": True, "results": results or [], "raw": payload}

    def fetch(self, url: str) -> dict:
        url = str(url or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ProviderError("只支持 http(s) URL")
        payload = self._post_tool("/v1/tools/fetch", {"url": url},
                                  timeout=max(30, self.timeout))
        if not isinstance(payload, dict):
            raise ProviderError("Fetch 返回格式不正确")
        return {"ok": True, "title": payload.get("title", ""),
                "content": payload.get("content", ""), "raw": payload}

    # -- OCR / ASR / TTS -------------------------------------------------
    def ocr(self, path: str, *, purpose: str = "text_recognition",
            timeout: int | None = None) -> dict:
        purpose = purpose if purpose in ("text_recognition", "rich_layout_recognition") \
            else "text_recognition"
        file = transport.MultipartFile("file", path)
        try:
            payload = transport.post_multipart(
                self._tool_root() + "/v1/tools/ocr",
                {"purpose": purpose}, [file], headers=self._auth_headers(),
                timeout=timeout or max(180, self.timeout),
            )
        except transport.TransportError as error:
            raise self._provider_error(error) from error
        if not isinstance(payload, dict):
            raise ProviderError("OCR 返回格式不正确")
        if payload.get("error"):
            raise ProviderError(str(payload["error"].get("message") or "OCR 失败"))
        return {"ok": True, "pages": payload.get("pages") or [],
                "page_count": payload.get("page_count", 0),
                "usage": payload.get("usage") or {}, "raw": payload}

    def asr(self, path: str, *, timeout: int | None = None) -> dict:
        file = transport.MultipartFile("file", path)
        try:
            payload = transport.post_multipart(
                self._tool_root() + "/v1/tools/asr", {}, [file],
                headers=self._auth_headers(), timeout=timeout or max(180, self.timeout),
            )
        except transport.TransportError as error:
            raise self._provider_error(error) from error
        if not isinstance(payload, dict):
            raise ProviderError("ASR 返回格式不正确")
        return {"ok": True, "text": str(payload.get("text") or ""),
                "duration_ms": int(payload.get("duration_ms") or 0),
                "request_id": payload.get("request_id", ""), "raw": payload}

    def tts(self, text: str, *, voice_id: str = "stella", fmt: str = "wav",
            out_path: str = "", filter_markdown: bool = True,
            timeout: int | None = None) -> dict:
        text = (text or "").strip()
        if not text:
            raise ProviderError("没有可朗读的文本")
        body = {"text": text[:10000], "voice_id": voice_id if voice_id in ("stella", "tide") else "stella",
                "format": fmt if fmt in ("wav", "pcm") else "wav",
                "filter_markdown": bool(filter_markdown)}
        url = self._tool_root() + "/v1/tools/tts"
        try:
            response = transport.request("POST", url, headers=self._auth_headers(),
                                         json_body=body, timeout=timeout or max(120, self.timeout),
                                         max_bytes=64 * 1024 * 1024)
        except transport.TransportError as error:
            raise self._provider_error(error) from error
        if response.status >= 400:
            raise ProviderError(f"TTS HTTP {response.status}: "
                                + response.body[:400].decode("utf-8", "replace"),
                                status=response.status)
        target = Path(out_path).expanduser() if out_path else \
            Path.home() / ".local/state/clavis-agent/voice" / f"tts-ds-{new_id('tts')}.wav"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(response.body)
        try:
            import os
            os.chmod(target, 0o600)
        except OSError:
            pass
        return {"ok": True, "output": {"path": str(target), "engine": "deepseek",
                                       "voice_id": body["voice_id"], "bytes": len(response.body)}}

    # -- Files -----------------------------------------------------------
    def upload_file(self, path: str, *, purpose: str = "user_data",
                    timeout: int | None = None) -> dict:
        purpose = purpose if purpose in ("user_data", "text_recognition",
                                         "rich_layout_recognition") else "user_data"
        # DeepSeek requires `purpose` before `file`; encode_multipart emits
        # form fields before file parts, which satisfies that contract.
        file = transport.MultipartFile("file", path)
        try:
            payload = transport.post_multipart(
                self._tool_root() + "/files", {"purpose": purpose}, [file],
                headers=self._auth_headers(), timeout=timeout or max(180, self.timeout),
            )
        except transport.TransportError as error:
            raise self._provider_error(error) from error
        return {"ok": True, "file": payload}

    def list_files(self, *, purpose: str = "", limit: int = 50) -> dict:
        query = {"limit": max(1, min(1000, int(limit or 50)))}
        if purpose:
            query["purpose"] = purpose
        from urllib.parse import urlencode
        url = self._tool_root() + "/files?" + urlencode(query)
        try:
            payload = transport.get_json(url, headers=self._auth_headers(), timeout=self.timeout)
        except transport.TransportError as error:
            raise self._provider_error(error) from error
        return {"ok": True, "files": payload.get("data") or [], "raw": payload}

    def delete_file(self, file_id: str) -> dict:
        url = self._tool_root() + "/files/" + str(file_id)
        try:
            response = transport.request("DELETE", url, headers=self._auth_headers(),
                                         timeout=self.timeout)
        except transport.TransportError as error:
            raise self._provider_error(error) from error
        return {"ok": response.status in (200, 204), "raw": response.body[:800].decode("utf-8", "replace")}

    # -- request helpers -------------------------------------------------
    def latest_reminder(self, *, location: str = "", platform: str = "Web",
                        language: str = "中文", when: _dt.date | None = None) -> str:
        when = when or _dt.date.today()
        weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
        return f"{when.isoformat()},{weekdays[when.weekday()]},{location},{platform},{language}"

    def complete(self, request: ModelRequest) -> ModelReply:
        if self.extensions.get("latest_reminder") and not request.options.get("latest_reminder"):
            request.options.setdefault("latest_reminder", self.latest_reminder(
                location=str(self.extensions.get("location") or ""),
                platform=str(self.extensions.get("platform") or "Web"),
                language=str(self.extensions.get("language") or "中文"),
            ))
        return super().complete(request)
