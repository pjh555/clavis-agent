"""L3.5 surface: step-by-step desktop/app guidance.

This is *navigation for apps*, not GPS: capture the focused screen, OCR it,
combine it with the user's goal and previous steps, and ask the model for one
small next action.  The shell renders the instruction; the user stays in
control and confirms any risky operation through the normal Agent flow.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from ..cognitive.base import ModelRequest
from .guide_memory import GuideMemory


@dataclass
class GuideService:
    capture: Callable[[str, str], dict]
    ocr: Callable[[str, str], tuple[str, Any]]
    provider_getter: Callable[[], Any]
    max_screen_chars: int = 6000
    memory: GuideMemory | None = None

    def _parse(self, text: str) -> dict:
        value = str(text or "").strip()
        match = re.search(r"\{[\s\S]*\}", value)
        if match:
            try:
                data = json.loads(match.group(0))
                if isinstance(data, dict):
                    return data
            except ValueError:
                pass
        return {"instruction": value, "target": "", "done": False, "risk": "low"}

    def observe(self, geometry: str = "", screen: str = "") -> dict:
        capture = self.capture(geometry, screen)
        if not capture.get("ok"):
            return {"ok": False, "error": str(capture.get("error") or "截图失败")}
        try:
            text, pages = self.ocr(capture["path"], "text_recognition")
        except Exception as error:
            return {"ok": False, "error": f"OCR 失败：{error}"}
        screen_text = str(text or "").strip()
        if not screen_text and isinstance(pages, (list, tuple)):
            screen_text = "\n".join(
                str(page.get("text") if isinstance(page, dict) else page or "")
                for page in pages).strip()
        return {"ok": True, "path": str(capture.get("path") or ""),
                "screen_text": screen_text}

    def step(self, goal: str, history: list | None = None,
             geometry: str = "", screen: str = "",
             observation: dict | None = None) -> dict:
        goal = str(goal or "").strip()
        if not goal:
            return {"ok": False, "error": "请先说明导航目标"}
        if observation is None:
            observation = self.observe(geometry, screen)
        if not observation.get("ok"):
            return {"ok": False, "error": str(observation.get("error") or "截图失败")}
        capture = {"path": str(observation.get("path") or "")}
        screen_text = str(observation.get("screen_text") or "").strip()
        cached = None
        if self.memory is not None and screen_text:
            cached = self.memory.get(goal, screen_text)
            if cached is not None:
                cached.update({"ok": True, "goal": goal,
                               "screen_text": screen_text[:12000],
                               "image_path": capture.get("path", ""),
                               "engine": "memory", "cached": True})
                return cached
        try:
            provider = self.provider_getter()
        except Exception as error:
            return {"ok": False, "error": f"模型不可用：{error}"}
        if provider is None:
            return {"ok": False, "error": "没有可用的模型供应商"}
        history_lines = []
        for item in (history or [])[-6:]:
            if isinstance(item, dict):
                history_lines.append(f"- {item.get('instruction', '')}")
            else:
                history_lines.append(f"- {item}")
        system = (
            "You are a desktop navigation copilot. The user has a goal. "
            "Given the current screen OCR and the steps already taken, return ONE next "
            "step that moves them closer. Be concrete, short (max 40 words), and refer to "
            "visible UI text when possible. Never invent hidden buttons. "
            'Return strict JSON: {"instruction": "...", "target": "visible text or empty", '
            '"done": false, "risk": "low|medium|high"}. '
            "If the goal is already achieved, set done=true and instruction to a short confirmation."
        )
        prompt = (f"Goal: {goal}\n\nPrevious steps:\n" + ("\n".join(history_lines) or "- none")
                  + f"\n\nCurrent screen OCR:\n{screen_text[:self.max_screen_chars]}")
        try:
            reply = provider.complete(ModelRequest(
                messages=[{"role": "user", "content": prompt}],
                system=system, max_tokens=400, temperature=0.2,
                options={"surface": "guide"}))
        except Exception as error:
            return {"ok": False, "error": f"导航失败：{error}"}
        parsed = self._parse(getattr(reply, "text", ""))
        instruction = str(parsed.get("instruction") or "").strip()
        if not instruction:
            return {"ok": False, "error": "模型没有给出下一步"}
        result = {
            "ok": True,
            "goal": goal,
            "instruction": instruction,
            "target": str(parsed.get("target") or ""),
            "done": parsed.get("done") is True,
            "risk": str(parsed.get("risk") or "low"),
            "screen_text": screen_text[:12000],
            "image_path": capture.get("path", ""),
            "engine": str(getattr(provider, "name", "")),
        }
        if self.memory is not None and screen_text and not result["done"]:
            self.memory.remember(goal, screen_text, result)
        return result
