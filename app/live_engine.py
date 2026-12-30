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
import json
import re
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Callable
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

BJ_TZ = ZoneInfo("Asia/Shanghai")

import websocket
from loguru import logger

from app.analytics_engine import LiveAnalyticsEngine, lookup_profile_cached
from app.config import ConfigManager, normalize_room_task
from app.ecom_tracker import EcomTracker
from app.paths import ensure_vendor_on_path
from app.pk_tracker import PKTracker
from app.recorder import FFmpegRecorder, select_stream_url
from app.short_video import fetch_user_profile_web
from app.stats_aggregator import StatsAggregator, format_cn_number, parse_cn_score
from app.tiktok_engine import TikTokRoomSession, is_tiktok_room_id, parse_tiktok_input
from app.twitch_engine import TwitchRoomSession, is_twitch_room_id, parse_twitch_input
from app.youtube_engine import YouTubeRoomSession, is_youtube_room_id, parse_youtube_input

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
    "UpdateFanTicketMessage": "stats",
    "SocialMessage": "social",
    "ControlMessage": "system",
    # PK / LinkMic Battle real-time telemetry
    "LinkMicBattle": "pk",
    "LinkMicMethod": "pk",
    "LinkMicArmies": "pk",
    "LinkMicBattleFinish": "pk",
    "LinkMicBattlePunish": "pk",
    "BattleEndPunishMessage": "pk",
    "BattleStatusMessage": "pk",
    "BattleStateSyncMessage": "pk",
    "LinkMessage": "pk",
    "LinkmicTeamfightMessage": "pk",
    "LinkmicTeamfightScoreMessage": "pk",
    "LinkmicUIMessage": "pk",
    # E-commerce (小黄车) & Local Life Groupon (本地生活团购) real-time telemetry
    "LiveShoppingMessage": "ecom",
    "ProductChangeMessage": "ecom",
    "LiveEcomMessage": "ecom",
    "LiveEcomGeneralMessage": "ecom",
    "ShelfTradeDataMessage": "ecom",
    "EcomBuyIntentionMessage": "ecom",
    "VideoLiveGoodsOrderMessage": "ecom",
    "AwemeShopExplainMessage": "ecom",
    "DataLifeLiveMessage": "ecom",
    "LifeLiveMessage": "ecom",
    "LocalLifeMessage": "ecom",
    # Deep Live Analytics (P0+P1+P2): Rankings, WRDS Lucky Bags, Barrage NLP, Group Live, Anchor Intro
    "RanklistHourEntranceMessage": "analytics",
    "RoomDataSyncMessage": "analytics",
    "RoomIntroMessage": "analytics",
    "HotChatMessage": "analytics",
    "ChatLikeMessage": "analytics",
    "LotteryEventNewMessage": "analytics",
    "LotteryEventMessage": "analytics",
    "LotteryDrawResultEventMessage": "analytics",
    "GroupLiveMemberChangeMessage": "analytics",
    "GroupLiveIncomeChangeMessage": "analytics",
    "RoomIndicatorMessage": "analytics",
}

# Wire method aliases Douyin Webcast sometimes uses on PushFrame (suffix 'Method' / 'Finish')
METHOD_ALIAS_MAP: dict[str, str] = {
    "LinkMicArmiesMethod": "LinkMicArmies",
    "LinkMicBattleMethod": "LinkMicBattle",
    "LinkMicBattleFinishMethod": "LinkMicBattleFinish",
    "LinkMicBattlePunishFinish": "LinkMicBattlePunish",
    "LinkMicBattlePunishMethod": "LinkMicBattlePunish",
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

# Standard diamond unit price fallback when lightweight gift packets omit diamond_count
LIGHT_GIFT_DIAMONDS: dict[str, int] = {
    "110": 1,
    "462": 1,
    "463": 1,
    "565": 2,
    "626": 9,
    "1389": 1,
}

DIRECT_PROXIES = {"http": "", "https": ""}

# Shared in-memory cache for Douyin user_id -> {nickname, display_id, ts} (used for PK opponent name resolution!)
_DOUYIN_USER_CACHE_LOCK = threading.Lock()
_DOUYIN_USER_CACHE: dict[str, dict[str, Any]] = {}


def lookup_douyin_user_profile(
    target_uid: str,
    room_id: str = "",
    use_system_proxy: bool = False,
    auth: DouyinAuth | None = None,
) -> dict[str, str]:
    """Resolve a numeric Douyin user_id to real Douyin nickname & display_id via live.douyin.com/webcast/user/."""
    uid = str(target_uid or "").strip()
    if not uid.isdigit() or len(uid) < 5:
        return {}
    now = time.time()
    with _DOUYIN_USER_CACHE_LOCK:
        cached = _DOUYIN_USER_CACHE.get(uid)
        if cached and (now - float(cached.get("ts") or 0.0)) < (3600.0 if cached.get("nickname") else 90.0):
            return {"nickname": str(cached.get("nickname") or ""), "display_id": str(cached.get("display_id") or "")}
    try:
        client = auth
        if client is None:
            client = DouyinAuth()
            if not use_system_proxy:
                client._proxies = dict(DIRECT_PROXIES)
            client.perepare_auth("")
        qs = f"aid=6383&live_id=1&device_platform=web&target_uid={uid}"
        if room_id:
            qs += f"&current_room_id={room_id}"
        resp = client.request(
            "GET",
            f"https://{LIVE_HOST}/webcast/user/?{qs}",
            headers={"referer": f"https://{LIVE_HOST}/", "accept": "application/json, text/plain, */*"},
            verify=False,
            timeout=8,
        )
        if resp.status_code == 200 and resp.text:
            body = resp.json()
            data = body.get("data") if isinstance(body, dict) else None
            if isinstance(data, dict):
                nick = str(data.get("nickname") or "").replace(ZWSP, "").strip()
                disp = str(data.get("display_id") or data.get("short_id") or "").strip()
                if nick:
                    with _DOUYIN_USER_CACHE_LOCK:
                        if len(_DOUYIN_USER_CACHE) > 2000:
                            _DOUYIN_USER_CACHE.clear()
                        _DOUYIN_USER_CACHE[uid] = {"nickname": nick, "display_id": disp, "ts": now}
                    return {"nickname": nick, "display_id": disp}
    except Exception as exc:
        logger.debug(f"解析对手主播 {uid} 抖音昵称失败: {exc}")
    with _DOUYIN_USER_CACHE_LOCK:
        _DOUYIN_USER_CACHE[uid] = {"nickname": "", "display_id": "", "ts": now}
    return {}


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
    follow_status = -1
    follower_count = 0
    try:
        fi = getattr(u, "follow_info", None)
        if fi is not None:
            fs = getattr(fi, "follow_status", None)
            if fs is not None:
                follow_status = int(fs)
            follower_count = int(getattr(fi, "follower_count", 0) or 0)
    except Exception:
        pass
    return {
        "id": uid,
        "sec_uid": str(getattr(u, "sec_uid", "") or ""),
        "display_id": str(getattr(u, "display_id", "") or ""),
        "nickname": str(getattr(u, "nickname", "") or "匿名用户").replace(ZWSP, ""),
        "pay_level": pay_level,
        "fans_level": fans_level,
        "fans_club_name": fans_club_name,
        "gender": int(getattr(u, "gender", 0) or 0),
        "follow_status": follow_status,
        "follower_count": follower_count,
        "city": str(getattr(u, "city", "") or ""),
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


def normalize_cookie_input(raw_input: str) -> str:
    """
    Smart cloud Cookie parser: accepts
    1) cURL (bash / Windows cmd) copied from browser DevTools Network tab (preserves HttpOnly sessionid!)
    2) Cookie-Editor / EditThisCookie JSON array
    3) Netscape cookies.txt lines
    4) 'Cookie: k=v; ...' header line
    5) Plain 'k=v; k2=v2' cookie string
    """
    import json as _json

    text = str(raw_input or "").strip()
    if not text:
        return ""

    # 1. Cookie-Editor JSON array export
    if text.startswith("[") and text.endswith("]"):
        try:
            arr = _json.loads(text)
            if isinstance(arr, list):
                pairs = []
                for item in arr:
                    if isinstance(item, dict) and item.get("name"):
                        k = re.sub(r"[\r\n\x00]+", "", str(item["name"])).strip()
                        v = re.sub(r"[\r\n\x00]+", "", str(item.get("value", ""))).strip()
                        if k:
                            pairs.append(f"{k}={v}")
                if pairs:
                    return "; ".join(pairs)
        except Exception:
            pass

    # 2. cURL command (bash, ANSI-C $'...', POSIX '\'', or Windows cmd with ^ escapes)
    if re.match(r"^\s*curl\b", text, re.IGNORECASE):
        unfolded = text.replace("^\r\n", " ").replace("^\n", " ").replace("\\\r\n", " ").replace("\\\n", " ")
        cleaned = (
            unfolded.replace('^"', '"')
            .replace("^%", "%")
            .replace("^&", "&")
            .replace("^|", "|")
            .replace("^<", "<")
            .replace("^>", ">")
            .replace("^^", "^")
        )

        def _unescape_ansi_c(s: str) -> str:
            return re.sub(
                r"""\\([\\'"nrt]|x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4})""",
                lambda m: (
                    {"\\": "\\", "'": "'", '"': '"', "n": "\n", "r": "\r", "t": "\t"}[m.group(1)]
                    if m.group(1) in ("\\", "'", '"', "n", "r", "t")
                    else chr(int(m.group(1)[1:], 16))
                ),
                s,
            )

        def _extract_curl_cookies(src: str) -> list[tuple[int, str]]:
            hits: list[tuple[int, str]] = []
            # Flag forms: -b / --cookie (space or =) and -H / --header (cookie: ...)
            specs = [
                # ANSI-C quoted ($'...'), POSIX single-quoted ('...'), double-quoted ("...")
                (r"""(?:^|\s)(?:-b|--cookie)(?:\s+|=)\$'((?:\\.|[^'\\])*)'""", _unescape_ansi_c),
                (r"""(?:^|\s)(?:-b|--cookie)(?:\s+|=)'((?:'\\''|[^'])*)'""", lambda s: s.replace("'\\''", "'")),
                (r"""(?:^|\s)(?:-b|--cookie)(?:\s+|=)"((?:\\.|[^"\\])*)\"""", lambda s: s.replace('\\"', '"').replace("\\\\", "\\")),
                (r"""(?:^|\s)(?:-H|--header)(?:\s+|=)\$'cookie\s*:\s*((?:\\.|[^'\\])*)'""", _unescape_ansi_c),
                (r"""(?:^|\s)(?:-H|--header)(?:\s+|=)'cookie\s*:\s*((?:'\\''|[^'])*)'""", lambda s: s.replace("'\\''", "'")),
                (r"""(?:^|\s)(?:-H|--header)(?:\s+|=)"cookie\s*:\s*((?:\\.|[^"\\])*)\"""", lambda s: s.replace('\\"', '"').replace("\\\\", "\\")),
            ]
            for pat, xform in specs:
                for m in re.finditer(pat, src, re.IGNORECASE):
                    val = xform(m.group(1)).strip()
                    if val:
                        hits.append((m.start(), val))
            hits.sort(key=lambda item: item[0])
            # Deduplicate identical segments while preserving order
            out: list[tuple[int, str]] = []
            seen: set[str] = set()
            for pos, val in hits:
                if val not in seen:
                    seen.add(val)
                    out.append((pos, val))
            return out

        extracted = _extract_curl_cookies(cleaned)
        if extracted:
            return re.sub(r"[\r\n\x00]+", "", "; ".join(v for _, v in extracted)).strip()
        # Never fall through and save a raw `curl 'https://...'` command that contains no Cookie header
        return ""

    # 3. Netscape cookies.txt tab-separated lines
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if lines and all("\t" in ln and len(ln.split("\t")) >= 7 for ln in lines[:3]):
        pairs = []
        for ln in lines:
            cols = ln.split("\t")
            if len(cols) >= 7 and cols[5].strip():
                k = re.sub(r"[\r\n\x00]+", "", cols[5]).strip()
                v = re.sub(r"[\r\n\x00]+", "", cols[6]).strip()
                if k:
                    pairs.append(f"{k}={v}")
        if pairs:
            return "; ".join(pairs)

    # 4. Header prefix 'Cookie: ...'
    m_hdr = re.match(r"^\s*cookie\s*:\s*(.+)$", text, re.IGNORECASE | re.DOTALL)
    if m_hdr:
        text = m_hdr.group(1).strip()

    # Flatten accidental newlines & strip control chars
    return re.sub(r"[\r\n\x00]+", " ", text).strip()


def validate_cookie_string(
    cookie_str: str,
    test_network: bool = True,
    use_system_proxy: bool = False,
) -> dict[str, Any]:
    from app.tiktok_engine import detect_cookie_platform

    detected = detect_cookie_platform(cookie_str)
    if detected in ("tiktok", "youtube"):
        lbl = "TikTok (国际版)" if detected == "tiktok" else "YouTube"
        return {
            "ok": False,
            "wrong_platform": detected,
            "token_count": 0,
            "has_ttwid": False,
            "has_login": False,
            "has_web_id": False,
            "normalized_cookie": "",
            "details": [f"检测到您粘贴的是 {lbl} Cookie"],
            "network_ok": False,
            "network_msg": "",
            "message": f"⚠️ 检测到您粘贴的是【{lbl}】Cookie！请切换到对应标签页保存，避免与抖音 Cookie 混淆。",
        }

    raw = normalize_cookie_input(cookie_str)
    if not raw and re.match(r"^\s*curl\b", str(cookie_str or "").strip(), re.IGNORECASE):
        return {
            "ok": False,
            "wrong_platform": "",
            "token_count": 0,
            "has_ttwid": False,
            "has_login": False,
            "has_web_id": False,
            "normalized_cookie": "",
            "details": ["cURL 命令中未包含 Cookie 请求头"],
            "network_ok": False,
            "network_msg": "",
            "message": "⚠️ 这条 cURL 命令中不含 Cookie（可能复制了静态资源/预检请求），请刷新页面后复制 live.douyin.com 主请求或接口请求。",
        }
    parsed = trans_cookies(raw)
    keys = set(parsed.keys())

    has_ttwid = bool(parsed.get("ttwid"))
    has_login = bool(keys.intersection({"sessionid", "sessionid_ss", "sid_tt", "uid_tt", "uid_tt_ss", "odin_tt"}))
    has_web_id = bool(parsed.get("s_v_web_id"))

    details = []
    details.append("已包含 ttwid" if has_ttwid else "未显式包含 ttwid（连接时将自动获取）")
    details.append(
        "✅ 已检测到抖音登录态（sessionid/sid_tt），可解锁贡献榜精确音浪"
        if has_login
        else "⚠ 未检测到登录态（缺少 HttpOnly 的 sessionid），仅处于游客态，无法解锁隐藏贡献分；请用 F12 → 网络 → 右键「复制为 cURL」整段粘贴！"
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
                mode_tag = "系统代理" if use_system_proxy else "云端直连"
                network_msg = f"{mode_tag}连通正常（HTTP {resp.status_code}）"
                if got_ttwid and not has_ttwid:
                    network_msg += "，已自动握手获取 ttwid"
            else:
                network_ok = False
                network_msg = f"响应异常（HTTP {resp.status_code}），可能触发安全验证"
        except Exception as exc:
            network_ok = False
            network_msg = f"连通测试失败: {exc}"

    summary_msg = f"已识别 {len(keys)} 个 Cookie 字段 · {details[1]}"
    if network_msg:
        summary_msg += f" · {network_msg}"

    return {
        "ok": bool(network_ok) if test_network else (len(keys) > 0),
        "token_count": len(keys),
        "has_ttwid": has_ttwid,
        "has_login": has_login,
        "has_web_id": has_web_id,
        "normalized_cookie": raw,
        "details": details,
        "network_ok": network_ok,
        "network_msg": network_msg,
        "message": summary_msg,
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
        config: Any,
        task_cfg: dict[str, Any] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        on_status: Callable[[str, dict[str, Any]], None] | None = None,
        db: Any = None,
        user_id: int | None = None,
        record_quota_lock: threading.RLock | None = None,
    ) -> None:
        self.live_id = str(live_id).strip()
        self.config = config
        self._db = db
        self._user_id = user_id
        self._record_quota_lock = record_quota_lock or threading.RLock()
        self._db_session_id: int | None = None
        self._last_history_flush_ts: float = 0.0
        self.task = normalize_room_task({**(task_cfg or {}), "live_id": self.live_id})
        self.stats = StatsAggregator()
        self._on_event = on_event
        self._on_status = on_status
        self.analytics = LiveAnalyticsEngine(
            live_id=self.live_id,
            db=db,
            user_id=user_id,
            on_system_event=lambda cat, txt, meta: self._emit_event(cat, txt, meta=meta),
            get_recording_offset=lambda: self.recorder.get_active_offset() if hasattr(self, "recorder") else (None, -1),
        )

        def _on_pk_ev(content: str, meta: dict[str, Any]) -> None:
            self._emit_event("pk", content, meta=meta)
            st_sub = str((meta or {}).get("sub_type") or "")
            if st_sub in ("start", "finish") or "开始 PK" in content or "PK 结束" in content:
                self.analytics.record_timeline_event(
                    "pk_start" if ("开始" in content or st_sub == "start") else "pk_finish",
                    f"⚔ {content[:26]}",
                    content,
                    viewers=self.stats.current_viewers,
                )

        self.pk = PKTracker(
            live_id=self.live_id,
            db=db,
            user_id=user_id,
            on_pk_event=_on_pk_ev,
            on_resolve_anchor=self._async_resolve_pk_anchor,
            on_pk_updated=lambda: self._set_status(self._status, self._status_message),
        )
        self.ecom = EcomTracker(
            live_id=self.live_id,
            db=db,
            user_id=user_id,
            on_ecom_event=lambda content, meta: self._emit_event("ecom", content, meta=meta),
            on_explain_switch=lambda info: self.analytics.record_timeline_event(
                "explain_switch",
                f"📦 讲解 #{info.get('index') or ''} {str(info.get('title') or '')[:18]}".strip(),
                f"切换讲解商品：{info.get('title') or ''}（¥{float(info.get('price') or 0):.2f}）",
                viewers=self.stats.current_viewers,
            ),
            get_current_viewers=lambda: self.stats.current_viewers,
        )
        self._last_ecom_sync_ts: float = 0.0
        # Heal any previously persisted PK records that still show placeholder 主播#xxxx
        threading.Thread(target=self.pk.heal_unresolved_names, daemon=True).start()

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
        self._removed: bool = False
        self._schedule_armed: bool = bool(self.task.get("schedule_enabled", False))
        self._schedule_triggered_date: str = ""
        self._next_schedule_sec: int = 0

        # 30-min offline countdown & broadcast-session isolation state
        self.platform: str = "douyin"
        self._active_broadcast_room_id: str = ""
        self._has_been_live: bool = False
        self._offline_since: float | None = None

        self._room_meta: dict[str, Any] = {
            "platform": "douyin",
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

        def _on_rec_start(info: dict[str, Any]) -> int | None:
            if self._db and self._user_id is not None:
                return self._db.create_recording_record(
                    user_id=self._user_id,
                    live_id=self.live_id,
                    anchor_name=info.get("anchor_name") or self.live_id,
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

    # ---------- Helpers & State Snapshots ----------

    def _async_resolve_pk_anchor(self, target_uid: str) -> None:
        if self._removed:
            return
        uid = str(target_uid or "").strip()
        if not uid.isdigit():
            return

        def _worker():
            if self._removed:
                return
            with self._lock:
                rid = str(self._room_meta.get("room_id") or "")
            use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
            prof = lookup_douyin_user_profile(uid, room_id=rid, use_system_proxy=use_proxy)
            if self._removed:
                return
            nick = prof.get("nickname") or ""
            disp = prof.get("display_id") or ""
            if nick:
                logger.info(f"[{self.live_id}] 自动识别 PK 对手主播：{uid} → {nick} (抖音号 {disp or '-'})")
                self.pk.register_anchor(uid=uid, nickname=nick, display_id=disp)

        threading.Thread(target=_worker, name=f"PKNameResolve-{uid[-4:]}", daemon=True).start()

    def _offline_remaining_sec(self) -> int:
        timeout_min = int(self.task.get("offline_stop_minutes", 30) or 0)
        if timeout_min <= 0 or self._offline_since is None:
            return -1
        elapsed = time.time() - self._offline_since
        return max(0, int(timeout_min * 60 - elapsed))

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
        # Read sub-component snapshots strictly outside self._lock to guarantee acyclic lock ordering
        return {
            "live_id": self.live_id,
            "platform": self.platform,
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
            "platform": self.platform,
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

    def get_history(self, limit: int = 250) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._history)
        return items[-limit:]

    def clear_history(self) -> None:
        with self._lock:
            self._history.clear()

    def update_task(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._removed:
                removed = True
                task_copy = None
            else:
                removed = False
                merged = {**self.task, **(patch or {}), "live_id": self.live_id}
                self.task = normalize_room_task(merged)
                self._schedule_armed = bool(self.task.get("schedule_enabled", False))
                # Reset daily trigger lock when user explicitly updates schedule parameters
                if any(k in (patch or {}) for k in ("schedule_enabled", "schedule_start", "schedule_end", "schedule_daily")):
                    self._schedule_triggered_date = ""
                if self.task.get("alias") and not self._room_meta.get("room_id"):
                    self._room_meta["anchor_name"] = self.task["alias"]
                if self._schedule_armed and not self._running:
                    self._status = "scheduled"
                    self._status_message = f"定时待命（{self.task['schedule_start']} 开始）"
                elif not self._schedule_armed and self._status == "scheduled":
                    self._status = "idle"
                    self._status_message = "待启动监控"
                task_copy = dict(self.task)
                cur_status, cur_msg = self._status, self._status_message
        if removed:
            return self.get_state()
        if task_copy is not None:
            self.config.upsert_saved_room(task_copy)
        self._set_status(cur_status, cur_msg)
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
                "time": datetime.fromtimestamp(now, BJ_TZ).strftime("%H:%M:%S"),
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

    def _flush_history_to_db(self, write_snapshot: bool = True, ended: bool = False) -> None:
        if self._removed or not self._db or self._user_id is None:
            return
        try:
            with self._lock:
                sid = self._db_session_id
                anchor = self._room_meta.get("anchor_name") or self.live_id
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
            logger.debug(f"[{self.live_id}] 写入历史快照异常: {exc}")

    def start(self, reset_stats: bool = True, triggered_by_schedule: bool = False) -> dict[str, Any]:
        self._stop_worker_only()
        with self._lock:
            self._stop_event.clear()
            self._hb_stop.clear()
            self._aux_stop.clear()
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
            self.ecom.reset_session_counters()
        if hasattr(self.config, "set_room_auto_monitor") and not triggered_by_schedule:
            self.config.set_room_auto_monitor(self.live_id, True)

        if self._db and self._user_id is not None and self._db_session_id is None:
            try:
                anchor = self._room_meta.get("anchor_name") or self.live_id
                title = self._room_meta.get("room_title") or ""
                self._db_session_id = self._db.start_monitor_session(self._user_id, self.live_id, anchor, title)
            except Exception as exc:
                logger.debug(f"[{self.live_id}] 创建监控场次记录异常: {exc}")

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

    def _stop_worker_only(self, flush_history: bool = True) -> None:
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
        if flush_history and not self._removed:
            self.pk.check_timeouts(force_close=True)
            self.ecom.flush()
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
                    # Prevent scheduler from immediately re-triggering on the same calendar day after manual stop
                    self._schedule_triggered_date = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
        self._stop_worker_only(flush_history=flush_history and not self._removed)
        with self._lock:
            self._offline_since = None
        self._set_status(final_status, reason)
        self._emit_event("system", reason)
        return self.get_state()

    def scheduler_tick(self, now_dt: datetime) -> None:
        """Called every 1s by MultiRoomManager to enforce schedule windows & offline countdown updates."""
        if self._removed:
            return
        self.pk.check_timeouts(force_close=False)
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
                # Avoid immediately restarting in the same day if auto_stopped or manually stopped today!
                if self._schedule_triggered_date == today_key:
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
            return {"ok": False, "error": "当前暂无可用直播流地址（请先确保直播间正在开播）"}
        with self._record_quota_lock:
            if self.recorder.is_recording():
                return {"ok": True, "already_recording": True, "status": self.recorder.status()}
            if self._db and self._user_id is not None:
                is_desk = bool(getattr(self.config, "desktop_mode", False))
                quota = self._db.get_user_recording_quota(self._user_id, unlimited_local=is_desk)
                if not quota.get("allowed"):
                    return {
                        "ok": False,
                        "quota_exceeded": True,
                        "quota": quota,
                        "error": quota.get("error") or "录制数量已达会员上限，请先删除旧录制后再试",
                    }
            res = self.recorder.start(
                stream_url=url,
                anchor_name=self._room_meta.get("anchor_name") or self.live_id,
                save_dir=target_dir,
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
            if self.ecom.has_cart:
                threading.Thread(target=self.refresh_ecom_cart, args=(True,), daemon=True).start()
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
            self._set_status(self._status, self._status_message)
        except Exception as exc:
            logger.debug(f"[{self.live_id}] 拉取贡献榜失败: {exc}")
        return self.stats.get_full_ranklist()

    def refresh_ecom_cart(self, fetch_list: bool = True) -> dict[str, Any]:
        """Fetch live shopping cart product list (with exact prices) & current explaining card (with live sales)."""
        if self._removed:
            return self.ecom.snapshot()
        with self._lock:
            room_id = self._room_meta.get("room_id") or ""
            anchor_id = self._room_meta.get("anchor_id") or ""
            sec_uid = self._room_meta.get("sec_uid") or ""
        if not room_id or not anchor_id:
            return self.ecom.snapshot()
        try:
            auth = self._live_auth or self._build_auth()
            use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
            auth._proxies = None if use_proxy else dict(DIRECT_PROXIES)
            hdrs = {"referer": f"https://{LIVE_HOST}/{self.live_id}", "accept": "application/json, text/plain, */*"}

            # 1. Fetch live shopping cart product list with exact prices (aid=1128 returns real fen prices!)
            if fetch_list:
                r_list = auth.request(
                    "GET",
                    f"https://{LIVE_HOST}/live/promotions/page/?aid=1128&room_id={room_id}&author_id={anchor_id}&sec_author_id={sec_uid}&offset=0&limit=50&need_promotion_list=1",
                    headers=hdrs,
                    verify=False,
                    timeout=10,
                )
                if r_list.status_code == 200 and r_list.text and r_list.text.strip().startswith("{"):
                    self.ecom.ingest_promotions_page(r_list.json())

            # 2. Fetch currently explaining popup card with real-time hot_atmosphere.sale_num (aid=6383)
            r_pop = auth.request(
                "GET",
                f"https://{LIVE_HOST}/live/promotions/pop/v3/?aid=6383&live_id=1&device_platform=web&room_id={room_id}&author_id={anchor_id}&sec_author_id={sec_uid}",
                headers=hdrs,
                verify=False,
                timeout=8,
            )
            if r_pop.status_code == 200 and r_pop.text and r_pop.text.strip().startswith("{"):
                self.ecom.ingest_pop_card(r_pop.json())

            self._last_ecom_sync_ts = time.time()
            self._set_status(self._status, self._status_message)
        except Exception as exc:
            logger.debug(f"[{self.live_id}] 拉取小黄车商品数据失败: {exc}")
        return self.ecom.snapshot()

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
            init_fan_ticket = max(
                parse_cn_score(rstats.get("fan_ticket")),
                parse_cn_score(room_obj.get("fan_ticket")),
                parse_cn_score(rstats.get("money_str")),
            )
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
            if init_fan_ticket > 0:
                self.stats.update_room_fan_ticket(init_fan_ticket)
            urls = _extract_stream_urls_from_state(state_data)
            if urls.get("flv") or urls.get("hls") or urls.get("default"):
                self._stream_urls = urls
            self._apply_ssr_pk_state(room_obj)
            self.ecom.ingest_ssr_cart(
                has_commerce_goods=bool(room_obj.get("has_commerce_goods")),
                room_cart=room_obj.get("room_cart") if isinstance(room_obj.get("room_cart"), dict) else None,
                toolbar_data=room_obj.get("toolbar_data") if isinstance(room_obj.get("toolbar_data"), dict) else None,
            )
        except Exception as exc:
            logger.debug(f"[{self.live_id}] SSR 状态解析异常: {exc}")

    def _apply_ssr_pk_state(self, room_obj: dict[str, Any]) -> None:
        """Recover in-progress PK info if connecting when anchor is already mid-PK."""
        try:
            lm = room_obj.get("link_mic")
            if not isinstance(lm, dict) or not lm:
                return
            # Harvest linked anchor names & team info from SSR link_mic
            ssr_team_map: dict[str, int] = {}
            ssr_res_map: dict[str, int] = {}
            uinfos = lm.get("user_infos")
            if isinstance(uinfos, dict):
                for k, bui in uinfos.items():
                    if not isinstance(bui, dict):
                        continue
                    u = bui.get("user") if isinstance(bui.get("user"), dict) else {}
                    uid = str(u.get("user_id_str") or u.get("user_id") or u.get("id_str") or k or "")
                    nick = str(u.get("nick_name") or u.get("nickname") or "").replace(ZWSP, "").strip()
                    rid = str(bui.get("room_id") or "")
                    tid = int(bui.get("multi_pk_team_id") or 0)
                    pkr = int(bui.get("pk_result") or 0)
                    if uid:
                        if nick:
                            self.pk.register_anchor(uid=uid, nickname=nick, room_id=rid)
                        if tid > 0:
                            ssr_team_map[uid] = tid
                        if pkr > 0:
                            ssr_res_map[uid] = pkr
            for list_key in ("linked_user_list", "anchor_list", "rival_anchor_list", "users"):
                arr = lm.get(list_key)
                if isinstance(arr, list):
                    for item in arr:
                        if not isinstance(item, dict):
                            continue
                        u = item.get("user") if isinstance(item.get("user"), dict) else item
                        uid = str(u.get("id_str") or u.get("id") or u.get("user_id") or "")
                        nick = str(u.get("nickname") or u.get("nick_name") or "").replace(ZWSP, "").strip()
                        if uid and nick:
                            self.pk.register_anchor(uid=uid, nickname=nick)
            bs = lm.get("battle_settings")
            b_scores = lm.get("battle_scores") or lm.get("user_scores") or []
            if isinstance(bs, dict) and bs.get("battle_id"):
                bid = str(bs.get("battle_id_str") or bs.get("battle_id") or "")
                cid = str(bs.get("channel_id_str") or bs.get("channel_id") or lm.get("channel_id") or "")
                st_ms = int(bs.get("start_time_ms") or 0)
                dur = int(bs.get("duration") or 0)
                theme = str(bs.get("theme") or "")
                finished = bool(int(bs.get("finished") or 0))
                if not finished and isinstance(b_scores, list) and b_scores:
                    parsed_scores = []
                    for s in b_scores:
                        if not isinstance(s, dict):
                            continue
                        uid = str(s.get("user_id_str") or s.get("user_id") or "")
                        sc = int(s.get("score") or 0)
                        tsc = int(s.get("multi_pk_team_score") or 0)
                        if tsc <= 0:
                            tsc = parse_cn_score(s.get("multi_pk_team_score_text") or "")
                        trank = int(s.get("multi_pk_team_rank") or 0)
                        brank = int(s.get("battle_rank") or 0)
                        if uid:
                            parsed_scores.append({
                                "uid": uid,
                                "score": sc,
                                "team_score": tsc,
                                "team_id": ssr_team_map.get(uid, 0),
                                "team_rank": trank,
                                "battle_rank": brank,
                                "pk_result": ssr_res_map.get(uid, 0),
                            })
                    if parsed_scores:
                        self.pk.ingest_scores(
                            scores=parsed_scores,
                            battle_id=bid,
                            channel_id=cid,
                            start_time_ms=st_ms,
                            duration_sec=dur,
                            theme=theme,
                            authoritative=True,
                            finished=False,
                        )
        except Exception as exc:
            logger.debug(f"[{self.live_id}] SSR PK 状态解析跳过: {exc}")

    def _handle_offline_transition(self, anchor_name: str) -> bool:
        """
        Handle offline state & 30-minute auto-stop rule.
        Returns True if the worker should terminate cleanly now.
        """
        # Always stop active FFmpeg segment gracefully when stream goes offline
        if self.recorder.is_recording():
            self.recorder.stop(timeout=18.0)
        self.pk.check_timeouts(force_close=True)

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
                    self.pk.set_room_identity(
                        anchor_id=room_patch["anchor_id"],
                        anchor_name=anchor_name,
                        room_id=room_patch["room_id"],
                        sec_uid=room_patch["sec_uid"],
                    )
                    if not self._removed and not self._stop_event.is_set():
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

                    # Live! Detect new broadcast session (room_id changed) so contribution ranklist strictly reflects current live!
                    new_rid = str(room_info.get("room_id") or "")
                    prev_rid = getattr(self, "_active_broadcast_room_id", "")
                    if prev_rid and new_rid and new_rid != prev_rid:
                        self._flush_history_to_db(write_snapshot=True, ended=True)
                        self.stats.reset()
                        self.analytics.reset(keep_persisted=True)
                        self.ecom.reset_session_counters()
                        self._emit_event("system", f"检测到新一轮开播（RoomID {new_rid}），已自动重置当场贡献榜与本场数据")
                    if new_rid:
                        self._active_broadcast_room_id = new_rid

                    # Clear any previous offline countdown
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
            self.recorder.stop(timeout=18.0)
            with self._lock:
                self._running = False

    def _refresh_anchor_followers_reflow(self) -> None:
        """Fetch real-time authoritative anchor follower_count via public webcast/room/reflow/info API.
        Unlike RoomIntroMessage (which Douyin caches stale by tens of thousands to millions!),
        reflow/info returns the exact live counter matching SocialMessage.follow_count.
        """
        rid = str(self._room_meta.get("room_id") or "").strip()
        my_aid = str(self._room_meta.get("anchor_id") or "").strip()
        if not rid or not rid.isdigit():
            return
        try:
            import curl_cffi.requests as creq
            use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
            proxies = None if use_proxy else dict(DIRECT_PROXIES)
            r = creq.get(
                f"https://webcast.amemv.com/webcast/room/reflow/info/?type_id=0&live_id=1&room_id={rid}&app_id=1128",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                proxies=proxies,
                timeout=6,
            )
            if r.status_code != 200:
                return
            owner = ((r.json().get("data") or {}).get("room") or {}).get("owner") or {}
            oid = str(owner.get("id_str") or owner.get("id") or "").strip()
            if my_aid and oid and oid != my_aid:
                return
            fi = owner.get("follow_info") or {}
            fc = int(fi.get("follower_count") or 0)
            disp_id = str(owner.get("display_id") or "")
            if fc > 0:
                self.analytics.ingest_anchor_intro(fc, display_id=disp_id, authoritative=True)
        except Exception as exc:
            logger.debug(f"[{self.live_id}] reflow 粉丝校准跳过: {exc}")

    def _start_auxiliary_workers(self, auth: DouyinAuth, ws_conn) -> None:
        """Start ranklist poller (15s), REST ground-truth calibrator (30s), and 18s WS silence watchdog."""
        self._aux_stop.clear()
        self._last_ws_data_ts = time.time()

        def _aux_loop():
            # Initial authoritative follower count, ranklist & shopping cart pull immediately
            self._refresh_anchor_followers_reflow()
            self.refresh_ranklist()
            if self.ecom.has_cart:
                self.refresh_ecom_cart(fetch_list=True)
            last_rank = time.time()
            last_rest = time.time()
            last_fc_sync = time.time()
            last_ecom_pop = time.time()
            last_ecom_list = time.time()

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

                # 2. Periodic contributor ranklist refresh (every 10s for tighter accuracy)
                if now - last_rank >= 10.0:
                    last_rank = now
                    self.refresh_ranklist()

                # 2b. Periodic live shopping cart (小黄车) sales & explaining card refresh (only when cart exists!)
                if self.ecom.has_cart:
                    if now - last_ecom_list >= 45.0:
                        last_ecom_list = now
                        last_ecom_pop = now
                        self.refresh_ecom_cart(fetch_list=True)
                    elif now - last_ecom_pop >= 12.0:
                        last_ecom_pop = now
                        self.refresh_ecom_cart(fetch_list=False)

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

                # 3b. Periodic authoritative live follower count calibration (every 60s)
                if now - last_fc_sync >= 60.0:
                    last_fc_sync = now
                    self._refresh_anchor_followers_reflow()

                # 4. Periodic 7-day history persistence (every 60s, independent of open browser tabs!)
                if now - self._last_history_flush_ts >= 60.0:
                    self._last_history_flush_ts = now
                    self._flush_history_to_db(write_snapshot=True, ended=False)

                # 5. Polite background audience portrait sampler (1 profile every 3s, capped at 80/session)
                if not self._removed and not self._stop_event.is_set():
                    next_su = self.analytics.pop_next_sample_sec_uid()
                    if next_su:
                        try:
                            prof = lookup_profile_cached(next_su, lambda s: fetch_user_profile_web(auth, s, timeout=6))
                            if prof and not self._removed:
                                self.analytics.ingest_sampled_profile(prof)
                        except Exception:
                            pass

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
            raw_method = msg.method.removeprefix("Webcast")
            method = METHOD_ALIAS_MAP.get(raw_method, raw_method)
            category = METHOD_TO_CATEGORY.get(method)
            if not category:
                continue
            if deep_mute and category not in ("system", "pk", "ecom", "analytics") and not switches.get(category, True):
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
        # Handle Douyin Local Life Groupon (本地生活团购，如星巴克/肯德基) raw JSON inside protobuf payload
        if method in ("DataLifeLiveMessage", "LifeLiveMessage", "LocalLifeMessage"):
            self._handle_local_life_raw(payload)
            return

        cls = getattr(im, method, None)
        if cls is None:
            return
        m = cls.FromString(payload)

        if method == "ChatMessage":
            u = _extract_user_info(m.user)
            self.stats.note_active_fan(u["id"], u["fans_level"], u["fans_club_name"])
            app_id_s = str(getattr(getattr(m, "common", None), "app_id", "") or "")
            msg_id_s = str(getattr(getattr(m, "common", None), "msg_id", "") or "")
            self.analytics.ingest_audience_user(
                user_id=u["id"], nickname=u["nickname"], gender=u["gender"],
                pay_level=u["pay_level"], follow_status=u["follow_status"],
                follower_count=u["follower_count"], app_id=app_id_s,
                sec_uid=u["sec_uid"], city=u["city"], action_label="发言",
            )
            content = str(m.content or "").strip()
            if content:
                self.stats.record_chat()
                self.analytics.ingest_chat_text(msg_id_s, u["id"], u["nickname"], content)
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
            msg_id = str(getattr(m.common, "msg_id", "") or "")
            gift_id = str(getattr(m, "gift_id", "") or getattr(m.gift, "id", "") or "")
            gift_name = str(getattr(m.gift, "name", "") or LIGHT_GIFT_NAMES.get(gift_id, "") or f"礼物#{gift_id}")
            diamond_unit = int(getattr(m.gift, "diamond_count", 0) or 0)
            if diamond_unit <= 0 and gift_id in LIGHT_GIFT_DIAMONDS:
                diamond_unit = LIGHT_GIFT_DIAMONDS[gift_id]

            group_count = max(1, int(getattr(m, "group_count", 0) or 1))
            repeat_cnt = int(getattr(m, "repeat_count", 0) or 0)
            combo_cnt = int(getattr(m, "combo_count", 0) or 0)
            total_cnt = int(getattr(m, "total_count", 0) or 0)
            direct_cnt = int(getattr(m, "count", 0) or 0)
            # In Douyin GiftMessage, repeat_count/combo_count/total_count are already cumulative totals
            # (group_count is the latest batch size, NOT multiplied again — multiplying caused 520x520 / 1314x1314 squaring!).
            combo_count = max(1, repeat_cnt, combo_cnt, group_count)
            total_units = max(1, total_cnt, direct_cnt, combo_count, group_count)
            repeat_end = bool(getattr(m, "repeat_end", 0))
            group_id = str(getattr(m, "group_id", "") or "")
            to_nick = str(getattr(m.to_user, "nickname", "") or "").replace(ZWSP, "")

            room_ft = int(getattr(m, "room_fan_ticket_count", 0) or 0)
            if room_ft > 0:
                self.stats.update_room_fan_ticket(room_ft)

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
                group_count=group_count,
                total_units=total_units,
                msg_id=msg_id,
                count_as_gifter=True,
            )
            if calc.get("duplicate"):
                return
            # Record full per-viewer PK gift contribution whenever a PK is active in this room
            if calc.get("delta_diamonds", 0) > 0:
                to_uid_s = str(getattr(m.to_user, "id_str", "") or getattr(m.to_user, "id", "") or "")
                self.pk.ingest_room_gift(
                    user_id=u["id"],
                    nickname=u["nickname"],
                    gift_name=gift_name,
                    delta_units=calc.get("delta_units", 1),
                    delta_diamonds=calc["delta_diamonds"],
                    pay_level=u["pay_level"],
                    display_id=u.get("display_id", ""),
                    to_user_id=to_uid_s,
                )
            # Fansclub badge gift detection (only once on first frame of a combo, after dedup; record_fansclub also dedups per user)
            if (
                calc.get("delta_units", 0) > 0
                and calc["delta_units"] == calc["combo_units"]
                and (bool(getattr(m.gift, "for_fansclub", False)) or "灯牌" in gift_name)
            ):
                self.stats.record_fansclub("light", u["id"], max(1, u["fans_level"]), u["fans_club_name"])
            to_hint = f" 给 {to_nick}" if to_nick and to_nick != self._room_meta.get("anchor_name") else ""
            qty_label = f"×{calc['combo_units']}"
            end_tag = "（连击结束）" if (repeat_end and calc["combo_units"] > group_count) else ""
            diamond_str = f" · {calc['combo_diamonds']} 音浪" if calc["combo_diamonds"] > 0 else ""
            content = f"送出 {gift_name} {qty_label}{to_hint}{diamond_str}{end_tag}"
            self.analytics.ingest_audience_user(
                user_id=u["id"], nickname=u["nickname"], gender=u["gender"],
                pay_level=u["pay_level"], follow_status=u["follow_status"],
                follower_count=u["follower_count"],
                app_id=str(getattr(getattr(m, "common", None), "app_id", "") or ""),
                sec_uid=u["sec_uid"], city=u["city"], action_label="送礼",
            )
            if calc["combo_diamonds"] >= 1000 and (repeat_end or combo_count == 1):
                self.analytics.record_timeline_event(
                    "big_gift",
                    f"💎 {u['nickname'][:10]} 送 {gift_name} ({calc['combo_diamonds']:,}浪)",
                    content,
                    viewers=self.stats.current_viewers,
                )
            self._emit_event("gift", content, user=u, meta={"gift_name": gift_name, "combo_count": calc["combo_units"], "combo_diamonds": calc["combo_diamonds"]})

        elif method == "LightGiftMessage":
            msg_id = str(getattr(m.common, "msg_id", "") or "")
            gift_id = str(getattr(m.gift_info, "gift_id", "") or getattr(m.gift_struct, "id", "") or "")
            gift_name = str(
                getattr(m.gift_struct, "name", "")
                or LIGHT_GIFT_NAMES.get(gift_id, "")
                or (f"轻礼物#{gift_id}" if gift_id else "人气轻礼物")
            )
            diamond_unit = int(getattr(m.gift_struct, "diamond_count", 0) or getattr(m.gift_info, "diamond_count", 0) or 0)
            if diamond_unit <= 0 and gift_id in LIGHT_GIFT_DIAMONDS:
                diamond_unit = LIGHT_GIFT_DIAMONDS[gift_id]
            group_count = max(1, int(getattr(m, "group_count", 0) or 1))
            combo_count = max(1, int(getattr(m, "repeat_count", 0) or 0), int(getattr(m, "combo_count", 0) or 0), group_count)
            direct_cnt = int(getattr(m, "count", 0) or 0)
            total_units = max(1, direct_cnt, combo_count, group_count)
            u = _extract_user_info(getattr(m.common, "user", None))
            has_real_user = bool(u["id"]) or u["nickname"] not in ("系统", "匿名用户", "", "热心观众")
            if u["nickname"] in ("系统", "匿名用户", ""):
                u["nickname"] = "观众"
            calc = self.stats.record_gift(
                user_id=u["id"],
                nickname=u["nickname"],
                gift_id=gift_id or gift_name,
                group_id="",
                combo_count=combo_count,
                diamond_unit=diamond_unit,
                repeat_end=True,
                pay_level=u["pay_level"],
                fans_level=u["fans_level"],
                allow_leaderboard=has_real_user,
                group_count=group_count,
                total_units=total_units,
                msg_id=msg_id,
                count_as_gifter=has_real_user,
            )
            if calc.get("duplicate"):
                return
            # Record full per-viewer PK gift contribution whenever a PK is active in this room
            if calc.get("delta_diamonds", 0) > 0:
                to_uid_s = str(getattr(m.to_user, "id_str", "") or getattr(m.to_user, "id", "") or "")
                self.pk.ingest_room_gift(
                    user_id=u["id"],
                    nickname=u["nickname"],
                    gift_name=gift_name,
                    delta_units=calc.get("delta_units", 1),
                    delta_diamonds=calc["delta_diamonds"],
                    pay_level=u["pay_level"],
                    display_id=u.get("display_id", ""),
                    to_user_id=to_uid_s,
                )
            diamond_str = f" · {calc['combo_diamonds']} 音浪" if calc["combo_diamonds"] > 0 else ""
            self._emit_event("gift", f"送出 {gift_name} ×{calc['combo_units']}{diamond_str}", user=u, meta={"gift_name": gift_name, "light": True})

        elif method == "BindingGiftMessage":
            desc = str(getattr(m.common, "describe", "") or "送出了组合礼物")
            msg_id = str(getattr(m.common, "msg_id", "") or "")
            self.stats.record_gift("", "礼物播报", "binding", "", 1, 0, True, allow_leaderboard=False, msg_id=msg_id, count_as_gifter=False)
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
            self.analytics.ingest_audience_user(
                user_id=u["id"], nickname=u["nickname"], gender=u["gender"],
                pay_level=u["pay_level"], follow_status=u["follow_status"],
                follower_count=u["follower_count"],
                app_id=str(getattr(getattr(m, "common", None), "app_id", "") or ""),
                sec_uid=u["sec_uid"], city=u["city"], action_label="进房",
            )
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
            fc_mid = str(getattr(m.common, "msg_id", "") or "")
            self.stats.record_fansclub(sub_type, u["id"], max(1, u["fans_level"]), u["fans_club_name"], msg_id=fc_mid)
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
            share_total = int(getattr(m, "share_total_count", 0) or 0)
            soc_mid = str(getattr(m.common, "msg_id", "") or "")
            soc_rid = str(getattr(m.common, "room_id", "") or "")
            my_rid = str(self._room_meta.get("room_id") or "")
            if soc_rid and soc_rid != "0" and my_rid and soc_rid != my_rid:
                # Ignore foreign-room follow_count during cross-room PK/linkmic
                follow_count = 0
                share_total = 0
            fc_ok = self.analytics.ingest_social(action, follow_count, msg_id=soc_mid, user_id=u["id"], share_total=share_total)
            text = _safe_render_text(m.common.display_text)
            if not text:
                text = "关注了主播" if action == 1 else "分享了直播间"
            else:
                if u["nickname"]:
                    text = text.replace(u["nickname"], "", 1)
                text = re.sub(r"^\(\d+(?:\s+\d+)*\)\s*", "", text).strip()
                text = re.sub(r"^\(\d+\)\s*", "", text).strip()
                text = text or ("关注了主播" if action == 1 else "分享了直播间")
            if action == 1 and follow_count > 0 and fc_ok:
                text = f"{text}（主播粉丝 {format_cn_number(follow_count)}）"
            self._emit_event("social", text, user=u, meta={"action": action, "follow_count": follow_count if fc_ok else 0})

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
            self.analytics.note_viewer_tick(
                self.stats.current_viewers,
                self.stats.total_viewers,
                session_gmv=self.ecom.compact_summary().get("session_gmv", 0.0),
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
                raw_list = list(getattr(m, "ranks", []) or []) or list(getattr(m, "audience_ranks", []) or [])
                ws_ranks = []
                for idx, rk in enumerate(raw_list, 1):
                    ru = _extract_user_info(rk.user)
                    ws_ranks.append({
                        "rank": int(getattr(rk, "rank", 0) or idx),
                        "user_id": ru["id"],
                        "nickname": ru["nickname"],
                        "pay_level": ru["pay_level"],
                        "fans_level": ru["fans_level"],
                        "score": int(getattr(rk, "score", 0) or 0) or parse_cn_score(getattr(rk, "score_str", "")),
                    })
                if ws_ranks:
                    self.stats.update_ws_ranks(ws_ranks)
            except Exception:
                pass

        elif method == "UpdateFanTicketMessage":
            room_ft = int(getattr(m, "room_fan_ticket_count", 0) or 0)
            if room_ft <= 0:
                room_ft = parse_cn_score(getattr(m, "room_fan_ticket_count_text", ""))
            force_upd = bool(getattr(m, "force_update", False))
            if room_ft > 0:
                self.stats.update_room_fan_ticket(room_ft, force_update=force_upd)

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

        elif METHOD_TO_CATEGORY.get(method) == "pk":
            self._dispatch_pk_protobuf(method, m)

        elif METHOD_TO_CATEGORY.get(method) == "ecom":
            self._dispatch_ecom_protobuf(method, m)

        elif METHOD_TO_CATEGORY.get(method) == "analytics":
            self._dispatch_analytics_protobuf(method, m)

    def _dispatch_analytics_protobuf(self, method: str, m) -> None:
        if method == "RanklistHourEntranceMessage":
            info = getattr(m, "info", None)
            if info is None:
                return
            entries: list[dict[str, Any]] = []
            for bucket_attr, bucket_name in (("global_infos", "global"), ("vertical_infos", "vertical")):
                for grp in (getattr(info, bucket_attr, None) or []):
                    for det in (getattr(grp, "details", None) or []):
                        pages = [str(getattr(pg, "content", "") or "").strip() for pg in (getattr(det, "pages", None) or [])]
                        entries.append({
                            "bucket": bucket_name,
                            "ranklist_type": getattr(det, "ranklist_type", ""),
                            "title": str(getattr(det, "title", "") or ""),
                            "pages": pages,
                        })
            if entries:
                self.analytics.ingest_ranklist_entrance(entries, current_viewers=self.stats.current_viewers)

        elif method == "RoomIntroMessage":
            u = getattr(m, "user", None)
            if u is not None:
                intro_uid = str(getattr(u, "id_str", "") or getattr(u, "id", "") or "").strip()
                my_aid = str(self._room_meta.get("anchor_id") or "").strip()
                if my_aid and intro_uid and intro_uid != "0" and intro_uid != my_aid:
                    return
                fi = getattr(u, "follow_info", None)
                fc = int(getattr(fi, "follower_count", 0) or 0) if fi is not None else 0
                disp_id = str(getattr(u, "display_id", "") or "")
                # RoomIntroMessage follower_count is CDN-cached/stale; only use as temporary display fallback!
                self.analytics.ingest_anchor_intro(fc, display_id=disp_id, authoritative=False)

        elif method == "HotChatMessage":
            title = str(getattr(m, "title", "") or "大家说")
            content = str(getattr(m, "content", "") or "").strip()
            nums = list(getattr(m, "num", None) or [])
            top_n = 1
            for n in nums:
                try:
                    top_n = max(top_n, int(n))
                except Exception:
                    pass
            if content:
                self.analytics.ingest_hot_chat(title, content, top_n)

        elif method == "ChatLikeMessage":
            tmd = getattr(m, "total_msg_data", None)
            if tmd:
                like_map: dict[str, int] = {}
                for mid, info_obj in tmd.items():
                    try:
                        like_map[str(mid)] = int(getattr(info_obj, "count", 0) or 0)
                    except Exception:
                        pass
                if like_map:
                    self.analytics.ingest_chat_likes(like_map)

        elif method in ("LotteryEventNewMessage", "LotteryEventMessage"):
            lid = str(getattr(m, "lottery_id", "") or "")
            if lid and lid != "0":
                self.analytics.ingest_lottery_sync(
                    lottery_id=lid,
                    prize_count=int(getattr(m, "prize_count", 0) or 0),
                    lucky_count=int(getattr(m, "lucky_count", 0) or 0),
                    start_time=int(getattr(m, "lottery_start_time", 0) or 0),
                    draw_time=int(getattr(m, "lottery_draw_time", 0) or 0),
                    award_name=str(getattr(m, "award_name", "") or ""),
                    current_viewers=self.stats.current_viewers,
                )

        elif method == "LotteryDrawResultEventMessage":
            lid = str(getattr(m, "lottery_id", "") or "")
            uids = [str(x) for x in (getattr(m, "user_ids", None) or [])]
            if lid and lid != "0":
                self.analytics.ingest_lottery_draw(lid, uids, current_viewers=self.stats.current_viewers)

        elif method == "RoomDataSyncMessage":
            sk = str(getattr(m, "syncKey", "") or getattr(m, "sync_key", "") or "")
            raw_b = bytes(getattr(m, "payload", b"") or b"")
            if not sk or not raw_b:
                return
            if sk == "LotteryInfoSyncData":
                cls = getattr(im, "LotteryInfoSyncData", None)
                if cls:
                    obj = cls.FromString(raw_b)
                    self.analytics.ingest_lottery_sync(
                        lottery_id=str(getattr(obj, "lottery_id", "") or ""),
                        prize_count=int(getattr(obj, "prize_count", 0) or 0),
                        lucky_count=int(getattr(obj, "lucky_count", 0) or 0),
                        candidates=int(getattr(obj, "candidate_total_count", 0) or 0),
                        start_time=int(getattr(obj, "start_time", 0) or 0),
                        draw_time=int(getattr(obj, "draw_time", 0) or 0),
                        current_viewers=self.stats.current_viewers,
                    )
            elif sk == "HighlightContainerSyncData":
                cls = getattr(im, "HighlightContainerSyncData", None)
                if cls:
                    obj = cls.FromString(raw_b)
                    for hi in (getattr(obj, "highlight_items", None) or []):
                        cd = getattr(hi, "comment_data", None)
                        if cd is not None:
                            c_txt = str(getattr(cd, "content", "") or "").strip()
                            c_nick = str(getattr(cd, "nick_name", "") or "").strip()
                            if c_txt:
                                self.analytics.ingest_featured_comment(c_nick, c_txt, scene="官方精选")
            elif sk == "PreviewFeaturedChatSyncData":
                cls = getattr(im, "PreviewFeaturedChatSyncData", None)
                if cls:
                    obj = cls.FromString(raw_b)
                    for fc in (getattr(obj, "featured_chat_list", None) or []):
                        c_txt = str(getattr(fc, "content", "") or "").strip()
                        u_obj = getattr(fc, "user", None)
                        c_nick = str(getattr(u_obj, "nickname", "") or "") if u_obj else ""
                        if c_txt:
                            self.analytics.ingest_featured_comment(c_nick, c_txt, scene="高光评论")
            elif sk == "DoubleLikeSyncData":
                cls = getattr(im, "DoubleLikeSyncData", None)
                if cls:
                    obj = cls.FromString(raw_b)
                    dt_txt = _safe_render_text(getattr(obj, "self_display_text", None))
                    m_num = re.search(r"(\d+)", dt_txt.replace(",", ""))
                    if m_num:
                        self.analytics.ingest_double_like(int(m_num.group(1)))

        elif method == "GroupLiveMemberChangeMessage":
            members_out = []
            for mb in (getattr(m, "members", None) or []):
                u = getattr(mb, "user", None)
                uid = str(getattr(u, "id_str", "") or getattr(u, "id", "") or "") if u else ""
                nick = str(getattr(u, "nickname", "") or "").replace(ZWSP, "") if u else ""
                av = ""
                try:
                    av = str((getattr(getattr(u, "avatar_thumb", None), "url_list", None) or [""])[0])
                except Exception:
                    pass
                sc = int(getattr(mb, "score", 0) or 0)
                if uid or nick:
                    members_out.append({"user_id": uid, "nickname": nick, "avatar": av, "score": sc})
            if members_out:
                self.analytics.ingest_group_live_members(members_out)

    def _handle_local_life_raw(self, payload: bytes) -> None:
        """Decode JSON objects embedded inside WebcastDataLifeLiveMessage (local-life groupon live rooms like Starbucks)."""
        if not payload:
            return
        text = payload.decode("utf-8", errors="ignore")
        dec = json.JSONDecoder()
        pos = 0
        parsed_any = False
        while pos < len(text):
            brace = text.find("{", pos)
            if brace < 0:
                break
            try:
                obj, end_idx = dec.raw_decode(text, brace)
                if isinstance(obj, dict) and obj:
                    if self.ecom.ingest_local_life_message(obj):
                        parsed_any = True
                pos = end_idx
            except Exception:
                pos = brace + 1
        if parsed_any:
            self._set_status(self._status, self._status_message)

    def _dispatch_ecom_protobuf(self, method: str, m) -> None:
        if method == "LiveShoppingMessage":
            msg_type = int(getattr(m, "msg_type", 0) or 0)
            pid = str(getattr(m, "promotion_id", "") or "")
            pnum = int(getattr(m, "promotions_num", 0) or 0)
            upi = getattr(m, "updated_product_info", None)
            title = str(getattr(upi, "title", "") or "").strip() if upi else ""
            price_fen = int(getattr(upi, "price", 0) or 0) if upi else 0
            cover = str(getattr(upi, "cover", "") or "").strip() if upi else ""
            if price_fen <= 0:
                usi = getattr(m, "update_sku_info", None)
                if usi is not None:
                    price_fen = int(getattr(usi, "coupon_price", 0) or getattr(usi, "min_price", 0) or 0)
            sold_out = bool(getattr(m, "sold_out", False))
            ha = getattr(m, "hot_atmosphere", None)
            hot_sale = str(getattr(ha, "sale_num", "") or getattr(ha, "num", "") or "").strip() if ha else ""
            toast = str(getattr(m, "update_toast", "") or getattr(m, "ecom_notice", "") or "").strip()

            need_refresh = self.ecom.ingest_ws_shopping(
                msg_type=msg_type,
                promotion_id=pid,
                promotions_num=pnum,
                title=title,
                price_fen=price_fen,
                cover=cover,
                sold_out=sold_out,
                hot_sale_num=hot_sale,
                toast=toast,
            )
            # Auction success counts as an exact live order!
            auc = getattr(m, "auction_success", None)
            if auc is not None and int(getattr(auc, "price", 0) or 0) > 0:
                self.ecom.ingest_ws_order_event(
                    units=max(1, int(getattr(auc, "total", 1) or 1)),
                    money_fen=int(getattr(auc, "price", 0) or 0),
                    text=f"竞拍成交：{getattr(auc, 'product_name', '') or getattr(auc, 'title', '')}",
                    promotion_id=str(getattr(auc, "product_id", "") or pid),
                )
            if need_refresh and (time.time() - self._last_ecom_sync_ts) >= 5.0:
                self._last_ecom_sync_ts = time.time()
                threading.Thread(target=self.refresh_ecom_cart, args=(True,), daemon=True).start()

        elif method == "ProductChangeMessage":
            total = int(getattr(m, "total", 0) or 0)
            toast = str(getattr(m, "update_toast", "") or "").strip()
            items = []
            for pi in (getattr(m, "update_product_info", None) or []):
                items.append({
                    "promotion_id": str(getattr(pi, "promotion_id", "") or ""),
                    "index": int(getattr(pi, "index", 0) or 0),
                    "explain_type": int(getattr(pi, "explain_type", 0) or 0),
                })
            need_refresh = self.ecom.ingest_ws_product_change(total=total, items=items, toast=toast)
            if need_refresh and (time.time() - self._last_ecom_sync_ts) >= 8.0:
                self._last_ecom_sync_ts = time.time()
                threading.Thread(target=self.refresh_ecom_cart, args=(True,), daemon=True).start()

        elif method == "LiveEcomMessage":
            nick = str(getattr(m, "nick_name", "") or "").replace(ZWSP, "").strip()
            cnt = int(getattr(m, "purchase_cnt", 0) or 0)
            text = str(getattr(m, "text", "") or "").strip()
            if nick or cnt > 0 or text:
                self.ecom.ingest_ws_order_event(
                    buyer_name=nick,
                    units=max(1, cnt),
                    text=f"{nick} {text}".strip() if (nick and text and nick not in text) else (text or f"{nick} 正在抢购 ×{max(1, cnt)}"),
                )

        elif method == "VideoLiveGoodsOrderMessage":
            u = _extract_user_info(getattr(m, "user", None))
            go = getattr(m, "goods_order", None)
            if go is not None:
                self.ecom.ingest_ws_order_event(
                    buyer_name=u["nickname"],
                    units=max(1, int(getattr(go, "order_num", 1) or 1)),
                    money_fen=int(getattr(go, "order_money", 0) or 0),
                )

        elif method == "EcomBuyIntentionMessage":
            counts = []
            for c in (getattr(m, "counts", None) or []):
                counts.append({
                    "id": str(getattr(c, "id", "") or ""),
                    "title": str(getattr(c, "title", "") or ""),
                    "count": int(getattr(c, "count", 0) or 0),
                })
            self.ecom.ingest_ws_buy_intention(counts)

        elif method == "ShelfTradeDataMessage":
            data = getattr(m, "data", None)
            if data is not None:
                top_list = []
                for td in (getattr(data, "top_data", None) or []):
                    t_title = str(getattr(td, "top_data_title", "") or "").strip()
                    t_val = str(getattr(td, "top_data_value", "") or "").strip()
                    if t_title and t_val:
                        top_list.append({"title": t_title, "value": t_val})
                self.ecom.ingest_ws_shelf_trade(top_list)

        elif method == "AwemeShopExplainMessage":
            ex = getattr(m, "extra", None)
            if ex is not None:
                pid = str(getattr(ex, "promotion_id", "") or "")
                active = bool(getattr(ex, "active", False))
                if pid and pid != "0" and active:
                    need = self.ecom.ingest_ws_shopping(msg_type=2, promotion_id=pid)
                    if need and (time.time() - self._last_ecom_sync_ts) >= 5.0:
                        self._last_ecom_sync_ts = time.time()
                        threading.Thread(target=self.refresh_ecom_cart, args=(True,), daemon=True).start()

        elif method == "LiveEcomGeneralMessage":
            ct = str(getattr(m, "content_type", "") or "")
            if ct == "LivePopMessage" and self.ecom.has_cart and (time.time() - self._last_ecom_sync_ts) >= 2.0:
                self._last_ecom_sync_ts = time.time()
                threading.Thread(target=self.refresh_ecom_cart, args=(False,), daemon=True).start()
            elif ct == "ProductListRefreshMessage" and self.ecom.has_cart and (time.time() - self._last_ecom_sync_ts) >= 4.0:
                self._last_ecom_sync_ts = time.time()
                threading.Thread(target=self.refresh_ecom_cart, args=(True,), daemon=True).start()

    def _extract_battle_participants(self, msg_obj) -> list[dict[str, Any]]:
        participants: list[dict[str, Any]] = []
        seen: set[str] = set()
        for map_attr in ("user_infos", "open_user_infos"):
            mp = getattr(msg_obj, map_attr, None)
            if mp is None or not hasattr(mp, "items"):
                continue
            for k, bui in mp.items():
                u = getattr(bui, "user", None)
                uid = str(getattr(u, "user_id_str", "") or getattr(u, "user_id", "") or (k if map_attr == "user_infos" else "") or "")
                oid = str(getattr(u, "open_id", "") or getattr(u, "user_open_id_str", "") or (k if map_attr == "open_user_infos" else "") or "")
                nick = str(getattr(u, "nick_name", "") or "").replace(ZWSP, "").strip()
                rid = str(getattr(bui, "room_id", "") or "")
                key = uid or oid or rid
                if not key or key in seen:
                    continue
                seen.add(key)
                participants.append({
                    "uid": uid or oid,
                    "open_id": oid,
                    "nickname": nick,
                    "room_id": rid,
                    "team_id": int(getattr(bui, "multi_pk_team_id", 0) or 0),
                    "pk_result": int(getattr(bui, "pk_result", 0) or 0),
                })
        # LinkMicBattleFinish also carries repeated anchors: User
        for anc in (getattr(msg_obj, "anchors", None) or []):
            uid = str(getattr(anc, "id_str", "") or getattr(anc, "id", "") or "")
            nick = str(getattr(anc, "nickname", "") or "").replace(ZWSP, "").strip()
            if uid:
                self.pk.register_anchor(uid=uid, nickname=nick)
                if uid not in seen:
                    seen.add(uid)
                    participants.append({"uid": uid, "nickname": nick})
        return participants

    def _dispatch_pk_protobuf(self, method: str, m) -> None:
        if method == "LinkMicBattle":
            bs = getattr(m, "battle_settings", None)
            bid = str(getattr(bs, "battle_id_str", "") or getattr(bs, "battle_id", "") or "")
            cid = str(getattr(bs, "channel_id_str", "") or getattr(bs, "channel_id", "") or "")
            st_ms = int(getattr(bs, "start_time_ms", 0) or 0)
            dur = int(getattr(bs, "duration", 0) or 0)
            theme = str(getattr(bs, "theme", "") or getattr(bs, "normal_activity_name", "") or "")
            finished = bool(int(getattr(bs, "finished", 0) or 0))
            parts = self._extract_battle_participants(m)
            if bid or parts:
                self.pk.ingest_battle_start(
                    battle_id=bid,
                    channel_id=cid,
                    start_time_ms=st_ms,
                    duration_sec=dur,
                    theme=theme,
                    participants=parts,
                    finished=finished,
                )
                self._set_status(self._status, self._status_message)

        elif method == "LinkMicMethod":
            # 1. Harvest linked anchor names from linked_users / linked_list_users / from_user
            for arr_name in ("linked_users", "linked_list_users"):
                for lu in (getattr(m, arr_name, None) or []):
                    u = getattr(lu, "user", None)
                    if u is not None:
                        uid = str(getattr(u, "id_str", "") or getattr(u, "id", "") or "")
                        nick = str(getattr(u, "nickname", "") or "").replace(ZWSP, "").strip()
                        if uid and nick:
                            self.pk.register_anchor(uid=uid, nickname=nick)
            fu = getattr(m, "from_user", None)
            if fu is not None:
                fuid = str(getattr(fu, "id_str", "") or getattr(fu, "id", "") or "")
                fnick = str(getattr(fu, "nickname", "") or "").replace(ZWSP, "").strip()
                if fuid and fnick:
                    self.pk.register_anchor(uid=fuid, nickname=fnick)

            # 2. Extract top contributors per anchor if present
            contrib_map: dict[str, list[dict[str, Any]]] = {}
            cm = getattr(m, "contributors", None)
            if cm is not None and hasattr(cm, "items"):
                for aid, clist in cm.items():
                    items = []
                    for c in (getattr(clist, "contributor_list", None) or []):
                        cu = getattr(c, "user", None)
                        cnick = str(getattr(cu, "nickname", "") or "").replace(ZWSP, "").strip()
                        cuid = str(getattr(c, "user_id", "") or getattr(cu, "id_str", "") or getattr(cu, "id", "") or "")
                        coid = str(getattr(c, "open_id", "") or "")
                        csc = int(getattr(c, "score", 0) or 0)
                        cpl = _extract_user_info(cu)["pay_level"] if cu is not None else 0
                        if (cnick or cuid) and csc > 0:
                            items.append({
                                "user_id": cuid,
                                "open_id": coid,
                                "nickname": cnick,
                                "pay_level": cpl,
                                "score": csc,
                            })
                    if items:
                        contrib_map[str(aid)] = items

            # 3. Real-time authoritative PK score updates (user_scores)
            us_list = list(getattr(m, "user_scores", None) or [])
            if us_list:
                bid = str(getattr(m, "battle_id_str", "") or getattr(m, "battle_id", "") or "")
                cid = str(getattr(m, "channel_id", "") or "")
                st_ms = int(getattr(m, "start_time_ms", 0) or 0)
                if st_ms <= 0:
                    st_sec = int(getattr(m, "start_time", 0) or 0)
                    st_ms = st_sec * 1000 if st_sec > 0 else 0
                dur = int(getattr(m, "duration", 0) or 0)
                theme = str(getattr(m, "theme", "") or "")
                parsed_scores = []
                for us in us_list:
                    uid = str(getattr(us, "user_id_str", "") or getattr(us, "user_id", "") or "")
                    oid = str(getattr(us, "open_id_str", "") or getattr(us, "open_id", "") or "")
                    rid = str(getattr(us, "room_id", "") or "")
                    sc = int(getattr(us, "score", 0) or 0)
                    tsc = int(getattr(us, "multi_pk_team_score", 0) or 0)
                    if tsc <= 0:
                        tsc = parse_cn_score(getattr(us, "multi_pk_team_score_text", ""))
                    trank = int(getattr(us, "multi_pk_team_rank", 0) or 0)
                    brank = int(getattr(us, "battle_rank", 0) or 0)
                    ccnt = int(getattr(us, "contribute_count", 0) or 0)
                    if uid or oid:
                        parsed_scores.append({
                            "uid": uid or oid,
                            "open_id": oid,
                            "room_id": rid,
                            "score": sc,
                            "team_score": tsc,
                            "team_rank": trank,
                            "battle_rank": brank,
                            "contribute_count": ccnt,
                            "top_contributors": contrib_map.get(uid) or contrib_map.get(oid) or [],
                        })
                if parsed_scores:
                    self.pk.ingest_scores(
                        scores=parsed_scores,
                        battle_id=bid,
                        channel_id=cid,
                        start_time_ms=st_ms,
                        duration_sec=dur,
                        theme=theme,
                        authoritative=True,
                    )

        elif method == "LinkMicArmies":
            rl2 = getattr(m, "rank_list_v2", None)
            bs = getattr(rl2, "battle_settings", None) if rl2 is not None else None
            bid = str(getattr(bs, "battle_id_str", "") or getattr(bs, "battle_id", "") or "")
            cid = str(getattr(bs, "channel_id_str", "") or getattr(bs, "channel_id", "") or "")
            st_ms = int(getattr(bs, "start_time_ms", 0) or 0)
            dur = int(getattr(bs, "duration", 0) or 0)
            theme = str(getattr(bs, "theme", "") or "")
            finished = bool(int(getattr(bs, "finished", 0) or 0))

            armies_by_anchor: dict[str, list[dict[str, Any]]] = {}
            for map_attr in ("user_armies_map", "open_user_armies_map"):
                mp = getattr(m, map_attr, None)
                if mp is not None and hasattr(mp, "items"):
                    for aid, ua in mp.items():
                        aid_s = str(aid)
                        items = []
                        for x in (getattr(ua, "user_armies", None) or []):
                            xuid = str(getattr(x, "user_id", "") or "")
                            xoid = str(getattr(x, "open_id", "") or "")
                            xnick = str(getattr(x, "nickname", "") or "").replace(ZWSP, "").strip()
                            xsc = int(getattr(x, "score", 0) or 0)
                            if (xnick or xuid) and xsc > 0:
                                items.append({
                                    "user_id": xuid,
                                    "open_id": xoid,
                                    "nickname": xnick,
                                    "score": xsc,
                                })
                        if items or aid_s:
                            armies_by_anchor[aid_s] = items

            ac_map = getattr(rl2, "anchor_contributors", None) if rl2 is not None else None
            if ac_map is not None and hasattr(ac_map, "items"):
                for aid, bac in ac_map.items():
                    aid_s = str(aid)
                    items = []
                    for rk in (getattr(bac, "ranks", None) or []):
                        ru = getattr(rk, "user", None)
                        ru_info = _extract_user_info(ru) if ru is not None else {"id": "", "nickname": "", "pay_level": 0}
                        rsc = int(getattr(rk, "score", 0) or 0) + int(getattr(rk, "grade_buff_score", 0) or 0)
                        if (ru_info["nickname"] or ru_info["id"]) and rsc > 0:
                            items.append({
                                "user_id": ru_info["id"],
                                "nickname": ru_info["nickname"],
                                "pay_level": ru_info["pay_level"],
                                "score": rsc,
                            })
                    if items or aid_s not in armies_by_anchor:
                        armies_by_anchor[aid_s] = items

            if armies_by_anchor:
                self.pk.ingest_armies(
                    armies_by_anchor=armies_by_anchor,
                    battle_id=bid,
                    channel_id=cid,
                    start_time_ms=st_ms,
                    duration_sec=dur,
                    theme=theme,
                    finished=finished,
                )

        elif method == "LinkMicBattleFinish":
            bs = getattr(m, "battle_settings", None)
            bid = str(getattr(bs, "battle_id_str", "") or getattr(bs, "battle_id", "") or "")
            cid = str(getattr(bs, "channel_id_str", "") or getattr(bs, "channel_id", "") or "")
            st_ms = int(getattr(bs, "start_time_ms", 0) or 0)
            dur = int(getattr(bs, "duration", 0) or 0)
            theme = str(getattr(bs, "theme", "") or "")
            parts = self._extract_battle_participants(m)

            armies_map: dict[str, list[dict[str, Any]]] = {}
            for ba in (getattr(m, "battle_armies", None) or []):
                aid = str(getattr(ba, "anchor_id_str", "") or getattr(ba, "anchor_id", "") or getattr(ba, "anchor_open_id", "") or "")
                items = []
                for ru in (getattr(ba, "rank_list", None) or []):
                    ruid = str(getattr(ru, "user_id_str", "") or getattr(ru, "user_id", "") or getattr(ru, "open_id", "") or "")
                    rnick = str(getattr(ru, "nickname", "") or "").replace(ZWSP, "").strip()
                    rsc = int(getattr(ru, "score", 0) or 0)
                    if (rnick or ruid) and rsc > 0:
                        items.append({
                            "user_id": ruid,
                            "open_id": str(getattr(ru, "open_id", "") or ""),
                            "nickname": rnick,
                            "score": rsc,
                        })
                if aid and items:
                    armies_map[aid] = items

            final_scores = []
            for sc_obj in (getattr(m, "battle_scores", None) or []):
                uid = str(getattr(sc_obj, "user_id_str", "") or getattr(sc_obj, "user_id", "") or "")
                oid = str(getattr(sc_obj, "open_id", "") or "")
                rid = str(getattr(sc_obj, "room_id", "") or "")
                sc = int(getattr(sc_obj, "score", 0) or 0)
                tsc = int(getattr(sc_obj, "multi_pk_team_score", 0) or 0)
                if tsc <= 0:
                    tsc = parse_cn_score(getattr(sc_obj, "multi_pk_team_score_text", ""))
                trank = int(getattr(sc_obj, "multi_pk_team_rank", 0) or 0)
                brank = int(getattr(sc_obj, "battle_rank", 0) or 0)
                if uid or oid:
                    final_scores.append({
                        "uid": uid or oid,
                        "open_id": oid,
                        "room_id": rid,
                        "score": sc,
                        "team_score": tsc,
                        "team_rank": trank,
                        "battle_rank": brank,
                        "top_contributors": armies_map.get(uid) or armies_map.get(oid) or [],
                    })

            self.pk.ingest_finish(
                battle_id=bid,
                channel_id=cid,
                start_time_ms=st_ms,
                duration_sec=dur,
                theme=theme,
                participants=parts,
                scores=final_scores,
                armies_by_anchor=armies_map,
            )
            self._set_status(self._status, self._status_message)

        elif method == "LinkMicBattlePunish":
            bid = str(getattr(m, "battle_id", "") or "")
            cid = str(getattr(m, "channel_id", "") or "")
            pdur = int(getattr(m, "duration", 0) or 0)
            mvp_u = getattr(m, "mvp", None)
            mvp_name = str(getattr(mvp_u, "nickname", "") or "").replace(ZWSP, "").strip()
            self.pk.ingest_punish(battle_id=bid, channel_id=cid, punish_duration=pdur, mvp_name=mvp_name)
            self._set_status(self._status, self._status_message)

        elif method == "BattleEndPunishMessage":
            bs = getattr(m, "battle_settings", None)
            bid = str(getattr(bs, "battle_id_str", "") or getattr(bs, "battle_id", "") or "")
            cid = str(getattr(bs, "channel_id_str", "") or getattr(bs, "channel_id", "") or "")
            self.pk.ingest_finish(battle_id=bid, channel_id=cid)
            self._set_status(self._status, self._status_message)

        elif method == "BattleStatusMessage":
            bid = str(getattr(m, "battle_id", "") or "")
            cid = str(getattr(m, "channel_id", "") or "")
            st_code = int(getattr(m, "status", 0) or 0)
            dur = int(getattr(m, "duration", 0) or 0)
            pdur = int(getattr(m, "punish_duration", 0) or 0)
            st_ms_raw = str(getattr(m, "start_time_ms", "") or "0")
            st_ms = int(st_ms_raw) if st_ms_raw.isdigit() else 0
            if st_code == 2:
                self.pk.ingest_punish(battle_id=bid, channel_id=cid, punish_duration=pdur)
            elif st_code >= 3:
                self.pk.ingest_finish(battle_id=bid, channel_id=cid, start_time_ms=st_ms, duration_sec=dur)
                self._set_status(self._status, self._status_message)

        elif method == "BattleStateSyncMessage":
            bs = getattr(m, "battle_settings", None)
            bid = str(getattr(bs, "battle_id_str", "") or getattr(bs, "battle_id", "") or "")
            cid = str(getattr(bs, "channel_id_str", "") or getattr(bs, "channel_id", "") or "")
            st_ms = int(getattr(bs, "start_time_ms", 0) or 0)
            dur = int(getattr(bs, "duration", 0) or 0)
            finished = bool(int(getattr(bs, "finished", 0) or 0))
            if bid and finished:
                self.pk.ingest_finish(battle_id=bid, channel_id=cid, start_time_ms=st_ms, duration_sec=dur)
                self._set_status(self._status, self._status_message)

        elif method == "LinkMessage":
            # Harvest linked opponent anchor nicknames as soon as anchors link up
            for container_attr, list_attr in (
                ("linked_list_change_content", "linked_users"),
                ("linker_battle_connect_content", "anchor_user_list"),
                ("linker_client_ui_info_change_content", "linked_list_users"),
            ):
                cont = getattr(m, container_attr, None)
                if cont is None:
                    continue
                for lu in (getattr(cont, list_attr, None) or []):
                    u = getattr(lu, "user", None)
                    if u is not None:
                        uid = str(getattr(u, "id_str", "") or getattr(u, "id", "") or "")
                        nick = str(getattr(u, "nickname", "") or "").replace(ZWSP, "").strip()
                        if uid and nick:
                            self.pk.register_anchor(uid=uid, nickname=nick)

        elif method in ("LinkmicTeamfightMessage", "LinkmicTeamfightScoreMessage"):
            ti = getattr(m, "teamfight_info", None)
            if ti is None:
                return
            bid = str(getattr(ti, "teamfight_id_str", "") or getattr(ti, "teamfight_id", "") or "")
            st_sec = int(getattr(ti, "start_time", 0) or 0)
            dur = int(getattr(ti, "duration", 0) or 0)
            status_code = int(getattr(ti, "status", 0) or 0)
            finished = status_code >= 3 or (method == "LinkmicTeamfightMessage" and int(getattr(m, "msg_type", 0) or 0) in (2, 3))
            scores = []
            for team in (getattr(ti, "team_infos", None) or []):
                tid = int(getattr(team, "team_id", 0) or 0)
                oid = str(getattr(team, "owner_id", "") or getattr(team, "team_id_str", "") or tid)
                sc = int(getattr(team, "score", 0) or 0)
                if sc <= 0:
                    sc = parse_cn_score(getattr(team, "score_str", ""))
                top_c = []
                ctl = getattr(team, "team_contributor_top_list", None)
                for cu in (getattr(ctl, "user_list", None) or []):
                    cnick = str(getattr(cu, "nickname", "") or "").replace(ZWSP, "").strip()
                    if cnick:
                        top_c.append({"nickname": cnick, "score": 0})
                scores.append({
                    "uid": oid,
                    "team_id": tid,
                    "score": sc,
                    "team_score": sc,
                    "top_contributors": top_c[:3],
                })
            if bid and scores:
                self.pk.ingest_scores(
                    scores=scores,
                    battle_id=f"tf_{bid}",
                    start_time_ms=st_sec * 1000 if st_sec > 0 else 0,
                    duration_sec=dur,
                    mode_hint="房内团战",
                    authoritative=True,
                    finished=finished,
                )

        elif method == "LinkmicUIMessage":
            basic = getattr(m, "basic", None)
            if basic is not None:
                for pos in (getattr(basic, "positions", None) or []):
                    u = getattr(pos, "user", None)
                    if u is not None:
                        uid = str(getattr(u, "id_str", "") or getattr(u, "id", "") or "")
                        nick = str(getattr(u, "nickname", "") or "").replace(ZWSP, "").strip()
                        if uid and nick:
                            self.pk.register_anchor(uid=uid, nickname=nick)
            comp = getattr(m, "component", None)
            if comp is not None:
                for bar_attr, id_attr, mode_lbl in (
                    ("room_battle_pk_bar", "battle_id", "1v1 PK"),
                    ("teamfight_v2_pk_bar", "teamfight_id", "房内团战"),
                    ("arena_battle_bar", "battle_id", "多人竞技"),
                ):
                    bar = getattr(comp, bar_attr, None)
                    if bar is None:
                        continue
                    bid = str(getattr(bar, id_attr, "") or "").strip()
                    tinfos = list(getattr(bar, "team_infos", None) or [])
                    if not bid or not tinfos:
                        continue
                    st_raw = str(getattr(bar, "start_time", "") or "0")
                    dur_raw = str(getattr(bar, "duration", "") or "0")
                    st_sec = int(st_raw) if st_raw.isdigit() else 0
                    dur_sec = int(dur_raw) if dur_raw.isdigit() else 0
                    theme = str(getattr(bar, "theme_title", "") or getattr(bar, "title", "") or "")
                    status_code = int(getattr(bar, "status", 0) or 0)
                    scores = []
                    for ti in tinfos:
                        u = getattr(ti, "user", None)
                        uid = str(getattr(ti, "owner_id", "") or getattr(u, "id_str", "") or getattr(u, "id", "") or "")
                        rid = str(getattr(ti, "room_id", "") or "")
                        tid = int(getattr(ti, "team_id", 0) or 0)
                        nick = str(getattr(u, "nickname", "") or "").replace(ZWSP, "").strip()
                        sc_raw = str(getattr(ti, "score", "") or "")
                        sc = int(sc_raw) if sc_raw.isdigit() else parse_cn_score(getattr(ti, "score_str", ""))
                        win_st = int(getattr(ti, "win_status", 0) or 0)
                        if uid or rid:
                            scores.append({
                                "uid": uid or rid,
                                "room_id": rid,
                                "team_id": tid,
                                "nickname": nick,
                                "score": sc,
                                "pk_result": win_st if win_st in (1, 2, 3) else 0,
                            })
                    if scores:
                        self.pk.ingest_scores(
                            scores=scores,
                            battle_id=bid,
                            start_time_ms=st_sec * 1000 if st_sec > 0 else 0,
                            duration_sec=dur_sec,
                            theme=theme,
                            mode_hint=mode_lbl,
                            authoritative=True,
                            finished=(status_code >= 3),
                        )


class MultiRoomManager:
    """Coordinates multiple concurrent RoomMonitorSession instances & their schedule timers."""

    def __init__(
        self,
        config: Any,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        on_status: Callable[[str, dict[str, Any]], None] | None = None,
        db: Any = None,
        user_id: int | None = None,
    ) -> None:
        self.config = config
        self._db = db
        self._user_id = user_id
        self._on_event = on_event
        self._on_status = on_status
        self._lock = threading.RLock()
        self._record_quota_lock = threading.RLock()
        self._rooms: dict[str, RoomMonitorSession] = {}
        self._room_order: list[str] = []
        self._stop_sched = threading.Event()

        # Restore persisted room configurations (armed schedules & active background monitors resume automatically!)
        auto_resume_sessions: list[Any] = []
        for saved in self.config.get_saved_rooms():
            lid = saved.get("live_id")
            if lid and lid not in self._rooms:
                sess = self._create_session(lid, saved)
                self._rooms[lid] = sess
                self._room_order.append(lid)
                if saved.get("auto_monitor") and not saved.get("schedule_enabled"):
                    auto_resume_sessions.append(sess)

        self._sched_thread = threading.Thread(
            target=self._scheduler_loop,
            name=f"MultiRoomScheduler-u{user_id or 0}",
            daemon=True,
        )
        self._sched_thread.start()

        for sess in auto_resume_sessions:
            try:
                sess.start(reset_stats=True, triggered_by_schedule=False)
            except Exception as exc:
                logger.debug(f"[{sess.live_id}] 自动恢复后台监控失败: {exc}")

    def _scheduler_loop(self) -> None:
        while not self._stop_sched.wait(timeout=1.0):
            now_dt = datetime.now(BJ_TZ)
            with self._lock:
                sessions = [self._rooms[lid] for lid in self._room_order if lid in self._rooms]
            for sess in sessions:
                try:
                    sess.scheduler_tick(now_dt)
                except Exception as exc:
                    logger.debug(f"[{sess.live_id}] scheduler tick err: {exc}")

    def _create_session(self, live_id: str, task_cfg: dict[str, Any]) -> Any:
        if is_tiktok_room_id(live_id):
            cls = TikTokRoomSession
        elif is_twitch_room_id(live_id):
            cls = TwitchRoomSession
        elif is_youtube_room_id(live_id):
            cls = YouTubeRoomSession
        else:
            cls = RoomMonitorSession
        return cls(
            live_id=live_id,
            config=self.config,
            task_cfg=task_cfg,
            on_event=self._on_event,
            on_status=self._on_status,
            db=self._db,
            user_id=self._user_id,
            record_quota_lock=self._record_quota_lock,
        )

    def resolve_live_id(self, raw_input: str) -> str:
        text = str(raw_input or "").strip()
        if not text:
            raise ValueError("请输入抖音 / TikTok / YouTube / Twitch 直播间链接或频道号")
        # 1. Fast local Twitch & YouTube detection FIRST (before TikTok's bare @handle matcher!)
        tw_id = parse_twitch_input(text)
        if tw_id:
            return tw_id
        yt_id = parse_youtube_input(text)
        if yt_id:
            return yt_id
        # 2. Fast local TikTok detection (@username / tiktok.com / tt:...)
        tt_id = parse_tiktok_input(text)
        if tt_id:
            return tt_id
        # 3. Fast zero-network path for plain numeric Douyin ID or live.douyin.com/<id>
        if text.isascii() and text.isdigit():
            return text
        m_direct = re.search(r"live\.douyin\.com/(\d{4,20})", text, re.IGNORECASE)
        if m_direct:
            return m_direct.group(1)
        # 4. Only construct DouyinAuth for short links (v.douyin.com) requiring HTTP redirect!
        auth = DouyinAuth()
        if not self.config.get_options().get("use_system_proxy", False):
            auth._proxies = dict(DIRECT_PROXIES)
        auth.perepare_auth(self.config.get_cookie())
        return extract_live_id(text, auth=auth)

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
                # Enforce per-tier max_rooms limit on new rooms
                if self._db and self._user_id is not None:
                    u = self._db.get_user_by_id(self._user_id)
                    if u:
                        max_rooms = int(u["tier_limits"].get("max_rooms", -1))
                        if max_rooms > 0 and len(self._rooms) >= max_rooms:
                            raise RuntimeError(
                                f"{u['tier_label']}最多同时添加 {max_rooms} 个直播间监控（当前已有 {len(self._rooms)} 个），请先移除不用的房间或联系管理员升级会员等级。"
                            )
                cfg = {**(task_patch or {}), "live_id": live_id}
                sess = self._create_session(live_id, cfg)
                self._rooms[live_id] = sess
                self._room_order.append(live_id)
                self.config.upsert_saved_room(sess.task)
            elif task_patch:
                sess.update_task(task_patch)

        if auto_start and not sess.task.get("schedule_enabled", False):
            sess.start(reset_stats=True)
        elif sess.task.get("schedule_enabled", False):
            sess.scheduler_tick(datetime.now(BJ_TZ))
        return sess.get_state()

    def get_room(self, live_id: str) -> RoomMonitorSession | None:
        with self._lock:
            return self._rooms.get(str(live_id or "").strip())

    def remove_room(self, live_id: str, purge_data: bool = False) -> bool:
        lid = str(live_id or "").strip()
        if not lid:
            return False
        existed_in_saved = any(r.get("live_id") == lid for r in self.config.get_saved_rooms())
        with self._lock:
            sess = self._rooms.pop(lid, None)
            if lid in self._room_order:
                self._room_order.remove(lid)
        if sess is not None:
            # Mark removed FIRST so neither stop() nor any background thread can re-save to saved_rooms or DB!
            sess._removed = True
            if purge_data:
                with sess._lock:
                    sess._db_session_id = None
                sess.pk._db = None
                sess.ecom._db = None
                sess.analytics._db = None
            sess.stop(
                reason="已移除直播间监控",
                disarm_schedule=True,
                persist_saved=False,
                flush_history=not purge_data,
            )
        # Always remove from saved_rooms AFTER stop() completes so it can never resurrect on restart
        self.config.remove_saved_room(lid)
        if purge_data and hasattr(self.config, "remove_recent_room"):
            self.config.remove_recent_room(lid)
        return sess is not None or existed_in_saved

    def get_all_summaries(self) -> list[dict[str, Any]]:
        with self._lock:
            sessions = [self._rooms[lid] for lid in self._room_order if lid in self._rooms]
        return [s.get_summary() for s in sessions]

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
            if getattr(sess, "platform", "douyin") == "douyin":
                sess.reload_cookie(cookie_str)

    def reload_tiktok_cookie(self, cookie_str: str) -> None:
        with self._lock:
            sessions = list(self._rooms.values())
        for sess in sessions:
            if getattr(sess, "platform", "douyin") == "tiktok" and hasattr(sess, "reload_tiktok_cookie"):
                sess.reload_tiktok_cookie(cookie_str)

    def reload_youtube_cookie(self, cookie_str: str) -> None:
        with self._lock:
            sessions = list(self._rooms.values())
        for sess in sessions:
            if getattr(sess, "platform", "douyin") == "youtube" and hasattr(sess, "reload_youtube_cookie"):
                sess.reload_youtube_cookie(cookie_str)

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
        if not sessions:
            return
        # Stop all rooms concurrently so restarting with 10+ active rooms finishes well inside systemd TimeoutStopSec
        threads: list[threading.Thread] = []
        for sess in sessions:
            def _stop_one(s=sess):
                try:
                    s._stop_worker_only()
                except Exception:
                    pass
            th = threading.Thread(target=_stop_one, daemon=True)
            th.start()
            threads.append(th)
        for th in threads:
            th.join(timeout=6.0)
        # Graceful shutdown: wait (bounded) for in-flight TS->MP4 remux so multi-GB recordings are never left half-written
        deadline = time.time() + 200.0
        for sess in sessions:
            try:
                if sess.recorder.is_finalizing():
                    logger.info(f"[{sess.live_id}] 等待录制文件封装完成后再退出...")
                    sess.recorder.wait_finalized(timeout=max(1.0, deadline - time.time()))
            except Exception:
                pass
