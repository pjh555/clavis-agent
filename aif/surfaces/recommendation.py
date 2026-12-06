"""Context-aware, app-grounded recommendation engine.

The engine now does more than rank a static template list:

* it learns time-of-day / weekday usage patterns from the activity database;
* it resolves the focused window to a *real* app with capabilities via
  :mod:`aif.surfaces.apps` (no more "generic activity switch" bubbles);
* it combines explicit knowledge-base preferences with observed behaviour,
  session length and app transitions;
* it generates app-appropriate *companion strategies* (listen together and
  talk about the song, play together and encourage, watch together, read
  together) instead of a one-size-fits-all "go do X" prompt;
* it suppresses recent/dismissed/low-confidence suggestions and enforces a
  global cooldown so a window switch never spams the bubble.
"""
from __future__ import annotations

import datetime as _dt
import math
import re
import time
from collections import defaultdict

from .apps import clean_app_id, describe_app, resolve_app

_BUCKETS = (
    ("late-night", range(0, 6)),
    ("morning", range(6, 11)),
    ("noon", range(11, 14)),
    ("afternoon", range(14, 17)),
    ("evening", range(17, 22)),
    ("night", range(22, 24)),
)

_VIDEO_RE = re.compile(r"bilibili|youtube|v\.qq|douyin|iqiyi|youku|电影|视频", re.I)
_GAME_RE = re.compile(r"game|steam|sgame|speedmobile|yyslscn|王者|飞车", re.I)
_MUSIC_RE = re.compile(r"qqmusic|music|spotify|网易云|音乐|song", re.I)

# Weights are explicit so behaviour can be tuned without rewriting the model.
_WEIGHTS = {
    "affinity": 1.3,
    "transition": 0.8,
    "recency": 0.9,
    "frequency": 0.6,
    "explicit": 1.4,
    "congruence": 0.8,
    "companion": 0.9,
}
_MIN_CONFIDENCE = 0.35
_DEFAULT_MIN_INTERVAL = 15 * 60
_REPEAT_AFTER = 3 * 3600
_QUIET_HOURS = range(0, 7)


_BUCKET_LABELS = {
    "late-night": "深夜", "morning": "早上", "noon": "中午",
    "afternoon": "下午", "evening": "傍晚", "night": "晚上", "day": "白天",
}


def _bucket(hour: int) -> str:
    for name, hours in _BUCKETS:
        if hour in hours:
            return name
    return "day"


def _bucket_label(hour: int) -> str:
    return _BUCKET_LABELS.get(_bucket(hour), "白天")


def _friendly(value: str) -> str:
    value = str(value or "").strip()
    if not value:
        return "这个应用"
    if value.startswith("com.") or value.startswith("ai.") or value.endswith(".desktop"):
        return clean_app_id(value)
    value = value.replace("speedmobile", "QQ飞车").replace("sgame", "王者荣耀")
    value = value.replace("yyslscn", "燕云十六声")
    return value


def _age_weight(ts: float, now: float, window: float = 24 * 3600) -> float:
    return max(0.0, 1.0 - max(0.0, now - float(ts or now)) / window)


def _freq_weight(count: float) -> float:
    return min(1.0, math.log1p(max(0.0, count)) / 3.0)


class RecommendationEngine:
    def __init__(self, activity, knowledge, *, clock=time.time,
                 min_interval: float = _DEFAULT_MIN_INTERVAL):
        self.activity = activity
        self.knowledge = knowledge
        self.clock = clock
        self.min_interval = max(0.0, float(min_interval))
        self._last_prompt_ts: float | None = None

    # ------------------------------------------------------------------
    # Evidence gathering
    # ------------------------------------------------------------------
    def _patterns(self, now: float) -> dict:
        rows = self.activity.rows(24 * 60)
        app_rows = [row for row in rows if row.get("kind") == "app"]
        web_rows = [row for row in rows if row.get("kind") == "web"]
        by_hour_category: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        by_weekday_category: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        by_hour_app: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        app_totals: dict[str, float] = defaultdict(float)
        app_names: dict[str, str] = {}
        media: dict[str, dict] = {}
        web: dict[str, dict] = {}
        transitions: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for index, row in enumerate(app_rows):
            if index > 0:
                previous = str(app_rows[index - 1].get("category") or "other")
                current = str(row.get("category") or "other")
                transitions[previous][current] += 1
            ts = int(row.get("ts") or 0)
            end = int(app_rows[index + 1].get("ts") or now) if index + 1 < len(app_rows) else int(now)
            duration = max(1, min(3600, end - ts))
            category = str(row.get("category") or "other")
            stamp = _dt.datetime.fromtimestamp(ts)
            by_hour_category[stamp.hour][category] += duration
            by_weekday_category[stamp.weekday()][category] += duration
            app_id = str(row.get("app_id") or row.get("title") or "")
            if app_id:
                by_hour_app[stamp.hour][app_id] += duration
                app_totals[app_id] += duration
                app_names[app_id] = _friendly(app_id)
            artist = str(row.get("media_artist") or "")
            title = str(row.get("media_title") or "")
            if title or artist:
                key = " - ".join(filter(None, (artist, title)))
                item = media.setdefault(key, {"key": key, "artist": artist,
                                               "title": title, "count": 0, "seconds": 0,
                                               "last": 0})
                item["count"] += 1
                item["seconds"] += duration
                item["last"] = max(item["last"], ts)
        for row in web_rows:
            url = str(row.get("url") or "")
            if not url:
                continue
            item = web.setdefault(url, {"url": url, "title": str(row.get("title") or ""),
                                         "count": 0, "last": 0})
            item["count"] += 1
            item["last"] = max(item["last"], int(row.get("ts") or 0))
        last_category = str(app_rows[-1].get("category") or "other") if app_rows else "other"
        latest_media = next((row for row in reversed(app_rows)
                             if row.get("media_title") or row.get("media_artist")), None)
        return {"app_rows": app_rows, "by_hour_category": by_hour_category,
                "by_weekday_category": by_weekday_category,
                "by_hour_app": by_hour_app, "app_totals": app_totals,
                "app_names": app_names, "media": media, "web": web,
                "transitions": transitions, "last_category": last_category,
                "latest_media": latest_media,
                "total_app_seconds": sum(app_totals.values()) or 1}

    def _session(self, app_rows: list[dict], now: float, category: str) -> dict:
        if not app_rows:
            return {"category": category, "events": 0, "seconds": 0}
        run = 0
        for row in reversed(app_rows):
            if str(row.get("category") or "other") != category:
                break
            run += 1
        first_ts = int(app_rows[-run].get("ts") or now) if run else int(now)
        return {"category": category, "events": run,
                "seconds": max(0, min(7200, int(now) - first_ts))}

    def _context(self, now: float) -> dict:
        stamp = _dt.datetime.fromtimestamp(now)
        hour = stamp.hour
        window = self.activity.window_provider() or {}
        identity = resolve_app(window)
        title = str(window.get("title") or "")
        return {"now": int(now), "hour": hour, "weekday": stamp.weekday(),
                "bucket": _bucket(hour), "weekend": stamp.weekday() >= 5,
                "current_app": identity.app_id, "current_title": title,
                "current_category": identity.category,
                "app": identity.as_dict(), "app_name": identity.name,
                "app_description": describe_app(identity),
                "capabilities": list(identity.capabilities),
                "meal": 11 <= hour < 14 or 17 <= hour < 20,
                "evening": 17 <= hour < 24,
                "late": hour >= 22 or hour < 6,
                "quiet": hour in _QUIET_HOURS}

    # ------------------------------------------------------------------
    # Companion strategies
    # ------------------------------------------------------------------
    def _companion(self, strategy: str, context: dict, patterns: dict,
                   explicit: dict, session: dict) -> dict | None:
        """Build an app-grounded 'do it together' suggestion."""
        app = context["app"]
        app_name = context["app_name"]
        capability = set(context["capabilities"])

        if strategy == "music_together":
            latest = patterns.get("latest_media") or {}
            songs = sorted(patterns["media"].values(),
                           key=lambda item: (item.get("count", 0), item.get("last", 0)),
                           reverse=True)
            song = songs[0] if songs else None
            title = str(latest.get("media_title") or (song or {}).get("title") or "")
            artist = str(latest.get("media_artist") or (song or {}).get("artist") or "")
            if not title and not artist and not capability.intersection({"play", "lyrics", "next"}):
                return None
            song_label = "《" + title + "》" if title else "这首歌"
            artist_label = f" - {artist}" if artist else ""
            taste = explicit.get("music") or ""
            grounding = f"{song_label}{artist_label}"
            taste_line = f"用户记录过喜欢{taste}，" if taste else ""
            return {
                "id": "companion:music:" + (song["key"] if song else (title or app_name)),
                "type": "music", "domain": "music", "strategy": "music_together",
                "title": "一起听 " + grounding,
                "reason": f"检测到你正在{app_name}听{song_label}{artist_label}，"
                          "我可以顺着歌名、歌手和你的口味聊几句，不用你分心切窗口。",
                "goal": (f"用户正在{app_name}听{song_label}{artist_label}。"
                         f"{taste_line}请用一两句说出你对这首歌真实的感受（基于歌名、歌手和你确实知道的公开信息，"
                         "不要编造歌词或细节），然后问用户最喜欢这首歌的哪一部分；语气像一起听歌的朋友，简短自然。"),
                "score": 2.5, "confidence": 0.9 if title else 0.55,
                "evidence": {"song": grounding, "app": app_name,
                             "count": (song or {}).get("count", 0)},
                "grounding": grounding,
            }

        if strategy == "game_together":
            game_weights = patterns["by_hour_app"].get(context["hour"], {})
            games = [(app_id, seconds) for app_id, seconds in game_weights.items()
                     if _GAME_RE.search(app_id)]
            if not games:
                games = [(app_id, seconds) for app_id, seconds in patterns["app_totals"].items()
                         if _GAME_RE.search(app_id)]
            games.sort(key=lambda item: item[1], reverse=True)
            game = patterns["app_names"].get(games[0][0], _friendly(games[0][0])) if games else app_name
            minutes = session["seconds"] // 60 if session["category"] == "gaming" else 0
            session_line = f"这一局已经玩了约 {minutes} 分钟，" if minutes >= 5 else ""
            return {
                "id": "companion:game:" + game,
                "type": "game", "domain": "game", "strategy": "game_together",
                "title": "陪你玩 " + game,
                "reason": f"你在玩{game}，{session_line}我可以陪你聊战术、复盘或单纯给你加加油。",
                "goal": (f"用户正在玩{game}。{session_line}请发一条很短的陪玩消息："
                         "语气轻快、鼓励但不打扰操作，可以说一句具体的加油或观察，"
                         "并给用户一个选择：要不要你帮忙查攻略或复盘这局。不要长篇大论。"),
                "score": 2.4, "confidence": 0.85 if games else 0.5,
                "evidence": {"game": game, "session_seconds": session["seconds"]},
                "grounding": game,
            }

        if strategy == "video_together":
            videos = [item for item in patterns["web"].values()
                      if _VIDEO_RE.search((item.get("url") or "") + " " + (item.get("title") or ""))]
            videos.sort(key=lambda item: item.get("last", 0), reverse=True)
            latest = videos[0] if videos else None
            subject = (latest or {}).get("title") or context["current_title"] or "这个视频"
            return {
                "id": "companion:video:" + ((latest or {}).get("url") or subject),
                "type": "video", "domain": "video", "strategy": "video_together",
                "title": "陪你看：" + subject,
                "reason": f"你正在{app_name}看视频，我可以安安静静陪着，看完帮你一起梳理或聊聊感受。",
                "goal": (f"用户正在{app_name}看《{subject}》。请说一句很轻的陪看的话（不要剧透、不要刷屏），"
                         "告诉用户看完可以找你聊感受或让你总结要点；先不要主动长篇分析画面。"),
                "score": 2.2, "confidence": 0.8 if latest else 0.5,
                "evidence": {"subject": subject, "app": app_name},
                "grounding": subject,
            }

        if strategy == "doc_together":
            subject = context["current_title"] or "当前文档"
            return {
                "id": "companion:doc:" + subject,
                "type": "habit", "domain": "docs", "strategy": "doc_together",
                "title": "一起读：" + subject,
                "reason": f"检测到你在{app_name}处理文档，我可以帮你划重点或把要点讲清楚。",
                "goal": (f"用户正在{app_name}查看《{subject}》。请先问用户是否需要你帮忙总结这一段、"
                         "划重点或续写；得到同意后再读取当前页面，不要擅自改动文档。"),
                "score": 1.9, "confidence": 0.7,
                "evidence": {"document": subject, "app": app_name},
                "grounding": subject,
            }

        if strategy == "focus_nudge":
            coding = int(patterns["by_hour_category"].get(context["hour"], {}).get("coding", 0))
            if context["current_category"] != "coding" or coding < 45 * 60:
                return None
            return {
                "id": "break:coding", "type": "habit", "domain": "activity",
                "strategy": "focus_nudge",
                "title": "写代码有一会儿了，起来走走？",
                "reason": f"你在这个时段已经持续编码约 {coding // 60} 分钟。",
                "goal": "", "score": 2.3, "confidence": 0.8,
                "evidence": {"coding_seconds": coding, "current_app": context["current_app"]},
                "grounding": app_name,
            }

        # chat_together / browse_together / general are intentionally quiet by
        # default: proactive messages about private chats or generic browsing
        # feel invasive.  They stay available as explicit user-invoked skills.
        return None

    # ------------------------------------------------------------------
    # Scoring helpers
    # ------------------------------------------------------------------
    def _add(self, out: list[dict], item: dict) -> list[dict]:
        score = float(item.get("score", 0) or 0)
        if score <= 0:
            return out
        item["score"] = round(score, 4)
        item.setdefault("confidence", 0.6)
        out.append(item)
        return out

    def recommend(self, now: float | None = None, limit: int = 5) -> dict:
        now = float(now if now is not None else self.clock())
        context = self._context(now)
        patterns = self._patterns(now)
        session = self._session(patterns["app_rows"], now, context["current_category"])
        profile = self.knowledge.profile(80)
        domains: dict[str, list[str]] = profile.get("domains") or {}
        history = self.knowledge.recommendation_history(30)
        by_id = {str(item.get("id")): item for item in history}
        suggestions: list[dict] = []
        hour_weights = patterns["by_hour_category"].get(context["hour"], {})
        weekday_weights = patterns["by_weekday_category"].get(context["weekday"], {})
        total_hour = sum(hour_weights.values()) or 1
        total_weekday = sum(weekday_weights.values()) or 1
        current_category = context["current_category"]
        if current_category == "other":
            current_category = str(patterns.get("last_category") or "other")
        transitions = patterns.get("transitions") or {}
        weights = _WEIGHTS

        def affinity(category: str) -> float:
            return (hour_weights.get(category, 0) / total_hour) * 2.0 + \
                   (weekday_weights.get(category, 0) / total_weekday) * 0.8

        def transition(category: str) -> float:
            row = transitions.get(current_category) or {}
            total = sum(row.values()) or 1
            return (row.get(category, 0) / total) * 0.8

        def feedback_adjust(item_id: str) -> float:
            row = by_id.get(item_id)
            if not row:
                return 0
            status = str(row.get("status") or "")
            age = now - float(row.get("created_ts") or now)
            if status == "dismiss":
                return -4.0 if age < 7 * 86400 else -1.0
            if status == "accept":
                return 1.2 if age < 2 * 86400 else 0.2
            if age < 6 * 3600:
                return -1.0
            return 0

        def explicit(domain: str) -> str:
            values = domains.get(domain) or []
            return str(values[0]) if values else ""

        def congruence(category: str) -> float:
            if category == context["app"]["category"]:
                return 1.0
            if category == "music" and "play" in context["capabilities"]:
                return 0.6
            if category == "game" and "match" in context["capabilities"]:
                return 0.6
            return 0.0

        def factors(base: float, category: str, *, ts: float = now, count: float = 0,
                    explicit_value: str = "", companion: bool = False) -> float:
            return (base
                    + weights["affinity"] * affinity(category)
                    + weights["transition"] * transition(category)
                    + weights["recency"] * _age_weight(ts, now)
                    + weights["frequency"] * _freq_weight(count)
                    + (weights["explicit"] if explicit_value else 0.0)
                    + weights["congruence"] * congruence(category)
                    + (weights["companion"] if companion else 0.0)
                    + feedback_adjust(category))

        explicit_values = {domain: explicit(domain)
                           for domain in ("food", "game", "video", "activity", "shopping", "music")}

        # 1. Companion suggestion matched to the app actually in focus.
        companion = self._companion(context["app"]["companion"], context, patterns,
                                    explicit_values, session)
        if companion:
            category = str(companion.get("domain") or "activity")
            companion["score"] = factors(
                float(companion.get("score", 0)), category,
                ts=(patterns.get("latest_media") or {}).get("ts", now),
                count=(companion.get("evidence") or {}).get("count", 0),
                explicit_value=explicit_values.get(category, ""), companion=True)
            self._add(suggestions, companion)

        # 2. Behavioural patterns -> real recommendations, not raw history.
        #    The history is evidence for a taste profile; the suggestion is a
        #    *variation* grounded in that profile.
        def taste_basis(category: str, item: dict | None = None) -> str:
            label = _bucket_label(context["hour"])
            if category == "music" and item:
                return (f"你在{label}时段反复播放{item.get('key')}共 {item.get('count')} 次，"
                        "说明偏好这类歌")
            if category == "game" and item:
                return (f"你在{label}时段玩{item.get('name')}累计约 {item.get('seconds', 0) // 60} 分钟，"
                        "是稳定的兴趣")
            if category == "video" and item:
                return f"你最近在{label}时段反复访问{item.get('title') or item.get('url')}这类内容"
            totals = patterns.get("by_hour_category", {}).get(context["hour"], {})
            top = max(totals.items(), key=lambda pair: pair[1]) if totals else (category, 0)
            return f"你在{label}时段主要花时间在{top[0]}（约 {int(top[1]) // 60} 分钟）"

        media = sorted(patterns["media"].values(),
                       key=lambda item: (item.get("count", 0), item.get("last", 0)),
                       reverse=True)
        if media:
            item = media[0]
            key = item["key"]
            artist = str(item.get("artist") or item.get("title") or key)
            score = factors(1.1, "music", ts=item["last"], count=item["count"],
                            explicit_value=explicit_values.get("music", ""))
            score += 0.8 if context["evening"] else 0
            score += feedback_adjust("music:" + key)
            self._add(suggestions, {
                "id": "music:" + key, "type": "music", "domain": "music",
                "title": f"今晚换{artist}同类歌单，别单曲循环。",
                "reason": taste_basis("music", item),
                "goal": "打开QQ音乐搜索和" + artist + "风格相近的歌单",
                "score": score, "confidence": 0.7 + 0.2 * _freq_weight(item["count"]),
                "novelty": 0.65,
                "basis": taste_basis("music", item),
                "evidence": {"count": item["count"], "bucket": context["bucket"]},
            })

        game_weights = patterns["by_hour_app"].get(context["hour"], {})
        games = [(app, seconds) for app, seconds in game_weights.items() if _GAME_RE.search(app)]
        if not games:
            games = [(app, seconds) for app, seconds in patterns["app_totals"].items()
                     if _GAME_RE.search(app)]
        games.sort(key=lambda item: item[1], reverse=True)
        if games:
            app, seconds = games[0]
            name = patterns["app_names"].get(app, _friendly(app))
            score = factors(1.3, "game", count=seconds / 120,
                            explicit_value=explicit_values.get("game", ""))
            score += 0.7 if context["weekend"] else 0
            score += feedback_adjust("game:" + app)
            basis = taste_basis("game", {"name": name, "seconds": seconds})
            self._add(suggestions, {
                "id": "game:" + app, "type": "game", "domain": "game",
                "title": f"{name}该换打法了：先练英雄再排位。",
                "reason": basis,
                "goal": "打开" + name + "并尝试一种和上次不同的玩法或英雄",
                "score": score, "confidence": 0.65 + 0.25 * min(1.0, seconds / 1800),
                "novelty": 0.55, "basis": basis,
                "evidence": {"seconds": int(seconds)},
            })

        videos = [item for item in patterns["web"].values()
                  if _VIDEO_RE.search((item.get("url") or "") + " " + (item.get("title") or ""))]
        if videos:
            item = max(videos, key=lambda value: value.get("last", 0))
            score = factors(0.9, "video", ts=item["last"],
                            explicit_value=explicit_values.get("video", ""))
            score += 0.8 if context["evening"] else 0
            score += feedback_adjust("video:" + item["url"])
            basis = taste_basis("video", item)
            self._add(suggestions, {
                "id": "video:" + item["url"], "type": "video", "domain": "video",
                "title": "这类看太多了，今晚换个小众题材。",
                "reason": basis,
                "goal": "打开Chrome搜索与" + (item["title"] or "相似主题") + "不同题材的内容",
                "score": score, "confidence": 0.65 + 0.25 * _age_weight(item["last"], now),
                "novelty": 0.6, "basis": basis,
                "evidence": {"last": item["last"]},
            })

        # 3. Explicit preferences: treat them as taste evidence and offer a
        #    concrete next step, instead of echoing the stored value verbatim.
        for domain, value in explicit_values.items():
            if not value:
                continue
            if domain == "food":
                if not context["meal"]:
                    continue
                score = 2.5 + feedback_adjust("pref:food")
                self._add(suggestions, {
                    "id": "pref:food", "type": "habit", "domain": "food",
                    "title": "这个点就吃 " + value + "。",
                    "reason": "你在本地知识库记录过这个偏好，而且现在接近用餐时间。",
                    "goal": "打开Chrome搜索" + value + " 附近", "score": score,
                    "confidence": 0.9, "novelty": 0.2,
                    "basis": "显式偏好：" + value, "evidence": {"preference": value},
                })
            elif domain == "game":
                score = 2.0 + feedback_adjust("pref:game") + affinity("gaming")
                self._add(suggestions, {
                    "id": "pref:game", "type": "game", "domain": "game",
                    "title": value + " 换种模式玩，别老一套。",
                    "reason": "你记录过这个游戏偏好，可以去试试不同模式。",
                    "goal": "打开" + value,
                    "score": score, "confidence": 0.9, "novelty": 0.4,
                    "basis": "显式偏好：" + value, "evidence": {"preference": value},
                })
            elif domain in ("video", "activity", "shopping", "music"):
                score = 1.5 + feedback_adjust("pref:" + domain)
                goal = ("打开QQ音乐搜索与" + value + "相近的歌" if domain == "music"
                        else "打开Chrome搜索" + value + " 相关的新内容")
                self._add(suggestions, {
                    "id": "pref:" + domain,
                    "type": domain if domain in ("music", "video") else "habit",
                    "domain": domain,
                    "title": ("听点跟" + value + "相近的，别重复老歌单。" if domain == "music"
                              else "看看跟" + value + "相关的新内容。"),
                    "reason": "来自你本地知识库中的明确偏好。", "goal": goal,
                    "score": score, "confidence": 0.9, "novelty": 0.45,
                    "basis": "显式偏好：" + value, "evidence": {"preference": value},
                })

        # 4. Rank, deduplicate and apply maximal marginal relevance so the
        # bubble never shows two near-identical "go play X" cards in a row.
        unique: dict[str, dict] = {}
        for item in suggestions:
            if item["id"] not in unique or item["score"] > unique[item["id"]]["score"]:
                unique[item["id"]] = item
        ranked = sorted(unique.values(),
                        key=lambda item: float(item.get("confidence", 0)) * float(item["score"]),
                        reverse=True)
        ranked = [item for item in ranked if float(item.get("confidence", 0)) >= _MIN_CONFIDENCE]
        ranked = [item for item in ranked
                  if not (by_id.get(item["id"], {}).get("status") == "dismiss"
                          and now - float(by_id[item["id"]].get("created_ts") or now) < 7 * 86400)]
        ranked = [item for item in ranked
                  if now - float(by_id.get(item["id"], {}).get("created_ts") or 0) >= _REPEAT_AFTER]

        final: list[dict] = []
        seen_domains: set[str] = set()
        for item in ranked:
            domain = str(item.get("domain") or item.get("type") or "")
            # Highest-ranked card wins per domain; an app-grounded companion
            # card outranks the generic "go do X" card because of its confidence.
            if domain in seen_domains:
                continue
            seen_domains.add(domain)
            final.append(item)
            if len(final) >= max(1, int(limit)):
                break

        # 5. Cooldown and quiet hours: a window switch must not re-trigger the
        # bubble.  Suggestions are still logged so explicit feedback works.
        cooling = (self._last_prompt_ts is not None
                   and 0 <= now - self._last_prompt_ts < self.min_interval)
        quiet = context["quiet"] and not any(
            str(item.get("strategy") or "") == "focus_nudge" for item in final)
        if cooling or quiet:
            final = []

        hour_totals = {hour: sum(cats.values())
                       for hour, cats in patterns["by_hour_category"].items()}
        learned_hours = [hour for hour, _ in sorted(
            hour_totals.items(), key=lambda item: item[1], reverse=True)[:4]
            if hour_totals[hour] > 0]
        schedule = _schedule(patterns, fallback=learned_hours or [9, 12, 18, 21])
        minute = _dt.datetime.fromtimestamp(now).minute
        has_companion = any(str(item.get("id") or "").startswith("companion:")
                            for item in final)
        due = bool(final) and ((context["hour"] in schedule and minute <= 12) or has_companion)
        if final:
            for item in final:
                item["created_ts"] = int(now)
                self.knowledge.log_recommendation(item)
            if due:
                self._last_prompt_ts = now
        next_hour = next((hour for hour in schedule if hour > context["hour"]), schedule[0])
        companion_card = final[0] if final and str(final[0].get("id") or "").startswith("companion:") else None
        return {
            "ok": True, "generated_at": int(now), "context": context,
            "due": due, "schedule": schedule,
            "next_reminder": f"{next_hour:02d}:00",
            "suggestions": final,
            "live": {"app": context["app"], "session": session,
                     "now_playing": ((patterns.get("latest_media") or {}).get("media_title") or ""),
                     "window_title": context["current_title"],
                     "observed_at": int(now)},
            "companion": ({"strategy": companion_card["strategy"],
                           "prompt": companion_card.get("goal", ""),
                           "grounding": companion_card.get("grounding", "")}
                          if companion_card else {"strategy": "idle", "prompt": "", "grounding": ""}),
            "summary": {"top_categories": dict(sorted(
                ((key, int(value)) for key, value in hour_weights.items()),
                key=lambda item: item[1], reverse=True)[:5]),
                "total_seconds": int(patterns["total_app_seconds"]),
                "transitions": {key: dict(value) for key, value in transitions.items()}},
        }


def _schedule(patterns: dict, *, fallback: list[int] | None = None) -> list[int]:
    hour_totals = {hour: sum(cats.values())
                   for hour, cats in patterns["by_hour_category"].items()}
    learned = [hour for hour, _ in sorted(
        hour_totals.items(), key=lambda item: item[1], reverse=True)[:4]
        if hour_totals[hour] > 0]
    return sorted(learned or fallback or [9, 12, 18, 21])
