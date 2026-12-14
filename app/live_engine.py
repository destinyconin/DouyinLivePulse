# -*- coding: utf-8 -*-
"""
Multi-Room Douyin Live Monitoring Engine (v2.0.0) built on vendored cv-cat/DouYin_Spider modules.

Key capabilities:
- Concurrent multi-room live monitoring (MultiRoomManager -> N RoomMonitorSession instances)
- Mega-room (2M+ viewers) stability: 18s WS silence watchdog, ControlMessage CHANGE_NODE handling,
  30s REST authoritative calibration, UI feed backpressure aggregation without losing exact counts
- Scheduled time-window monitoring (start/end HH:MM, daily or one-shot, midnight crossing supported)
- Automatic stop after offline timeout (default 30 minutes without resuming live)
- Integrated FFmpeg zero-transcode live stream recording per room
- Full contributor ranklist + total soundwave inference + detailed Fansclub metrics
"""

from __future__ import annotations

import gzip
import re
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Callable
from urllib.parse import urlencode

import websocket
from loguru import logger

from app.config import ConfigManager, normalize_room_task
from app.paths import ensure_vendor_on_path
from app.recorder import FFmpegRecorder, select_stream_url
from app.stats_aggregator import StatsAggregator, format_cn_number

ensure_vendor_on_path()

from builder.auth import DouyinAuth  # noqa: E402
from builder.header import HeaderBuilder  # noqa: E402
from builder.params import Params  # noqa: E402
from dy_apis.douyin_api import LIVE_HOST, DouyinAPI, extract_live_id  # noqa: E402
from dy_live.protobuf.douyin.bizIm.webcast import im_pb2 as im  # noqa: E402
from dy_live.protobuf.douyin.transport.webcast import im_pb2 as transport  # noqa: E402
from dy_live.utils.renderer import render_text  # noqa: E402
from utils.dy_util import generate_signature, trans_cookies  # noqa: E402

ZWSP = "\u200b"

METHOD_TO_CATEGORY: dict[str, str] = {
    "ChatMessage": "chat",
    "EmojiChatMessage": "chat",
    "ScreenChatMessage": "chat",
    "PrivilegeScreenChatMessage": "chat",
    "GiftMessage": "gift",
    "LightGiftMessage": "gift",
    "BindingGiftMessage": "gift",
    "LikeMessage": "like",
    "MemberMessage": "member",
    "FansclubMessage": "fansclub",
    "FansclubStatisticsMessage": "fansclub",
    "EcomFansClubMessage": "fansclub",
    "RoomUserSeqMessage": "stats",
    "RoomStatsMessage": "stats",
    "RoomRankMessage": "stats",
    "SocialMessage": "social",
    "ControlMessage": "system",
}

WS_HOSTS: tuple[str, ...] = (
    "webcast5-ws-web-lf.douyin.com",
    "webcast5-ws-web-hl.douyin.com",
    "webcast100-ws-web-hl.douyin.com",
)

LIGHT_GIFT_NAMES: dict[str, str] = {
    "110": "粉丝团灯牌",
    "462": "玫瑰",
    "463": "小心心",
    "565": "大啤酒",
    "626": "棒棒糖",
    "1389": "人气票",
    "1663": "点赞心",
}

DIRECT_PROXIES = {"http": "", "https": ""}


def _parse_hhmm(value: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return None


def evaluate_schedule_window(
    now_dt: datetime,
    start_str: str,
    end_str: str = "",
) -> tuple[bool, int]:
    """
    Determine whether `now_dt` falls inside [start_str, end_str) (supporting midnight crossing).
    If end_str is empty, window opens at start_str for the rest of the day (until 23:59:59).
    Returns: (is_active_now, seconds_until_next_start)
    """
    s_hm = _parse_hhmm(start_str)
    if s_hm is None:
        return True, 0
    now_mins = now_dt.hour * 60 + now_dt.minute
    s_mins = s_hm[0] * 60 + s_hm[1]
    e_hm = _parse_hhmm(end_str) if end_str else None

    if e_hm is None:
        # Open-ended start time on current calendar day
        if now_mins >= s_mins:
            return True, 0
        target = now_dt.replace(hour=s_hm[0], minute=s_hm[1], second=0, microsecond=0)
        return False, max(1, int((target - now_dt).total_seconds()))

    e_mins = e_hm[0] * 60 + e_hm[1]
    if s_mins == e_mins:
        return True, 0

    if s_mins < e_mins:
        if s_mins <= now_mins < e_mins:
            return True, 0
        target = now_dt.replace(hour=s_hm[0], minute=s_hm[1], second=0, microsecond=0)
        if now_mins >= e_mins:
            target += timedelta(days=1)
        return False, max(1, int((target - now_dt).total_seconds()))
    else:
        # Cross-midnight window (e.g. 22:00 -> 02:30)
        if now_mins >= s_mins or now_mins < e_mins:
            return True, 0
        target = now_dt.replace(hour=s_hm[0], minute=s_hm[1], second=0, microsecond=0)
        return False, max(1, int((target - now_dt).total_seconds()))


def _safe_render_text(text_obj) -> str:
    try:
        rendered = render_text(text_obj)
        return rendered.replace(ZWSP, "").strip()
    except Exception:
        try:
            return str(getattr(text_obj, "default_pattern", "") or "").strip()
        except Exception:
            return ""


def _extract_user_info(u) -> dict[str, Any]:
    if u is None:
        return {
            "id": "",
            "nickname": "系统",
            "pay_level": 0,
            "fans_level": 0,
            "fans_club_name": "",
            "gender": 0,
        }
    pay_level = 0
    fans_level = 0
    fans_club_name = ""
    try:
        pay_level = int(u.pay_grade.level or 0)
    except Exception:
        pass
    try:
        fans_level = int(u.fans_club.data.level or 0)
        fans_club_name = str(u.fans_club.data.club_name or "")
    except Exception:
        pass
    uid = str(getattr(u, "id_str", "") or getattr(u, "id", "") or "")
    return {
        "id": uid,
        "nickname": str(getattr(u, "nickname", "") or "匿名用户").replace(ZWSP, ""),
        "pay_level": pay_level,
        "fans_level": fans_level,
        "fans_club_name": fans_club_name,
        "gender": int(getattr(u, "gender", 0) or 0),
    }


def _extract_stream_urls_from_state(state_data: dict[str, Any] | None) -> dict[str, Any]:
    """Extract FLV/HLS pull URLs from Douyin live SSR room state."""
    room_obj = (state_data or {}).get("roomStore", {}).get("roomInfo", {}).get("room", {}) or {}
    su = room_obj.get("stream_url") or {}
    flv_map = su.get("flv_pull_url") or {}
    hls_map = su.get("hls_pull_url_map") or {}
    default_url = str(su.get("hls_pull_url") or "")
    if not default_url and isinstance(flv_map, dict) and flv_map:
        default_url = str(next(iter(flv_map.values())))
    return {
        "flv": {str(k).upper(): str(v) for k, v in flv_map.items() if v} if isinstance(flv_map, dict) else {},
        "hls": {str(k).upper(): str(v) for k, v in hls_map.items() if v} if isinstance(hls_map, dict) else {},
        "default": default_url,
    }


def _classify_fansclub_event(action: int, content: str) -> tuple[str, str]:
    """Classify FansclubMessage into (sub_type, cn_label)."""
    txt = str(content or "")
    if action == 2 or any(k in txt for k in ("加入", "成为", "新成员")):
        return "join", "入团"
    if action == 1 or "升级" in txt:
        return "upgrade", "升级"
    if action in (3, 4, 5) or any(k in txt for k in ("点亮", "续亮", "灯牌", "亲密")):
        return "light", "点亮"
    return "other", "动态"


def validate_cookie_string(
    cookie_str: str,
    test_network: bool = True,
    use_system_proxy: bool = False,
) -> dict[str, Any]:
    raw = (cookie_str or "").strip()
    parsed = trans_cookies(raw)
    keys = set(parsed.keys())

    has_ttwid = bool(parsed.get("ttwid"))
    has_login = bool(keys.intersection({"sessionid", "sessionid_ss", "sid_tt", "uid_tt", "odin_tt"}))
    has_web_id = bool(parsed.get("s_v_web_id"))

    details = []
    details.append("已包含 ttwid" if has_ttwid else "未显式包含 ttwid（连接时将自动获取）")
    details.append(
        "检测到登录态凭证（可解锁贡献榜精确分）"
        if has_login
        else "游客态（支持公开直播间监听，登录后可解锁完整贡献榜数值）"
    )

    network_ok = None
    network_msg = ""
    if test_network:
        try:
            auth = DouyinAuth()
            if not use_system_proxy:
                auth._proxies = dict(DIRECT_PROXIES)
            auth.perepare_auth(raw)
            resp = auth.request(
                "GET",
                f"https://{LIVE_HOST}/",
                headers={"accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
                verify=False,
                timeout=12,
            )
            got_ttwid = resp.cookies.get("ttwid") or auth.cookie.get("ttwid", "")
            if resp.status_code == 200 and ("__ac_nonce" not in (resp.text or "") or got_ttwid):
                network_ok = True
                mode_tag = "系统代理" if use_system_proxy else "国内直连"
                network_msg = f"{mode_tag}连通正常（HTTP {resp.status_code}）"
                if got_ttwid and not has_ttwid:
                    network_msg += "，已自动握手获取 ttwid"
            else:
                network_ok = False
                network_msg = f"响应异常（HTTP {resp.status_code}），可能触发安全验证"
        except Exception as exc:
            network_ok = False
            network_msg = f"连通测试失败: {exc}"

    return {
        "ok": bool(network_ok) if test_network else (len(keys) > 0),
        "token_count": len(keys),
        "has_ttwid": has_ttwid,
        "has_login": has_login,
        "has_web_id": has_web_id,
        "details": details,
        "network_ok": network_ok,
        "network_msg": network_msg,
    }


def auto_fetch_guest_cookie(use_system_proxy: bool = False) -> dict[str, Any]:
    auth = DouyinAuth()
    if not use_system_proxy:
        auth._proxies = dict(DIRECT_PROXIES)
    auth.perepare_auth("")
    resp = auth.request(
        "GET",
        f"https://{LIVE_HOST}/",
        headers={
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "accept-language": "zh-CN,zh;q=0.9",
            "user-agent": HeaderBuilder.ua,
        },
        verify=False,
        timeout=15,
    )
    try:
        from utils.passport import merge_set_cookies
        merge_set_cookies(auth, resp.cookies.get_dict())
    except Exception:
        for k, v in resp.cookies.get_dict().items():
            auth.cookie[k] = v
        auth._sync_cookie_str()
    ck = auth.cookie_str or ""
    return {
        "cookie": ck,
        "has_ttwid": bool((auth.cookie or {}).get("ttwid")),
        "token_count": len(auth.cookie or {}),
        "status_code": resp.status_code,
    }


class RoomMonitorSession:
    """Independent monitor, scheduler, offline-countdown, and FFmpeg recorder for one live room."""

    MAX_HISTORY = 800
    WS_SILENCE_TIMEOUT_SEC = 18.0
    REST_CALIBRATION_SEC = 30.0

    def __init__(
        self,
        live_id: str,
        config: ConfigManager,
        task_cfg: dict[str, Any] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        on_status: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.live_id = str(live_id).strip()
        self.config = config
        self.task = normalize_room_task({**(task_cfg or {}), "live_id": self.live_id})
        self.stats = StatsAggregator()
        self._on_event = on_event
        self._on_status = on_status

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._hb_stop = threading.Event()
        self._aux_stop = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._ws: websocket.WebSocketApp | None = None
        self._live_auth: DouyinAuth | None = None

        self._seq_id = 0
        self._history: deque[dict[str, Any]] = deque(maxlen=self.MAX_HISTORY)

        # High-frequency mega-room display throttle state (stats ALWAYS count 100% accurately!)
        self._ui_like_acc = 0
        self._ui_like_last_ts = 0.0
        self._ui_member_window_ts = 0.0
        self._ui_member_window_cnt = 0
        self._ui_chat_window_ts = 0.0
        self._ui_chat_window_cnt = 0

        # Lifecycle & schedule state
        # status: idle | scheduled | connecting | waiting | connected | offline_wait | auto_stopped | error
        self._status: str = "idle"
        self._status_message: str = "待启动监控"
        self._running: bool = False
        self._schedule_armed: bool = bool(self.task.get("schedule_enabled", False))
        self._schedule_triggered_date: str = ""
        self._next_schedule_sec: int = 0

        # 30-min offline countdown state
        self._has_been_live: bool = False
        self._offline_since: float | None = None

        self._room_meta: dict[str, Any] = {
            "live_id": self.live_id,
            "room_id": "",
            "anchor_id": "",
            "sec_uid": "",
            "anchor_name": self.task.get("anchor_name") or self.task.get("alias") or f"直播间 {self.live_id}",
            "anchor_avatar": "",
            "room_title": self.task.get("room_title") or "",
            "room_status": 0,
        }
        self._stream_urls: dict[str, Any] = {"flv": {}, "hls": {}, "default": ""}
        self._last_stats_log_ts: float = 0.0
        self._last_ws_data_ts: float = 0.0

        self.recorder = FFmpegRecorder(
            live_id=self.live_id,
            on_log=lambda msg: self._emit_event("system", f"[录制] {msg}"),
        )

        if self._schedule_armed:
            self._status = "scheduled"
            self._status_message = f"定时待命（{self.task['schedule_start']} 开始）"

    # ---------- Helpers & State Snapshots ----------

    def _offline_remaining_sec(self) -> int:
        timeout_min = int(self.task.get("offline_stop_minutes", 30) or 0)
        if timeout_min <= 0 or self._offline_since is None:
            return -1
        elapsed = time.time() - self._offline_since
        return max(0, int(timeout_min * 60 - elapsed))

    def get_summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "live_id": self.live_id,
                "status": self._status,
                "status_message": self._status_message,
                "running": self._running,
                "schedule_armed": self._schedule_armed,
                "next_schedule_sec": self._next_schedule_sec,
                "offline_remaining_sec": self._offline_remaining_sec(),
                "room": dict(self._room_meta),
                "task": dict(self.task),
                "has_stream": bool(self._stream_urls.get("flv") or self._stream_urls.get("hls") or self._stream_urls.get("default")),
                "recording": self.recorder.status(),
                "stats": self.stats.compact_summary(),
            }

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "live_id": self.live_id,
                "status": self._status,
                "status_message": self._status_message,
                "running": self._running,
                "schedule_armed": self._schedule_armed,
                "next_schedule_sec": self._next_schedule_sec,
                "offline_remaining_sec": self._offline_remaining_sec(),
                "room": dict(self._room_meta),
                "task": dict(self.task),
                "has_stream": bool(self._stream_urls.get("flv") or self._stream_urls.get("hls") or self._stream_urls.get("default")),
                "stream_qualities": sorted(
                    set(list((self._stream_urls.get("flv") or {}).keys()) + list((self._stream_urls.get("hls") or {}).keys()))
                ),
                "recording": self.recorder.status(),
                "stats": self.stats.snapshot(),
            }

    def get_history(self, limit: int = 250) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._history)
        return items[-limit:]

    def clear_history(self) -> None:
        with self._lock:
            self._history.clear()

    def update_task(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            merged = {**self.task, **(patch or {}), "live_id": self.live_id}
            self.task = normalize_room_task(merged)
            self._schedule_armed = bool(self.task.get("schedule_enabled", False))
            if self.task.get("alias") and not self._room_meta.get("room_id"):
                self._room_meta["anchor_name"] = self.task["alias"]
            if self._schedule_armed and not self._running:
                self._status = "scheduled"
                self._status_message = f"定时待命（{self.task['schedule_start']} 开始）"
            elif not self._schedule_armed and self._status == "scheduled":
                self._status = "idle"
                self._status_message = "待启动监控"
            self.config.upsert_saved_room(self.task)
        self._set_status(self._status, self._status_message)
        return self.get_state()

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
                "time": datetime.fromtimestamp(now).strftime("%H:%M:%S"),
                "user": user or _extract_user_info(None),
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

    # ---------- Start / Stop / Schedule / Record Controls ----------

    def start(self, reset_stats: bool = True, triggered_by_schedule: bool = False) -> dict[str, Any]:
        self._stop_worker_only()
        with self._lock:
            self._stop_event.clear()
            self._hb_stop.clear()
            self._aux_stop.clear()
            self._running = True
            self._has_been_live = False
            self._offline_since = None
            if reset_stats:
                self._history.clear()
                self.stats.reset()

        prefix = "【定时触发】" if triggered_by_schedule else ""
        self._set_status("connecting", f"{prefix}正在连接直播间 {self.live_id}...")
        self._emit_event("system", f"{prefix}开始监控直播间 {self.live_id}（下播超时自动停止：{self.task['offline_stop_minutes']} 分钟）")

        self._worker_thread = threading.Thread(
            target=self._run_live_loop,
            name=f"RoomMonitor-{self.live_id}",
            daemon=True,
        )
        self._worker_thread.start()
        return self.get_state()

    def _stop_worker_only(self) -> None:
        self._stop_event.set()
        self._hb_stop.set()
        self._aux_stop.set()
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        t = self._worker_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=3.5)
        self._worker_thread = None
        self.recorder.stop(timeout=4.0)
        self._live_auth = None
        with self._lock:
            self._running = False

    def stop(self, reason: str = "已手动停止监控", final_status: str = "idle", disarm_schedule: bool = True) -> dict[str, Any]:
        if disarm_schedule:
            with self._lock:
                self._schedule_armed = False
                self.task["schedule_enabled"] = False
                self.config.upsert_saved_room(self.task)
        self._stop_worker_only()
        with self._lock:
            self._offline_since = None
        self._set_status(final_status, reason)
        self._emit_event("system", reason)
        return self.get_state()

    def scheduler_tick(self, now_dt: datetime) -> None:
        """Called every 1s by MultiRoomManager to enforce schedule windows & offline countdown updates."""
        with self._lock:
            armed = self._schedule_armed and bool(self.task.get("schedule_enabled", False))
            running = self._running
            start_s = self.task.get("schedule_start", "")
            end_s = self.task.get("schedule_end", "")
            daily = bool(self.task.get("schedule_daily", True))
            offline_since = self._offline_since
            status = self._status

        # Refresh countdown status message while waiting offline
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
                # Avoid immediately restarting in the same day if auto_stopped after 30min offline!
                if status == "auto_stopped" and self._schedule_triggered_date == today_key:
                    return
                if not daily and self._schedule_triggered_date == today_key:
                    return
                self._schedule_triggered_date = today_key
                self._next_schedule_sec = 0
                logger.info(f"[{self.live_id}] 到达定时监控时段 ({start_s}~{end_s or '下播止'})，自动启动监控")
                self.start(reset_stats=True, triggered_by_schedule=True)
        else:
            self._next_schedule_sec = sec_to_start
            if running and end_s:
                logger.info(f"[{self.live_id}] 定时监控结束时间 ({end_s}) 已到，自动停止")
                if daily:
                    self._stop_worker_only()
                    self._set_status("scheduled", f"今日定时段已结束，明日 {start_s} 自动监控")
                    self._emit_event("system", f"定时段 ({start_s}~{end_s}) 已结束，已保存录制并切回每日定时待命。")
                else:
                    self.stop(reason=f"定时监控时段 ({start_s}~{end_s}) 已结束", final_status="auto_stopped", disarm_schedule=True)
            elif not running and status in ("idle", "scheduled"):
                hh, rem = divmod(sec_to_start, 3600)
                mm, ss = divmod(rem, 60)
                self._set_status("scheduled", f"定时待命 · {start_s} 开始（距开始 {hh:02d}:{mm:02d}:{ss:02d}）")

    def start_recording(self, quality: str | None = None, fmt: str | None = None) -> dict[str, Any]:
        rec_cfg = self.config.get_recorder_config()
        q = quality or self.task.get("record_quality") or rec_cfg.get("quality") or "FULL_HD1"
        f = fmt or self.task.get("record_format") or rec_cfg.get("format") or "mp4"
        url, q_label = select_stream_url(self._stream_urls, q)
        if not url:
            return {"ok": False, "error": "当前暂无可用直播流地址（请先确保直播间正在开播）"}
        res = self.recorder.start(
            stream_url=url,
            anchor_name=self._room_meta.get("anchor_name") or self.live_id,
            save_dir=rec_cfg.get("save_dir", ""),
            ffmpeg_path=rec_cfg.get("ffmpeg_path", ""),
            fmt=f,
            quality_label=q_label,
            use_system_proxy=bool(self.config.get_options().get("use_system_proxy", False)),
        )
        self._set_status(self._status, self._status_message)
        return res

    def stop_recording(self) -> dict[str, Any]:
        res = self.recorder.stop()
        self._set_status(self._status, self._status_message)
        return res

    def reload_cookie(self, cookie_str: str) -> None:
        if not self._running:
            return
        try:
            self._live_auth = self._build_auth(cookie_str)
            threading.Thread(target=self.refresh_ranklist, daemon=True).start()
        except Exception as exc:
            logger.debug(f"[{self.live_id}] 热更新 Cookie 失败: {exc}")

    def _build_auth(self, cookie_str: str | None = None) -> DouyinAuth:
        ck = (cookie_str if cookie_str is not None else self.config.get_cookie()).strip()
        auth = DouyinAuth()
        if not self.config.get_options().get("use_system_proxy", False):
            auth._proxies = dict(DIRECT_PROXIES)
        auth.perepare_auth(ck)
        return auth

    def refresh_ranklist(self) -> dict[str, Any]:
        with self._lock:
            room_id = self._room_meta.get("room_id") or ""
            anchor_id = self._room_meta.get("anchor_id") or ""
            sec_uid = self._room_meta.get("sec_uid") or ""
        if not room_id or not anchor_id:
            return self.stats.get_full_ranklist()
        try:
            auth = self._live_auth or self._build_auth()
            use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
            auth._proxies = None if use_proxy else dict(DIRECT_PROXIES)
            resp = DouyinAPI.get_live_contribution_rank(
                auth,
                room_id=room_id,
                anchor_id=anchor_id,
                sec_anchor_id=sec_uid,
                web_rid=self.live_id,
                rank_type="30",
                timeout=12,
            )
            self.stats.update_rest_ranklist(resp)
        except Exception as exc:
            logger.debug(f"[{self.live_id}] 拉取贡献榜失败: {exc}")
        return self.stats.get_full_ranklist()

    # ---------- Real Douyin Live Worker Loop ----------

    def _apply_ssr_room_state(self, state_data: dict[str, Any] | None) -> None:
        if not state_data:
            return
        try:
            room_obj = state_data.get("roomStore", {}).get("roomInfo", {}).get("room", {}) or {}
            vs = room_obj.get("room_view_stats") or {}
            rstats = room_obj.get("stats") or {}
            cur_val = int(vs.get("display_value") or room_obj.get("user_count") or 0)
            tot_val = int(rstats.get("total_user") or 0)
            tot_str = str(rstats.get("total_user_str") or "")
            init_likes = int(room_obj.get("like_count") or 0)
            if cur_val > 0 or tot_val > 0 or tot_str:
                self.stats.record_viewer_stats(
                    current=cur_val if cur_val > 0 else None,
                    current_str=str(vs.get("display_short_anchor") or vs.get("display_short") or ""),
                    total=tot_val if tot_val > 0 else None,
                    total_str=tot_str,
                    from_rest=True,
                )
            if init_likes > 0:
                self.stats.seed_initial_likes(init_likes)
            urls = _extract_stream_urls_from_state(state_data)
            if urls.get("flv") or urls.get("hls") or urls.get("default"):
                self._stream_urls = urls
        except Exception as exc:
            logger.debug(f"[{self.live_id}] SSR 状态解析异常: {exc}")

    def _handle_offline_transition(self, anchor_name: str) -> bool:
        """
        Handle offline state & 30-minute auto-stop rule.
        Returns True if the worker should terminate cleanly now.
        """
        # Always stop active FFmpeg segment gracefully when stream goes offline
        if self.recorder.is_recording():
            self.recorder.stop(timeout=4.0)

        timeout_min = int(self.task.get("offline_stop_minutes", 30) or 0)
        if self._has_been_live and timeout_min > 0:
            if self._offline_since is None:
                self._offline_since = time.time()
                self._emit_event(
                    "system",
                    f"主播「{anchor_name}」已下播：将在 {timeout_min} 分钟内持续检测复播，超时未复播将自动停止监控。",
                )
            rem = self._offline_remaining_sec()
            if rem == 0:
                msg = f"主播「{anchor_name}」下播已超过 {timeout_min} 分钟且未再次开播，已自动停止监控。"
                self._emit_event("system", msg)
                self._set_status("auto_stopped", f"下播超 {timeout_min} 分钟未复播，已自动停止")
                return True
            mm, ss = divmod(rem, 60)
            self._set_status("offline_wait", f"已下播 · 等待复播（剩余 {mm:02d}:{ss:02d} 自动停止）")
        else:
            self._set_status("waiting", f"{anchor_name} 当前未开播，等待开播轮询中...")
        return False

    def _run_live_loop(self) -> None:
        auth = self._build_auth()
        poll_interval = 12

        try:
            while not self._stop_event.is_set():
                try:
                    use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
                    auth._proxies = None if use_proxy else dict(DIRECT_PROXIES)

                    if not self._offline_since:
                        self._set_status("connecting", f"正在获取直播间 {self.live_id} 状态...")
                    room_info, state_data = DouyinAPI.get_live_info(auth, self.live_id, timeout=15)

                    if self._stop_event.is_set():
                        break

                    if not room_info or not room_info.get("room_id"):
                        if self._has_been_live:
                            if self._handle_offline_transition(self._room_meta.get("anchor_name") or self.live_id):
                                break
                        else:
                            self._set_status("waiting", f"未解析到直播间 {self.live_id}（可能未开播或需登录 Cookie）")
                            self._emit_event("system", "暂未获取到开播信息，自动轮询重试中（可在右上角自动获取 Cookie）。")
                            if not self.config.get_options().get("auto_reconnect", True):
                                self._set_status("error", "未解析到有效直播间信息")
                                break
                        self._stop_event.wait(timeout=poll_interval)
                        continue

                    room_status = int(room_info.get("room_status") or 0)
                    anchor_name = room_info.get("anchor_name") or self.task.get("alias") or f"主播 {self.live_id}"
                    room_title = room_info.get("room_title") or ""
                    room_patch = {
                        "live_id": self.live_id,
                        "room_id": str(room_info.get("room_id") or ""),
                        "anchor_id": str(room_info.get("anchor_id") or ""),
                        "sec_uid": str(room_info.get("sec_uid") or ""),
                        "anchor_name": anchor_name,
                        "anchor_avatar": room_info.get("anchor_avatar") or "",
                        "room_title": room_title,
                        "room_status": room_status,
                    }
                    self._live_auth = auth
                    self.config.remember_room(self.live_id, anchor_name, room_title)

                    if room_status == 4:
                        with self._lock:
                            self._room_meta.update(room_patch)
                        if self._handle_offline_transition(anchor_name):
                            break
                        if not self.config.get_options().get("auto_reconnect", True) and not self._has_been_live:
                            break
                        self._stop_event.wait(timeout=15)
                        continue

                    # Live! Clear any previous offline countdown
                    was_offline = self._offline_since is not None
                    self._has_been_live = True
                    self._offline_since = None
                    self._apply_ssr_room_state(state_data)
                    if was_offline:
                        self._emit_event("system", f"主播「{anchor_name}」在倒计时内重新开播，已恢复实时监控！")

                    self._set_status("connecting", f"已获取房间 {room_info['room_id']}，正在建立实时连接...", room_patch)

                    # Auto-start FFmpeg recording if enabled on this room
                    if self.task.get("auto_record") and not self.recorder.is_recording():
                        rec_res = self.start_recording()
                        if not rec_res.get("ok"):
                            self._emit_event("system", f"[录制提示] {rec_res.get('error')}")

                    self._connect_ws(auth, room_info)

                    if self._stop_event.is_set():
                        break

                    if not self.config.get_options().get("auto_reconnect", True):
                        self._set_status("idle", "直播连接已结束")
                        break

                    # Quick check before sleeping so offline transitions enter countdown immediately
                    self._stop_event.wait(timeout=4)

                except Exception as exc:
                    err_msg = str(exc) or exc.__class__.__name__
                    logger.error(f"[{self.live_id}] 直播采集异常: {err_msg}\n{traceback.format_exc()}")
                    try:
                        if auth.http is not None:
                            auth.http.close()
                    except Exception:
                        pass
                    auth = self._build_auth()

                    friendly = err_msg
                    if "timed out" in err_msg.lower() or "curl: (28)" in err_msg.lower():
                        friendly = "网络请求超时（建议保持「使用系统代理」为关闭以国内直连）"
                    self._emit_event("system", f"连接异常：{friendly}")
                    if not self.config.get_options().get("auto_reconnect", True):
                        self._set_status("error", f"连接失败：{friendly}")
                        break
                    self._set_status("error", f"异常：{friendly}（{poll_interval}s后重试）")
                    self._stop_event.wait(timeout=poll_interval)
        finally:
            self.recorder.stop(timeout=4.0)
            with self._lock:
                self._running = False

    def _start_auxiliary_workers(self, auth: DouyinAuth, ws_conn) -> None:
        """Start ranklist poller (15s), REST ground-truth calibrator (30s), and 18s WS silence watchdog."""
        self._aux_stop.clear()
        self._last_ws_data_ts = time.time()

        def _aux_loop():
            # Initial ranklist pull immediately
            self.refresh_ranklist()
            last_rank = time.time()
            last_rest = time.time()

            while not self._aux_stop.wait(timeout=3.0):
                if self._stop_event.is_set():
                    break
                now = time.time()

                # 1. Mega-room anti-freeze watchdog: force reconnect if WS delivers 0 frames for 18s!
                if now - self._last_ws_data_ts >= self.WS_SILENCE_TIMEOUT_SEC:
                    logger.warning(f"[{self.live_id}] WS 超过 {self.WS_SILENCE_TIMEOUT_SEC:.0f}s 无数据包，触发防卡死自动重连")
                    self.stats.ws_reconnect_count += 1
                    self._emit_event("system", "推送流长时间无新数据包，已触发防卡死看门狗自动重连...")
                    try:
                        ws_conn.close()
                    except Exception:
                        pass
                    return

                # 2. Periodic contributor ranklist refresh (every 15s)
                if now - last_rank >= 15.0:
                    last_rank = now
                    self.refresh_ranklist()

                # 3. Periodic REST authoritative calibration (every 30s) — fixes 2M+ room drift & detects offline!
                if now - last_rest >= self.REST_CALIBRATION_SEC:
                    last_rest = now
                    try:
                        ri, st_data = DouyinAPI.get_live_info(auth, self.live_id, timeout=12)
                        if ri and int(ri.get("room_status") or 0) == 4:
                            logger.info(f"[{self.live_id}] REST 校准检测到主播已下播，关闭 WS 进入 30 分钟复播倒计时")
                            try:
                                ws_conn.close()
                            except Exception:
                                pass
                            return
                        if st_data:
                            self._apply_ssr_room_state(st_data)
                    except Exception as exc:
                        logger.debug(f"[{self.live_id}] REST 校准跳过: {exc}")

        threading.Thread(target=_aux_loop, name=f"AuxMonitor-{self.live_id}", daemon=True).start()

    def _connect_ws(self, auth: DouyinAuth, room_info: dict[str, Any]) -> None:
        room_id = str(room_info["room_id"])
        user_id = str(room_info["user_id"])
        ttwid = str(room_info.get("ttwid") or (auth.cookie or {}).get("ttwid") or "")
        room_url = f"https://{LIVE_HOST}/{self.live_id}"

        cursor = ""
        internal_ext = ""
        has_login_cookie = any(
            k in (auth.cookie or {})
            for k in ("sessionid", "sessionid_ss", "sid_tt", "uid_tt")
        )
        if has_login_cookie:
            try:
                raw_fetch = DouyinAPI.get_webcast_detail(auth, user_id, room_id, room_url, timeout=4)
                if raw_fetch:
                    init_resp = transport.Response.FromString(raw_fetch)
                    cursor = str(init_resp.cursor or "")
                    internal_ext = str(init_resp.internal_ext or "")
            except Exception as exc:
                logger.debug(f"[{self.live_id}] im/fetch skipped: {exc}")

        ws_cookie = auth.cookie_str or ""
        if ttwid and "ttwid=" not in ws_cookie:
            ws_cookie = f"ttwid={ttwid}; {ws_cookie}".strip("; ")
        if not ws_cookie and ttwid:
            ws_cookie = f"ttwid={ttwid}"

        sig = generate_signature(room_id, user_id)
        params = Params({
            "app_name": "douyin_web",
            "version_code": "180800",
            "webcast_sdk_version": "1.0.15",
            "update_version_code": "1.0.15",
            "compress": "gzip",
            "device_platform": "web",
            "cookie_enabled": "true",
            "screen_width": "1920",
            "screen_height": "1080",
            "browser_language": "zh-CN",
            "browser_platform": "Win32",
            "browser_name": "Mozilla",
            "browser_version": HeaderBuilder.ua.split("Mozilla/")[-1],
            "browser_online": "true",
            "tz_name": "Asia/Shanghai",
            "cursor": cursor,
            "internal_ext": internal_ext,
            "host": f"https://{LIVE_HOST}",
            "aid": "6383",
            "live_id": "1",
            "did_rule": "3",
            "endpoint": "live_pc",
            "support_wrds": "1",
            "user_unique_id": user_id,
            "im_path": "/webcast/im/fetch/",
            "identity": "audience",
            "need_persist_msg_count": "15",
            "insert_task_id": "",
            "live_reason": "",
            "room_id": room_id,
            "heartbeatDuration": "0",
            "signature": sig,
        })
        query_str = urlencode(params.get())

        for host in WS_HOSTS:
            if self._stop_event.is_set():
                return
            ws_url = f"wss://{host}/webcast/im/push/v2/?{query_str}"
            self._hb_stop.clear()
            opened = {"flag": False}
            last_err = {"msg": ""}

            def heartbeat(ws_conn):
                while not self._hb_stop.wait(timeout=10.0):
                    if self._stop_event.is_set():
                        break
                    try:
                        hb = transport.PushFrame(payload_type="hb")
                        ws_conn.send(hb.SerializeToString(), websocket.ABNF.OPCODE_PING)
                    except Exception as exc:
                        logger.debug(f"[{self.live_id}] 心跳失败: {exc}")
                        try:
                            ws_conn.close()
                        except Exception:
                            pass
                        break

            def on_open(ws_conn):
                opened["flag"] = True
                self._last_ws_data_ts = time.time()
                self.stats.mark_started()
                self.stats.sample_trend_if_due(force=True)
                self._set_status("connected", f"实时监听中 · {room_info.get('anchor_name') or self.live_id}")
                self._emit_event("system", f"已连接推送节点（{host} · RoomID {room_id}）")
                threading.Thread(target=heartbeat, args=(ws_conn,), daemon=True).start()
                self._start_auxiliary_workers(auth, ws_conn)

            def on_error(ws_conn, err):
                if not self._stop_event.is_set():
                    last_err["msg"] = str(err)
                    logger.warning(f"[{self.live_id}] WS error ({host}): {err}")

            def on_close(ws_conn, code, msg):
                self._hb_stop.set()
                self._aux_stop.set()
                logger.debug(f"[{self.live_id}] WS closed ({host}): code={code}, msg={msg}")

            def on_message(ws_conn, binary_data):
                if self._stop_event.is_set():
                    return
                self._handle_ws_frame(ws_conn, binary_data)

            ws_app = websocket.WebSocketApp(
                url=ws_url,
                header={
                    "Pragma": "no-cache",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                    "User-Agent": HeaderBuilder.ua,
                    "Upgrade": "websocket",
                    "Cache-Control": "no-cache",
                    "Connection": "Upgrade",
                },
                cookie=ws_cookie,
                on_open=on_open,
                on_message=on_message,
                on_error=on_error,
                on_close=on_close,
            )
            self._ws = ws_app
            try:
                ws_app.run_forever(origin=f"https://{LIVE_HOST}", ping_interval=0)
            finally:
                self._hb_stop.set()
                self._aux_stop.set()
                if self._ws is ws_app:
                    self._ws = None

            if opened["flag"] or self._stop_event.is_set():
                return
            logger.info(f"[{self.live_id}] 节点 {host} 握手失败 ({last_err['msg'] or 'closed'})，切换备用节点...")

        raise RuntimeError("所有抖音 WebSocket 推送节点均未能建立连接，请检查网络或刷新登录 Cookie。")

    def _handle_ws_frame(self, ws_conn, binary_data: bytes) -> None:
        try:
            frame = transport.PushFrame.FromString(binary_data)
            self._last_ws_data_ts = time.time()
            self.stats.mark_ws_frame()
            if frame.payload_type in ("hb", "ack") or not frame.payload:
                return
            headers = {h.key: h.value for h in frame.headers}
            payload = frame.payload
            if headers.get("compress_type") == "gzip":
                payload = gzip.decompress(payload)
            response = transport.Response.FromString(payload)
        except Exception as exc:
            logger.debug(f"[{self.live_id}] Frame decode error: {exc}")
            return

        if response.need_ack:
            try:
                ack = transport.PushFrame(
                    LogID=frame.LogID,
                    payload_type="ack",
                    payload=response.internal_ext.encode("utf-8"),
                )
                ws_conn.send(ack.SerializeToString(), websocket.ABNF.OPCODE_BINARY)
            except Exception:
                pass

        switches = self.config.get_switches()
        deep_mute = bool(self.config.get_options().get("deep_mute", False))

        for msg in response.messages:
            method = msg.method.removeprefix("Webcast")
            category = METHOD_TO_CATEGORY.get(method)
            if not category:
                continue
            if deep_mute and category != "system" and not switches.get(category, True):
                continue
            try:
                self._dispatch_protobuf(method, msg.payload, ws_conn)
            except Exception as exc:
                logger.debug(f"[{self.live_id}] Parse error ({method}): {exc}")

    def _allow_ui_display(self, category: str) -> bool:
        """Rate-limit noisy UI rows during 2M+ mega-room bursts while keeping stats 100% exact."""
        now = time.time()
        if category == "member":
            if now - self._ui_member_window_ts >= 1.0:
                self._ui_member_window_ts = now
                self._ui_member_window_cnt = 0
            self._ui_member_window_cnt += 1
            return self._ui_member_window_cnt <= 8
        if category == "chat":
            if now - self._ui_chat_window_ts >= 1.0:
                self._ui_chat_window_ts = now
                self._ui_chat_window_cnt = 0
            self._ui_chat_window_cnt += 1
            return self._ui_chat_window_cnt <= 25
        return True

    def _dispatch_protobuf(self, method: str, payload: bytes, ws_conn) -> None:
        cls = getattr(im, method, None)
        if cls is None:
            return
        m = cls.FromString(payload)

        if method == "ChatMessage":
            u = _extract_user_info(m.user)
            self.stats.note_active_fan(u["id"], u["fans_level"], u["fans_club_name"])
            content = str(m.content or "").strip()
            if content:
                self.stats.record_chat()
                if self._allow_ui_display("chat"):
                    self._emit_event("chat", content, user=u, meta={"sub_type": "text"})

        elif method == "EmojiChatMessage":
            u = _extract_user_info(m.user)
            self.stats.note_active_fan(u["id"], u["fans_level"], u["fans_club_name"])
            text = _safe_render_text(m.emoji_content) or "[表情弹幕]"
            self.stats.record_chat()
            if self._allow_ui_display("chat"):
                self._emit_event("chat", text, user=u, meta={"sub_type": "emoji"})

        elif method in ("ScreenChatMessage", "PrivilegeScreenChatMessage"):
            u = _extract_user_info(m.user)
            self.stats.note_active_fan(u["id"], u["fans_level"], u["fans_club_name"])
            content = str(getattr(m, "content", "") or "").strip()
            if content:
                self.stats.record_chat()
                self._emit_event("chat", content, user=u, meta={"sub_type": "screen"})

        elif method == "GiftMessage":
            u = _extract_user_info(m.user)
            self.stats.note_active_fan(u["id"], u["fans_level"], u["fans_club_name"])
            gift_id = str(getattr(m, "gift_id", "") or getattr(m.gift, "id", "") or "")
            gift_name = str(getattr(m.gift, "name", "") or LIGHT_GIFT_NAMES.get(gift_id, "") or f"礼物#{gift_id}")
            diamond_unit = int(getattr(m.gift, "diamond_count", 0) or 0)
            combo_count = max(1, int(getattr(m, "combo_count", 0) or getattr(m, "repeat_count", 0) or getattr(m, "total_count", 0) or 1))
            repeat_end = bool(getattr(m, "repeat_end", 0))
            group_id = str(getattr(m, "group_id", "") or "")
            to_nick = str(getattr(m.to_user, "nickname", "") or "").replace(ZWSP, "")

            room_ft = int(getattr(m, "room_fan_ticket_count", 0) or 0)
            if room_ft > 0:
                self.stats.update_room_fan_ticket(room_ft)

            # Fansclub badge gift detection
            if bool(getattr(m.gift, "for_fansclub", False)) or "灯牌" in gift_name:
                self.stats.record_fansclub("light", u["id"], max(1, u["fans_level"]), u["fans_club_name"])

            calc = self.stats.record_gift(
                user_id=u["id"],
                nickname=u["nickname"],
                gift_id=gift_id or gift_name,
                group_id=group_id,
                combo_count=combo_count,
                diamond_unit=diamond_unit,
                repeat_end=repeat_end,
                pay_level=u["pay_level"],
                fans_level=u["fans_level"],
                allow_leaderboard=True,
            )
            to_hint = f" 给 {to_nick}" if to_nick and to_nick != self._room_meta.get("anchor_name") else ""
            end_tag = "（连击结束）" if (repeat_end and combo_count > 1) else ""
            diamond_str = f" · {calc['combo_diamonds']} 钻" if calc["combo_diamonds"] > 0 else ""
            content = f"送出 {gift_name} ×{combo_count}{to_hint}{diamond_str}{end_tag}"
            self._emit_event("gift", content, user=u, meta={"gift_name": gift_name, "combo_count": combo_count, "combo_diamonds": calc["combo_diamonds"]})

        elif method == "LightGiftMessage":
            gift_id = str(getattr(m.gift_info, "gift_id", "") or getattr(m.gift_struct, "id", "") or "")
            gift_name = str(
                getattr(m.gift_struct, "name", "")
                or LIGHT_GIFT_NAMES.get(gift_id, "")
                or (f"轻礼物#{gift_id}" if gift_id else "人气轻礼物")
            )
            diamond_unit = int(getattr(m.gift_struct, "diamond_count", 0) or getattr(m.gift_info, "diamond_count", 0) or 0)
            combo_count = max(1, int(getattr(m, "combo_count", 0) or getattr(m, "repeat_count", 0) or getattr(m, "count", 0) or 1))
            u = _extract_user_info(getattr(m.common, "user", None))
            if u["nickname"] in ("系统", "匿名用户", ""):
                u["nickname"] = "观众"
            calc = self.stats.record_gift(
                user_id=u["id"] or f"light_{getattr(m.common, 'msg_id', '')}",
                nickname=u["nickname"],
                gift_id=gift_id or gift_name,
                group_id="",
                combo_count=combo_count,
                diamond_unit=diamond_unit,
                repeat_end=True,
                allow_leaderboard=False,
            )
            diamond_str = f" · {calc['combo_diamonds']} 钻" if calc["combo_diamonds"] > 0 else ""
            self._emit_event("gift", f"送出 {gift_name} ×{combo_count}{diamond_str}", user=u, meta={"gift_name": gift_name, "light": True})

        elif method == "BindingGiftMessage":
            desc = str(getattr(m.common, "describe", "") or "送出了组合礼物")
            self.stats.record_gift("", "礼物播报", "binding", "", 1, 0, True, allow_leaderboard=False)
            self._emit_event("gift", desc, meta={"gift_name": "组合礼物"})

        elif method == "LikeMessage":
            u = _extract_user_info(m.user)
            self.stats.note_active_fan(u["id"], u["fans_level"], u["fans_club_name"])
            count = max(1, int(getattr(m, "count", 1) or 1))
            total = int(getattr(m, "total", 0) or 0)
            self.stats.record_like(count, total)
            now = time.time()
            self._ui_like_acc += count
            if now - self._ui_like_last_ts >= 0.4:
                shown_cnt = self._ui_like_acc
                self._ui_like_acc = 0
                self._ui_like_last_ts = now
                total_hint = f"（总赞 {total:,}）" if total > 0 else ""
                verb = f"等观众共点赞 +{shown_cnt}" if shown_cnt > count else f"点了 {count} 个赞"
                self._emit_event("like", f"{verb} {total_hint}".strip(), user=u, meta={"count": shown_cnt, "total": total})

        elif method == "MemberMessage":
            u = _extract_user_info(m.user)
            self.stats.note_active_fan(u["id"], u["fans_level"], u["fans_club_name"])
            self.stats.record_member()
            # IMPORTANT: Do NOT overwrite current_viewers with sampled MemberMessage.member_count
            # (fixes massive viewer oscillation on 2M+ mega-rooms!)
            if self._allow_ui_display("member"):
                text = _safe_render_text(m.common.display_text) or str(getattr(m.common, "describe", "") or "")
                if not text or text == u["nickname"]:
                    text = "进入了直播间"
                else:
                    if u["nickname"]:
                        text = text.replace(u["nickname"], "", 1)
                    text = re.sub(r"^\(\d+(?:\s+\d+)*\)\s*", "", text).strip()
                    text = re.sub(r"^\(\d+\)\s*", "", text).strip()
                    text = text or "进入了直播间"
                self._emit_event("member", text, user=u, meta={"action": int(getattr(m, "action", 1) or 1)})

        elif method == "FansclubMessage":
            u = _extract_user_info(m.user)
            action = int(getattr(m, "action", 0) or 0)
            content = str(getattr(m, "content", "") or "").strip()
            if not content:
                content = _safe_render_text(m.common.display_text) or str(getattr(m.common, "describe", "") or "").strip()
            sub_type, sub_label = _classify_fansclub_event(action, content)
            if not content:
                if sub_type == "join":
                    content = "加入了主播粉丝团"
                elif sub_type == "upgrade":
                    lv_str = f" Lv.{u['fans_level']}" if u["fans_level"] > 0 else ""
                    content = f"粉丝团等级升级{lv_str}"
                elif sub_type == "light":
                    content = "点亮了粉丝团灯牌"
                else:
                    content = f"粉丝团互动 (Lv.{u['fans_level']})" if u["fans_level"] > 0 else "参与了粉丝团互动"
            self.stats.record_fansclub(sub_type, u["id"], max(1, u["fans_level"]), u["fans_club_name"])
            self._emit_event(
                "fansclub",
                f"[{sub_label}] {content}",
                user=u,
                meta={"action": action, "sub_type": sub_type, "sub_label": sub_label},
            )

        elif method == "FansclubStatisticsMessage":
            club_name = str(getattr(m, "name", "") or "").strip()
            fans_cnt = int(getattr(m, "fans_count", 0) or 0)
            self.stats.update_fansclub_statistics(fans_cnt, club_name)
            if fans_cnt > 0:
                title = f"【{club_name}】" if club_name else "粉丝团"
                self._emit_event(
                    "fansclub",
                    f"[总团员] {title} 当前粉丝团总人数：{fans_cnt:,} 人",
                    meta={"sub_type": "stats", "fans_count": fans_cnt, "club_name": club_name},
                )

        elif method == "EcomFansClubMessage":
            u = _extract_user_info(m.user)
            action = int(getattr(m, "action", 0) or 0)
            self.stats.record_fansclub("other", u["id"], max(1, u["fans_level"]), u["fans_club_name"])
            text = _safe_render_text(m.common.display_text) or "参与了电商粉丝团互动"
            self._emit_event("fansclub", f"[电商团] {text}", user=u, meta={"action": action, "sub_type": "other"})

        elif method == "SocialMessage":
            u = _extract_user_info(m.user)
            self.stats.note_active_fan(u["id"], u["fans_level"], u["fans_club_name"])
            self.stats.record_social()
            action = int(getattr(m, "action", 0) or 0)
            follow_count = int(getattr(m, "follow_count", 0) or 0)
            text = _safe_render_text(m.common.display_text)
            if not text:
                text = "关注了主播" if action == 1 else "分享了直播间"
            else:
                if u["nickname"]:
                    text = text.replace(u["nickname"], "", 1)
                text = re.sub(r"^\(\d+(?:\s+\d+)*\)\s*", "", text).strip()
                text = re.sub(r"^\(\d+\)\s*", "", text).strip()
                text = text or ("关注了主播" if action == 1 else "分享了直播间")
            if action == 1 and follow_count > 0:
                text = f"{text}（主播粉丝 {format_cn_number(follow_count)}）"
            self._emit_event("social", text, user=u, meta={"action": action, "follow_count": follow_count})

        elif method == "RoomUserSeqMessage":
            current = int(getattr(m, "total", 0) or 0)
            current_str = str(getattr(m, "online_user_for_anchor", "") or getattr(m, "total_str", "") or "")
            total_uv = int(getattr(m, "total_user", 0) or 0)
            total_str = str(getattr(m, "total_pv_for_anchor", "") or getattr(m, "total_user_str", "") or "")
            self.stats.record_viewer_stats(
                current=current if current > 0 else None,
                current_str=current_str,
                total=total_uv if total_uv > 0 else None,
                total_str=total_str,
            )
            try:
                ws_ranks = []
                for idx, rk in enumerate(getattr(m, "ranks", []) or [], 1):
                    ru = _extract_user_info(rk.user)
                    ws_ranks.append({
                        "rank": int(getattr(rk, "rank", 0) or idx),
                        "user_id": ru["id"],
                        "nickname": ru["nickname"],
                        "pay_level": ru["pay_level"],
                        "fans_level": ru["fans_level"],
                        "score": int(getattr(rk, "score", 0) or 0),
                    })
                if ws_ranks:
                    self.stats.update_ws_ranks(ws_ranks)
            except Exception:
                pass
            now = time.time()
            if now - self._last_stats_log_ts >= 4.0:
                self._last_stats_log_ts = now
                cur_num = f"{self.stats.current_viewers:,}" if self.stats.current_viewers > 0 else (current_str or "0")
                tot_num = f"{self.stats.total_viewers:,}" if self.stats.total_viewers > 0 else (total_str or "0")
                tot_cn = f"（{format_cn_number(self.stats.total_viewers)}）" if self.stats.total_viewers >= 10000 else ""
                self._emit_event(
                    "stats",
                    f"当前在线 {cur_num} 人 · 累计观看 {tot_num}{tot_cn} 人次",
                    meta={"current": self.stats.current_viewers, "total": self.stats.total_viewers},
                )

        elif method == "RoomRankMessage":
            try:
                ws_ranks = []
                for idx, rk in enumerate(getattr(m, "audience_ranks", []) or [], 1):
                    ru = _extract_user_info(rk.user)
                    ws_ranks.append({
                        "rank": idx,
                        "user_id": ru["id"],
                        "nickname": ru["nickname"],
                        "pay_level": ru["pay_level"],
                        "fans_level": ru["fans_level"],
                        "score": int(getattr(rk, "score", 0) or 0),
                    })
                if ws_ranks:
                    self.stats.update_ws_ranks(ws_ranks)
            except Exception:
                pass

        elif method == "RoomStatsMessage":
            # Only update online viewer count when display_type indicates real online audience (not incremental delta!)
            display_type = int(getattr(m, "display_type", 0) or 0)
            incremental = bool(getattr(m, "incremental", False))
            disp_long = str(getattr(m, "display_long", "") or "")
            current = int(getattr(m, "display_value", 0) or getattr(m, "total", 0) or 0)
            if current > 0 and not incremental and (display_type in (0, 1) or "在线" in disp_long):
                self.stats.record_viewer_stats(current=current)

        elif method == "ControlMessage":
            action = int(getattr(m, "action", 0) or 0)
            if action in (1, 2):
                text = _safe_render_text(m.common.display_text) or ("主播暂时离开" if action == 1 else "主播已回来")
                self._emit_event("system", text)
            elif action in (3, 4, 6):
                tips = str(getattr(m, "tips", "") or "本场直播已结束")
                self._emit_event("system", tips)
                self._handle_offline_transition(self._room_meta.get("anchor_name") or self.live_id)
                try:
                    ws_conn.close()
                except Exception:
                    pass
            elif action in (5, 7):
                # CHANGE_NODE / PING_TIMEOUT: cleanly cycle WS connection so mega-rooms never hang!
                logger.info(f"[{self.live_id}] 收到节点切换/心跳超时控制帧 (action={action})，自动重连")
                self.stats.ws_reconnect_count += 1
                try:
                    ws_conn.close()
                except Exception:
                    pass


class MultiRoomManager:
    """Coordinates multiple concurrent RoomMonitorSession instances & their schedule timers."""

    def __init__(
        self,
        config: ConfigManager,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        on_status: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.config = config
        self._on_event = on_event
        self._on_status = on_status
        self._lock = threading.RLock()
        self._rooms: dict[str, RoomMonitorSession] = {}
        self._room_order: list[str] = []
        self._stop_sched = threading.Event()

        # Restore persisted room configurations (armed schedules resume automatically)
        for saved in self.config.get_saved_rooms():
            lid = saved.get("live_id")
            if lid and lid not in self._rooms:
                self._rooms[lid] = RoomMonitorSession(
                    live_id=lid,
                    config=self.config,
                    task_cfg=saved,
                    on_event=self._on_event,
                    on_status=self._on_status,
                )
                self._room_order.append(lid)

        self._sched_thread = threading.Thread(
            target=self._scheduler_loop,
            name="MultiRoomScheduler",
            daemon=True,
        )
        self._sched_thread.start()

    def _scheduler_loop(self) -> None:
        while not self._stop_sched.wait(timeout=1.0):
            now_dt = datetime.now()
            with self._lock:
                sessions = [self._rooms[lid] for lid in self._room_order if lid in self._rooms]
            for sess in sessions:
                try:
                    sess.scheduler_tick(now_dt)
                except Exception as exc:
                    logger.debug(f"[{sess.live_id}] scheduler tick err: {exc}")

    def resolve_live_id(self, raw_input: str) -> str:
        auth = DouyinAuth()
        if not self.config.get_options().get("use_system_proxy", False):
            auth._proxies = dict(DIRECT_PROXIES)
        auth.perepare_auth(self.config.get_cookie())
        return extract_live_id(raw_input, auth=auth)

    def add_room(
        self,
        raw_input: str,
        task_patch: dict[str, Any] | None = None,
        auto_start: bool = True,
    ) -> dict[str, Any]:
        live_id = self.resolve_live_id(raw_input)
        with self._lock:
            sess = self._rooms.get(live_id)
            if sess is None:
                cfg = {**(task_patch or {}), "live_id": live_id}
                sess = RoomMonitorSession(
                    live_id=live_id,
                    config=self.config,
                    task_cfg=cfg,
                    on_event=self._on_event,
                    on_status=self._on_status,
                )
                self._rooms[live_id] = sess
                self._room_order.append(live_id)
                self.config.upsert_saved_room(sess.task)
            elif task_patch:
                sess.update_task(task_patch)

        if auto_start and not sess.task.get("schedule_enabled", False):
            sess.start(reset_stats=True)
        elif sess.task.get("schedule_enabled", False):
            # Immediately evaluate whether we are already inside the scheduled time window
            sess.scheduler_tick(datetime.now())
        return sess.get_state()

    def get_room(self, live_id: str) -> RoomMonitorSession | None:
        with self._lock:
            return self._rooms.get(str(live_id or "").strip())

    def remove_room(self, live_id: str) -> bool:
        lid = str(live_id or "").strip()
        with self._lock:
            sess = self._rooms.pop(lid, None)
            if lid in self._room_order:
                self._room_order.remove(lid)
        self.config.remove_saved_room(lid)
        if sess is not None:
            sess.stop(reason="已移除直播间监控", disarm_schedule=True)
            return True
        return False

    def get_all_summaries(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._rooms[lid].get_summary() for lid in self._room_order if lid in self._rooms]

    def get_room_state(self, live_id: str) -> dict[str, Any] | None:
        sess = self.get_room(live_id)
        return sess.get_state() if sess else None

    def get_first_room_id(self) -> str:
        with self._lock:
            return self._room_order[0] if self._room_order else ""

    def reload_cookie(self, cookie_str: str) -> None:
        with self._lock:
            sessions = list(self._rooms.values())
        for sess in sessions:
            sess.reload_cookie(cookie_str)

    def sample_trends(self) -> None:
        with self._lock:
            sessions = list(self._rooms.values())
        for sess in sessions:
            if sess._status == "connected" and sess.stats.current_viewers > 0:
                sess.stats.sample_trend_if_due(force=False)

    def stop_all(self) -> None:
        self._stop_sched.set()
        with self._lock:
            sessions = list(self._rooms.values())
        for sess in sessions:
            try:
                sess._stop_worker_only()
            except Exception:
                pass
