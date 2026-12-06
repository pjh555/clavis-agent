"""L4 surface: local user knowledge, preferences and recommendation feedback.

All data stays in a private SQLite database.  The knowledge base stores explicit
preferences and derived facts; it does not store full chat messages, keystrokes
or clipboard contents.
"""
from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..memory_hub import MemoryHub
from ..sqlite_store import sqlite_connection

_DOMAIN_RULES = (
    ("food", re.compile(r"吃|food|餐|火锅|烧烤|咖啡|奶茶|菜|饭|面|甜点", re.I)),
    ("game", re.compile(r"玩|game|游戏|开黑|王者|飞车|steam|原神", re.I)),
    ("music", re.compile(r"听|歌|music|音乐|歌手|专辑|播放", re.I)),
    ("video", re.compile(r"看|视频|电影|剧|番|video|bilibili|youtube|腾讯视频", re.I)),
    ("shopping", re.compile(r"买|购物|shopping|商品|衣服|鞋|数码", re.I)),
    ("activity", re.compile(r"做|想去|活动|运动|散步|旅行|学习|代码|coding", re.I)),
)

_PREFERENCE_PATTERNS = (
    re.compile(r"(?:我)?(?:喜欢|爱吃|爱玩|爱看|爱听|常吃|常玩|常看|常听|最近想|想要|想吃|想玩|想看|想听|想买|想做)\s*"
               r"(?P<value>[^，。！？\n]{1,60})", re.I),
    re.compile(r"我(?:最|很|比较)?(?:喜欢|爱)\s*(?P<value>[^，。！？\n]{1,60})", re.I),
)


def _domain(text: str) -> str:
    for domain, pattern in _DOMAIN_RULES:
        if pattern.search(text or ""):
            return domain
    return "general"


class UserKnowledgeBase:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.hub = MemoryHub(self.path)
        self._init_db()

    def _connect(self):
        return sqlite_connection(self.path, rows=True)

    def _init_db(self) -> None:
        # Facts live in MemoryHub; only recommendation/feedback journals are
        # local operational tables in the same database.
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS recommendation_log (
                    id TEXT PRIMARY KEY,
                    created_ts INTEGER NOT NULL,
                    domain TEXT NOT NULL DEFAULT 'general',
                    type TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    goal TEXT NOT NULL DEFAULT '',
                    score REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'shown'
                );
                CREATE TABLE IF NOT EXISTS feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recommendation_id TEXT NOT NULL DEFAULT '',
                    domain TEXT NOT NULL DEFAULT 'general',
                    value TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL DEFAULT '',
                    created_ts INTEGER NOT NULL
                );
            """)
            db.commit()

    def remember(self, value: str, *, domain: str = "", source: str = "chat",
                 confidence: float = 0.7) -> dict:
        value = str(value or "").strip()
        if not value:
            return {"ok": False, "error": "内容为空"}
        domain = domain or _domain(value)
        now = int(time.time())
        fact_id = self.hub.put(
            "knowledge", domain, value, value, source=source,
            confidence=confidence,
            meta={"domain": domain, "created_ts": now, "updated_ts": now})
        return {"ok": bool(fact_id), "id": fact_id, "domain": domain,
                "value": value}

    def ingest(self, text: str, source: str = "chat") -> list[dict]:
        text = str(text or "").strip()
        if not text:
            return []
        found: list[dict] = []
        for pattern in _PREFERENCE_PATTERNS:
            for match in pattern.finditer(text):
                value = match.group("value").strip(" ，。！？,.")
                domain = _domain(match.group(0)) or _domain(text)
                value = re.sub(r"^(?:吃|喝|玩|看|听|买|做|去)\s*", "", value)
                if len(value) < 2:
                    continue
                found.append(self.remember(value, domain=domain, source=source))
        # A short answer such as "电影", "火锅" or "王者荣耀" is a valid
        # response to a proactive question even without an explicit verb.
        if not found and len(text) <= 60:
            domain = _domain(text)
            if domain != "general":
                value = re.sub(r"^(?:吃|喝|玩|看|听|买|做|去)\s*", "", text).strip(" ，。！？,.")
                if len(value) >= 2:
                    found.append(self.remember(value, domain=domain, source=source))
        # Deduplicate by normalized value.
        unique = {}
        for item in found:
            if item.get("ok"):
                unique[(item["domain"], item["value"].casefold())] = item
        return list(unique.values())

    def search(self, query: str, limit: int = 12) -> list[dict]:
        needle = str(query or "").strip()
        if not needle:
            return []
        rows = self.hub.search(needle, namespaces=("knowledge",),
                               limit=max(1, int(limit)))
        return [{"id": row.id,
                 "domain": str(row.meta.get("domain") or "general"),
                 "value": row.value, "source": row.source,
                 "confidence": row.confidence,
                 "updated_ts": int(row.updated_at)} for row in rows]

    def profile(self, limit: int = 80) -> dict:
        rows = self.hub.recent("knowledge", limit=max(1, int(limit)))
        items = [{"id": row.id,
                  "domain": str(row.meta.get("domain") or "general"),
                  "value": row.value, "source": row.source,
                  "confidence": row.confidence,
                  "created_ts": int(row.created_at),
                  "updated_ts": int(row.updated_at)} for row in rows]
        domains: dict[str, list[str]] = {}
        for row in items:
            domains.setdefault(str(row["domain"]), []).append(str(row["value"]))
        return {"ok": True, "items": items,
                "domains": domains, "count": len(items)}

    def log_recommendation(self, item: dict) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO recommendation_log"
                "(id,created_ts,domain,type,title,reason,goal,score,status) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (str(item.get("id") or ""), int(item.get("created_ts") or time.time()),
                 str(item.get("domain") or "general"), str(item.get("type") or ""),
                 str(item.get("title") or ""), str(item.get("reason") or ""),
                 str(item.get("goal") or ""), float(item.get("score") or 0),
                 str(item.get("status") or "shown")))
            db.commit()

    def recommendation_history(self, days: int = 30) -> list[dict]:
        since = int(time.time()) - max(1, int(days)) * 86400
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM recommendation_log WHERE created_ts >= ? "
                "ORDER BY created_ts DESC", (since,)).fetchall()
        return [dict(row) for row in rows]

    def feedback(self, recommendation_id: str, action: str, *,
                 domain: str = "general", value: str = "") -> dict:
        with self._connect() as db:
            db.execute(
                "INSERT INTO feedback(recommendation_id,domain,value,action,created_ts) "
                "VALUES(?,?,?,?,?)",
                (str(recommendation_id or ""), str(domain or "general"),
                 str(value or ""), str(action or ""), int(time.time())))
            db.execute("UPDATE recommendation_log SET status=? WHERE id=?",
                       (str(action or ""), str(recommendation_id or "")))
            db.commit()
        return {"ok": True}

    def preference_summary(self) -> dict:
        profile = self.profile()
        domains = profile.get("domains") or {}
        questions = []
        if not domains.get("food"):
            questions.append({"domain": "food", "prompt": "你最近想吃什么？",
                              "options": ["火锅", "烧烤", "家常菜", "咖啡/奶茶"]})
        if not domains.get("game"):
            questions.append({"domain": "game", "prompt": "最近想玩什么游戏？",
                              "options": ["王者荣耀", "QQ飞车", "单机游戏", "不想玩"]})
        if not domains.get("video"):
            questions.append({"domain": "video", "prompt": "最近想看什么视频/电影？",
                              "options": ["电影", "番剧", "短视频", "纪录片"]})
        if not domains.get("music"):
            questions.append({"domain": "music", "prompt": "最近想听什么歌？",
                              "options": ["许嵩", "轻音乐", "流行", "播我的歌单"]})
        if not domains.get("shopping"):
            questions.append({"domain": "shopping", "prompt": "最近想买什么？",
                              "options": ["数码", "衣服", "日用品", "暂时不买"]})
        if not domains.get("activity"):
            questions.append({"domain": "activity", "prompt": "最近想做什么？",
                              "options": ["运动", "学习", "写代码", "出门走走", "休息"]})
        return {"ok": True, "domains": domains, "questions": questions}
