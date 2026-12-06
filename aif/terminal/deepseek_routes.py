"""Domain routes for DeepSeek provider tools (stage B migration)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .http_router import HttpRouter, json_response


@dataclass
class DeepSeekRouteDependencies:
    capabilities: Callable[[], dict]
    list_files: Callable[[str], dict]
    delete_file: Callable[[str], dict]
    search: Callable[[str, int, bool, str], dict]
    fetch: Callable[[str], dict]
    ocr: Callable[[str, str], dict]
    asr: Callable[[str], dict]
    tts: Callable[[str, str], dict]
    upload_file: Callable[[str, str], dict]


def _call(fn: Callable[[], dict]) -> Any:
    try:
        return json_response(fn())
    except Exception as error:
        return json_response({"ok": False, "error": str(error)}, status=502)


def register_deepseek_routes(router: HttpRouter, deps: DeepSeekRouteDependencies) -> None:
    router.add("GET", "/v1/deepseek/capabilities",
               lambda r: _call(deps.capabilities))

    def list_files(request):
        return _call(lambda: deps.list_files(request.query_one("purpose")))

    def delete_file(request):
        return _call(lambda: deps.delete_file(request.params["file_id"]))

    router.add("GET", "/v1/deepseek/files", list_files)
    router.add("DELETE", "/v1/deepseek/files/{file_id}", delete_file)

    def search(request):
        body = request.json()
        return _call(lambda: deps.search(
            str(body.get("query") or ""), int(body.get("count") or 10),
            bool(body.get("need_content")), str(body.get("ori_question") or "")))

    def fetch(request):
        body = request.json()
        return _call(lambda: deps.fetch(str(body.get("url") or "")))

    def ocr(request):
        body = request.json()
        return _call(lambda: deps.ocr(str(body.get("path") or ""),
                                     str(body.get("purpose") or "text_recognition")))

    def asr(request):
        body = request.json()
        return _call(lambda: deps.asr(str(body.get("path") or "")))

    def tts(request):
        body = request.json()
        return _call(lambda: deps.tts(str(body.get("text") or ""),
                                     str(body.get("voice_id") or "stella")))

    def upload(request):
        body = request.json()
        return _call(lambda: deps.upload_file(str(body.get("path") or ""),
                                             str(body.get("purpose") or "user_data")))

    for path, handler in (("/v1/deepseek/search", search),
                          ("/v1/deepseek/fetch", fetch),
                          ("/v1/deepseek/ocr", ocr),
                          ("/v1/deepseek/asr", asr),
                          ("/v1/deepseek/tts", tts),
                          ("/v1/deepseek/files", upload)):
        router.add("POST", path, handler)
