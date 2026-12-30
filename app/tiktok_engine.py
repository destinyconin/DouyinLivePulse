# -*- coding: utf-8 -*-
"""
TikTok Live Monitoring & Recording Engine for Douyin Live Pulse.

Provides full feature parity with RoomMonitorSession:
- Auto-detects TikTok live inputs: @username, tiktok.com/@username/live, vm/vt.tiktok.com short links, tt:username
- Canonical room ID: tt:<unique_id> (isolated from numeric Douyin live IDs)
- Direct REST room metadata & FLV/HLS stream discovery (api-live/user/room + webcast/room/info)
- Real-time chat, gifts (combo-deduplicated current-broadcast contribution ranklist), likes, joins,
  follows, shares, online viewer counts via TikTokLive WebSocket client
- 24h background scheduling, 30-min offline auto-stop countdown, 7-day SQLite history,
  and lossless FFmpeg MPEG-TS -> avc3 faststart MP4 recording!
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from curl_cffi import requests as creq
from loguru import logger

from app.analytics_engine import LiveAnalyticsEngine
from app.config import normalize_room_task
from app.ecom_tracker import EcomTracker
from app.pk_tracker import PKTracker
from app.recorder import FFmpegRecorder, select_stream_url
from app.stats_aggregator import StatsAggregator

BJ_TZ = ZoneInfo("Asia/Shanghai")

_TT_USER_RE = re.compile(r"^[a-zA-Z0-9_.]{2,32}$")
_TT_URL_USER_RE = re.compile(r"tiktok\.com/@([a-zA-Z0-9_.]{2,32})", re.IGNORECASE)
_TT_SHORT_URL_RE = re.compile(r"https?://(?:vm|vt)\.tiktok\.com/[^\s]+", re.IGNORECASE)


def parse_tiktok_input(raw_input: str) -> str | None:
    """
    Detect if `raw_input` is a TikTok live room reference.
    Returns canonical live_id `'tt:<unique_id>'`, or None if not TikTok.
    """
    text = str(raw_input or "").strip()
    if not text:
        return None

    low = text.lower()
    if low.startswith("tt:"):
        uid = text[3:].strip().lstrip("@")
        if _TT_USER_RE.match(uid):
            return f"tt:{uid.lower()}"
        raise ValueError("无效的 TikTok 用户名，请输入如 @username 或 https://www.tiktok.com/@username/live")

    if low.startswith("tiktok:"):
        uid = text[7:].strip().lstrip("@")
        if _TT_USER_RE.match(uid):
            return f"tt:{uid.lower()}"
        raise ValueError("无效的 TikTok 用户名")

    if text.startswith("@"):
        uid = text[1:].strip().split("/")[0].split("?")[0]
        if _TT_USER_RE.match(uid):
            return f"tt:{uid.lower()}"

    m_url = _TT_URL_USER_RE.search(text)
    if m_url:
        return f"tt:{m_url.group(1).lower()}"

    m_short = _TT_SHORT_URL_RE.search(text)
    if m_short:
        try:
            s = creq.Session(impersonate="chrome124")
            r = s.get(m_short.group(0), allow_redirects=True, timeout=10)
            m2 = _TT_URL_USER_RE.search(str(r.url or ""))
            if m2:
                return f"tt:{m2.group(1).lower()}"
        except Exception as exc:
            logger.debug(f"TikTok short link resolve failed: {exc}")
        raise ValueError("TikTok 短链未能解析到 @用户名，请直接输入 @用户名 或 https://www.tiktok.com/@用户名/live")

    return None


def is_tiktok_room_id(live_id: str) -> bool:
    return str(live_id or "").strip().lower().startswith("tt:")


def parse_cookie_map(raw_cookie: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for seg in str(raw_cookie or "").split(";"):
        if "=" in seg:
            k, v = seg.split("=", 1)
            k = k.strip()
            if k:
                out[k] = v.strip()
    return out


def detect_cookie_platform(raw_input: str) -> str:
    """Detect whether a pasted cURL / Cookie clearly belongs to 'douyin', 'tiktok', 'youtube', or 'unknown'."""
    low = str(raw_input or "").lower()
    if any(d in low for d in ("youtube.com", "sapisid=", "__secure-3papisid=", "visitor_info1_live=", "login_info=")):
        if "douyin.com" not in low and "tiktok.com" not in low:
            return "youtube"
    if any(d in low for d in ("tiktok.com", "tiktokv.com", "tt-target-idc=", "tt_chain_token=", "tiktok_webapp_theme=")):
        if "douyin.com" not in low:
            return "tiktok"
    if any(d in low for d in ("douyin.com", "iesdouyin.com", "jinritemai.com", "__ac_nonce=", "d_ticket=", "login_status=")):
        if "tiktok.com" not in low:
            return "douyin"
    return "unknown"


def validate_tiktok_cookie(raw_input: str, test_network: bool = True) -> dict[str, Any]:
    """Normalize, guard against Douyin/YouTube mix-up, and validate a TikTok login Cookie."""
    from app.live_engine import normalize_cookie_input

    detected = detect_cookie_platform(raw_input)
    if detected in ("douyin", "youtube"):
        lbl = "抖音 (国内版)" if detected == "douyin" else "YouTube"
        return {
            "ok": False,
            "wrong_platform": detected,
            "has_login": False,
            "token_count": 0,
            "normalized_cookie": "",
            "message": f"⚠️ 检测到您粘贴的是【{lbl}】Cookie！请切换到对应标签页保存，避免与 TikTok Cookie 混淆。",
        }

    norm = normalize_cookie_input(raw_input)
    if not norm and re.match(r"^\s*curl\b", str(raw_input or "").strip(), re.IGNORECASE):
        return {
            "ok": False,
            "wrong_platform": "",
            "has_login": False,
            "token_count": 0,
            "normalized_cookie": "",
            "message": "⚠️ 这条 cURL 命令中不含 Cookie（可能复制了静态资源/预检请求或未登录前的请求），请登录后刷新页面，复制 www.tiktok.com 主请求或 /api/ 请求。",
        }
    # Convenience: if user pastes a bare sessionid copied from F12 -> Application -> Cookies -> sessionid
    if norm and "=" not in norm and " " not in norm and re.fullmatch(r"[A-Za-z0-9_\-]{20,128}", norm):
        norm = f"sessionid={norm}"
    cmap = parse_cookie_map(norm)
    keys = set(cmap.keys())
    session_id = cmap.get("sessionid") or cmap.get("sessionid_ss") or cmap.get("sid_tt") or cmap.get("sid_guard") or ""
    has_login = bool(session_id or cmap.get("uid_tt") or cmap.get("uid_tt_ss"))
    tt_idc = cmap.get("tt-target-idc") or cmap.get("store-idc") or ""

    account_name = ""
    net_ok = None
    net_msg = ""
    if test_network and norm:
        idc_low = tt_idc.lower()
        if idc_low.startswith(("eu", "ie", "no", "gb")):
            hosts = ["login-eu.www.tiktok.com", "www.tiktok.com", "web-sg.tiktok.com"]
        elif idc_low.startswith(("sg", "ali", "my", "ap", "jp", "kr")):
            hosts = ["web-sg.tiktok.com", "www.tiktok.com", "login-eu.www.tiktok.com"]
        else:
            hosts = ["www.tiktok.com", "login-eu.www.tiktok.com", "web-sg.tiktok.com"]

        s = creq.Session(impersonate="chrome124")
        hdrs = {"Cookie": norm, "Referer": "https://www.tiktok.com/", "Accept": "application/json"}
        if cmap.get("tt-target-idc"):
            hdrs["tt-target-idc"] = cmap["tt-target-idc"]
        last_err = ""
        for host in hosts:
            try:
                r = s.get(f"https://{host}/passport/web/account/info/?aid=1459", headers=hdrs, timeout=8)
                if r.status_code == 200 and r.text.strip().startswith("{"):
                    j = r.json()
                    d = j.get("data") or {}
                    if j.get("message") == "success" and (d.get("username") or d.get("screen_name") or d.get("user_id_str")):
                        account_name = str(d.get("username") or d.get("screen_name") or "").strip()
                        net_ok = True
                        net_msg = f"TikTok 登录态有效（账号 @{account_name} · {host}）" if account_name else f"TikTok 登录态校验有效（{host}）"
                        break
                    last_err = f"{d.get('description') or j.get('message') or '请重新登录'}"
                else:
                    last_err = f"HTTP {r.status_code}"
            except Exception as exc:
                last_err = f"异常: {exc}"
        if net_ok is not True:
            net_ok = False
            net_msg = f"TikTok 接口提示未登录或 Cookie 已过期（{last_err or '请重新登录'}）"

    login_hint = (
        "✅ 已识别 TikTok 登录态（sessionid）"
        if has_login
        else "⚠ 未检测到 sessionid（仅游客 Cookie；建议用手机扫码或 F12 复制为 cURL）"
    )
    msg = f"已识别 {len(keys)} 个 TikTok Cookie 字段 · {login_hint}"
    if tt_idc:
        msg += f" · IDC={tt_idc}"
    if net_msg:
        msg += f" · {net_msg}"

    return {
        "ok": bool(net_ok) if (test_network and norm) else bool(keys),
        "wrong_platform": "",
        "token_count": len(keys),
        "has_login": has_login and (net_ok is not False),
        "account_name": account_name,
        "tt_target_idc": tt_idc,
        "normalized_cookie": norm,
        "message": msg,
    }


def fetch_tiktok_room_info(unique_id: str, timeout: int = 12, cookie: str = "") -> dict[str, Any]:
    """
    Fetch TikTok live room metadata, viewer stats, and FLV/HLS stream pull URLs
    using TikTok web APIs (works without login; optional TikTok Cookie unlocks richer ranklist/rooms).
    """
    uid = str(unique_id or "").strip().lstrip("@").lower()
    s = creq.Session(impersonate="chrome124")
    hdrs = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": f"https://www.tiktok.com/@{uid}/live",
    }
    if cookie and cookie.strip():
        hdrs["Cookie"] = cookie.strip()

    r1 = s.get(
        f"https://www.tiktok.com/api-live/user/room/?aid=1988&sourceType=54&uniqueId={urllib.parse.quote(uid)}",
        headers=hdrs,
        timeout=timeout,
    )
    if r1.status_code != 200 or not r1.text.strip().startswith("{"):
        raise RuntimeError(f"无法获取 TikTok 主播 @{uid} 信息 (HTTP {r1.status_code})")
    j1 = r1.json()
    d1 = j1.get("data") or {}
    user = d1.get("user") or {}
    lr = d1.get("liveRoom") or {}
    stats1 = d1.get("stats") or {}
    lr_stats = lr.get("liveRoomStats") or {}

    room_id = str(user.get("roomId") or lr.get("roomId") or "").strip()
    status = int(lr.get("status") or 0)  # 2 = LIVE, 4 = OFFLINE
    anchor_name = str(user.get("nickname") or f"@{uid}").strip()
    anchor_id = str(user.get("id") or "").strip()
    anchor_avatar = str(user.get("avatarMedium") or user.get("avatarLarger") or user.get("avatarThumb") or "").strip()
    title = str(lr.get("title") or f"@{uid} TikTok LIVE").strip()
    follower_count = int(stats1.get("followerCount") or 0)
    current_viewers = int(lr_stats.get("userCount") or 0)
    total_viewers = int(lr_stats.get("enterCount") or 0)
    like_count = 0
    fan_ticket = 0
    stream_urls: dict[str, Any] = {"flv": {}, "hls": {}, "default": ""}

    if room_id:
        try:
            r2 = s.get(
                f"https://webcast.tiktok.com/webcast/room/info/?aid=1988&room_id={room_id}",
                headers=hdrs,
                timeout=timeout,
            )
            if r2.status_code == 200 and r2.text.strip().startswith("{"):
                d2 = (r2.json() or {}).get("data") or {}
                if d2:
                    st2 = int(d2.get("status") or 0)
                    if st2 in (2, 4):
                        status = st2
                    if d2.get("title"):
                        title = str(d2["title"]).strip()
                    if int(d2.get("user_count") or 0) > 0:
                        current_viewers = int(d2["user_count"])
                    if int(d2.get("like_count") or 0) > 0:
                        like_count = int(d2["like_count"])
                    s2 = d2.get("stats") or {}
                    if int(s2.get("total_user") or 0) > total_viewers:
                        total_viewers = int(s2["total_user"])
                    if int(s2.get("fan_ticket") or 0) > 0:
                        fan_ticket = int(s2["fan_ticket"])
                    ow2 = d2.get("owner") or {}
                    if ow2.get("nickname"):
                        anchor_name = str(ow2["nickname"]).strip()
                    if (ow2.get("follow_info") or {}).get("follower_count"):
                        follower_count = int(ow2["follow_info"]["follower_count"])

                    su = d2.get("stream_url") or {}
                    flv_raw = su.get("flv_pull_url") or {}
                    hls_raw = su.get("hls_pull_url_map") or {}
                    hls_def = str(su.get("hls_pull_url") or "").strip()
                    flv_map = {str(k).upper(): str(v) for k, v in flv_raw.items() if v} if isinstance(flv_raw, dict) else {}
                    hls_map = {str(k).upper(): str(v) for k, v in hls_raw.items() if v} if isinstance(hls_raw, dict) else {}
                    if hls_def and not hls_map:
                        hls_map["HD1"] = hls_def
                    default_u = next(iter(flv_map.values()), "") or hls_def or next(iter(hls_map.values()), "")
                    stream_urls = {"flv": flv_map, "hls": hls_map, "default": default_u}
        except Exception as exc:
            logger.debug(f"[tt:{uid}] webcast/room/info fallback: {exc}")

    return {
        "unique_id": uid,
        "room_id": room_id,
        "room_status": status if status in (2, 4) else (2 if stream_urls.get("default") else 4),
        "anchor_id": anchor_id,
        "anchor_name": anchor_name,
        "anchor_avatar": anchor_avatar,
        "room_title": title,
        "follower_count": follower_count,
        "current_viewers": current_viewers,
        "total_viewers": total_viewers,
        "like_count": like_count,
        "fan_ticket": fan_ticket,
        "stream_urls": stream_urls,
    }


def _tt_user_dict(u: Any) -> dict[str, Any]:
    if u is None:
        return {"id": "", "nickname": "系统", "pay_level": 0, "fans_level": 0, "fans_club_name": "", "gender": 0}
    uid = str(getattr(u, "id", "") or getattr(u, "user_id", "") or "")
    nick = str(getattr(u, "nickname", "") or getattr(u, "nick_name", "") or getattr(u, "unique_id", "") or "TikTok用户").strip()
    disp = str(getattr(u, "unique_id", "") or getattr(u, "display_id", "") or "").strip()
    return {
        "id": uid,
        "sec_uid": "",
        "display_id": disp,
        "nickname": nick,
        "pay_level": 0,
        "fans_level": 0,
        "fans_club_name": "",
        "gender": 0,
        "follow_status": -1,
        "follower_count": 0,
        "city": "",
    }


class TikTokRoomSession:
    """Self-contained monitoring + FFmpeg recording session for a TikTok live room."""

    MAX_HISTORY = 1200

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
        self.unique_id = self.live_id.removeprefix("tt:").lstrip("@")
        self.platform: str = "tiktok"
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
        self._tt_loop: asyncio.AbstractEventLoop | None = None
        self._tt_client: Any = None

        self._seq_id = 0
        self._history: deque[dict[str, Any]] = deque(maxlen=self.MAX_HISTORY)
        self._db_session_id: int | None = None
        self._last_history_flush_ts: float = 0.0
        self._active_broadcast_room_id: str = ""

        self._ui_member_window_ts = 0.0
        self._ui_member_window_cnt = 0
        self._ui_like_acc = 0
        self._ui_like_last_ts = 0.0

        self._status: str = "idle"
        self._status_message: str = "待启动监控 (TikTok)"
        self._running: bool = False
        self._removed: bool = False
        self._schedule_armed: bool = bool(self.task.get("schedule_enabled", False))
        self._schedule_triggered_date: str = ""
        self._next_schedule_sec: int = 0
        self._has_been_live: bool = False
        self._offline_since: float | None = None

        self._room_meta: dict[str, Any] = {
            "platform": "tiktok",
            "live_id": self.live_id,
            "unique_id": self.unique_id,
            "room_id": "",
            "anchor_id": "",
            "sec_uid": "",
            "anchor_name": self.task.get("anchor_name") or self.task.get("alias") or f"@{self.unique_id}",
            "anchor_avatar": "",
            "room_title": self.task.get("room_title") or "TikTok 直播间",
            "room_status": 0,
        }
        self._stream_urls: dict[str, Any] = {"flv": {}, "hls": {}, "default": ""}

        def _on_rec_start(info: dict[str, Any]) -> int | None:
            if self._db and self._user_id is not None:
                return self._db.create_recording_record(
                    user_id=self._user_id,
                    live_id=self.live_id,
                    anchor_name=info.get("anchor_name") or f"@{self.unique_id}",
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
            has_stream = bool(self._stream_urls.get("flv") or self._stream_urls.get("hls") or self._stream_urls.get("default"))
        return {
            "live_id": self.live_id,
            "platform": "tiktok",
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
            has_stream = bool(self._stream_urls.get("flv") or self._stream_urls.get("hls") or self._stream_urls.get("default"))
            qualities = sorted(
                set(list((self._stream_urls.get("flv") or {}).keys()) + list((self._stream_urls.get("hls") or {}).keys()))
            )
        stats_snap = self.stats.snapshot()
        ecom_snap = self.ecom.snapshot()
        return {
            "live_id": self.live_id,
            "platform": "tiktok",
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
                "user": user or _tt_user_dict(None),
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
                    self._status_message = "待启动监控 (TikTok)"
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
                anchor = self._room_meta.get("anchor_name") or f"@{self.unique_id}"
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
            logger.debug(f"[{self.live_id}] TikTok 历史入库异常: {exc}")

    def start(self, reset_stats: bool = True, triggered_by_schedule: bool = False) -> dict[str, Any]:
        self._stop_worker_only()
        with self._lock:
            self._stop_event.clear()
            self._running = True
            self._has_been_live = False
            self._offline_since = None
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
        self._set_status("connecting", f"{prefix}正在连接 TikTok 直播间 @{self.unique_id}...")
        self._emit_event("system", f"{prefix}开始监控 TikTok 直播间 @{self.unique_id}")

        self._worker_thread = threading.Thread(
            target=self._run_worker,
            name=f"TikTokMonitor-{self.unique_id}",
            daemon=True,
        )
        self._worker_thread.start()
        return self.get_state()

    def _stop_worker_only(self, flush_history: bool = True) -> None:
        self._stop_event.set()
        loop = self._tt_loop
        client = self._tt_client
        if loop and loop.is_running() and client is not None:
            try:
                asyncio.run_coroutine_threadsafe(client.disconnect(), loop)
            except Exception:
                pass
        t = self._worker_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=3.5)
        self._worker_thread = None
        self.recorder.stop(timeout=4.0)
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

    def start_recording(
        self,
        quality: str | None = None,
        fmt: str | None = None,
        save_dir: str | None = None,
    ) -> dict[str, Any]:
        rec_cfg = self.config.get_recorder_config()
        q = quality or self.task.get("record_quality") or rec_cfg.get("quality") or "FULL_HD1"
        f = fmt or self.task.get("record_format") or rec_cfg.get("format") or "mp4"
        target_dir = (
            str(save_dir or "").strip()
            or str(self.task.get("record_save_dir") or "").strip()
            or str(rec_cfg.get("save_dir") or "").strip()
        )
        url, q_label = select_stream_url(self._stream_urls, q)
        if not url:
            return {"ok": False, "error": "当前暂无可用 TikTok 直播流地址（请确认主播正在开播）"}
        with self._record_quota_lock:
            if self.recorder.is_recording():
                return {"ok": True, "already_recording": True, "status": self.recorder.status()}
            if self._db and self._user_id is not None:
                is_desk = bool(getattr(self.config, "desktop_mode", False))
                quota = self._db.get_user_recording_quota(self._user_id, unlimited_local=is_desk)
                if not quota.get("allowed"):
                    return {"ok": False, "quota_exceeded": True, "quota": quota, "error": quota.get("error") or "录制数量已达上限"}
            res = self.recorder.start(
                stream_url=url,
                anchor_name=self._room_meta.get("anchor_name") or f"@{self.unique_id}",
                save_dir=target_dir,
                ffmpeg_path=rec_cfg.get("ffmpeg_path", ""),
                fmt=f,
                quality_label=q_label,
                use_system_proxy=bool(self.config.get_options().get("use_system_proxy", False)),
                referer="https://www.tiktok.com/",
            )
        self._set_status(self._status, self._status_message)
        return res

    def stop_recording(self) -> dict[str, Any]:
        res = self.recorder.stop()
        self._set_status(self._status, self._status_message)
        return res

    def reload_cookie(self, cookie_str: str) -> None:
        # Douyin cookie updates must NEVER affect TikTok sessions!
        return None

    def reload_tiktok_cookie(self, cookie_str: str) -> None:
        # Refresh TikTok online audience ranklist if running & connected
        if self._running and self._room_meta.get("room_id"):
            threading.Thread(target=self.refresh_ranklist, daemon=True).start()

    def _get_tiktok_cookie(self) -> str:
        if hasattr(self.config, "get_tiktok_cookie"):
            return str(self.config.get_tiktok_cookie() or "").strip()
        return ""

    def refresh_ranklist(self) -> dict[str, Any]:
        tt_ck = self._get_tiktok_cookie()
        with self._lock:
            rid = str(self._room_meta.get("room_id") or "")
            aid = str(self._room_meta.get("anchor_id") or "")
        if not tt_ck:
            with self.stats._lock:
                self.stats._ranklist_score_hidden = True
            return self.stats.get_full_ranklist()
        if rid and aid:
            try:
                s = creq.Session(impersonate="chrome124")
                r = s.get(
                    f"https://webcast.tiktok.com/webcast/ranklist/online_audience/?aid=1988&room_id={rid}&anchor_id={aid}",
                    headers={"Cookie": tt_ck, "Referer": f"https://www.tiktok.com/@{self.unique_id}/live", "Accept": "application/json"},
                    timeout=10,
                )
                if r.status_code == 200 and r.text.strip().startswith("{"):
                    j = r.json()
                    sc = int(j.get("status_code", -1))
                    if sc == 0 and isinstance(j.get("data"), dict):
                        self.stats.update_rest_ranklist(j)
                    elif sc == 20003:
                        with self.stats._lock:
                            self.stats._ranklist_score_hidden = True
            except Exception as exc:
                logger.debug(f"[{self.live_id}] TikTok ranklist sync skipped: {exc}")
        return self.stats.get_full_ranklist()

    def refresh_ecom_cart(self, fetch_list: bool = True) -> dict[str, Any]:
        return self.ecom.snapshot()

    def _handle_offline_transition(self, anchor_name: str) -> bool:
        if self.recorder.is_recording():
            self.recorder.stop(timeout=4.0)
        timeout_min = int(self.task.get("offline_stop_minutes", 30) or 0)
        if self._has_been_live and timeout_min > 0:
            if self._offline_since is None:
                self._offline_since = time.time()
                self._emit_event("system", f"TikTok 主播「{anchor_name}」已下播：将在 {timeout_min} 分钟内持续检测复播。")
            rem = self._offline_remaining_sec()
            if rem == 0:
                self._emit_event("system", f"主播「{anchor_name}」下播已超过 {timeout_min} 分钟，已自动停止监控。")
                self._set_status("auto_stopped", f"下播超 {timeout_min} 分钟未复播，已自动停止")
                return True
            mm, ss = divmod(rem, 60)
            self._set_status("offline_wait", f"已下播 · 等待复播（剩余 {mm:02d}:{ss:02d} 自动停止）")
        else:
            self._set_status("waiting", f"TikTok @{self.unique_id} 当前未开播，轮询等待中...")
        return False

    def _run_worker(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._tt_loop = loop
        try:
            loop.run_until_complete(self._async_live_loop())
        except Exception as exc:
            logger.error(f"[{self.live_id}] TikTok 监控线程异常: {exc}")
        finally:
            self._tt_client = None
            self._tt_loop = None
            self.recorder.stop(timeout=4.0)
            with self._lock:
                self._running = False
            try:
                loop.close()
            except Exception:
                pass

    async def _async_live_loop(self) -> None:
        from TikTokLive import TikTokLiveClient
        from TikTokLive.events import (
            CommentEvent,
            ConnectEvent,
            DisconnectEvent,
            FollowEvent,
            GiftEvent,
            JoinEvent,
            LikeEvent,
            LiveEndEvent,
            RoomUserSeqEvent,
            ShareEvent,
        )

        poll_interval = 15.0
        while not self._stop_event.is_set():
            try:
                tt_ck = self._get_tiktok_cookie()
                info = await asyncio.to_thread(fetch_tiktok_room_info, self.unique_id, 12, tt_ck)
                if self._stop_event.is_set():
                    break

                anchor_name = info.get("anchor_name") or f"@{self.unique_id}"
                room_title = info.get("room_title") or "TikTok LIVE"
                status = int(info.get("room_status") or 4)
                room_id = str(info.get("room_id") or "")

                room_patch = {
                    "platform": "tiktok",
                    "live_id": self.live_id,
                    "unique_id": self.unique_id,
                    "room_id": room_id,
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
                    await asyncio.sleep(poll_interval)
                    continue

                # Live! Reset current-broadcast contribution ranklist if room_id changed
                if self._active_broadcast_room_id and room_id and room_id != self._active_broadcast_room_id:
                    await asyncio.to_thread(self._flush_history_to_db, True, True)
                    self.stats.reset()
                    self.analytics.reset()
                    self._emit_event("system", f"检测到 TikTok 新一轮开播（RoomID {room_id}），已重置当场贡献榜")
                if room_id:
                    self._active_broadcast_room_id = room_id

                self._has_been_live = True
                self._offline_since = None
                if info.get("stream_urls", {}).get("default"):
                    self._stream_urls = info["stream_urls"]
                if info.get("follower_count", 0) > 0:
                    self.analytics.ingest_anchor_intro(int(info["follower_count"]), display_id=self.unique_id, authoritative=True)
                if info.get("current_viewers", 0) > 0 or info.get("total_viewers", 0) > 0:
                    self.stats.record_viewer_stats(
                        current=info.get("current_viewers") or None,
                        total=info.get("total_viewers") or None,
                        from_rest=True,
                    )
                if info.get("like_count", 0) > 0:
                    self.stats.seed_initial_likes(info["like_count"])
                if info.get("fan_ticket", 0) > 0:
                    self.stats.update_room_fan_ticket(info["fan_ticket"])

                self._set_status("connecting", f"TikTok 已开播 · 正在连接 @{self.unique_id} 实时推送...", room_patch)

                if self.task.get("auto_record") and not self.recorder.is_recording():
                    rec_res = self.start_recording()
                    if not rec_res.get("ok"):
                        self._emit_event("system", f"[录制提示] {rec_res.get('error')}")

                client = TikTokLiveClient(unique_id=self.unique_id)
                if tt_ck:
                    cmap = parse_cookie_map(tt_ck)
                    sid = cmap.get("sessionid") or cmap.get("sessionid_ss") or cmap.get("sid_tt") or ""
                    idc = cmap.get("tt-target-idc") or None
                    if sid:
                        try:
                            client.web.set_session(sid, idc)
                        except Exception as exc:
                            logger.debug(f"[{self.live_id}] TikTok set_session skipped: {exc}")
                self._tt_client = client
                ended_evt = asyncio.Event()

                @client.on(ConnectEvent)
                async def _on_connect(ev: ConnectEvent):
                    self.stats.mark_started()
                    self.stats.mark_ws_frame()
                    self.stats.sample_trend_if_due(force=True)
                    self._set_status("connected", f"TikTok 实时监听中 · {anchor_name}")
                    self._emit_event("system", f"已连接 TikTok 直播实时推送（@{self.unique_id} · RoomID {ev.room_id or room_id}）")
                    asyncio.create_task(asyncio.to_thread(self.refresh_ranklist))

                @client.on(CommentEvent)
                async def _on_comment(ev: CommentEvent):
                    self.stats.mark_ws_frame()
                    u = _tt_user_dict(getattr(ev, "user", None))
                    txt = str(getattr(ev, "comment", "") or "").strip()
                    if txt:
                        self.stats.record_chat()
                        self.analytics.ingest_chat_text("", u["id"], u["nickname"], txt)
                        self._emit_event("chat", txt, user=u, meta={"sub_type": "text"})

                @client.on(GiftEvent)
                async def _on_gift(ev: GiftEvent):
                    self.stats.mark_ws_frame()
                    u = _tt_user_dict(getattr(ev, "user", None))
                    gift_obj = getattr(ev, "gift", None)
                    gid = str(getattr(gift_obj, "id", "") or getattr(ev, "gift_id", "") or "")
                    gname = str(getattr(gift_obj, "name", "") or f"Gift#{gid}")
                    unit_diamonds = int(getattr(gift_obj, "diamond_count", 0) or 0)
                    repeat_cnt = max(1, int(getattr(ev, "repeat_count", 1) or 1))
                    streaking = bool(getattr(ev, "streaking", False))
                    grp_id = str(getattr(ev, "group_id", "") or f"{u['id']}_{gid}_{int(time.time() // 15)}")
                    res = self.stats.record_gift(
                        user_id=u["id"],
                        nickname=u["nickname"],
                        gift_id=gid,
                        group_id=grp_id,
                        combo_count=repeat_cnt,
                        diamond_unit=unit_diamonds,
                        repeat_end=not streaking,
                    )
                    if not res.get("duplicate") and (res.get("delta_units", 0) > 0 or not streaking):
                        tot_d = int(res.get("combo_diamonds", repeat_cnt * unit_diamonds))
                        self._emit_event(
                            "gift",
                            f"送出 {gname} ×{repeat_cnt}（{tot_d} 币）",
                            user=u,
                            meta={"gift_name": gname, "diamonds": tot_d, "repeat_count": repeat_cnt},
                        )

                @client.on(LikeEvent)
                async def _on_like(ev: LikeEvent):
                    self.stats.mark_ws_frame()
                    cnt = max(1, int(getattr(ev, "count", 1) or 1))
                    tot = int(getattr(ev, "total", 0) or 0)
                    self.stats.record_like(delta=cnt, total=tot)
                    now_t = time.time()
                    self._ui_like_acc += cnt
                    if now_t - self._ui_like_last_ts >= 2.5:
                        acc = self._ui_like_acc
                        self._ui_like_acc = 0
                        self._ui_like_last_ts = now_t
                        u = _tt_user_dict(getattr(ev, "user", None))
                        self._emit_event("like", f"为直播间点赞 +{acc}", user=u)

                @client.on(JoinEvent)
                async def _on_join(ev: JoinEvent):
                    self.stats.mark_ws_frame()
                    self.stats.record_member()
                    now_t = time.time()
                    if now_t - self._ui_member_window_ts >= 1.0:
                        self._ui_member_window_ts = now_t
                        self._ui_member_window_cnt = 0
                    self._ui_member_window_cnt += 1
                    if self._ui_member_window_cnt <= 5:
                        u = _tt_user_dict(getattr(ev, "user", None))
                        self._emit_event("member", "进入了直播间", user=u)

                @client.on(FollowEvent)
                async def _on_follow(ev: FollowEvent):
                    self.stats.mark_ws_frame()
                    self.stats.record_social()
                    u = _tt_user_dict(getattr(ev, "user", None))
                    self.analytics.ingest_social(action=1, user_id=u["id"])
                    self._emit_event("social", "关注了主播", user=u)

                @client.on(ShareEvent)
                async def _on_share(ev: ShareEvent):
                    self.stats.mark_ws_frame()
                    self.stats.record_social()
                    u = _tt_user_dict(getattr(ev, "user", None))
                    self.analytics.ingest_social(action=3, user_id=u["id"])
                    self._emit_event("social", "分享了直播间", user=u)

                @client.on(RoomUserSeqEvent)
                async def _on_viewers(ev: RoomUserSeqEvent):
                    self.stats.mark_ws_frame()
                    cv = int(getattr(ev, "total", 0) or 0)
                    if cv > 0:
                        self.stats.record_viewer_stats(current=cv)
                        self.analytics.note_viewer_tick(cv, self.stats.total_viewers, 0.0)

                @client.on(LiveEndEvent)
                async def _on_live_end(ev: LiveEndEvent):
                    self._emit_event("system", f"TikTok 主播「{anchor_name}」已结束本场直播")
                    ended_evt.set()

                @client.on(DisconnectEvent)
                async def _on_disconnect(ev: DisconnectEvent):
                    ended_evt.set()

                # Auxiliary background poller while TikTok client runs (25s REST calibration + 60s DB snapshot)
                async def _aux_task():
                    last_rest = time.time()
                    last_db = time.time()
                    while not self._stop_event.is_set() and not ended_evt.is_set():
                        await asyncio.sleep(3.0)
                        now_t = time.time()
                        if now_t - last_rest >= 25.0:
                            last_rest = now_t
                            try:
                                cur_tt_ck = self._get_tiktok_cookie()
                                ri = await asyncio.to_thread(fetch_tiktok_room_info, self.unique_id, 10, cur_tt_ck)
                                if int(ri.get("room_status") or 0) == 4:
                                    ended_evt.set()
                                    await client.disconnect()
                                    return
                                if ri.get("stream_urls", {}).get("default"):
                                    self._stream_urls = ri["stream_urls"]
                                if ri.get("follower_count", 0) > 0:
                                    self.analytics.ingest_anchor_intro(int(ri["follower_count"]), display_id=self.unique_id, authoritative=True)
                                if ri.get("current_viewers", 0) > 0 or ri.get("total_viewers", 0) > 0:
                                    self.stats.record_viewer_stats(
                                        current=ri.get("current_viewers") or None,
                                        total=ri.get("total_viewers") or None,
                                        from_rest=True,
                                    )
                                if ri.get("like_count", 0) > 0:
                                    self.stats.seed_initial_likes(ri["like_count"])
                            except Exception:
                                pass
                        if now_t - last_db >= 60.0:
                            last_db = now_t
                            await asyncio.to_thread(self._flush_history_to_db, True, False)

                aux_t = asyncio.create_task(_aux_task())
                ws_t = asyncio.create_task(client.start())
                try:
                    while not self._stop_event.is_set() and not ended_evt.is_set() and not ws_t.done():
                        await asyncio.sleep(0.5)
                finally:
                    ended_evt.set()
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                    for t_obj in (aux_t, ws_t):
                        if not t_obj.done():
                            t_obj.cancel()
                            try:
                                await t_obj
                            except BaseException:
                                pass
                self._tt_client = None

                if self._stop_event.is_set():
                    break
                if not self.config.get_options().get("auto_reconnect", True):
                    self._set_status("idle", "TikTok 直播连接已结束")
                    break
                await asyncio.sleep(4.0)

            except Exception as exc:
                err_msg = str(exc) or exc.__class__.__name__
                logger.warning(f"[{self.live_id}] TikTok 采集异常: {err_msg}")
                self._emit_event("system", f"TikTok 连接异常：{err_msg}")
                if not self.config.get_options().get("auto_reconnect", True):
                    self._set_status("error", f"连接失败：{err_msg}")
                    break
                self._set_status("error", f"TikTok 异常：{err_msg[:80]}（{int(poll_interval)}s后重试）")
                for _ in range(int(poll_interval * 2)):
                    if self._stop_event.is_set():
                        break
                    await asyncio.sleep(0.5)
