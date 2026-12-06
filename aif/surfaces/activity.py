"""L4 surface: local user-activity memory and proactive suggestions.

The recorder stores *metadata* only: focused app, window title, category,
media title/artist and browser URL. It never records keystrokes, clipboard
contents, message bodies or screenshots.  This keeps proactive assistance
useful without turning the agent into a keylogger.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..sqlite_store import sqlite_connection
from .apps import classify


class ActivityRecorder:
    def __init__(self, path: str | Path, *,
                 window_provider: Callable[[], dict],
                 media_provider: Callable[[], dict] | None = None,
                 web_provider: Callable[[], list[dict]] | None = None,
                 name_resolver: Callable[[str], str] | None = None,
                 retention_days: int = 30,
                 poll_seconds: float = 5.0):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.window_provider = window_provider
        self.media_provider = media_provider
        self.web_provider = web_provider
        self.name_resolver = name_resolver
        self.retention_days = max(1, int(retention_days))
        self.poll_seconds = max(1.0, float(poll_seconds))
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._last_key: tuple | None = None
        self._last_ts = 0.0
        self._last_web_keys: set[tuple[str, str]] = set()
        self._init_db()

    def _connect(self):
        return sqlite_connection(self.path, rows=True)

    def _init_db(self) -> None:
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'app',
                    app_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'other',
                    url TEXT NOT NULL DEFAULT '',
                    media_title TEXT NOT NULL DEFAULT '',
                    media_artist TEXT NOT NULL DEFAULT ''
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS idx_activity_ts ON activity(ts)")
            db.commit()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="clavis-activity",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> bool:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        return self._thread is None or not self._thread.is_alive()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._sample()
            except Exception:
                pass
            self._stop.wait(self.poll_seconds)

    def _sample(self) -> None:
        window = self.window_provider() or {}
        app_id = str(window.get("app_id") or window.get("appId") or "")
        title = str(window.get("title") or "")
        media = self.media_provider() if self.media_provider else {}
        media_title = str((media or {}).get("title") or "")
        media_artist = str((media or {}).get("artist") or "")
        category = classify(app_id, title)
        if not app_id and not title and not media_title:
            return
        key = (app_id, title, media_title, media_artist, category)
        now = time.time()
        if key != self._last_key or now - self._last_ts > 300:
            self._insert(now=int(now), kind="app", app_id=app_id, title=title,
                         category=category, media_title=media_title,
                         media_artist=media_artist)
            self._last_key = key
            self._last_ts = now
        if self.web_provider:
            seen: set[tuple[str, str]] = set()
            for item in (self.web_provider() or [])[:8]:
                url = str(item.get("url") or "")
                page_title = str(item.get("title") or "")
                if not url:
                    continue
                web_key = (url, page_title)
                seen.add(web_key)
                if web_key not in self._last_web_keys:
                    self._insert(now=int(time.time()), kind="web", app_id="",
                                 title=page_title, category="browsing", url=url)
            self._last_web_keys = seen

    def _insert(self, **values: Any) -> None:
        with self._lock, self._connect() as db:
            db.execute("""
                INSERT INTO activity (ts, kind, app_id, title, category, url,
                                      media_title, media_artist)
                VALUES (:ts, :kind, :app_id, :title, :category, :url,
                        :media_title, :media_artist)
            """, {
                "ts": int(values.get("ts") or time.time()),
                "kind": str(values.get("kind") or "app"),
                "app_id": str(values.get("app_id") or ""),
                "title": str(values.get("title") or ""),
                "category": str(values.get("category") or "other"),
                "url": str(values.get("url") or ""),
                "media_title": str(values.get("media_title") or ""),
                "media_artist": str(values.get("media_artist") or ""),
            })
            cutoff = int(time.time()) - self.retention_days * 86400
            db.execute("DELETE FROM activity WHERE ts < ?", (cutoff,))
            db.commit()

    def clear(self) -> int:
        with self._lock, self._connect() as db:
            cur = db.execute("DELETE FROM activity")
            db.commit()
            return int(cur.rowcount or 0)

    def _rows(self, hours: int = 24) -> list[dict]:
        since = int(time.time()) - max(1, int(hours)) * 3600
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM activity WHERE ts >= ? ORDER BY ts ASC",
                (since,)).fetchall()
        return [dict(row) for row in rows]

    def rows(self, hours: int = 24) -> list[dict]:
        return self._rows(hours)

    def summary(self, hours: int = 24) -> dict:
        rows = self._rows(hours)
        if not rows:
            return {"ok": True, "hours": hours, "events": 0, "categories": {},
                    "apps": [], "media": [], "web": [], "timeline": []}
        now = int(time.time())
        app_rows = [row for row in rows if row["kind"] == "app"]
        web_rows = [row for row in rows if row["kind"] == "web"]
        categories: dict[str, float] = {}
        apps: dict[str, float] = {}
        media: dict[str, float] = {}
        timeline = []
        for index, row in enumerate(app_rows):
            end = app_rows[index + 1]["ts"] if index + 1 < len(app_rows) else now
            duration = max(1, min(3600, end - int(row["ts"])))
            category = row["category"] or "other"
            categories[category] = categories.get(category, 0) + duration
            app_key = row["app_id"] or row["title"] or "unknown"
            apps[app_key] = apps.get(app_key, 0) + duration
            media_key = " - ".join(filter(None, (row["media_artist"], row["media_title"])))
            if media_key:
                media[media_key] = media.get(media_key, 0) + duration
            timeline.append({
                "ts": row["ts"], "kind": "app", "app_id": row["app_id"],
                "title": row["title"], "category": category,
                "duration": int(duration), "media": media_key,
            })
        web: dict[str, dict] = {}
        for row in web_rows:
            web[row["url"]] = {"url": row["url"], "title": row["title"],
                               "ts": row["ts"]}
            timeline.append({"ts": row["ts"], "kind": "web",
                             "title": row["title"], "url": row["url"],
                             "category": "browsing", "duration": 0})
        def ranked(items: dict[str, float]) -> list[dict]:
            return [{"name": key, "seconds": int(value)} for key, value in
                    sorted(items.items(), key=lambda item: item[1], reverse=True)[:8]]
        timeline.sort(key=lambda item: item["ts"])
        return {
            "ok": True, "hours": hours, "events": len(rows),
            "categories": {key: int(value) for key, value in
                           sorted(categories.items(), key=lambda item: item[1], reverse=True)},
            "apps": ranked(apps), "media": ranked(media),
            "web": list(web.values())[:8], "timeline": timeline[-100:],
        }

    def recommendations(self, limit: int = 3) -> dict:
        data = self.summary(24 * 30)
        suggestions: list[dict] = []
        categories = data.get("categories") or {}
        apps = data.get("apps") or []
        media = data.get("media") or []
        web = data.get("web") or []
        if media:
            top = media[0]["name"]
            suggestions.append({
                "id": "music",
                "type": "music",
                "title": "继续听 " + top,
                "reason": "你最近经常播放这首歌，可能还想继续。",
                "goal": "打开QQ音乐播放" + top.split(" - ")[-1],
            })
        gaming = [item for item in apps if classify(item["name"], "") == "gaming"]
        if gaming:
            game_name = self.name_resolver(gaming[0]["name"]) if self.name_resolver else gaming[0]["name"]
            suggestions.append({
                "id": "game",
                "type": "game",
                "title": "来一局 " + game_name,
                "reason": "这是你最近投入时间较多的游戏。",
                "goal": "打开" + game_name,
            })
        coding = int(categories.get("coding") or 0)
        if coding >= 3600:
            suggestions.append({
                "id": "coding-break",
                "type": "habit",
                "title": "写代码有一段时间了，先休息一下？",
                "reason": f"最近 30 天你在编码上累计约 {coding // 3600} 小时。",
                "goal": "打开设置",
            })
        if web:
            suggestions.append({
                "id": "web",
                "type": "video" if any(token in web[0]["url"] for token in
                                       ("bilibili", "youtube", "v.qq", "douyin")) else "reading",
                "title": "继续看看：" + (web[0]["title"] or web[0]["url"]),
                "reason": "这是你最近访问过的页面。",
                "goal": "打开Chrome搜索" + (web[0]["title"] or web[0]["url"]),
            })
        return {"ok": True, "generated_at": int(time.time()),
                "suggestions": suggestions[:max(1, int(limit))],
                "summary": {"categories": categories, "apps": apps[:4],
                            "media": media[:3]}}

    def timeline(self, hours: int = 24) -> dict:
        return {"ok": True, "hours": hours, "events": self._rows(hours)}
