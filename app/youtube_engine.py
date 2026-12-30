# -*- coding: utf-8 -*-
"""
YouTube Live Monitoring & Recording Engine for Douyin Live Pulse.

Provides full feature parity with RoomMonitorSession, TikTokRoomSession & TwitchRoomSession:
- Auto-detects YouTube Live inputs:
  * https://www.youtube.com/@handle(/live|/streams) -> yt:@handle
  * https://www.youtube.com/channel/UC...(/live)     -> yt:UC...
  * https://www.youtube.com/watch?v=<11-char-id>     -> yt:v:<id>
  * https://www.youtube.com/live/<11-char-id>        -> yt:v:<id>
  * https://youtu.be/<11-char-id>                    -> yt:v:<id>
  * yt:@handle / yt:UC... / yt:v:<id>
- Multi-strategy live metadata & HLS extraction:
  1. Direct HTML ytInitialData + ytInitialPlayerResponse (zero-cookie live status, title, viewers, chat!)
  2. InnerTube /youtubei/v1/player (authenticated WEB/TVHTML5 with SAPISIDHASH when youtube_cookie is set;
     unauthenticated IOS / ANDROID_VR / TVHTML5 / MWEB / WEB on residential IPs)
  3. Automatic optional yt-dlp fallback when yt-dlp binary is present / 1-click deployed
- Split video + separate `#EXT-X-MEDIA:TYPE=AUDIO` HLS master manifest parsing so FFmpeg records
  the EXACT requested quality (1080p / 720p / 480p / 360p) WITH synchronized audio (-c copy)!
- Real-time Live Chat, SuperChat, SuperSticker & Membership polling via /youtubei/v1/live_chat/get_live_chat
- 24h background scheduling, auto-record on live, 30-min offline auto-stop countdown,
  7-day SQLite history, and lossless FFmpeg MPEG-TS -> avc3/hev1 faststart MP4 recording!
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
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
from app.paths import detect_ytdlp_binary
from app.pk_tracker import PKTracker
from app.recorder import FFmpegRecorder, _is_safe_stream_url, select_stream_pair
from app.stats_aggregator import StatsAggregator

BJ_TZ = ZoneInfo("Asia/Shanghai")
DIRECT_PROXIES = {"http": "", "https": ""}

_YT_HANDLE_RE = re.compile(r"^@[^\s/?#\"'<>\\]{2,60}$")
_YT_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_\-]{22}$")
_YT_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{11}$")

_YT_URL_HANDLE_RE = re.compile(
    r"(?:https?://)?(?:(?:www|m)\.)?youtube\.com/(@[^\s/?#\"'<>\\]{2,60})(?:/(?:live|streams|featured|videos)?)?(?:[/?#]|$)",
    re.IGNORECASE,
)
_YT_URL_CHANNEL_RE = re.compile(
    r"(?:https?://)?(?:(?:www|m)\.)?youtube\.com/channel/(UC[A-Za-z0-9_\-]{22})(?:/(?:live|streams|featured|videos)?)?(?:[/?#]|$)",
    re.IGNORECASE,
)
_YT_URL_LIVE_RE = re.compile(
    r"(?:https?://)?(?:(?:www|m)\.)?youtube\.com/live/([A-Za-z0-9_\-]{11})(?:[/?#]|$)",
    re.IGNORECASE,
)
_YT_URL_WATCH_RE = re.compile(
    r"(?:https?://)?(?:(?:www|m)\.)?youtube\.com/watch\?[^\s#]*\bv=([A-Za-z0-9_\-]{11})",
    re.IGNORECASE,
)
_YT_URL_SHORT_RE = re.compile(
    r"(?:https?://)?youtu\.be/([A-Za-z0-9_\-]{11})(?:[/?#]|$)",
    re.IGNORECASE,
)

_YT_DEFAULT_SOCS = "CAESHAgBEhJnd3NfMjAyNDA4MTUtMF9SQzIaAmVuIAEaBgiA_LyaBg"
_YT_LOGIN_KEYS = ("SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID", "SID", "__Secure-3PSID", "LOGIN_INFO")


def parse_youtube_input(raw_input: str) -> str | None:
    """
    Detect if `raw_input` is a YouTube Live channel or video reference.
    Preserves exact case for Channel IDs (`UC...`) and Video IDs (`v:<11-char>`),
    while normalizing `@handle` to lowercase.
    Returns canonical live_id (`yt:@handle` | `yt:UC...` | `yt:v:<id>`), or None if not YouTube.
    """
    text = str(raw_input or "").strip()
    if not text:
        return None

    low = text.lower()
    if low.startswith("yt:") or low.startswith("youtube:"):
        rest = text.split(":", 1)[1].strip()
        if rest.lower().startswith("v:"):
            vid = rest[2:].strip().split("?")[0].split("&")[0].split("/")[0]
            if _YT_VIDEO_ID_RE.match(vid):
                return f"yt:v:{vid}"
            raise ValueError("无效的 YouTube 视频 ID（应为 11 位字符，如 yt:v:jfKfPfyJRdk）")
        if rest.startswith("@"):
            hdl = urllib.parse.unquote(rest.split("/")[0].split("?")[0].split("#")[0])
            if _YT_HANDLE_RE.match(hdl):
                return f"yt:{hdl.lower()}"
            raise ValueError("无效的 YouTube 频道 Handle（如 yt:@LofiGirl）")
        clean_rest = rest.split("/")[0].split("?")[0].split("#")[0]
        if len(clean_rest) == 24 and clean_rest[:2].upper() == "UC" and _YT_CHANNEL_ID_RE.match("UC" + clean_rest[2:]):
            return f"yt:UC{clean_rest[2:]}"
        if _YT_VIDEO_ID_RE.match(clean_rest):
            return f"yt:v:{clean_rest}"
        raise ValueError("无效的 YouTube 频道或直播 ID，请输入完整链接（如 https://www.youtube.com/@LofiGirl/live）")

    m_hdl = _YT_URL_HANDLE_RE.search(text)
    if m_hdl:
        hdl = urllib.parse.unquote(m_hdl.group(1))
        if _YT_HANDLE_RE.match(hdl):
            return f"yt:{hdl.lower()}"

    m_ch = _YT_URL_CHANNEL_RE.search(text)
    if m_ch:
        cid = m_ch.group(1)
        return f"yt:UC{cid[2:]}"

    m_live = _YT_URL_LIVE_RE.search(text)
    if m_live:
        return f"yt:v:{m_live.group(1)}"

    m_watch = _YT_URL_WATCH_RE.search(text)
    if m_watch:
        return f"yt:v:{m_watch.group(1)}"

    m_short = _YT_URL_SHORT_RE.search(text)
    if m_short:
        return f"yt:v:{m_short.group(1)}"

    if "youtube.com" in low or "youtu.be" in low:
        raise ValueError("未识别到有效的 YouTube 频道或直播链接，请粘贴如 https://www.youtube.com/@频道名/live 或 watch?v=...")

    return None


def is_youtube_room_id(live_id: str) -> bool:
    return str(live_id or "").strip().lower().startswith("yt:")


def _parse_cookie_map(raw_cookie: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for seg in str(raw_cookie or "").split(";"):
        if "=" in seg:
            k, v = seg.split("=", 1)
            k = k.strip()
            if k:
                out[k] = v.strip()
    return out


def _is_youtube_domain(dom: str) -> bool:
    d = str(dom or "").strip().lower().lstrip(".")
    return d == "youtube.com" or d.endswith(".youtube.com")


def normalize_youtube_cookie_input(raw_input: str) -> str:
    """
    Accept browser F12 cURL, Cookie-Editor JSON, Netscape cookies.txt, or raw `k=v; ...` Cookie string
    and return a clean normalized YouTube-only Cookie string (never importing google.com master auth).
    """
    from app.live_engine import normalize_cookie_input

    text = str(raw_input or "").strip()
    if not text:
        return ""

    # Support Cookie-Editor JSON export filtered strictly to youtube.com domains
    if text.startswith("[") and text.endswith("]"):
        try:
            arr = json.loads(text)
            if isinstance(arr, list):
                pairs: dict[str, str] = {}
                for item in arr:
                    if not isinstance(item, dict) or not item.get("name"):
                        continue
                    dom = str(item.get("domain") or "").strip().lower()
                    if dom and not _is_youtube_domain(dom):
                        continue
                    k = re.sub(r"[\r\n\x00]+", "", str(item["name"])).strip()
                    v = re.sub(r"[\r\n\x00]+", "", str(item.get("value", ""))).strip()
                    if k and v:
                        pairs[k] = v
                if pairs:
                    return "; ".join(f"{k}={v}" for k, v in pairs.items())
        except Exception:
            pass

    # Support Netscape HTTP Cookie File format (commonly exported for YouTube/yt-dlp)
    if "\t" in text and any(
        ln.startswith(("# Netscape", "# HTTP Cookie", ".youtube.com\t", "www.youtube.com\t"))
        for ln in text.splitlines()[:25]
    ):
        pairs = {}
        for ln in text.splitlines():
            s = ln.strip()
            if not s or s.startswith("#"):
                continue
            cols = s.split("\t")
            if len(cols) >= 7:
                dom = cols[0].strip().lower()
                name = re.sub(r"[\r\n\x00]+", "", cols[5]).strip()
                val = re.sub(r"[\r\n\x00]+", "", cols[6]).strip()
                if name and val and _is_youtube_domain(dom):
                    pairs[name] = val
        if pairs:
            return "; ".join(f"{k}={v}" for k, v in pairs.items())

    return re.sub(r"[\r\n\x00]+", "", normalize_cookie_input(text)).strip()


def _detect_yt_cookie_wrong_platform(raw_input: str) -> str:
    low = str(raw_input or "").lower()
    has_yt = any(k in low for k in ("youtube.com", "sapisid=", "__secure-3papisid=", "ysc=", "visitor_info1_live=", "login_info="))
    if has_yt:
        return ""
    if any(k in low for k in ("douyin.com", "iesdouyin.com", "__ac_nonce=", "d_ticket=")):
        return "douyin"
    if any(k in low for k in ("tiktok.com", "tt-target-idc=", "tt_chain_token=")):
        return "tiktok"
    return ""


def _build_sapisidhash(cookie_map: dict[str, str], origin: str = "https://www.youtube.com") -> str:
    sapisid = (
        cookie_map.get("SAPISID")
        or cookie_map.get("__Secure-3PAPISID")
        or cookie_map.get("__Secure-1PAPISID")
        or ""
    ).strip()
    if not sapisid:
        return ""
    ts = int(time.time())
    digest = hashlib.sha1(f"{ts} {sapisid} {origin}".encode("utf-8")).hexdigest()
    return f"SAPISIDHASH {ts}_{digest}"


def _find_yt_account_name(obj: Any) -> str:
    """Recursively extract YouTube account name / channel handle from parsed account_menu JSON."""
    if isinstance(obj, dict):
        if "activeAccountHeaderRenderer" in obj and isinstance(obj["activeAccountHeaderRenderer"], dict):
            hdr = obj["activeAccountHeaderRenderer"]
            hdl = _runs_to_text(hdr.get("channelHandle"))
            acc = _runs_to_text(hdr.get("accountName"))
            if hdl or acc:
                return hdl or acc
        for k in ("channelHandle", "accountName"):
            if k in obj and isinstance(obj[k], dict):
                txt = _runs_to_text(obj[k])
                if txt:
                    return txt
        for v in obj.values():
            found = _find_yt_account_name(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_yt_account_name(item)
            if found:
                return found
    return ""


def validate_youtube_cookie(raw_input: str, test_network: bool = True, use_system_proxy: bool = False) -> dict[str, Any]:
    """Normalize, guard against Douyin/TikTok mix-up, and validate a YouTube login Cookie."""
    wrong = _detect_yt_cookie_wrong_platform(raw_input)
    if wrong:
        lbl = "抖音 (国内版)" if wrong == "douyin" else "TikTok (国际版)"
        return {
            "ok": False,
            "wrong_platform": wrong,
            "has_login": False,
            "token_count": 0,
            "normalized_cookie": "",
            "message": f"⚠️ 检测到您粘贴的是【{lbl}】Cookie！请切换到对应标签页保存，避免混淆。",
        }

    norm = normalize_youtube_cookie_input(raw_input)
    if not norm and re.match(r"^\s*curl\b", str(raw_input or "").strip(), re.IGNORECASE):
        return {
            "ok": False,
            "wrong_platform": "",
            "has_login": False,
            "token_count": 0,
            "normalized_cookie": "",
            "message": "⚠️ 这条 cURL 命令中不含 Cookie，请登录 youtube.com 后刷新，复制 www.youtube.com 主请求为 cURL (bash)。",
        }

    cmap = _parse_cookie_map(norm)
    has_login = any(cmap.get(k) for k in _YT_LOGIN_KEYS)
    has_sapisid = bool(cmap.get("SAPISID") or cmap.get("__Secure-3PAPISID") or cmap.get("__Secure-1PAPISID"))

    account_name = ""
    net_ok = None
    net_msg = ""
    if test_network and norm:
        try:
            proxies = None if use_system_proxy else dict(DIRECT_PROXIES)
            with creq.Session(impersonate="chrome124") as s:
                hdrs = {
                    "Content-Type": "application/json",
                    "Origin": "https://www.youtube.com",
                    "Referer": "https://www.youtube.com/",
                    "X-Origin": "https://www.youtube.com",
                    "X-Goog-AuthUser": "0",
                    "Cookie": norm,
                }
                auth_h = _build_sapisidhash(cmap)
                if auth_h:
                    hdrs["Authorization"] = auth_h
                r = s.post(
                    "https://www.youtube.com/youtubei/v1/account/account_menu?prettyPrint=false",
                    headers=hdrs,
                    json={
                        "context": {
                            "client": {"clientName": "WEB", "clientVersion": "2.20250312.04.00", "hl": "en", "gl": "US"}
                        }
                    },
                    proxies=proxies,
                    timeout=10,
                )
            if r.status_code == 200 and r.text.strip().startswith("{"):
                parsed_menu = r.json()
                account_name = _find_yt_account_name(parsed_menu)
                if account_name:
                    net_ok = True
                    net_msg = f"YouTube 登录态有效（账号 {account_name}）"
                else:
                    net_ok = False
                    net_msg = "YouTube 接口返回未登录状态，请重新复制登录后 Cookie"
            else:
                net_ok = False
                net_msg = f"YouTube 校验返回 HTTP {r.status_code}"
        except Exception as exc:
            net_ok = False
            net_msg = f"网络校验异常：{exc}"

    login_hint = (
        "✅ 已识别 YouTube 登录态（含 SAPISID）"
        if has_sapisid
        else ("✅ 已识别 YouTube 登录态" if has_login else "⚠ 未检测到 SAPISID/SID（仅游客 Cookie，建议登录后复制 cURL 或 cookies.txt）")
    )
    msg = f"已识别 {len(cmap)} 个 YouTube Cookie 字段 · {login_hint}"
    if net_msg:
        msg += f" · {net_msg}"

    return {
        "ok": bool(net_ok) if (test_network and norm) else bool(cmap),
        "wrong_platform": "",
        "token_count": len(cmap),
        "has_login": has_login and (net_ok is not False),
        "account_name": account_name,
        "normalized_cookie": norm,
        "message": msg,
    }


def _extract_json_after_marker(html: str, markers: tuple[str, ...]) -> dict[str, Any] | None:
    dec = json.JSONDecoder()
    for mk in markers:
        pos = 0
        while True:
            idx = html.find(mk, pos)
            if idx == -1:
                break
            start = idx + len(mk)
            while start < len(html) and html[start] in " \t\r\n":
                start += 1
            if start < len(html) and html[start] == "{":
                try:
                    obj, _ = dec.raw_decode(html[start:])
                    if isinstance(obj, dict):
                        return obj
                except Exception:
                    pass
            pos = idx + len(mk)
    return None


def _parse_human_count(text: str) -> int:
    s = str(text or "").strip().replace(",", "")
    if not s:
        return 0
    # Require word boundary after Latin K/M/B multipliers so "100 members" never parses as 100M!
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:([KMBkmb])(?![A-Za-z])|([万亿]))?", s)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2) or m.group(3) or ""
    mult = {
        "K": 1_000, "k": 1_000,
        "M": 1_000_000, "m": 1_000_000,
        "B": 1_000_000_000, "b": 1_000_000_000,
        "万": 10_000,
        "亿": 100_000_000,
    }.get(unit, 1)
    return int(round(val * mult))


def _runs_to_text(obj: Any) -> str:
    if not isinstance(obj, dict):
        return str(obj or "").strip()
    if "simpleText" in obj:
        return str(obj.get("simpleText") or "").strip()
    runs = obj.get("runs")
    if isinstance(runs, list):
        parts = []
        for r in runs:
            if not isinstance(r, dict):
                continue
            if "text" in r:
                parts.append(str(r["text"]))
            elif "emoji" in r:
                emo = r["emoji"]
                sc = (emo.get("shortcuts") or [""])[0] if isinstance(emo, dict) else ""
                parts.append(str(sc or ""))
        return "".join(parts).strip()
    return ""


def parse_hls_master_manifest(m3u8_text: str, base_url: str = "") -> dict[str, Any]:
    """
    Parse a YouTube (or generic) HLS master `.m3u8` manifest.
    Handles BOTH muxed HLS variants AND split video + `#EXT-X-MEDIA:TYPE=AUDIO` renditions,
    returning `{"flv": {}, "hls": {quality: video_url}, "hls_audio": {quality: audio_url},
                "default": best_video_url, "default_audio": best_audio_url}`.
    """
    lines = [ln.strip() for ln in str(m3u8_text or "").splitlines() if ln.strip()]
    audio_groups: dict[str, list[tuple[int, str]]] = {}
    default_audio_any = ""

    for ln in lines:
        if not ln.startswith("#EXT-X-MEDIA:"):
            continue
        attrs = ln[len("#EXT-X-MEDIA:"):]
        if "TYPE=AUDIO" not in attrs.upper():
            continue
        m_grp = re.search(r'GROUP-ID="([^"]+)"', attrs)
        m_uri = re.search(r'URI="([^"]+)"', attrs)
        if not m_uri:
            continue
        aud_url = urllib.parse.urljoin(base_url, m_uri.group(1)) if base_url else m_uri.group(1)
        if not _is_safe_stream_url(aud_url):
            continue
        grp = m_grp.group(1) if m_grp else "default"
        prio = 2 if "DEFAULT=YES" in attrs.upper() else (1 if "AUTOSELECT=YES" in attrs.upper() else 0)
        audio_groups.setdefault(grp, []).append((prio, aud_url))
        if not default_audio_any or prio >= 2:
            default_audio_any = aud_url

    best_audio_by_group: dict[str, str] = {}
    for grp, items in audio_groups.items():
        items.sort(key=lambda x: x[0], reverse=True)
        best_audio_by_group[grp] = items[0][1]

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
        m_aud = re.search(r'AUDIO="([^"]+)"', attrs)
        m_cod = re.search(r'CODECS="([^"]+)"', attrs)
        bw = int(m_bw.group(1)) if m_bw else 0
        w = int(m_res.group(1)) if m_res else 0
        h = int(m_res.group(2)) if m_res else 0
        aud_grp = m_aud.group(1) if m_aud else ""
        codecs = (m_cod.group(1) if m_cod else "").lower()
        # Skip audio-only stream variants
        if w == 0 and h == 0:
            continue
        # Rank MPEG-TS compatible codecs: avc1 (2) > hev1/hvc1/unspecified (1) > vp09/av01 (0)
        if "avc" in codecs:
            codec_rank = 2
        elif "vp09" in codecs or "vp9" in codecs or "av01" in codecs:
            codec_rank = 0
        else:
            codec_rank = 1
        aud_url = best_audio_by_group.get(aud_grp, "") if aud_grp else ""
        variants.append({
            "url": full_url,
            "audio_url": aud_url,
            "bw": bw,
            "width": w,
            "height": h,
            "codec_rank": codec_rank,
        })

    if not variants:
        if base_url and _is_safe_stream_url(base_url):
            return {"flv": {}, "hls": {"FULL_HD1": base_url}, "hls_audio": {}, "default": base_url, "default_audio": ""}
        return {"flv": {}, "hls": {}, "hls_audio": {}, "default": "", "default_audio": ""}

    # Prefer MPEG-TS-compatible H.264/HEVC streams over VP9/AV1 so TS staging -> faststart MP4 always succeeds
    ts_compat = [v for v in variants if v["codec_rank"] >= 1]
    pool = ts_compat if ts_compat else variants
    pool.sort(key=lambda x: (x["codec_rank"], x["height"], x["bw"]), reverse=True)

    best = pool[0]
    hls_map: dict[str, str] = {"FULL_HD1": best["url"]}
    hls_audio_map: dict[str, str] = {}
    if best["audio_url"]:
        hls_audio_map["FULL_HD1"] = best["audio_url"]

    for v in pool:
        h = v["height"]
        tier = ""
        if h >= 1000:
            tier = "FULL_HD1"
        elif 680 <= h < 1000:
            tier = "HD1"
        elif 420 <= h < 680:
            tier = "SD1"
        elif 0 < h < 420:
            tier = "SD2"
        if tier and tier not in hls_map:
            hls_map[tier] = v["url"]
            if v["audio_url"]:
                hls_audio_map[tier] = v["audio_url"]

    return {
        "flv": {},
        "hls": hls_map,
        "hls_audio": hls_audio_map,
        "default": best["url"],
        "default_audio": best["audio_url"] or (default_audio_any if hls_audio_map else ""),
    }


def _write_netscape_cookies_tempfile(cookie_str: str) -> str:
    """Write a temporary 0600 Netscape cookiefile for yt-dlp fallback. Caller MUST unlink it."""
    cmap = _parse_cookie_map(cookie_str)
    fd, path = tempfile.mkstemp(prefix="dlp_ytck_", suffix=".txt")
    try:
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("# Netscape HTTP Cookie File\n")
            exp = str(int(time.time()) + 86400 * 30)
            for k, v in cmap.items():
                if not k or "\n" in k or "\r" in k or "\t" in k or "\n" in v or "\r" in v or "\t" in v:
                    continue
                sec = "TRUE" if k.startswith("__Secure-") else "FALSE"
                f.write(f".youtube.com\tTRUE\t/\t{sec}\t{exp}\t{k}\t{v}\n")
        return path
    except Exception:
        try:
            os.unlink(path)
        except Exception:
            pass
        return ""


def _extract_yt_hls_via_ytdlp(
    video_id: str,
    youtube_cookie: str = "",
    use_system_proxy: bool = False,
    timeout: int = 20,
) -> tuple[str, dict[str, Any] | None]:
    """Optional resilient fallback using standalone yt-dlp binary if installed/deployed."""
    ytdlp = detect_ytdlp_binary()
    if not ytdlp or not _YT_VIDEO_ID_RE.match(video_id):
        return "", None

    ck_file = ""
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    env = os.environ.copy()
    if not use_system_proxy:
        for pk in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            env.pop(pk, None)

    try:
        cmd = [
            ytdlp,
            "--ignore-config",
            "--no-playlist",
            "--no-warnings",
            "--skip-download",
            "-J",
        ]
        if youtube_cookie and youtube_cookie.strip():
            ck_file = _write_netscape_cookies_tempfile(youtube_cookie)
            if ck_file:
                cmd += ["--cookies", ck_file]
        cmd += ["--", f"https://www.youtube.com/watch?v={video_id}"]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            creationflags=creation_flags,
        )
        if proc.returncode != 0 or not proc.stdout.strip().startswith("{"):
            return "", None
        data = json.loads(proc.stdout)
        manifest = str(data.get("manifest_url") or "").strip()
        if _is_safe_stream_url(manifest):
            return manifest, None

        # First scan formats for any valid HLS master manifest_url so parse_hls_master_manifest handles split audio & all tiers!
        fmts = data.get("formats") or []
        for f in fmts:
            if not isinstance(f, dict):
                continue
            mf_u = str(f.get("manifest_url") or "").strip()
            proto = str(f.get("protocol") or "").lower()
            if "m3u8" in proto and _is_safe_stream_url(mf_u):
                return mf_u, None

        # Fallback: build hls map directly from muxed variant URLs only (never master manifest_url)
        hls_map: dict[str, str] = {}
        best_url = ""
        best_h = -1
        for f in fmts:
            if not isinstance(f, dict):
                continue
            u = str(f.get("url") or "").strip()
            proto = str(f.get("protocol") or "").lower()
            vcodec = str(f.get("vcodec") or "none").lower()
            acodec = str(f.get("acodec") or "none").lower()
            h = int(f.get("height") or 0)
            if not _is_safe_stream_url(u) or "m3u8" not in proto:
                continue
            if vcodec == "none" or acodec == "none":
                continue
            if h > best_h:
                best_h = h
                best_url = u
            if h >= 1000:
                hls_map.setdefault("FULL_HD1", u)
            elif 680 <= h < 1000:
                hls_map.setdefault("HD1", u)
            elif 420 <= h < 680:
                hls_map.setdefault("SD1", u)
            elif h > 0:
                hls_map.setdefault("SD2", u)
        if best_url:
            hls_map.setdefault("FULL_HD1", best_url)
            return "", {"flv": {}, "hls": hls_map, "hls_audio": {}, "default": best_url, "default_audio": ""}
        return "", None
    except Exception as exc:
        logger.debug(f"[yt:v:{video_id}] yt-dlp fallback skipped: {exc}")
        return "", None
    finally:
        if ck_file:
            try:
                os.unlink(ck_file)
            except Exception:
                pass


def _target_url_for_youtube_id(live_id: str) -> str:
    body = str(live_id or "").strip()
    if body.lower().startswith("yt:"):
        body = body[3:]
    if body.startswith("@"):
        return f"https://www.youtube.com/{urllib.parse.quote(body, safe='@._-')}/live"
    if body.lower().startswith("v:"):
        vid = body[2:]
        return f"https://www.youtube.com/watch?v={urllib.parse.quote(vid, safe='')}"
    if _YT_CHANNEL_ID_RE.match(body):
        return f"https://www.youtube.com/channel/{urllib.parse.quote(body, safe='')}/live"
    return f"https://www.youtube.com/watch?v={urllib.parse.quote(body, safe='')}"


def fetch_youtube_room_info(
    live_id: str,
    timeout: int = 15,
    youtube_cookie: str = "",
    use_system_proxy: bool = False,
    fetch_hls: bool = True,
) -> dict[str, Any]:
    """
    Fetch YouTube Live channel/video status, concurrent viewers, title, author,
    live chat continuation token, and HLS manifest URLs.
    """
    target_url = _target_url_for_youtube_id(live_id)
    proxies = None if use_system_proxy else dict(DIRECT_PROXIES)

    base_cookie = f"CONSENT=PENDING+999; SOCS={_YT_DEFAULT_SOCS}"
    user_ck = str(youtube_cookie or "").strip()
    cookie_hdr = f"{base_cookie}; {user_ck}" if user_ck else base_cookie
    cmap = _parse_cookie_map(user_ck) if user_ck else {}
    auth_hdr = _build_sapisidhash(cmap) if cmap else ""

    page_hdrs = {
        "Accept-Language": "en-US,en;q=0.9",
        "Cookie": cookie_hdr,
    }
    with creq.Session(impersonate="chrome124") as s:
        r = s.get(target_url, headers=page_hdrs, proxies=proxies, timeout=timeout)
        if r.status_code != 200:
            raise RuntimeError(f"无法访问 YouTube 页面 (HTTP {r.status_code})")

        html = r.text
        pr_json = _extract_json_after_marker(html, ("var ytInitialPlayerResponse = ", "ytInitialPlayerResponse = ")) or {}
        id_json = _extract_json_after_marker(html, ("var ytInitialData = ", "window[\"ytInitialData\"] = ")) or {}

        m_vis = re.search(r'"visitorData":"([^"]+)"', html)
        visitor_data = m_vis.group(1) if m_vis else ""

        vd = pr_json.get("videoDetails") or {}
        ps = pr_json.get("playabilityStatus") or {}
        mf = (pr_json.get("microformat") or {}).get("playerMicroformatRenderer") or {}
        lbd = mf.get("liveBroadcastDetails") or {}

        # Extract videoId from playerResponse or ytInitialData
        video_id = str(vd.get("videoId") or "").strip()
        if not video_id:
            video_id = str(((id_json.get("currentVideoEndpoint") or {}).get("watchEndpoint") or {}).get("videoId") or "").strip()
        if not video_id and live_id.lower().startswith("yt:v:"):
            video_id = live_id[5:].strip()

        # Extract rich live metadata from ytInitialData (works even on datacenter IPs without login!)
        tc = (id_json.get("contents") or {}).get("twoColumnWatchNextResults") or {}
        res_contents = ((tc.get("results") or {}).get("results") or {}).get("contents") or []
        pi_title = ""
        pi_viewers = 0
        pi_is_live = False
        pi_is_upcoming = False
        owner_name = ""
        owner_cid = ""
        owner_avatar = ""
        owner_subs = 0

        for block in res_contents:
            if not isinstance(block, dict):
                continue
            if "videoPrimaryInfoRenderer" in block:
                pi = block["videoPrimaryInfoRenderer"] or {}
                pi_title = _runs_to_text(pi.get("title"))
                vc = ((pi.get("viewCount") or {}).get("videoViewCountRenderer") or {})
                vc_txt = _runs_to_text(vc.get("viewCount"))
                vc_low = vc_txt.lower()
                if any(k in vc_low for k in ("waiting", "等待", "scheduled", "premieres")):
                    pi_is_upcoming = True
                elif vc.get("isLive") or ("watching" in vc_low or "正在观看" in vc_low):
                    pi_is_live = True
                    orig_vc = str(vc.get("originalViewCount") or "").strip()
                    if orig_vc.isdigit():
                        pi_viewers = int(orig_vc)
                    elif vc_txt:
                        pi_viewers = _parse_human_count(vc_txt)
            elif "videoSecondaryInfoRenderer" in block:
                si = block["videoSecondaryInfoRenderer"] or {}
                ow = (si.get("owner") or {}).get("videoOwnerRenderer") or {}
                owner_name = _runs_to_text(ow.get("title"))
                owner_subs = _parse_human_count(_runs_to_text(ow.get("subscriberCountText")))
                thumbs = ((ow.get("thumbnail") or {}).get("thumbnails") or [])
                if thumbs and isinstance(thumbs[-1], dict):
                    owner_avatar = str(thumbs[-1].get("url") or "")
                runs_ow = ((ow.get("title") or {}).get("runs") or [])
                if runs_ow and isinstance(runs_ow[0], dict):
                    owner_cid = str((((runs_ow[0].get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId")) or "")

        # Fallback channel name from channel page header (when channel is currently offline!)
        if not owner_name:
            meta_hdr = (id_json.get("metadata") or {}).get("channelMetadataRenderer") or {}
            if meta_hdr.get("title"):
                owner_name = str(meta_hdr["title"]).strip()
            if not owner_cid and meta_hdr.get("externalId"):
                owner_cid = str(meta_hdr["externalId"]).strip()
            if not owner_avatar:
                av_thumbs = ((meta_hdr.get("avatar") or {}).get("thumbnails") or [])
                if av_thumbs and isinstance(av_thumbs[-1], dict):
                    owner_avatar = str(av_thumbs[-1].get("url") or "")

        # Extract live chat continuation token from ytInitialData
        chat_cont = ""
        conv = (tc.get("conversationBar") or {}).get("liveChatRenderer") or {}
        for cobj in (conv.get("continuations") or []):
            if not isinstance(cobj, dict):
                continue
            for ckey in ("reloadContinuationData", "invalidationContinuationData", "timedContinuationData"):
                if ckey in cobj and isinstance(cobj[ckey], dict) and cobj[ckey].get("continuation"):
                    chat_cont = str(cobj[ckey]["continuation"])
                    break
            if chat_cont:
                break

        # Determine live status cleanly (distinguishing live vs upcoming vs VOD/offline)
        is_upcoming = bool(vd.get("isUpcoming")) or str(ps.get("status") or "") == "LIVE_STREAM_OFFLINE" or pi_is_upcoming
        is_vod = (vd.get("isLiveContent") is False) and (not is_upcoming) and (not pi_is_live)
        is_unavailable = str(ps.get("status") or "") == "ERROR"
        is_live = False
        if not is_upcoming and not is_unavailable:
            if vd.get("isLive") is True or lbd.get("isLiveNow") is True or pi_is_live:
                is_live = True

        anchor_name = str(vd.get("author") or owner_name or live_id.removeprefix("yt:")).strip()
        channel_id = str(vd.get("channelId") or owner_cid or "").strip()
        room_title = str(vd.get("title") or pi_title or f"{anchor_name} · YouTube Live").strip()
        # Concurrent live viewers ONLY from live watching counter (never poison with lifetime vd["viewCount"]!)
        current_viewers = pi_viewers if is_live else 0
        total_viewers = 0
        try:
            raw_tv = str(vd.get("viewCount") or "").replace(",", "").strip()
            if raw_tv.isdigit():
                total_viewers = int(raw_tv)
        except Exception:
            total_viewers = 0

        # Extract HLS stream URLs when live
        hls_manifest_url = str((pr_json.get("streamingData") or {}).get("hlsManifestUrl") or "").strip()
        if hls_manifest_url and not _is_safe_stream_url(hls_manifest_url):
            hls_manifest_url = ""
        stream_user_agent = ""
        stream_origin = "https://www.youtube.com"
        login_required = str(ps.get("status") or "") == "LOGIN_REQUIRED"
        login_reason = str(ps.get("reason") or "").strip()
        stream_urls: dict[str, Any] = {"flv": {}, "hls": {}, "hls_audio": {}, "default": "", "default_audio": ""}

        if is_live and fetch_hls and video_id:
            if not hls_manifest_url:
                clients: list[tuple[str, dict[str, Any], dict[str, str], bool]] = []
                if user_ck:
                    clients.append((
                        "WEB_AUTH",
                        {"clientName": "WEB", "clientVersion": "2.20250312.04.00", "hl": "en", "gl": "US"},
                        {},
                        True,
                    ))
                    clients.append((
                        "TVHTML5_AUTH",
                        {"clientName": "TVHTML5", "clientVersion": "7.20250312.16.00", "hl": "en", "gl": "US"},
                        {"User-Agent": "Mozilla/5.0 (ChromiumStylePlatform) Cobalt/Version"},
                        True,
                    ))
                clients.extend([
                    (
                        "IOS",
                        {
                            "clientName": "IOS", "clientVersion": "20.10.4",
                            "deviceMake": "Apple", "deviceModel": "iPhone16,2",
                            "osName": "iPhone", "osVersion": "18.3.2.22D82",
                            "hl": "en", "gl": "US",
                        },
                        {"User-Agent": "com.google.ios.youtube/20.10.4 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)"},
                        False,
                    ),
                    (
                        "ANDROID_VR",
                        {
                            "clientName": "ANDROID_VR", "clientVersion": "1.61.48",
                            "deviceMake": "Oculus", "deviceModel": "Quest 3",
                            "osName": "Android", "osVersion": "12L",
                            "hl": "en", "gl": "US",
                        },
                        {"User-Agent": "com.google.android.apps.youtube.vr.oculus/1.61.48 (Linux; U; Android 12L) gzip"},
                        False,
                    ),
                    (
                        "TVHTML5",
                        {"clientName": "TVHTML5", "clientVersion": "7.20250312.16.00", "hl": "en", "gl": "US"},
                        {"User-Agent": "Mozilla/5.0 (ChromiumStylePlatform) Cobalt/Version"},
                        False,
                    ),
                    (
                        "WEB",
                        {"clientName": "WEB", "clientVersion": "2.20250312.04.00", "hl": "en", "gl": "US"},
                        {},
                        False,
                    ),
                ])
                for cname, cctx, extra_h, send_auth in clients:
                    try:
                        hdrs = {
                            "Content-Type": "application/json",
                            "Origin": "https://www.youtube.com",
                            "Referer": f"https://www.youtube.com/watch?v={video_id}",
                            **extra_h,
                        }
                        if visitor_data:
                            hdrs["X-Goog-Visitor-Id"] = visitor_data
                        if send_auth and user_ck:
                            hdrs["Cookie"] = cookie_hdr
                            hdrs["X-Origin"] = "https://www.youtube.com"
                            hdrs["X-Goog-AuthUser"] = "0"
                            if auth_hdr:
                                hdrs["Authorization"] = auth_hdr
                        rp = s.post(
                            "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
                            headers=hdrs,
                            json={
                                "context": {"client": cctx},
                                "videoId": video_id,
                                "contentCheckOk": True,
                                "racyCheckOk": True,
                            },
                            proxies=proxies,
                            timeout=12,
                        )
                        if rp.status_code != 200 or not rp.text.strip().startswith("{"):
                            continue
                        dj = rp.json()
                        sd = dj.get("streamingData") or {}
                        u = str(sd.get("hlsManifestUrl") or "").strip()
                        if _is_safe_stream_url(u):
                            hls_manifest_url = u
                            login_required = False
                            if extra_h.get("User-Agent"):
                                stream_user_agent = extra_h["User-Agent"]
                            if cname in ("IOS", "ANDROID_VR"):
                                stream_origin = ""
                            vd2 = dj.get("videoDetails") or {}
                            if vd2.get("title"):
                                room_title = str(vd2["title"]).strip()
                            if vd2.get("author"):
                                anchor_name = str(vd2["author"]).strip()
                            break
                        ps2 = dj.get("playabilityStatus") or {}
                        if ps2.get("status") == "LOGIN_REQUIRED":
                            login_required = True
                            login_reason = str(ps2.get("reason") or login_reason)
                    except Exception as exc:
                        logger.debug(f"[{live_id}] InnerTube {cname} player skip: {exc}")

            # Optional resilient yt-dlp fallback when binary is available
            if not hls_manifest_url:
                ytdlp_manifest, ytdlp_streams = _extract_yt_hls_via_ytdlp(
                    video_id,
                    youtube_cookie=user_ck,
                    use_system_proxy=use_system_proxy,
                )
                if ytdlp_manifest and _is_safe_stream_url(ytdlp_manifest):
                    hls_manifest_url = ytdlp_manifest
                    login_required = False
                elif ytdlp_streams and ytdlp_streams.get("default"):
                    stream_urls = ytdlp_streams
                    login_required = False

            if hls_manifest_url:
                try:
                    mf_hdrs = {}
                    if stream_user_agent:
                        mf_hdrs["User-Agent"] = stream_user_agent
                    if stream_origin:
                        mf_hdrs["Origin"] = stream_origin
                        mf_hdrs["Referer"] = f"{stream_origin}/"
                    rm = s.get(hls_manifest_url, headers=mf_hdrs, proxies=proxies, timeout=12)
                    if rm.status_code == 200 and "#EXTM3U" in rm.text:
                        stream_urls = parse_hls_master_manifest(rm.text, base_url=hls_manifest_url)
                    else:
                        stream_urls = {"flv": {}, "hls": {"FULL_HD1": hls_manifest_url}, "hls_audio": {}, "default": hls_manifest_url, "default_audio": ""}
                except Exception:
                    stream_urls = {"flv": {}, "hls": {"FULL_HD1": hls_manifest_url}, "hls_audio": {}, "default": hls_manifest_url, "default_audio": ""}

        if stream_user_agent:
            stream_urls["user_agent"] = stream_user_agent
        stream_urls["origin"] = stream_origin

    return {
        "video_id": video_id,
        "room_id": video_id,
        "room_status": 2 if is_live else 4,
        "is_upcoming": is_upcoming,
        "is_vod": is_vod,
        "is_unavailable": is_unavailable,
        "anchor_id": channel_id,
        "anchor_name": anchor_name,
        "anchor_avatar": owner_avatar,
        "room_title": room_title,
        "follower_count": owner_subs,
        "current_viewers": current_viewers,
        "total_viewers": total_viewers,
        "chat_continuation": chat_cont,
        "visitor_data": visitor_data,
        "login_required": login_required and not bool(stream_urls.get("default")),
        "login_reason": login_reason,
        "stream_urls": stream_urls,
    }


def _yt_user_dict(renderer: dict[str, Any]) -> dict[str, Any]:
    nick = _runs_to_text(renderer.get("authorName")) or "YouTube观众"
    uid = str(renderer.get("authorExternalChannelId") or nick).strip()
    badges = renderer.get("authorBadges") or []
    is_member = any(
        "member" in str(((b.get("liveChatAuthorBadgeRenderer") or {}).get("tooltip") or "")).lower()
        for b in badges
        if isinstance(b, dict)
    )
    return {
        "id": uid,
        "sec_uid": "",
        "display_id": nick,
        "nickname": nick,
        "pay_level": 0,
        "fans_level": 1 if is_member else 0,
        "fans_club_name": "会员" if is_member else "",
        "gender": 0,
        "follow_status": -1,
        "follower_count": 0,
        "city": "",
    }


def _parse_superchat_units(amount_text: str) -> int:
    """Convert SuperChat display amount (e.g. '$5.00', '¥500', 'NT$150') into integer score units."""
    m = re.search(r"(\d+(?:,\d+)*(?:\.\d+)?)", str(amount_text or ""))
    if not m:
        return 10
    try:
        val = float(m.group(1).replace(",", ""))
        return max(1, int(round(val * 10)))
    except ValueError:
        return 10


class YouTubeRoomSession:
    """Self-contained monitoring + lossless FFmpeg HLS recording session for a YouTube Live channel/video."""

    MAX_HISTORY = 1200
    STREAM_TTL_SEC = 600.0  # Refresh HLS manifest every 10 minutes or before recording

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
        self.platform: str = "youtube"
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
        self._chat_stop = threading.Event()
        self._chat_thread: threading.Thread | None = None
        self._chat_continuation: str = ""
        self._chat_video_id: str = ""
        self._seen_chat_ids_q: deque[str] = deque(maxlen=2000)
        self._seen_chat_ids_set: set[str] = set()

        self._seq_id = 0
        self._history: deque[dict[str, Any]] = deque(maxlen=self.MAX_HISTORY)
        self._db_session_id: int | None = None
        self._last_history_flush_ts: float = 0.0
        self._active_broadcast_room_id: str = ""
        self._locked_video_id: str = ""
        self._visitor_data: str = ""
        self._manual_rec_stopped: bool = False
        self._auto_rec_blocked_reason: str = ""
        self._auto_rec_started_in_broadcast: bool = False
        self._login_hint_emitted: bool = False
        self._stream_hint: str = ""

        self._status: str = "idle"
        self._status_message: str = "待启动监控 (YouTube)"
        self._running: bool = False
        self._removed: bool = False
        self._schedule_armed: bool = bool(self.task.get("schedule_enabled", False))
        self._schedule_triggered_date: str = ""
        self._next_schedule_sec: int = 0
        self._has_been_live: bool = False
        self._offline_since: float | None = None

        display_fallback = self.live_id.removeprefix("yt:")
        self._room_meta: dict[str, Any] = {
            "platform": "youtube",
            "live_id": self.live_id,
            "room_id": "",
            "anchor_id": "",
            "sec_uid": "",
            "anchor_name": self.task.get("anchor_name") or self.task.get("alias") or display_fallback,
            "anchor_avatar": "",
            "room_title": self.task.get("room_title") or f"YouTube Live · {display_fallback}",
            "room_status": 0,
        }
        self._stream_urls: dict[str, Any] = {"flv": {}, "hls": {}, "hls_audio": {}, "default": "", "default_audio": ""}
        self._stream_fetched_at: float = 0.0

        def _on_rec_start(info: dict[str, Any]) -> int | None:
            if self._db and self._user_id is not None:
                return self._db.create_recording_record(
                    user_id=self._user_id,
                    live_id=self.live_id,
                    anchor_name=info.get("anchor_name") or display_fallback,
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

    def _get_youtube_cookie(self) -> str:
        if hasattr(self.config, "get_youtube_cookie"):
            return str(self.config.get_youtube_cookie() or "").strip()
        return ""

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
            stream_hint = self._stream_hint
        return {
            "live_id": self.live_id,
            "platform": "youtube",
            "status": status,
            "status_message": status_message,
            "running": running,
            "schedule_armed": schedule_armed,
            "next_schedule_sec": next_schedule_sec,
            "offline_remaining_sec": offline_rem,
            "room": room_copy,
            "task": task_copy,
            "has_stream": has_stream,
            "stream_hint": stream_hint,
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
            stream_hint = self._stream_hint
            qualities = sorted(
                set(list((self._stream_urls.get("flv") or {}).keys()) + list((self._stream_urls.get("hls") or {}).keys()))
            )
        stats_snap = self.stats.snapshot()
        ecom_snap = self.ecom.snapshot()
        return {
            "live_id": self.live_id,
            "platform": "youtube",
            "status": status,
            "status_message": status_message,
            "running": running,
            "schedule_armed": schedule_armed,
            "next_schedule_sec": next_schedule_sec,
            "offline_remaining_sec": offline_rem,
            "room": room_copy,
            "task": task_copy,
            "has_stream": has_stream,
            "stream_hint": stream_hint,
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
                    self._status_message = "待启动监控 (YouTube)"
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
                anchor = self._room_meta.get("anchor_name") or self.live_id.removeprefix("yt:")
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
            logger.debug(f"[{self.live_id}] YouTube 历史入库异常: {exc}")

    def start(self, reset_stats: bool = True, triggered_by_schedule: bool = False) -> dict[str, Any]:
        self._stop_worker_only()
        with self._lock:
            self._stop_event.clear()
            self._running = True
            self._has_been_live = False
            self._offline_since = None
            self._locked_video_id = ""
            self._manual_rec_stopped = False
            self._auto_rec_blocked_reason = ""
            self._auto_rec_started_in_broadcast = False
            self._login_hint_emitted = False
            self._stream_hint = ""
            self._last_history_flush_ts = 0.0
            if reset_stats:
                self._history.clear()
                self._active_broadcast_room_id = ""
                self._db_session_id = None
                self._seen_chat_ids_q.clear()
                self._seen_chat_ids_set.clear()
        if reset_stats:
            self.stats.reset()
            self.analytics.reset(keep_persisted=True)
        if hasattr(self.config, "set_room_auto_monitor") and not triggered_by_schedule:
            self.config.set_room_auto_monitor(self.live_id, True)

        prefix = "【定时触发】" if triggered_by_schedule else ""
        disp = self.live_id.removeprefix("yt:")
        self._set_status("connecting", f"{prefix}正在连接 YouTube 直播间 {disp}...")
        self._emit_event("system", f"{prefix}开始监控 YouTube 直播间 {disp}")

        self._worker_thread = threading.Thread(
            target=self._run_worker,
            name=f"YouTubeMonitor-{disp[:20]}",
            daemon=True,
        )
        self._worker_thread.start()
        return self.get_state()

    def _stop_chat(self) -> None:
        self._chat_stop.set()
        t = self._chat_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.5)
        self._chat_thread = None

    def _stop_worker_only(self, flush_history: bool = True) -> None:
        self._stop_event.set()
        self._stop_chat()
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

    def _active_poll_id(self) -> str:
        """Lock channel monitors (@handle/UC...) onto the active video_id while live so multi-stream channels never thrash."""
        with self._lock:
            lvid = self._locked_video_id
        if lvid and not self.live_id.lower().startswith("yt:v:"):
            return f"yt:v:{lvid}"
        return self.live_id

    def _refresh_streams_if_stale(self, force: bool = False) -> None:
        now = time.time()
        with self._lock:
            stale = force or (not self._has_stream()) or ((now - self._stream_fetched_at) >= self.STREAM_TTL_SEC)
        if not stale:
            return
        use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
        yt_ck = self._get_youtube_cookie()
        try:
            info = fetch_youtube_room_info(
                self._active_poll_id(),
                timeout=15,
                youtube_cookie=yt_ck,
                use_system_proxy=use_proxy,
                fetch_hls=True,
            )
            if info.get("room_status") == 2 and info.get("stream_urls", {}).get("default"):
                with self._lock:
                    self._stream_urls = info["stream_urls"]
                    self._stream_fetched_at = time.time()
                    self._stream_hint = ""
            elif info.get("login_required"):
                with self._lock:
                    self._stream_hint = (
                        "YouTube 限制当前网络匿名拉流（云服务器 IP 常见）：请在左侧「Cookie → YouTube」配置登录 Cookie，"
                        "或在本地 Windows 桌面版直接录制。"
                    )
        except Exception as exc:
            logger.debug(f"[{self.live_id}] 刷新 YouTube HLS 地址跳过: {exc}")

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
            anchor = self._room_meta.get("anchor_name") or self.live_id.removeprefix("yt:")
            hint = self._stream_hint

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
            return {
                "ok": False,
                "need_youtube_cookie": bool(hint),
                "error": hint or "当前暂无可用 YouTube 直播流地址（请确认主播正在开播，如在云服务器请配置 YouTube Cookie）",
            }

        stream_ua = str(su_copy.get("user_agent") or "")
        stream_orig = str(su_copy.get("origin") or "")
        extra_hdrs = {"Origin": stream_orig} if stream_orig else None
        ref_val = f"{stream_orig}/" if stream_orig else ""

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
                referer=ref_val,
                extra_headers=extra_hdrs,
                user_agent=stream_ua,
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
        # Immediately refresh HLS stream URLs in background when user configures YouTube Cookie!
        if self._running:
            self._login_hint_emitted = False
            self._auto_rec_blocked_reason = ""

            def _do_reload():
                self._refresh_streams_if_stale(force=True)
                with self._lock:
                    can_auto = (
                        not self._removed
                        and not self._stop_event.is_set()
                        and self._running
                        and self._has_stream()
                        and bool(self.task.get("auto_record"))
                        and not self._manual_rec_stopped
                    )
                    anchor = self._room_meta.get("anchor_name") or self.live_id.removeprefix("yt:")
                    cur_status = self._status
                if self._has_stream() and not self._stop_event.is_set() and not self._removed:
                    self._set_status(cur_status, f"YouTube 实时监听中 · {anchor}")
                    if can_auto and not self.recorder.is_recording() and not self.recorder.is_finalizing():
                        self.start_recording(force_refresh=False, is_auto=True)

            threading.Thread(target=_do_reload, daemon=True).start()

    def refresh_ranklist(self) -> dict[str, Any]:
        return self.stats.get_full_ranklist()

    def refresh_ecom_cart(self, fetch_list: bool = True) -> dict[str, Any]:
        return self.ecom.snapshot()

    def _handle_offline_transition(self, anchor_name: str, is_upcoming: bool = False) -> bool:
        self._stop_chat()
        if self.recorder.is_recording():
            self.recorder.stop(timeout=8.0)
        with self._lock:
            self._locked_video_id = ""
            self._stream_urls = {"flv": {}, "hls": {}, "hls_audio": {}, "default": "", "default_audio": ""}
            self._stream_fetched_at = 0.0
        timeout_min = int(self.task.get("offline_stop_minutes", 30) or 0)
        if self._has_been_live and timeout_min > 0:
            if self._offline_since is None:
                self._offline_since = time.time()
                self._emit_event("system", f"YouTube 主播「{anchor_name}」已下播：将在 {timeout_min} 分钟内持续检测复播。")
            rem = self._offline_remaining_sec()
            if rem == 0:
                self._emit_event("system", f"YouTube 主播「{anchor_name}」下播已超过 {timeout_min} 分钟，已自动停止监控。")
                self._set_status("auto_stopped", f"下播超 {timeout_min} 分钟未复播，已自动停止")
                return True
            mm, ss = divmod(rem, 60)
            self._set_status("offline_wait", f"已下播 · 等待复播（剩余 {mm:02d}:{ss:02d} 自动停止）")
        else:
            wait_msg = f"YouTube {anchor_name} 预告待开播，轮询等待中..." if is_upcoming else f"YouTube {anchor_name} 当前未开播，轮询等待开播中..."
            self._set_status("waiting", wait_msg)
        return False

    def _mark_chat_seen(self, mid: str) -> bool:
        if not mid:
            return False
        if mid in self._seen_chat_ids_set:
            return True
        if len(self._seen_chat_ids_q) >= self._seen_chat_ids_q.maxlen:
            old = self._seen_chat_ids_q.popleft()
            self._seen_chat_ids_set.discard(old)
        self._seen_chat_ids_q.append(mid)
        self._seen_chat_ids_set.add(mid)
        return False

    def _ensure_chat_running(self, video_id: str, continuation: str) -> None:
        if not video_id or not continuation:
            return
        if self._chat_thread is not None and self._chat_thread.is_alive() and self._chat_video_id == video_id:
            return
        self._stop_chat()
        self._chat_stop.clear()
        self._chat_video_id = video_id
        self._chat_continuation = continuation
        self._chat_thread = threading.Thread(
            target=self._run_chat_loop,
            args=(video_id, continuation),
            name=f"YouTubeChat-{video_id}",
            daemon=True,
        )
        self._chat_thread.start()

    def _run_chat_loop(self, video_id: str, initial_cont: str) -> None:
        """Polls YouTube's public live_chat/get_live_chat continuation endpoint cleanly."""
        cont = initial_cont
        first_batch = True
        consecutive_err = 0

        with creq.Session(impersonate="chrome124") as s:
            while not self._stop_event.is_set() and not self._chat_stop.is_set() and cont:
                try:
                    use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
                    proxies = None if use_proxy else dict(DIRECT_PROXIES)
                    chat_hdrs = {
                        "Content-Type": "application/json",
                        "Origin": "https://www.youtube.com",
                        "Referer": f"https://www.youtube.com/live_chat?v={video_id}",
                    }
                    if self._visitor_data:
                        chat_hdrs["X-Goog-Visitor-Id"] = self._visitor_data
                    yt_ck = self._get_youtube_cookie()
                    if yt_ck:
                        chat_hdrs["Cookie"] = yt_ck
                        chat_hdrs["X-Origin"] = "https://www.youtube.com"
                        chat_hdrs["X-Goog-AuthUser"] = "0"
                        auth_h = _build_sapisidhash(_parse_cookie_map(yt_ck))
                        if auth_h:
                            chat_hdrs["Authorization"] = auth_h
                    r = s.post(
                        "https://www.youtube.com/youtubei/v1/live_chat/get_live_chat?prettyPrint=false",
                        headers=chat_hdrs,
                        json={
                            "context": {"client": {"clientName": "WEB", "clientVersion": "2.20250312.04.00", "hl": "en", "gl": "US"}},
                            "continuation": cont,
                        },
                        proxies=proxies,
                        timeout=12,
                    )
                    if r.status_code != 200 or not r.text.strip().startswith("{"):
                        consecutive_err += 1
                        if consecutive_err >= 5:
                            break
                        self._chat_stop.wait(timeout=5.0)
                        continue

                    consecutive_err = 0
                    j = r.json()
                    lc = (j.get("continuationContents") or {}).get("liveChatContinuation") or {}
                    actions = lc.get("actions") or []
                    sw = self.config.get_switches()

                    batch = actions[-20:] if first_batch and len(actions) > 20 else actions
                    first_batch = False

                    for act in batch:
                        if not isinstance(act, dict):
                            continue
                        item = (act.get("addChatItemAction") or {}).get("item") or {}
                        if not isinstance(item, dict):
                            continue

                        if "liveChatTextMessageRenderer" in item:
                            mr = item["liveChatTextMessageRenderer"] or {}
                            mid = str(mr.get("id") or "")
                            if self._mark_chat_seen(mid):
                                continue
                            txt = _runs_to_text(mr.get("message"))
                            if not txt:
                                continue
                            u = _yt_user_dict(mr)
                            self.stats.mark_ws_frame()
                            self.stats.record_chat()
                            self.analytics.ingest_chat_text("", u["id"], u["nickname"], txt)
                            if sw.get("chat", True):
                                self._emit_event("chat", txt, user=u, meta={"sub_type": "text"})

                        elif "liveChatPaidMessageRenderer" in item or "liveChatPaidStickerRenderer" in item:
                            pr = item.get("liveChatPaidMessageRenderer") or item.get("liveChatPaidStickerRenderer") or {}
                            mid = str(pr.get("id") or "")
                            if self._mark_chat_seen(mid):
                                continue
                            amt = _runs_to_text(pr.get("purchaseAmountText"))
                            txt = _runs_to_text(pr.get("message"))
                            u = _yt_user_dict(pr)
                            units = _parse_superchat_units(amt)
                            self.stats.mark_ws_frame()
                            res = self.stats.record_gift(
                                user_id=u["id"],
                                nickname=u["nickname"],
                                gift_id="yt_superchat",
                                group_id=mid or f"sc_{u['id']}_{int(time.time() * 1000)}",
                                combo_count=1,
                                diamond_unit=units,
                                repeat_end=True,
                            )
                            if not res.get("duplicate") and sw.get("gift", True):
                                lbl = f"SuperChat {amt}：{txt}" if txt else f"SuperChat {amt}"
                                self._emit_event("gift", lbl, user=u, meta={"gift_name": f"SuperChat {amt}", "diamonds": units, "repeat_count": 1})

                        elif "liveChatMembershipItemRenderer" in item:
                            mem = item["liveChatMembershipItemRenderer"] or {}
                            mid = str(mem.get("id") or "")
                            if self._mark_chat_seen(mid):
                                continue
                            u = _yt_user_dict(mem)
                            hdr = _runs_to_text(mem.get("headerPrimaryText")) or _runs_to_text(mem.get("headerSubtext")) or "加入频道会员"
                            msg = _runs_to_text(mem.get("message"))
                            self.stats.mark_ws_frame()
                            self.stats.record_fansclub(
                                sub_type="join",
                                user_id=u["id"],
                                fans_level=1,
                                club_name="会员",
                            )
                            if sw.get("fansclub", True):
                                self._emit_event("fansclub", f"{hdr} · {msg}" if msg else hdr, user=u, meta={"sub_type": "membership"})

                    next_cont = ""
                    wait_ms = 3500
                    for cobj in (lc.get("continuations") or []):
                        if not isinstance(cobj, dict):
                            continue
                        for ckey in ("invalidationContinuationData", "timedContinuationData", "reloadContinuationData"):
                            cd = cobj.get(ckey)
                            if isinstance(cd, dict) and cd.get("continuation"):
                                next_cont = str(cd["continuation"])
                                if cd.get("timeoutMs"):
                                    wait_ms = int(cd["timeoutMs"])
                                break
                        if next_cont:
                            break
                    cont = next_cont
                    sleep_sec = max(2.0, min(8.0, wait_ms / 1000.0))
                    self._chat_stop.wait(timeout=sleep_sec)

                except Exception as exc:
                    consecutive_err += 1
                    logger.debug(f"[{self.live_id}] YouTube Chat 轮询异常: {exc}")
                    if consecutive_err >= 5:
                        break
                    self._chat_stop.wait(timeout=5.0)

    def _run_worker(self) -> None:
        poll_live = 20.0
        poll_offline = 20.0
        last_hls_refresh = 0.0
        try:
            while not self._stop_event.is_set():
                try:
                    use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
                    yt_ck = self._get_youtube_cookie()
                    need_hls = (not self._has_stream()) or ((time.time() - last_hls_refresh) >= self.STREAM_TTL_SEC)
                    poll_target = self._active_poll_id()
                    info = fetch_youtube_room_info(
                        poll_target,
                        timeout=15,
                        youtube_cookie=yt_ck,
                        use_system_proxy=use_proxy,
                        fetch_hls=need_hls,
                    )
                    if self._stop_event.is_set():
                        break

                    if info.get("visitor_data"):
                        self._visitor_data = str(info["visitor_data"])

                    anchor_name = info.get("anchor_name") or self.live_id.removeprefix("yt:")
                    room_title = info.get("room_title") or f"YouTube · {anchor_name}"
                    status = int(info.get("room_status") or 4)
                    video_id = str(info.get("video_id") or "")

                    room_patch = {
                        "platform": "youtube",
                        "live_id": self.live_id,
                        "room_id": video_id,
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
                        # Fixed video URL that is a regular VOD or unavailable -> stop cleanly instead of polling forever!
                        if (
                            self.live_id.lower().startswith("yt:v:")
                            and not self._has_been_live
                            and (info.get("is_vod") or info.get("is_unavailable"))
                        ):
                            msg = "该 YouTube 视频不可用或为普通点播视频（非直播流），已停止监控"
                            self._emit_event("system", msg)
                            self._set_status("idle", msg, room_patch)
                            break
                        if self._handle_offline_transition(anchor_name, is_upcoming=bool(info.get("is_upcoming"))):
                            break
                        if not self.config.get_options().get("auto_reconnect", True) and not self._has_been_live:
                            break
                        self._stop_event.wait(timeout=poll_offline)
                        continue

                    # Live! Lock channel monitors (@handle/UC...) to this active video_id until it finishes
                    if video_id and not self.live_id.lower().startswith("yt:v:"):
                        with self._lock:
                            self._locked_video_id = video_id

                    # Detect new broadcast session (video_id changed)
                    new_stream = bool(self._active_broadcast_room_id and video_id and video_id != self._active_broadcast_room_id)
                    if new_stream:
                        if self.recorder.is_recording():
                            self.recorder.stop(timeout=8.0)
                        self._stop_chat()
                        self._flush_history_to_db(write_snapshot=True, ended=True)
                        self.stats.reset()
                        self.analytics.reset(keep_persisted=True)
                        self._seen_chat_ids_q.clear()
                        self._seen_chat_ids_set.clear()
                        self._manual_rec_stopped = False
                        self._auto_rec_blocked_reason = ""
                        self._auto_rec_started_in_broadcast = False
                        self._emit_event("system", f"检测到 YouTube 新一场开播（VideoID {video_id}），已重置本场统计")
                    if video_id:
                        self._active_broadcast_room_id = video_id

                    was_offline = self._offline_since is not None
                    first_live = not self._has_been_live
                    self._has_been_live = True
                    self._offline_since = None

                    if info.get("stream_urls", {}).get("default"):
                        with self._lock:
                            self._stream_urls = info["stream_urls"]
                            self._stream_fetched_at = time.time()
                            self._stream_hint = ""
                        last_hls_refresh = time.time()
                    elif info.get("login_required"):
                        hint = (
                            "YouTube 限制当前网络匿名拉流（云服务器 IP 常见）：实时监控与弹幕已连接，"
                            "如需直接录制请在左侧「Cookie → YouTube」配置登录 Cookie，或使用本地 Windows 桌面版直接录制。"
                        )
                        with self._lock:
                            self._stream_hint = hint
                        if not self._login_hint_emitted:
                            self._login_hint_emitted = True
                            self._emit_event("system", f"[录制提示] {hint}")

                    if info.get("follower_count", 0) > 0:
                        self.analytics.ingest_anchor_intro(
                            int(info["follower_count"]),
                            display_id=self.live_id.removeprefix("yt:"),
                            authoritative=True,
                        )
                    cv = int(info.get("current_viewers") or 0)
                    tv = int(info.get("total_viewers") or 0)
                    if cv > 0 or tv > 0:
                        self.stats.record_viewer_stats(
                            current=cv if cv > 0 else None,
                            total=tv if tv > 0 else None,
                            from_rest=True,
                        )
                        if cv > 0:
                            self.analytics.note_viewer_tick(cv, self.stats.total_viewers, 0.0)

                    self.stats.mark_started()
                    self.stats.sample_trend_if_due(force=first_live)

                    if was_offline:
                        self._emit_event("system", f"YouTube 主播「{anchor_name}」已重新开播，恢复实时监控！")
                    elif first_live:
                        self._emit_event("system", f"YouTube 直播间「{anchor_name}」已开播（当前 {cv:,} 人观看）")

                    status_msg = f"YouTube 实时监听中 · {anchor_name}"
                    if not self._has_stream() and self._stream_hint:
                        status_msg = f"YouTube 监听中（需配置 YouTube Cookie 解锁云端录制）· {anchor_name}"
                    self._set_status("connected", status_msg, room_patch)

                    # Priority #1: Start FFmpeg lossless HLS recording immediately when auto_record is enabled & stream ready!
                    if (
                        self.task.get("auto_record")
                        and not self._manual_rec_stopped
                        and not self._auto_rec_blocked_reason
                        and self._has_stream()
                        and not self.recorder.is_recording()
                        and not self.recorder.is_finalizing()
                    ):
                        need_force = bool(self._auto_rec_started_in_broadcast)
                        rec_res = self.start_recording(force_refresh=need_force, is_auto=True)
                        if rec_res.get("ok"):
                            self._auto_rec_started_in_broadcast = True
                        elif not rec_res.get("suppressed"):
                            self._emit_event("system", f"[录制提示] {rec_res.get('error')}")

                    # Priority #2: Connect live chat poller cleanly in background thread
                    if video_id and info.get("chat_continuation"):
                        self._ensure_chat_running(video_id, info["chat_continuation"])

                    # Periodic 7-day SQLite history persistence (every 60s)
                    now_t = time.time()
                    if now_t - self._last_history_flush_ts >= 60.0:
                        self._last_history_flush_ts = now_t
                        self._flush_history_to_db(write_snapshot=True, ended=False)

                    self._stop_event.wait(timeout=poll_live)

                except Exception as exc:
                    err_msg = str(exc) or exc.__class__.__name__
                    logger.warning(f"[{self.live_id}] YouTube 采集异常: {err_msg}")
                    friendly = err_msg
                    if "timed out" in err_msg.lower() or "curl: (28)" in err_msg.lower() or "could not resolve" in err_msg.lower():
                        friendly = "连接 YouTube 网络超时（如在国内网络，请开启左侧「系统代理」选项）"
                    self._emit_event("system", f"YouTube 连接异常：{friendly}")
                    if not self.config.get_options().get("auto_reconnect", True):
                        self._set_status("error", f"连接失败：{friendly}")
                        break
                    self._set_status("error", f"YouTube 异常：{friendly[:80]}（{int(poll_live)}s后重试）")
                    self._stop_event.wait(timeout=poll_live)
        finally:
            self._stop_chat()
            self.recorder.stop(timeout=8.0)
            if not self._removed:
                self._flush_history_to_db(write_snapshot=True, ended=True)
            with self._lock:
                self._running = False
