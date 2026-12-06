"""Domain routes for voice and wake word (stage B migration)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .http_router import HttpRouter, json_response


@dataclass
class VoiceRouteDependencies:
    voice_state: Callable[[], dict]
    voice_capabilities: Callable[[], dict]
    wake_state: Callable[[], dict]
    listen: Callable[[], dict]
    stop: Callable[[], dict]
    tts: Callable[[str], dict]
    phrase: Callable[[str, list, str], dict]
    wake_start: Callable[[], dict]
    wake_stop: Callable[[], dict]
    wake_ack: Callable[[], dict]
    speak: Callable[[str, bool], dict] | None = None
    playback_feedback: Callable[[str, bool, str], dict] | None = None
    playback_state: Callable[[], dict] | None = None
    stop_playback: Callable[[], dict] | None = None


def register_voice_routes(router: HttpRouter, deps: VoiceRouteDependencies) -> None:
    router.add("GET", "/v1/voice/state", lambda r: json_response({
        "ok": True, "state": deps.voice_state(),
        "capabilities": deps.voice_capabilities()}))
    router.add("GET", "/v1/wake/state", lambda r: json_response({
        "ok": True, "state": deps.wake_state()}))

    router.add("POST", "/v1/voice/listen", lambda r: json_response(deps.listen()))
    router.add("POST", "/v1/voice/stop", lambda r: json_response(deps.stop()))

    def tts(request):
        return json_response(deps.tts(str(request.json().get("text") or "")))

    def speak(request):
        body = request.json()
        text = str(body.get("text") or "")
        verify = bool(body.get("verify"))
        call = deps.speak or (lambda value, _verify: deps.tts(value))
        return json_response(call(text, verify))

    def phrase(request):
        body = request.json()
        result = deps.phrase(str(body.get("app") or ""),
                             list(body.get("actions") or []),
                             str(body.get("context") or ""))
        return json_response({"ok": True, "phrase": result.get("phrase", ""),
                              "grounding": result.get("grounding", {})})

    router.add("POST", "/v1/voice/tts", tts)
    router.add("POST", "/v1/voice/speak", speak)
    router.add("POST", "/v1/voice/phrase", phrase)

    def playback_feedback(request):
        body = request.json()
        if deps.playback_feedback is None:
            return json_response({"ok": False, "error": "反馈接口不可用"}, status=503)
        return json_response(deps.playback_feedback(
            str(body.get("playback_id") or ""),
            bool(body.get("audible")),
            str(body.get("notes") or "")))

    router.add("POST", "/v1/voice/playback/feedback", playback_feedback)
    router.add("GET", "/v1/voice/playback", lambda request: json_response(
        deps.playback_state() if deps.playback_state else {"ok": True, "playbacks": []}))
    router.add("POST", "/v1/voice/playback/stop", lambda request: json_response(
        deps.stop_playback() if deps.stop_playback else {"ok": True, "stopped": False}))

    def wake_start(request):
        result = deps.wake_start()
        if result.get("ok") is False and "未启用" in str(result.get("error") or ""):
            return json_response(result, status=403)
        return json_response(result)

    router.add("POST", "/v1/wake/start", wake_start)
    router.add("POST", "/v1/wake/stop", lambda r: json_response(deps.wake_stop()))
    router.add("POST", "/v1/wake/ack", lambda r: json_response(deps.wake_ack()))
