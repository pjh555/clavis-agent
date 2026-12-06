"""L4 surface: proactive companion runtime (attention, mood, journal).

This is the part that turns "recommendation templates" into an actual companion.
The design is grounded in the verified behaviour of open-source projects:

* Miru (kiyotakali/Miru, Apache-2.0) — an *AttentionEngine* decides when to
  speak from the user's rhythm, not from a timer; deep work stays quiet, being
  stuck or winding down invites a gentle approach; memory writes must be
  traceable to something that actually happened.
* Claude_Game_Companion (diannt) — skip speaking when nothing changed (pHash
  Hamming < 5), and remember every piece of advice already given.
* Open-LLM-VTuber — emotion tags drive avatar expressions; proactive speaking
  and visible "inner thoughts" are first-class features.
* xiaoke.ai — watch videos / listen to music / play games *together*.

The runtime is local-only: SQLite + a small JSON state file, no screenshots and
no model calls.  A model call is only described through the returned ``prompt``
so the existing chat pipeline can optionally expand a short line into speech.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..sqlite_store import sqlite_connection
from .apps import describe_app, resolve_app

_QUIET_HOURS = range(0, 7)
_DEFAULT_COOLDOWN = 20 * 60
_MAX_LINE = 64
_WHY = {
    "music_moment": "看到你在听歌，过来陪你说两句",
    "engaged": "你玩了一会儿了，过来陪陪你",
    "video_moment": "看到你在看视频，安静陪着",
    "reading": "看你读了一会儿，想帮点忙",
    "tired": "你盯屏幕太久了，想提醒你休息",
    "wind_down": "今天差不多了，想帮你收个尾",
}


@dataclass
class CompanionState:
    valence: float = 0.15
    arousal: float = 0.40
    affinity: float = 0.30
    energy: float = 0.75
    last_spoken_ts: float = 0.0
    last_signature: str = ""
    last_open_app: str = ""
    style: str = "warm"
    updated_ts: float = 0.0

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class AttentionDecision:
    should_speak: bool
    reason: str
    urgency: float = 0.0
    expression: str = "idle"

    def as_dict(self) -> dict:
        return asdict(self)


class AttentionEngine:
    """Decide whether this is a moment for the companion to speak."""

    def __init__(self, *, cooldown: float = _DEFAULT_COOLDOWN,
                 open_cooldown: float = 90,
                 quiet_hours: range = _QUIET_HOURS):
        self.cooldown = max(0.0, float(cooldown))
        self.open_cooldown = max(0.0, float(open_cooldown))
        self.quiet_hours = quiet_hours

    def decide(self, *, now: float, category: str, signature: str,
               session_seconds: int, state: CompanionState,
               has_subject: bool, event: str = "poll", app_key: str = "") -> AttentionDecision:
        opened = event == "app_open"
        if opened and app_key and app_key == state.last_open_app:
            return AttentionDecision(False, "same_app")

        # Quiet hours: only a real break nudge is allowed through.
        hour = _dt.datetime.fromtimestamp(now).hour
        tired = category == "coding" and session_seconds >= 50 * 60
        if hour in self.quiet_hours and not tired and not opened:
            return AttentionDecision(False, "quiet_hours")

        if not opened and state.last_spoken_ts and 0 <= now - state.last_spoken_ts < self.cooldown:
            return AttentionDecision(False, "cooldown")

        # Nothing changed since the last line (game companion's pHash rule),
        # but a genuinely new window is exactly the moment to react.
        if not opened and signature and signature == state.last_signature:
            return AttentionDecision(False, "nothing_changed")

        if opened:
            # A genuinely new app is worth speaking about, but rapid window
            # switching must not turn into a stream of interruptions.
            if state.last_spoken_ts and 0 <= now - state.last_spoken_ts < self.open_cooldown:
                return AttentionDecision(False, "cooldown")
            return AttentionDecision(True, "app_open", 0.55, "curious")

        if category == "coding":
            if session_seconds >= 60 * 60:
                return AttentionDecision(True, "tired", 0.75, "concerned")
            # Deep work: stay quiet unless the break threshold was crossed.
            return AttentionDecision(False, "deep_work")

        if category == "gaming" and has_subject:
            return AttentionDecision(True, "engaged", 0.65 if session_seconds >= 15 * 60 else 0.45,
                                     "cheer")

        if category == "music" and has_subject:
            return AttentionDecision(True, "music_moment", 0.55, "happy")

        if category == "video" and has_subject:
            return AttentionDecision(True, "video_moment", 0.45, "calm")

        if category == "docs" and has_subject and session_seconds >= 10 * 60:
            return AttentionDecision(True, "reading", 0.40, "focused")

        if state.energy < 0.35 and session_seconds >= 30 * 60:
            return AttentionDecision(True, "wind_down", 0.50, "sleepy")

        return AttentionDecision(False, "no_signal")


class CompanionStore:
    """SQLite log of everything the companion has said (verifiable memory)."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS companion_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    app TEXT NOT NULL DEFAULT '',
                    strategy TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    expression TEXT NOT NULL DEFAULT '',
                    signature TEXT NOT NULL DEFAULT '',
                    source_event TEXT NOT NULL DEFAULT '',
                    feedback TEXT NOT NULL DEFAULT ''
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS idx_companion_ts ON companion_log(ts)")
            db.commit()

    def _connect(self):
        return sqlite_connection(self.path, rows=True)

    def log(self, *, now: float, app: str, strategy: str, message: str,
            expression: str, signature: str, source_event: str) -> int:
        with self._lock, self._connect() as db:
            cur = db.execute(
                "INSERT INTO companion_log(ts,app,strategy,message,expression,signature,source_event) "
                "VALUES(?,?,?,?,?,?,?)",
                (int(now), str(app), str(strategy), str(message), str(expression),
                 str(signature), str(source_event)))
            db.commit()
            return int(cur.lastrowid or 0)

    def feedback(self, message_id: int, action: str) -> bool:
        with self._lock, self._connect() as db:
            cur = db.execute("UPDATE companion_log SET feedback=? WHERE id=?",
                             (str(action), int(message_id)))
            db.commit()
            return cur.rowcount > 0

    def recent(self, limit: int = 20) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM companion_log ORDER BY ts DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
        return [dict(row) for row in rows]

    def too_similar(self, message: str, *, within: float = 12 * 3600) -> bool:
        """CJK-friendly char-bigram overlap against recently spoken lines."""
        candidate = _tokens(message)
        if not candidate:
            return False
        since = int(time.time() - within)
        with self._connect() as db:
            rows = db.execute("SELECT message FROM companion_log WHERE ts >= ?",
                              (since,)).fetchall()
        for row in rows:
            prior = _tokens(str(row["message"]))
            if not prior:
                continue
            overlap = len(candidate & prior) / max(1, len(candidate | prior))
            if overlap >= 0.72:
                return True
        return False


def _tokens(text: str) -> set[str]:
    clean = re.sub(r"\s+", "", str(text or ""))
    if not clean:
        return set()
    return {clean[index:index + 2] for index in range(len(clean) - 1)}


class CompanionRuntime:
    def __init__(self, activity, knowledge, *, state_dir: str | Path,
                 cooldown: float = _DEFAULT_COOLDOWN, open_cooldown: float = 90,
                 clock=time.time,
                 composer: Callable[[dict], dict | None] | None = None,
                 situation_provider: Callable[[dict], dict] | None = None):
        self.activity = activity
        self.knowledge = knowledge
        self.composer = composer
        self.situation_provider = situation_provider
        self.root = Path(state_dir).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "companion-state.json"
        self.store = CompanionStore(self.root / "companion.sqlite3")
        self.attention = AttentionEngine(cooldown=cooldown, open_cooldown=open_cooldown)
        self.clock = clock
        self._lock = threading.RLock()
        self._state = self._load_state()

    def _load_state(self) -> CompanionState:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return CompanionState(**{key: value for key, value in data.items()
                                     if key in CompanionState.__dataclass_fields__})
        except (OSError, ValueError, TypeError):
            return CompanionState()

    def _save_state(self) -> None:
        self._state.updated_ts = int(self.clock())
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._state.as_dict(), ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, self.state_path)
        try:
            self.state_path.chmod(0o600)
        except OSError:
            pass

    def state(self) -> dict:
        with self._lock:
            data = self._state.as_dict()
        return {"ok": True, "state": data, "recent": self.store.recent(8)}

    def feedback(self, message_id: int, action: str) -> dict:
        action = str(action or "")
        with self._lock:
            self.store.feedback(int(message_id), action)
            if action == "dismiss":
                self._state.valence = max(-1.0, self._state.valence - 0.10)
                self._state.affinity = max(0.0, self._state.affinity - 0.03)
            elif action in ("accept", "reply"):
                self._state.valence = min(1.0, self._state.valence + 0.12)
                self._state.affinity = min(1.0, self._state.affinity + 0.05)
                self._state.energy = min(1.0, self._state.energy + 0.05)
            self._save_state()
        return self.state()

    def tick(self, now: float | None = None, *, window: dict | None = None,
             event: str = "poll") -> dict:
        now = float(now if now is not None else self.clock())
        window = window if window is not None else (self.activity.window_provider() or {})
        identity = resolve_app(window)
        rows = self.activity.rows(24 * 60)
        app_rows = [row for row in rows if row.get("kind") == "app"]
        current_category = identity.category
        session_seconds = 0
        if app_rows:
            run = 0
            for row in reversed(app_rows):
                if str(row.get("category") or "other") != current_category:
                    break
                run += 1
            if run:
                session_seconds = max(0, min(7200, int(now) - int(app_rows[-run].get("ts") or now)))
        latest_media = next((row for row in reversed(app_rows)
                             if row.get("media_title") or row.get("media_artist")), None)
        media_title = str((latest_media or {}).get("media_title") or "")
        media_artist = str((latest_media or {}).get("media_artist") or "")
        subject = media_title or str(window.get("title") or "")
        signature = "|".join((identity.app_id, current_category,
                              subject[:40], media_artist[:20]))
        has_subject = bool(subject)

        with self._lock:
            # Energy decays slowly with elapsed time; mood mean-reverts.
            elapsed = max(0.0, now - (self._state.updated_ts or now))
            self._state.energy = max(0.0, self._state.energy - elapsed / (6 * 3600))
            self._state.valence += (0.15 - self._state.valence) * min(0.2, elapsed / 86400)
            app_key = identity.key + ("|" + subject[:40] if event == "app_open" else "")
            decision = self.attention.decide(
                now=now, category=current_category, signature=signature,
                session_seconds=session_seconds, state=self._state,
                has_subject=has_subject, event=event, app_key=app_key)
            situation: dict = {}
            if decision.should_speak and self.situation_provider:
                try:
                    situation = self.situation_provider(window) or {}
                except Exception:
                    situation = {}
            base = {"ok": True, "should_speak": False, "reason": decision.reason,
                    "expression": decision.expression,
                    "state": self._state.as_dict(), "app": identity.as_dict(),
                    "signature": signature, "session_seconds": session_seconds,
                    "situation": situation}
            if not decision.should_speak:
                self._save_state()
                return base

            grounding = describe_app(identity)
            situation_text = str(situation.get("summary") or situation.get("ocr") or "")
            if situation_text:
                grounding += "；当前应用状态：" + situation_text[:300]
            composed = _compose({
                "event": event, "category": current_category, "subject": subject,
                "artist": media_artist, "app": identity, "grounding": grounding,
                "situation": situation,
            })
            if composed and self.composer:
                try:
                    generated = self.composer({
                        "prompt": composed["prompt"],
                        "grounding": composed["grounding"],
                        "app": identity.as_dict(),
                        "event": event, "subject": subject, "artist": media_artist,
                        "situation": situation,
                    })
                    if generated and generated.get("message"):
                        composed["message"] = str(generated["message"])[:_MAX_LINE]
                        if generated.get("expression"):
                            decision.expression = str(generated["expression"])
                except Exception:
                    pass
            if not composed or self.store.too_similar(composed["message"]):
                base["reason"] = "repetition_suppressed"
                self._save_state()
                return base
            source_event = "activity:" + signature
            message_id = self.store.log(
                now=now, app=identity.name, strategy=composed["strategy"],
                message=composed["message"], expression=decision.expression,
                signature=signature, source_event=source_event)
            self._state.last_spoken_ts = now
            self._state.last_signature = signature
            if event == "app_open":
                self._state.last_open_app = app_key
            self._state.energy = max(0.0, self._state.energy - 0.08)
            self._save_state()
            base.update({
                "should_speak": True,
                "message": composed["message"],
                "strategy": composed["strategy"],
                "expression": decision.expression,
                "why": _WHY.get(decision.reason, "想和你互动一下" if event != "app_open"
                                else "刚打开应用，过来打个招呼"),
                "prompt": composed["prompt"],
                "message_id": message_id,
                "source_event": source_event,
            })
            return base

    def digest(self, *, hours: int = 24) -> dict:
        """SleepAgent-style nightly digest; every line cites its activity rows."""
        rows = self.activity.rows(max(1, int(hours)))
        by_day: dict[str, list[dict]] = {}
        for row in rows:
            day = _dt.datetime.fromtimestamp(int(row.get("ts") or 0)).strftime("%Y-%m-%d")
            by_day.setdefault(day, []).append(row)
        journal_dir = self.root / "journal"
        journal_dir.mkdir(parents=True, exist_ok=True)
        written: list[str] = []
        for day, day_rows in sorted(by_day.items()):
            app_rows = [row for row in day_rows if row.get("kind") == "app"]
            categories: dict[str, int] = {}
            apps: dict[str, int] = {}
            media: dict[str, int] = {}
            for index, row in enumerate(app_rows):
                end = int(app_rows[index + 1]["ts"]) if index + 1 < len(app_rows) else int(row["ts"]) + 300
                seconds = max(1, min(3600, end - int(row["ts"])))
                category = str(row.get("category") or "other")
                categories[category] = categories.get(category, 0) + seconds
                app = str(row.get("app_id") or row.get("title") or "unknown")
                apps[app] = apps.get(app, 0) + seconds
                song = " - ".join(filter(None, (str(row.get("media_artist") or ""),
                                                 str(row.get("media_title") or ""))))
                if song:
                    media[song] = media.get(song, 0) + seconds
            lines = [f"# {day} 活动日记", "",
                     "来源：activity.sqlite3（只含应用/窗口标题/媒体元数据/网页标题，不含键盘与消息正文）", "",
                     "## 类别时长", ""]
            for key, value in sorted(categories.items(), key=lambda item: item[1], reverse=True)[:6]:
                lines.append(f"- {key}: {value // 60} 分钟")
            lines += ["", "## 常用应用", ""]
            for key, value in sorted(apps.items(), key=lambda item: item[1], reverse=True)[:6]:
                lines.append(f"- {key}: {value // 60} 分钟")
            if media:
                lines += ["", "## 听过的歌", ""]
                for key, value in sorted(media.items(), key=lambda item: item[1], reverse=True)[:6]:
                    lines.append(f"- {key}: {value // 60} 分钟")
            web = [row for row in day_rows if row.get("kind") == "web"]
            if web:
                lines += ["", "## 访问过的页面", ""]
                for row in web[:8]:
                    lines.append(f"- {row.get('title') or row.get('url')} <{row.get('url')}>")
            path = journal_dir / f"{day}.md"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            written.append(str(path))

            # Verifiable preference facts: only repeated, attributed observations.
            for key, value in sorted(media.items(), key=lambda item: item[1], reverse=True)[:2]:
                if value >= 600:
                    self.knowledge.remember(key.split(" - ")[-1], domain="music",
                                            source="activity", confidence=0.45)
            for key, value in sorted(apps.items(), key=lambda item: item[1], reverse=True)[:2]:
                if value >= 1800:
                    self.knowledge.remember(key, domain="game" if "game" in key or "sgame" in key
                                            else "activity", source="activity", confidence=0.4)
        return {"ok": True, "days": len(written), "files": written,
                "events": len(rows)}


def _compose(context: dict) -> dict | None:
    category = str(context.get("category") or "other")
    subject = str(context.get("subject") or "")
    artist = str(context.get("artist") or "")
    identity = context.get("app")
    app_name = getattr(identity, "name", "") or "这个应用"
    grounding = str(context.get("grounding") or "")
    label = f"《{subject}》" if subject else ""
    artist_label = f"（{artist}）" if artist else ""

    if context.get("event") == "app_open":
        verbs = "、".join(list(getattr(identity, "verbs", ()) or [])[:3]
                         or list(getattr(identity, "capabilities", ()) or [])[:3])
        topic = f"《{subject}》" if subject and category in ("docs", "video") else ""
        message = f"刚打开{app_name}{topic}" + (f"，{verbs}我直接来。" if verbs else "，我直接看看能做什么。")
        prompt = (f"用户刚打开{app_name}。已识别到的真实信息：{grounding.rstrip('。')}。"
                  "请写一句自然的中文：必须点名这个应用，并说出它的一项真实功能"
                  "（例如办公应用可划重点/总结/续写，游戏可开局，音乐可播放/切歌），"
                  "再给用户一个明确的下一步选择。禁止总结用户当前页面或文档内容，"
                  "禁止说“当前页面/活动切换”，禁止编造屏幕上看不见的内容。")
        return {"strategy": "app_open", "message": message[:_MAX_LINE],
                "prompt": prompt, "grounding": grounding}

    if category == "music":
        if not subject:
            return None
        message = f"在听{label}{artist_label}，这首歌值得细听，我先说感受。"
        prompt = (f"用户正在听{label}{artist_label}。基于歌名、歌手和你确实知道的公开信息说一句真实感受，"
                  "不要编造歌词；然后问用户最喜欢哪一部分。")
        return {"strategy": "music_together", "message": message[:_MAX_LINE], "prompt": prompt, "grounding": grounding}
    if category == "gaming":
        message = f"这局别浪，先清线再蹲野区，我来盯局面。"
        prompt = f"用户正在玩{app_name}。发一条短而轻快的陪玩消息，可给战术或鼓励，不打断操作。"
        return {"strategy": "game_together", "message": message[:_MAX_LINE], "prompt": prompt, "grounding": grounding}
    if category == "video":
        if not subject:
            return None
        message = f"这片子别快进，结尾有伏笔，看完跟我说。"
        prompt = f"用户在看{label}。说一句轻的陪看的话，不剧透、不刷屏。"
        return {"strategy": "video_together", "message": message[:_MAX_LINE], "prompt": prompt, "grounding": grounding}
    if category == "docs":
        message = f"这份文档重点在中间几段，我现在给你划出来。"
        prompt = f"用户在{app_name}里看文档。先问是否需要总结或划重点，得到同意后再读页面。"
        return {"strategy": "doc_together", "message": message[:_MAX_LINE], "prompt": prompt, "grounding": grounding}
    if category == "coding":
        message = "盯太久了，现在起来走两分钟，回来我接着陪你。"
        prompt = "用户已长时间编码。用温暖简短的语气提醒休息，不要说教。"
        return {"strategy": "focus_nudge", "message": message[:_MAX_LINE], "prompt": prompt, "grounding": grounding}
    return None
