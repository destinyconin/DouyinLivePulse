# -*- coding: utf-8 -*-
"""
Twitch Live Monitoring & Recording Engine for Douyin Live Pulse.

Provides full feature parity with RoomMonitorSession & TikTokRoomSession:
- Auto-detects Twitch inputs: https://www.twitch.tv/<login>, twitch.tv/<login>, tw:<login>, twitch:<login>
- Canonical room ID: tw:<login> (isolated from Douyin, TikTok, and YouTube IDs)
- Zero-cookie public GraphQL metadata & PlaybackAccessToken -> Usher HLS master manifest parsing
  (FULL_HD1 1080p60 / HD1 720p / SD1 480p / SD2 360p, muxed H.264 + AAC)
- Automatic Usher token refresh right before recording & during long live broadcasts
- Real-time anonymous IRC WebSocket (wss://irc-ws.chat.twitch.tv:443) for chat, Cheer bits & subs
- 24h background scheduling, auto-record on live, 30-min offline auto-stop countdown,
  7-day SQLite history, and lossless FFmpeg MPEG-TS -> avc3 faststart MP4 recording!
"""

from __future__ import annotations

import os
import random
import re
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

import websocket
from curl_cffi import requests as creq
from loguru import logger

from app.analytics_engine import LiveAnalyticsEngine
from app.config import normalize_room_task
from app.ecom_tracker import EcomTracker
from app.pk_tracker import PKTracker
from app.recorder import FFmpegRecorder, _is_safe_stream_url, select_stream_pair
from app.stats_aggregator import StatsAggregator

BJ_TZ = ZoneInfo("Asia/Shanghai")

TWITCH_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
TWITCH_GQL_URL = "https://gql.twitch.tv/gql"
TWITCH_IRC_WS_URL = "wss://irc-ws.chat.twitch.tv:443"
DIRECT_PROXIES = {"http": "", "https": ""}

_TW_LOGIN_RE = re.compile(r"^[a-zA-Z0-9_]{2,25}$")
_TW_URL_RE = re.compile(
    r"(?:https?://)?(?:(?:www|m|go)\.)?twitch\.tv/(?:popout/|embed/)?([a-zA-Z0-9_]{2,25})(?:[/?#]|$)",
    re.IGNORECASE,
)
_TW_PLAYER_URL_RE = re.compile(
    r"(?:https?://)?player\.twitch\.tv/\?[^\s#]*\bchannel=([a-zA-Z0-9_]{2,25})(?:[&#]|$)",
    re.IGNORECASE,
)
_TW_RESERVED_PATHS = frozenset({
    "directory", "videos", "downloads", "settings", "search", "subscriptions",
    "inventory", "drops", "wallet", "login", "signup", "turbo", "p", "jobs",
    "moderator", "u", "broadcast", "friends", "messages", "prime", "store",
    "team", "teams", "clip", "clips", "collections", "schedule", "about",
})

_GQL_CHANNEL_AND_TOKEN = """
query($login: String!, $playerType: String!) {
  user(login: $login) {
    id
    login
    displayName
    profileImageURL(width: 150)
    followers {
      totalCount
    }
    stream {
      id
      title
      viewersCount
      createdAt
      game {
        name
      }
    }
  }
  streamPlaybackAccessToken(
    channelName: $login,
    params: { platform: "web", playerBackend: "mediaplayer", playerType: $playerType }
  ) {
    value
    signature
  }
}
"""


def parse_twitch_input(raw_input: str) -> str | None:
    """
    Detect if `raw_input` is a Twitch channel reference.
    Returns canonical live_id `'tw:<login>'`, or None if not Twitch.
    """
    text = str(raw_input or "").strip()
    if not text:
        return None

    low = text.lower()
    if low.startswith("tw:"):
        login = text[3:].strip().lstrip("@").split("/")[0].split("?")[0].lower()
        if _TW_LOGIN_RE.match(login) and login not in _TW_RESERVED_PATHS:
            return f"tw:{login}"
        raise ValueError("无效的 Twitch 频道名，请输入如 https://www.twitch.tv/channel 或 tw:channel")

    if low.startswith("twitch:"):
        login = text[7:].strip().lstrip("@").split("/")[0].split("?")[0].lower()
        if _TW_LOGIN_RE.match(login) and login not in _TW_RESERVED_PATHS:
            return f"tw:{login}"
        raise ValueError("无效的 Twitch 频道名")

    m_pl = _TW_PLAYER_URL_RE.search(text)
    if m_pl:
        login = m_pl.group(1).lower()
        if login not in _TW_RESERVED_PATHS:
            return f"tw:{login}"

    m = _TW_URL_RE.search(text)
    if m:
        login = m.group(1).lower()
        if login in _TW_RESERVED_PATHS:
            raise ValueError("请输入具体的 Twitch 主播频道链接（例如 https://www.twitch.tv/shroud）")
        return f"tw:{login}"

    return None


def is_twitch_room_id(live_id: str) -> bool:
    return str(live_id or "").strip().lower().startswith("tw:")


def parse_twitch_hls_master(m3u8_text: str, base_url: str = "") -> dict[str, Any]:
    """
    Parse Twitch Usher master `.m3u8` into DouyinLivePulse quality tiers:
    FULL_HD1 (source / >=1080p), HD1 (~720p), SD1 (~480p), SD2 (<=360p).
    Skips audio_only unless no video rendition exists.
    """
    lines = [ln.strip() for ln in str(m3u8_text or "").splitlines() if ln.strip()]
    variants: list[dict[str, Any]] = []
    for idx, ln in enumerate(lines):
        if not ln.startswith("#EXT-X-STREAM-INF:"):
            continue
        if idx + 1 >= len(lines):
            continue
        uri = lines[idx + 1]
        if uri.startswith("#"):
            continue
        full_url = urllib.parse.urljoin(base_url, uri) if base_url else uri
        if not _is_safe_stream_url(full_url):
            continue
        attrs = ln[len("#EXT-X-STREAM-INF:"):]
        m_bw = re.search(r"BANDWIDTH=(\d+)", attrs)
        m_res = re.search(r"RESOLUTION=(\d+)x(\d+)", attrs)
        m_vid = re.search(r'VIDEO="([^"]+)"', attrs)
        bw = int(m_bw.group(1)) if m_bw else 0
        w = int(m_res.group(1)) if m_res else 0
        h = int(m_res.group(2)) if m_res else 0
        vgroup = (m_vid.group(1) if m_vid else "").lower()
        is_audio_only = ("audio_only" in vgroup) or (h == 0 and w == 0 and "avc" not in attrs.lower() and "hev" not in attrs.lower() and "hvc" not in attrs.lower())
        variants.append({
            "url": full_url,
            "bw": bw,
            "width": w,
            "height": h,
            "is_source": vgroup == "chunked",
            "is_audio_only": is_audio_only,
        })

    video_vars = [v for v in variants if not v["is_audio_only"]]
    if not video_vars:
        fallback = variants[0]["url"] if variants else ""
        return {"flv": {}, "hls": {"SD2": fallback} if fallback else {}, "default": fallback}

    # Sort highest quality first (source/chunked first, then height, then bandwidth)
    video_vars.sort(key=lambda x: (1 if x["is_source"] else 0, x["height"], x["bw"]), reverse=True)
    best_url = video_vars[0]["url"]
    hls_map: dict[str, str] = {"FULL_HD1": best_url}

    for v in video_vars:
        h = v["height"]
        if v["is_source"] or h >= 1000:
            hls_map.setdefault("FULL_HD1", v["url"])
        elif 680 <= h < 1000:
            hls_map.setdefault("HD1", v["url"])
        elif 420 <= h < 680:
            hls_map.setdefault("SD1", v["url"])
        elif 0 < h < 420:
            hls_map.setdefault("SD2", v["url"])

    return {"flv": {}, "hls": hls_map, "default": best_url}


def fetch_twitch_room_info(
    login: str,
    timeout: int = 12,
    use_system_proxy: bool = False,
    fetch_hls: bool = True,
) -> dict[str, Any]:
    """
    Query Twitch channel live state, metadata, viewer count, and (when live) Usher HLS URLs.
    Works completely anonymously without any Twitch login/OAuth token.
    """
    clean = str(login or "").strip().lower()
    if not _TW_LOGIN_RE.match(clean):
        raise ValueError(f"无效的 Twitch 频道名: {clean}")

    proxies = None if use_system_proxy else dict(DIRECT_PROXIES)
    with creq.Session(impersonate="chrome124") as s:
        r = s.post(
            TWITCH_GQL_URL,
            headers={
                "Client-ID": TWITCH_CLIENT_ID,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Origin": "https://www.twitch.tv",
                "Referer": f"https://www.twitch.tv/{clean}",
            },
            json={
                "query": _GQL_CHANNEL_AND_TOKEN,
                "variables": {"login": clean, "playerType": "site"},
            },
            proxies=proxies,
            timeout=timeout,
        )
        if r.status_code != 200:
            raise RuntimeError(f"Twitch GQL 请求失败 (HTTP {r.status_code})")

        payload = r.json()
        if payload.get("errors") and not (payload.get("data") or {}).get("user"):
            err_detail = str((payload["errors"][0] or {}).get("message") or "Twitch API 暂时不可用")
            raise RuntimeError(f"Twitch 接口返回错误：{err_detail[:120]}")
        data = payload.get("data") or {}
        user = data.get("user")
        if not user:
            raise RuntimeError(f"未找到 Twitch 主播频道：{clean}")

        stream = user.get("stream")
        is_live = isinstance(stream, dict) and bool(stream.get("id"))
        display_name = str(user.get("displayName") or user.get("login") or clean).strip()
        anchor_id = str(user.get("id") or "").strip()
        avatar = str(user.get("profileImageURL") or "").strip()
        followers = int((user.get("followers") or {}).get("totalCount") or 0)

        stream_id = ""
        raw_title = ""
        game_name = ""
        viewers = 0
        if is_live:
            stream_id = str(stream.get("id") or "").strip()
            raw_title = str(stream.get("title") or "").strip()
            game_name = str((stream.get("game") or {}).get("name") or "").strip()
            viewers = int(stream.get("viewersCount") or 0)

        if game_name and raw_title:
            room_title = f"[{game_name}] {raw_title}"
        else:
            room_title = raw_title or (f"[{game_name}] Twitch 直播" if game_name else f"{display_name} · Twitch")

        stream_urls: dict[str, Any] = {"flv": {}, "hls": {}, "default": ""}
        if is_live and fetch_hls:
            tok = data.get("streamPlaybackAccessToken") or {}
            tok_val = str(tok.get("value") or "")
            tok_sig = str(tok.get("signature") or "")
            if tok_val and tok_sig:
                usher_url = (
                    f"https://usher.ttvnw.net/api/channel/hls/{urllib.parse.quote(clean)}.m3u8"
                    f"?client_id={TWITCH_CLIENT_ID}"
                    f"&token={urllib.parse.quote(tok_val)}"
                    f"&sig={urllib.parse.quote(tok_sig)}"
                    f"&allow_source=true&allow_audio_only=true&fast_bread=true"
                    f"&p={random.randint(100000, 9999999)}"
                )
                try:
                    rm = s.get(
                        usher_url,
                        headers={"Referer": f"https://www.twitch.tv/{clean}", "Origin": "https://www.twitch.tv"},
                        proxies=proxies,
                        timeout=timeout,
                    )
                    if rm.status_code == 200 and "#EXTM3U" in rm.text:
                        stream_urls = parse_twitch_hls_master(rm.text, base_url=usher_url)
                    else:
                        logger.debug(f"[tw:{clean}] Usher HLS HTTP {rm.status_code}")
                except Exception as exc:
                    logger.debug(f"[tw:{clean}] Usher HLS 获取失败: {exc}")

    return {
        "login": clean,
        "room_id": stream_id,
        "room_status": 2 if is_live else 4,
        "anchor_id": anchor_id,
        "anchor_name": display_name,
        "anchor_avatar": avatar,
        "room_title": room_title,
        "game_name": game_name,
        "follower_count": followers,
        "current_viewers": viewers,
        "stream_urls": stream_urls,
    }


def _parse_irc_tags(tag_str: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if not tag_str:
        return out
    for part in tag_str.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            # Unescape IRCv3 tag escapes
            v = (
                v.replace(r"\s", " ")
                .replace(r"\:", ";")
                .replace(r"\r", "")
                .replace(r"\n", " ")
                .replace(r"\\", "\\")
            )
            out[k] = v
    return out


def _tw_user_dict(tags: dict[str, str], fallback_nick: str = "") -> dict[str, Any]:
    nick = str(tags.get("display-name") or fallback_nick or "Twitch观众").strip()
    uid = str(tags.get("user-id") or nick.lower()).strip()
    badges = str(tags.get("badges") or "")
    fans_lv = 0
    m_sub = re.search(r"subscriber/(\d+)", badges)
    if m_sub:
        try:
            fans_lv = min(99, max(1, int(m_sub.group(1))))
        except ValueError:
            fans_lv = 1
    return {
        "id": uid,
        "sec_uid": "",
        "display_id": fallback_nick or nick,
        "nickname": nick,
        "pay_level": 0,
        "fans_level": fans_lv,
        "fans_club_name": "Sub" if fans_lv > 0 else "",
        "gender": 0,
        "follow_status": -1,
        "follower_count": 0,
        "city": "",
    }


def _ws_proxy_kwargs(use_system_proxy: bool) -> dict[str, Any]:
    if not use_system_proxy:
        return {"http_no_proxy": ["*"]}
    proxy_url = (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
        or ""
    ).strip()
    if not proxy_url:
        return {"http_no_proxy": ["*"]}
    parsed = urllib.parse.urlparse(proxy_url)
    if not parsed.hostname or not parsed.port:
        return {}
    kw: dict[str, Any] = {
        "http_proxy_host": parsed.hostname,
        "http_proxy_port": int(parsed.port),
        "proxy_type": "socks5" if parsed.scheme.startswith("socks") else "http",
    }
    if parsed.username:
        kw["http_proxy_auth"] = (
            urllib.parse.unquote(parsed.username),
            urllib.parse.unquote(parsed.password or ""),
        )
    return kw


class TwitchRoomSession:
    """Self-contained monitoring + lossless FFmpeg HLS recording session for a Twitch live channel."""

    MAX_HISTORY = 1200
    STREAM_TTL_SEC = 360.0  # Refresh Usher token/URL if older than 6 minutes before recording

    def __init__(
        self,
        live_id: str,
        config: Any,
        task_cfg: dict[str, Any] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        on_status: Callable[[str, dict[str, Any]], None] | None = None,
        db: Any = None,
        user_id: int | None = None,
        record_quota_lock: threading.RLock | None = None,
    ) -> None:
        self.live_id = str(live_id).strip().lower()
        self.login = self.live_id.removeprefix("tw:").strip().lower()
        self.platform: str = "twitch"
        self.config = config
        self._db = db
        self._user_id = user_id
        self._record_quota_lock = record_quota_lock or threading.RLock()
        self.task = normalize_room_task({**(task_cfg or {}), "live_id": self.live_id})
        self._on_event = on_event
        self._on_status = on_status

        self.stats = StatsAggregator()
        self.pk = PKTracker(live_id=self.live_id, db=db, user_id=user_id)
        self.ecom = EcomTracker(live_id=self.live_id, db=db, user_id=user_id)
        self.analytics = LiveAnalyticsEngine(live_id=self.live_id, db=db, user_id=user_id)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._irc_stop = threading.Event()
        self._irc_thread: threading.Thread | None = None
        self._irc_ws: Any = None

        self._seq_id = 0
        self._history: deque[dict[str, Any]] = deque(maxlen=self.MAX_HISTORY)
        self._db_session_id: int | None = None
        self._last_history_flush_ts: float = 0.0
        self._active_broadcast_room_id: str = ""
        self._manual_rec_stopped: bool = False
        self._auto_rec_blocked_reason: str = ""
        self._auto_rec_started_in_broadcast: bool = False

        self._status: str = "idle"
        self._status_message: str = "待启动监控 (Twitch)"
        self._running: bool = False
        self._removed: bool = False
        self._schedule_armed: bool = bool(self.task.get("schedule_enabled", False))
        self._schedule_triggered_date: str = ""
        self._next_schedule_sec: int = 0
        self._has_been_live: bool = False
        self._offline_since: float | None = None

        self._room_meta: dict[str, Any] = {
            "platform": "twitch",
            "live_id": self.live_id,
            "login": self.login,
            "room_id": "",
            "anchor_id": "",
            "sec_uid": "",
            "anchor_name": self.task.get("anchor_name") or self.task.get("alias") or self.login,
            "anchor_avatar": "",
            "room_title": self.task.get("room_title") or f"Twitch · {self.login}",
            "room_status": 0,
        }
        self._stream_urls: dict[str, Any] = {"flv": {}, "hls": {}, "default": ""}
        self._stream_fetched_at: float = 0.0

        def _on_rec_start(info: dict[str, Any]) -> int | None:
            if self._db and self._user_id is not None:
                return self._db.create_recording_record(
                    user_id=self._user_id,
                    live_id=self.live_id,
                    anchor_name=info.get("anchor_name") or self.login,
                    file_path=info.get("file_path") or "",
                    fmt=info.get("format") or "mp4",
                    quality=info.get("quality") or "",
                )
            return None

        def _on_rec_finish(info: dict[str, Any]) -> None:
            if self._db and info.get("rec_id") is not None:
                self._db.finish_recording_record(
                    rec_id=int(info["rec_id"]),
                    size_bytes=int(info.get("size_bytes") or 0),
                    duration_sec=int(info.get("duration_sec") or 0),
                    file_path=str(info.get("file_path") or ""),
                )

        self.recorder = FFmpegRecorder(
            live_id=self.live_id,
            on_log=lambda msg: self._emit_event("system", f"[录制] {msg}"),
            on_start=_on_rec_start,
            on_finish=_on_rec_finish,
        )

        if self._schedule_armed:
            self._status = "scheduled"
            self._status_message = f"定时待命（{self.task['schedule_start']} 开始）"

    def _offline_remaining_sec(self) -> int:
        timeout_min = int(self.task.get("offline_stop_minutes", 30) or 0)
        if timeout_min <= 0 or self._offline_since is None:
            return -1
        return max(0, int(timeout_min * 60 - (time.time() - self._offline_since)))

    def _has_stream(self) -> bool:
        return bool(self._stream_urls.get("hls") or self._stream_urls.get("flv") or self._stream_urls.get("default"))

    def get_summary(self) -> dict[str, Any]:
        with self._lock:
            status = self._status
            status_message = self._status_message
            running = self._running
            schedule_armed = self._schedule_armed
            next_schedule_sec = self._next_schedule_sec
            offline_rem = self._offline_remaining_sec()
            room_copy = dict(self._room_meta)
            task_copy = dict(self.task)
            has_stream = self._has_stream()
        return {
            "live_id": self.live_id,
            "platform": "twitch",
            "status": status,
            "status_message": status_message,
            "running": running,
            "schedule_armed": schedule_armed,
            "next_schedule_sec": next_schedule_sec,
            "offline_remaining_sec": offline_rem,
            "room": room_copy,
            "task": task_copy,
            "has_stream": has_stream,
            "recording": self.recorder.status(),
            "stats": self.stats.compact_summary(),
            "pk": self.pk.compact_summary(),
            "ecom": self.ecom.compact_summary(),
            "analytics": self.analytics.compact_summary(),
        }

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            status = self._status
            status_message = self._status_message
            running = self._running
            schedule_armed = self._schedule_armed
            next_schedule_sec = self._next_schedule_sec
            offline_rem = self._offline_remaining_sec()
            room_copy = dict(self._room_meta)
            task_copy = dict(self.task)
            has_stream = self._has_stream()
            qualities = sorted(
                set(list((self._stream_urls.get("flv") or {}).keys()) + list((self._stream_urls.get("hls") or {}).keys()))
            )
        stats_snap = self.stats.snapshot()
        ecom_snap = self.ecom.snapshot()
        return {
            "live_id": self.live_id,
            "platform": "twitch",
            "status": status,
            "status_message": status_message,
            "running": running,
            "schedule_armed": schedule_armed,
            "next_schedule_sec": next_schedule_sec,
            "offline_remaining_sec": offline_rem,
            "room": room_copy,
            "task": task_copy,
            "has_stream": has_stream,
            "stream_qualities": qualities,
            "recording": self.recorder.status(),
            "stats": stats_snap,
            "pk": self.pk.snapshot(),
            "ecom": ecom_snap,
            "analytics": self.analytics.snapshot(stats_snap=stats_snap, ecom_snap=ecom_snap),
        }

    def get_history(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._history)[-limit:]

    def clear_history(self) -> None:
        with self._lock:
            self._history.clear()

    def _set_status(self, status: str, message: str, room_patch: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._status = status
            self._status_message = message
            if room_patch:
                self._room_meta.update(room_patch)
        payload = self.get_summary()
        if self._on_status:
            try:
                self._on_status(self.live_id, payload)
            except Exception:
                pass

    def _emit_event(
        self,
        category: str,
        content: str,
        user: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._seq_id += 1
            ev = {
                "id": self._seq_id,
                "room_id": self.live_id,
                "type": category,
                "ts": int(now * 1000),
                "time": datetime.fromtimestamp(now, BJ_TZ).strftime("%H:%M:%S"),
                "user": user or {"id": "", "nickname": "系统", "pay_level": 0, "fans_level": 0, "fans_club_name": "", "gender": 0},
                "content": content,
                "meta": meta or {},
            }
            self._history.append(ev)
        if self._on_event:
            try:
                self._on_event(self.live_id, ev)
            except Exception:
                pass
        return ev

    def update_task(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._removed:
                removed = True
                task_copy = None
            else:
                removed = False
                self.task = normalize_room_task({**self.task, **(patch or {}), "live_id": self.live_id})
                self._auto_rec_blocked_reason = ""
                self._schedule_armed = bool(self.task.get("schedule_enabled", False))
                if any(k in (patch or {}) for k in ("schedule_enabled", "schedule_start", "schedule_end", "schedule_daily")):
                    self._schedule_triggered_date = ""
                if self.task.get("alias") and not self._room_meta.get("room_id"):
                    self._room_meta["anchor_name"] = self.task["alias"]
                if self._schedule_armed and not self._running:
                    self._status = "scheduled"
                    self._status_message = f"定时待命（{self.task['schedule_start']} 开始）"
                elif not self._schedule_armed and self._status == "scheduled":
                    self._status = "idle"
                    self._status_message = "待启动监控 (Twitch)"
                task_copy = dict(self.task)
                cur_status, cur_msg = self._status, self._status_message
        if removed:
            return self.get_state()
        if task_copy is not None:
            self.config.upsert_saved_room(task_copy)
        self._set_status(cur_status, cur_msg)
        return self.get_state()

    def _flush_history_to_db(self, write_snapshot: bool = True, ended: bool = False) -> None:
        if self._removed or not self._db or self._user_id is None:
            return
        try:
            with self._lock:
                sid = self._db_session_id
                anchor = self._room_meta.get("anchor_name") or self.login
                title = self._room_meta.get("room_title") or ""
            snap = self.stats.snapshot()
            if sid is None and not ended:
                sid = self._db.start_monitor_session(self._user_id, self.live_id, anchor, title)
                with self._lock:
                    self._db_session_id = sid
            if sid is not None:
                self._db.record_monitor_tick(
                    user_id=self._user_id,
                    live_id=self.live_id,
                    session_id=sid,
                    snap=snap,
                    anchor_name=anchor,
                    room_title=title,
                    write_snapshot=write_snapshot,
                    ended=ended,
                )
                if ended:
                    with self._lock:
                        self._db_session_id = None
        except Exception as exc:
            logger.debug(f"[{self.live_id}] Twitch 历史入库异常: {exc}")

    def start(self, reset_stats: bool = True, triggered_by_schedule: bool = False) -> dict[str, Any]:
        self._stop_worker_only()
        with self._lock:
            self._stop_event.clear()
            self._running = True
            self._has_been_live = False
            self._offline_since = None
            self._manual_rec_stopped = False
            self._auto_rec_blocked_reason = ""
            self._auto_rec_started_in_broadcast = False
            self._last_history_flush_ts = 0.0
            if reset_stats:
                self._history.clear()
                self._active_broadcast_room_id = ""
                self._db_session_id = None
        if reset_stats:
            self.stats.reset()
            self.analytics.reset(keep_persisted=True)
        if hasattr(self.config, "set_room_auto_monitor") and not triggered_by_schedule:
            self.config.set_room_auto_monitor(self.live_id, True)

        prefix = "【定时触发】" if triggered_by_schedule else ""
        self._set_status("connecting", f"{prefix}正在连接 Twitch 直播间 {self.login}...")
        self._emit_event("system", f"{prefix}开始监控 Twitch 直播间 {self.login}")

        self._worker_thread = threading.Thread(
            target=self._run_worker,
            name=f"TwitchMonitor-{self.login}",
            daemon=True,
        )
        self._worker_thread.start()
        return self.get_state()

    def _stop_irc(self) -> None:
        self._irc_stop.set()
        ws = self._irc_ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        t = self._irc_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._irc_thread = None
        self._irc_ws = None

    def _stop_worker_only(self, flush_history: bool = True) -> None:
        self._stop_event.set()
        self._stop_irc()
        t = self._worker_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=3.5)
        self._worker_thread = None
        self.recorder.stop(timeout=8.0)
        if flush_history and not self._removed:
            self._flush_history_to_db(write_snapshot=True, ended=True)
        with self._lock:
            self._running = False

    def stop(
        self,
        reason: str = "已手动停止监控",
        final_status: str = "idle",
        disarm_schedule: bool = True,
        persist_saved: bool = True,
        flush_history: bool = True,
    ) -> dict[str, Any]:
        allow_persist = bool(persist_saved) and not self._removed
        if allow_persist and hasattr(self.config, "set_room_auto_monitor"):
            self.config.set_room_auto_monitor(self.live_id, False)
        if disarm_schedule:
            task_to_save = None
            with self._lock:
                self._schedule_armed = False
                self.task["schedule_enabled"] = False
                if allow_persist:
                    task_to_save = dict(self.task)
            if task_to_save is not None:
                self.config.upsert_saved_room(task_to_save)
        else:
            with self._lock:
                if self._schedule_armed:
                    self._schedule_triggered_date = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
        self._stop_worker_only(flush_history=flush_history and not self._removed)
        with self._lock:
            self._offline_since = None
        self._set_status(final_status, reason)
        self._emit_event("system", reason)
        return self.get_state()

    def scheduler_tick(self, now_dt: datetime) -> None:
        if self._removed:
            return
        from app.live_engine import evaluate_schedule_window

        with self._lock:
            armed = self._schedule_armed and bool(self.task.get("schedule_enabled", False))
            running = self._running
            start_s = self.task.get("schedule_start", "")
            end_s = self.task.get("schedule_end", "")
            daily = bool(self.task.get("schedule_daily", True))
            offline_since = self._offline_since
            status = self._status

        if running and status == "offline_wait" and offline_since is not None:
            rem = self._offline_remaining_sec()
            if rem == 0:
                mins = int(self.task.get("offline_stop_minutes", 30) or 30)
                self._stop_event.set()
                self._set_status("auto_stopped", f"下播超过 {mins} 分钟仍未复播，已自动停止监控")
                return
            elif rem > 0 and rem % 5 == 0:
                mm, ss = divmod(rem, 60)
                self._set_status("offline_wait", f"已下播 · 等待复播（剩余 {mm:02d}:{ss:02d} 自动停止）")

        if not armed:
            return
        in_window, sec_to_start = evaluate_schedule_window(now_dt, start_s, end_s)
        today_key = now_dt.strftime("%Y-%m-%d")
        if in_window:
            if not running:
                if self._schedule_triggered_date == today_key:
                    return
                self._schedule_triggered_date = today_key
                self._next_schedule_sec = 0
                self.start(reset_stats=True, triggered_by_schedule=True)
        else:
            self._next_schedule_sec = sec_to_start
            if running and end_s:
                if daily:
                    self._stop_worker_only()
                    self._set_status("scheduled", f"今日定时段已结束，明日 {start_s} 自动监控")
                else:
                    self.stop(reason=f"定时监控时段 ({start_s}~{end_s}) 已结束", final_status="auto_stopped", disarm_schedule=True)
            elif not running and status in ("idle", "scheduled"):
                hh, rem = divmod(sec_to_start, 3600)
                mm, ss = divmod(rem, 60)
                self._set_status("scheduled", f"定时待命 · {start_s} 开始（距开始 {hh:02d}:{mm:02d}:{ss:02d}）")

    def _refresh_streams_if_stale(self, force: bool = False) -> None:
        now = time.time()
        with self._lock:
            stale = force or (not self._has_stream()) or ((now - self._stream_fetched_at) >= self.STREAM_TTL_SEC)
        if not stale:
            return
        use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
        try:
            info = fetch_twitch_room_info(self.login, timeout=12, use_system_proxy=use_proxy, fetch_hls=True)
            if info.get("room_status") == 2 and info.get("stream_urls", {}).get("default"):
                with self._lock:
                    self._stream_urls = info["stream_urls"]
                    self._stream_fetched_at = time.time()
        except Exception as exc:
            logger.debug(f"[{self.live_id}] 刷新 Twitch HLS 地址跳过: {exc}")

    def start_recording(
        self,
        quality: str | None = None,
        fmt: str | None = None,
        save_dir: str | None = None,
        force_refresh: bool = False,
        is_auto: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if not is_auto:
                self._manual_rec_stopped = False
                self._auto_rec_blocked_reason = ""
            elif self._auto_rec_blocked_reason:
                return {"ok": False, "suppressed": True, "error": self._auto_rec_blocked_reason}
            if self._removed or (is_auto and (self._stop_event.is_set() or not self._running)):
                return {"ok": False, "error": "房间监控已停止"}

        self._refresh_streams_if_stale(force=force_refresh)

        # Re-check lifecycle guards AFTER network refresh so stop/remove never leaves a zombie FFmpeg process!
        with self._lock:
            if self._removed or self._stop_event.is_set() or self._manual_rec_stopped:
                return {"ok": False, "error": "监控或录制已停止，取消启动录制"}
            if is_auto and not self._running:
                return {"ok": False, "error": "监控已停止"}
            su_copy = dict(self._stream_urls)
            anchor = self._room_meta.get("anchor_name") or self.login

        rec_cfg = self.config.get_recorder_config()
        q = quality or self.task.get("record_quality") or rec_cfg.get("quality") or "FULL_HD1"
        f = fmt or self.task.get("record_format") or rec_cfg.get("format") or "mp4"
        target_dir = (
            str(save_dir or "").strip()
            or str(self.task.get("record_save_dir") or "").strip()
            or str(rec_cfg.get("save_dir") or "").strip()
        )
        url, aud_url, q_label = select_stream_pair(su_copy, q)
        if not url:
            return {"ok": False, "error": "当前暂无可用 Twitch 直播流地址（请确认主播正在开播）"}

        with self._record_quota_lock:
            with self._lock:
                if self._removed or self._stop_event.is_set() or self._manual_rec_stopped:
                    return {"ok": False, "error": "监控或录制已停止，取消启动录制"}
            if self.recorder.is_recording():
                return {"ok": True, "already_recording": True, "status": self.recorder.status()}
            if self._db and self._user_id is not None:
                is_desk = bool(getattr(self.config, "desktop_mode", False))
                quota = self._db.get_user_recording_quota(self._user_id, unlimited_local=is_desk)
                if not quota.get("allowed"):
                    err = quota.get("error") or "录制数量已达上限"
                    if is_auto:
                        self._auto_rec_blocked_reason = err
                    return {"ok": False, "quota_exceeded": True, "quota": quota, "error": err}
            res = self.recorder.start(
                stream_url=url,
                audio_stream_url=aud_url,
                anchor_name=anchor,
                save_dir=target_dir,
                ffmpeg_path=rec_cfg.get("ffmpeg_path", ""),
                fmt=f,
                quality_label=q_label,
                use_system_proxy=bool(self.config.get_options().get("use_system_proxy", False)),
                referer=f"https://www.twitch.tv/{self.login}",
                extra_headers={"Origin": "https://www.twitch.tv"},
            )
            if is_auto and not res.get("ok") and res.get("missing_tool"):
                self._auto_rec_blocked_reason = str(res.get("error") or "缺少 FFmpeg")
        self._set_status(self._status, self._status_message)
        return res

    def stop_recording(self) -> dict[str, Any]:
        self._manual_rec_stopped = True
        res = self.recorder.stop()
        self._set_status(self._status, self._status_message)
        return res

    def reload_cookie(self, cookie_str: str) -> None:
        return None

    def reload_tiktok_cookie(self, cookie_str: str) -> None:
        return None

    def reload_youtube_cookie(self, cookie_str: str) -> None:
        return None

    def refresh_ranklist(self) -> dict[str, Any]:
        return self.stats.get_full_ranklist()

    def refresh_ecom_cart(self, fetch_list: bool = True) -> dict[str, Any]:
        return self.ecom.snapshot()

    def _handle_offline_transition(self, anchor_name: str) -> bool:
        self._stop_irc()
        if self.recorder.is_recording():
            self.recorder.stop(timeout=8.0)
        with self._lock:
            self._stream_urls = {"flv": {}, "hls": {}, "default": ""}
            self._stream_fetched_at = 0.0
        timeout_min = int(self.task.get("offline_stop_minutes", 30) or 0)
        if self._has_been_live and timeout_min > 0:
            if self._offline_since is None:
                self._offline_since = time.time()
                self._emit_event("system", f"Twitch 主播「{anchor_name}」已下播：将在 {timeout_min} 分钟内持续检测复播。")
            rem = self._offline_remaining_sec()
            if rem == 0:
                self._emit_event("system", f"Twitch 主播「{anchor_name}」下播已超过 {timeout_min} 分钟，已自动停止监控。")
                self._set_status("auto_stopped", f"下播超 {timeout_min} 分钟未复播，已自动停止")
                return True
            mm, ss = divmod(rem, 60)
            self._set_status("offline_wait", f"已下播 · 等待复播（剩余 {mm:02d}:{ss:02d} 自动停止）")
        else:
            self._set_status("waiting", f"Twitch {anchor_name} 当前未开播，轮询等待开播中...")
        return False

    def _ensure_irc_running(self) -> None:
        if self._irc_thread is not None and self._irc_thread.is_alive():
            return
        self._irc_stop.clear()
        self._irc_thread = threading.Thread(
            target=self._run_irc_loop,
            name=f"TwitchIRC-{self.login}",
            daemon=True,
        )
        self._irc_thread.start()

    def _run_irc_loop(self) -> None:
        """Anonymous Twitch IRC WebSocket listener (decoupled from GQL/FFmpeg so recording never blocks)."""
        while not self._stop_event.is_set() and not self._irc_stop.is_set():
            ws = None
            try:
                use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
                proxy_kw = _ws_proxy_kwargs(use_proxy)
                ws = websocket.create_connection(
                    TWITCH_IRC_WS_URL,
                    timeout=20,
                    origin="https://www.twitch.tv",
                    **proxy_kw,
                )
                self._irc_ws = ws
                ws.send("CAP REQ :twitch.tv/tags twitch.tv/commands\r\n")
                ws.send(f"NICK justinfan{random.randint(10000, 99999)}\r\n")
                ws.send(f"JOIN #{self.login}\r\n")
                ws.settimeout(5.0)
                last_recv_ts = time.time()
                ping_sent = False
                while not self._stop_event.is_set() and not self._irc_stop.is_set():
                    try:
                        raw = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        idle_sec = time.time() - last_recv_ts
                        if idle_sec >= 180.0:
                            logger.debug(f"[{self.live_id}] Twitch IRC 超过 180s 无数据，重连...")
                            break
                        if idle_sec >= 120.0 and not ping_sent:
                            ping_sent = True
                            ws.send("PING :keepalive\r\n")
                        continue
                    if not raw:
                        break
                    last_recv_ts = time.time()
                    ping_sent = False
                    for line in str(raw).splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        if line.startswith("PING"):
                            ws.send(line.replace("PING", "PONG", 1) + "\r\n")
                            continue
                        self._handle_irc_line(line)
            except Exception as exc:
                if not self._stop_event.is_set() and not self._irc_stop.is_set():
                    logger.debug(f"[{self.live_id}] Twitch IRC 断开重连: {exc}")
            finally:
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass
                if self._irc_ws is ws:
                    self._irc_ws = None
            if self._stop_event.is_set() or self._irc_stop.is_set():
                break
            self._irc_stop.wait(timeout=5.0)

    def _handle_irc_line(self, line: str) -> None:
        tags: dict[str, str] = {}
        rest = line
        if rest.startswith("@"):
            parts = rest.split(" ", 1)
            if len(parts) < 2:
                return
            tags = _parse_irc_tags(parts[0][1:])
            rest = parts[1]

        prefix = ""
        if rest.startswith(":"):
            parts = rest.split(" ", 1)
            if len(parts) < 2:
                return
            prefix = parts[0][1:]
            rest = parts[1]

        fallback_nick = prefix.split("!", 1)[0] if "!" in prefix else prefix
        cmd_parts = rest.split(" ", 2)
        cmd = cmd_parts[0].upper() if cmd_parts else ""
        trailing = ""
        if " :" in rest:
            trailing = rest.split(" :", 1)[1].strip()

        sw = self.config.get_switches()

        if cmd == "PRIVMSG":
            self.stats.mark_ws_frame()
            u = _tw_user_dict(tags, fallback_nick)
            bits = 0
            try:
                bits = int(tags.get("bits") or 0)
            except ValueError:
                bits = 0
            if bits > 0:
                msg_id = str(tags.get("id") or f"bits_{u['id']}_{int(time.time() * 1000)}")
                res = self.stats.record_gift(
                    user_id=u["id"],
                    nickname=u["nickname"],
                    gift_id="twitch_bits",
                    group_id=msg_id,
                    combo_count=1,
                    diamond_unit=bits,
                    repeat_end=True,
                )
                if not res.get("duplicate") and sw.get("gift", True):
                    self._emit_event(
                        "gift",
                        f"打赏 {bits} Bits：{trailing}" if trailing else f"打赏 {bits} Bits",
                        user=u,
                        meta={"gift_name": "Bits", "diamonds": bits, "repeat_count": 1},
                    )
            if trailing:
                self.stats.record_chat()
                self.analytics.ingest_chat_text("", u["id"], u["nickname"], trailing)
                if sw.get("chat", True):
                    self._emit_event("chat", trailing, user=u, meta={"sub_type": "text"})

        elif cmd == "USERNOTICE":
            self.stats.mark_ws_frame()
            msg_id_type = str(tags.get("msg-id") or "").lower()
            if msg_id_type in ("sub", "resub", "subgift", "submysterygift", "anonsubgift", "raid"):
                u = _tw_user_dict(tags, fallback_nick)
                sys_msg = str(tags.get("system-msg") or "").strip()
                self.stats.record_fansclub(
                    sub_type="join",
                    user_id=u["id"],
                    fans_level=max(1, int(u.get("fans_level") or 1)),
                    club_name="Sub",
                )
                if sw.get("fansclub", True):
                    txt = sys_msg or (f"订阅了频道：{trailing}" if trailing else f"频道事件 ({msg_id_type})")
                    if sys_msg and trailing:
                        txt = f"{sys_msg} · {trailing}"
                    self._emit_event("fansclub", txt, user=u, meta={"sub_type": msg_id_type})

    def _run_worker(self) -> None:
        poll_live = 15.0
        poll_offline = 15.0
        last_hls_refresh = 0.0
        try:
            while not self._stop_event.is_set():
                try:
                    use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
                    need_hls = (not self._has_stream()) or ((time.time() - last_hls_refresh) >= self.STREAM_TTL_SEC)
                    info = fetch_twitch_room_info(
                        self.login,
                        timeout=12,
                        use_system_proxy=use_proxy,
                        fetch_hls=need_hls,
                    )
                    if self._stop_event.is_set():
                        break

                    anchor_name = info.get("anchor_name") or self.login
                    room_title = info.get("room_title") or f"Twitch · {anchor_name}"
                    status = int(info.get("room_status") or 4)
                    stream_id = str(info.get("room_id") or "")

                    room_patch = {
                        "platform": "twitch",
                        "live_id": self.live_id,
                        "login": self.login,
                        "room_id": stream_id,
                        "anchor_id": info.get("anchor_id") or "",
                        "anchor_name": anchor_name,
                        "anchor_avatar": info.get("anchor_avatar") or "",
                        "room_title": room_title,
                        "room_status": status,
                    }
                    if not self._removed and not self._stop_event.is_set():
                        self.config.remember_room(self.live_id, anchor_name, room_title)

                    if status != 2:
                        with self._lock:
                            self._room_meta.update(room_patch)
                        if self._handle_offline_transition(anchor_name):
                            break
                        if not self.config.get_options().get("auto_reconnect", True) and not self._has_been_live:
                            break
                        self._stop_event.wait(timeout=poll_offline)
                        continue

                    # Live! Detect new broadcast session (stream_id changed)
                    new_stream = bool(self._active_broadcast_room_id and stream_id and stream_id != self._active_broadcast_room_id)
                    if new_stream:
                        if self.recorder.is_recording():
                            self.recorder.stop(timeout=8.0)
                        self._flush_history_to_db(write_snapshot=True, ended=True)
                        self.stats.reset()
                        self.analytics.reset(keep_persisted=True)
                        self._manual_rec_stopped = False
                        self._auto_rec_blocked_reason = ""
                        self._auto_rec_started_in_broadcast = False
                        self._emit_event("system", f"检测到 Twitch 新一场开播（StreamID {stream_id}），已重置本场统计")
                    if stream_id:
                        self._active_broadcast_room_id = stream_id

                    was_offline = self._offline_since is not None
                    first_live = not self._has_been_live
                    self._has_been_live = True
                    self._offline_since = None

                    if info.get("stream_urls", {}).get("default"):
                        with self._lock:
                            self._stream_urls = info["stream_urls"]
                            self._stream_fetched_at = time.time()
                        last_hls_refresh = time.time()

                    if info.get("follower_count", 0) > 0:
                        self.analytics.ingest_anchor_intro(
                            int(info["follower_count"]),
                            display_id=self.login,
                            authoritative=True,
                        )
                    cv = int(info.get("current_viewers") or 0)
                    if cv > 0:
                        self.stats.record_viewer_stats(current=cv, from_rest=True)
                        self.analytics.note_viewer_tick(cv, self.stats.total_viewers, 0.0)

                    self.stats.mark_started()
                    self.stats.sample_trend_if_due(force=first_live)

                    if was_offline:
                        self._emit_event("system", f"Twitch 主播「{anchor_name}」已重新开播，恢复实时监控！")
                    elif first_live:
                        self._emit_event("system", f"Twitch 直播间「{anchor_name}」已开播（当前 {cv:,} 人观看）")

                    self._set_status("connected", f"Twitch 实时监听中 · {anchor_name}", room_patch)

                    # Priority #1: Start FFmpeg lossless HLS recording immediately when auto_record is enabled!
                    if (
                        self.task.get("auto_record")
                        and not self._manual_rec_stopped
                        and not self._auto_rec_blocked_reason
                        and self._has_stream()
                        and not self.recorder.is_recording()
                        and not self.recorder.is_finalizing()
                    ):
                        # Force-refresh Usher token when recovering from an earlier FFmpeg drop!
                        need_force = bool(self._auto_rec_started_in_broadcast)
                        rec_res = self.start_recording(force_refresh=need_force, is_auto=True)
                        if rec_res.get("ok"):
                            self._auto_rec_started_in_broadcast = True
                        elif not rec_res.get("suppressed"):
                            self._emit_event("system", f"[录制提示] {rec_res.get('error')}")

                    # Priority #2: Connect anonymous IRC WebSocket for real-time chat/bits/subs
                    self._ensure_irc_running()

                    # Periodic 7-day SQLite history persistence (every 60s)
                    now_t = time.time()
                    if now_t - self._last_history_flush_ts >= 60.0:
                        self._last_history_flush_ts = now_t
                        self._flush_history_to_db(write_snapshot=True, ended=False)

                    self._stop_event.wait(timeout=poll_live)

                except Exception as exc:
                    err_msg = str(exc) or exc.__class__.__name__
                    logger.warning(f"[{self.live_id}] Twitch 采集异常: {err_msg}")
                    friendly = err_msg
                    if "timed out" in err_msg.lower() or "curl: (28)" in err_msg.lower() or "could not resolve" in err_msg.lower():
                        friendly = "连接 Twitch 网络超时（如在国内网络，请开启左侧「系统代理」选项）"
                    self._emit_event("system", f"Twitch 连接异常：{friendly}")
                    if not self.config.get_options().get("auto_reconnect", True):
                        self._set_status("error", f"连接失败：{friendly}")
                        break
                    self._set_status("error", f"Twitch 异常：{friendly[:80]}（{int(poll_live)}s后重试）")
                    self._stop_event.wait(timeout=poll_live)
        finally:
            self._stop_irc()
            self.recorder.stop(timeout=8.0)
            if not self._removed:
                self._flush_history_to_db(write_snapshot=True, ended=True)
            with self._lock:
                self._running = False
