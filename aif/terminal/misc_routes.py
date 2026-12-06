"""Domain routes for skills, captions, local agents and knowledge."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .http_router import HttpRouter, json_response


@dataclass
class MiscRouteDependencies:
    skills: Callable[[], dict]
    skill_create: Callable[[str, str, str], tuple[bool, str]]
    skill_set: Callable[[str, bool], tuple[bool, str]]
    captions_state: Callable[[], dict]
    captions_start: Callable[[str, str], dict]
    captions_stop: Callable[[], dict]
    captions_clear: Callable[[], dict]
    knowledge_profile: Callable[[], dict]
    knowledge_search: Callable[[str], list[dict]]
    knowledge_remember: Callable[[str, str, str, float], dict]
    knowledge_feedback: Callable[[str, str, str, str], dict]


def _ok_pair(result: tuple[bool, str], payload: Callable[[], dict]):
    ok, error = result
    if not ok:
        return json_response({"error": error}, status=400)
    return json_response(payload())


def register_misc_routes(router: HttpRouter, deps: MiscRouteDependencies) -> None:
    router.add("GET", "/v1/skills", lambda r: json_response(deps.skills()))
    router.add("GET", "/v1/captions/state", lambda r: json_response(deps.captions_state()))
    router.add("GET", "/v1/knowledge/profile",
               lambda r: json_response(deps.knowledge_profile()))
    router.add("GET", "/v1/knowledge/search", lambda r: json_response({
        "ok": True, "items": deps.knowledge_search(r.query_one("q"))}))

    def skill_create(request):
        body = request.json()
        return _ok_pair(deps.skill_create(str(body.get("name") or "").strip(),
                                          str(body.get("description") or ""),
                                          str(body.get("content") or "")),
                        deps.skills)

    def skill_set(request):
        body = request.json()
        return _ok_pair(deps.skill_set(str(body.get("name") or "").strip(),
                                       bool(body.get("enabled"))), deps.skills)

    def captions_start(request):
        body = request.json()
        return json_response(deps.captions_start(str(body.get("source") or ""),
                                                 str(body.get("translate_to") or "")))

    def remember(request):
        body = request.json()
        try:
            confidence = float(body.get("confidence") or 0.7)
        except (TypeError, ValueError):
            confidence = 0.7
        return json_response(deps.knowledge_remember(
            str(body.get("value") or ""), str(body.get("domain") or ""),
            str(body.get("source") or "chat"), confidence))

    def feedback(request):
        body = request.json()
        return json_response(deps.knowledge_feedback(
            str(body.get("recommendation_id") or ""), str(body.get("action") or ""),
            str(body.get("domain") or "general"), str(body.get("value") or "")))

    router.add("POST", "/v1/skills/create", skill_create)
    router.add("POST", "/v1/skills/set", skill_set)
    router.add("POST", "/v1/captions/start", captions_start)
    router.add("POST", "/v1/captions/stop", lambda r: json_response(deps.captions_stop()))
    router.add("POST", "/v1/captions/clear", lambda r: json_response(deps.captions_clear()))
    router.add("POST", "/v1/knowledge/remember", remember)
    router.add("POST", "/v1/knowledge/feedback", feedback)
