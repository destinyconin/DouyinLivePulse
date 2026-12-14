# -*- coding: utf-8 -*-
"""
Slim live-stream API module derived from cv-cat/DouYin_Spider (dy_apis/douyin_api.py).
Stripped of lxml / blackboxprotobuf and non-live endpoints for lightweight .exe packaging.
"""

from __future__ import annotations

import base64
import html as html_lib
import json
import re
import traceback
import urllib.parse

from loguru import logger

from builder.header import HeaderBuilder, HeaderType
from builder.params import Params
from utils import http_client as requests
from utils.fingerprint import get_profile

LIVE_HOST = "live.douyin.com"
_SCRIPT_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL)


def extract_live_id(raw_input: str, auth=None) -> str:
    """Accept a numeric web_rid, live.douyin.com/<id> URL, or v.douyin.com share text."""
    text = (raw_input or "").strip()
    if not text:
        raise ValueError("请输入直播间号或直播间链接")

    if text.isascii() and text.isdigit():
        return text

    # Extract URL if user pasted full share copy from Douyin app
    url_match = re.search(r"https?://[^\s\u4e00-\u9fff]+", text)
    candidate = url_match.group(0) if url_match else text
    parsed = urllib.parse.urlparse(candidate)

    if parsed.hostname and LIVE_HOST in parsed.hostname:
        seg = parsed.path.strip("/").split("/")[0]
        if seg.isascii() and seg.isdigit():
            return seg

    # Resolve short share link (e.g. v.douyin.com) via redirect
    if parsed.scheme in ("http", "https") and parsed.hostname:
        try:
            headers = {"user-agent": get_profile()["ua"]}
            if auth is not None:
                resp = auth.request("GET", candidate, headers=headers, verify=False, allow_redirects=True, timeout=15)
            else:
                resp = requests.get(candidate, headers=headers, verify=False, allow_redirects=True, timeout=15)
            final_url = str(getattr(resp, "url", "") or "")
            fp = urllib.parse.urlparse(final_url)
            if fp.hostname and LIVE_HOST in fp.hostname:
                seg = fp.path.strip("/").split("/")[0]
                if seg.isascii() and seg.isdigit():
                    return seg
            # Check query room_id / web_rid fallback
            qs = urllib.parse.parse_qs(fp.query)
            for k in ("web_rid", "room_id"):
                if qs.get(k) and qs[k][0].isdigit():
                    return qs[k][0]
        except Exception as exc:
            logger.warning(f"短链解析失败: {exc}")

    # Last fallback: find a 6-20 digit number in the string
    num_match = re.search(r"\b(\d{5,20})\b", text)
    if num_match:
        return num_match.group(1)

    raise ValueError("无法识别直播间号，请输入纯数字直播间号或 https://live.douyin.com/<房间号>")


def check_risk_response(resp) -> None:
    """Translate Douyin anti-bot / empty responses into readable exceptions."""
    text = (resp.text or "").lstrip()
    if text.startswith("{") or text.startswith("["):
        return
    bd = resp.headers.get("X-Vc-Bdturing-Parameters")
    if bd:
        subtype = ""
        try:
            info = json.loads(base64.b64decode(bd + "=" * (-len(bd) % 4)))
            subtype = info.get("subtype", "")
        except Exception:
            pass
        raise RuntimeError(
            f"触发人机验证（bdturing {subtype or '未知类型'}），请在浏览器打开抖音完成验证后更新 Cookie。"
        )
    pp = resp.headers.get("X-Tt-Verify-Passport-Decision")
    if pp:
        raise RuntimeError("触发账号二次验证，请重新获取有效 Cookie 后重试。")
    if not text:
        raise RuntimeError(f"接口返回空响应（HTTP {resp.status_code}），可能是 Cookie 过期或网络受限。")
    if "__ac_nonce" in text or "_$jsvmprt" in text:
        raise RuntimeError(f"命中安全验证挑战页（HTTP {resp.status_code}），请在浏览器打开 live.douyin.com 后复制最新 Cookie。")


class DouyinAPI:
    douyin_url = "https://www.douyin.com"
    live_url = "https://live.douyin.com"

    @staticmethod
    def get_device_id(auth) -> str:
        return ""

    @staticmethod
    def get_my_uid(auth) -> str:
        return ""

    @staticmethod
    def get_live_info(auth, live_id: str, **kwargs) -> tuple[dict, dict]:
        """Fetch live room metadata (room_id, room_status, title, anchor, ttwid, user_unique_id)."""
        live_id = str(live_id).strip()
        url = f"https://{LIVE_HOST}/{live_id}"
        headers = {
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
            "accept-language": "zh-CN,zh;q=0.9,zh-TW;q=0.8,en;q=0.7",
            "cache-control": "no-cache",
            "pragma": "no-cache",
            "priority": "u=0, i",
            "referer": f"https://{LIVE_HOST}/?from_nav=1",
            "sec-ch-ua": '"Not)A;Brand";v="8", "Chromium";v="138", "Google Chrome";v="138"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "navigate",
            "sec-fetch-site": "same-origin",
            "upgrade-insecure-requests": "1",
            "user-agent": get_profile()["ua"],
        }
        kwargs.setdefault("timeout", 25)
        resp = auth.request("GET", url, headers=headers, verify=False, **kwargs)
        try:
            from utils.passport import merge_set_cookies
            merge_set_cookies(auth, resp.cookies.get_dict())
        except Exception:
            logger.debug("Ignored error while merging cookies")

        ttwid = resp.cookies.get("ttwid") or getattr(auth, "cookie", {}).get("ttwid", "")
        text = resp.text or ""

        if ("__ac_nonce" in text or "_$jsvmprt" in text) and "roomId" not in text:
            raise RuntimeError("命中抖音页面安全挑战（acrawler），请在浏览器访问 live.douyin.com 并粘贴最新 Cookie 后重试。")

        def parse_response(page_text: str) -> tuple[dict, dict]:
            scripts = [html_lib.unescape(m.group(1)) for m in _SCRIPT_RE.finditer(page_text)]
            for s in (sc for sc in scripts if "roomId" in sc):
                try:
                    raw_arr = json.loads(s.split("(", 1)[1].rsplit(")", 1)[0])
                    payload = json.loads(re.split(r"^\w+:", raw_arr[1], 1)[1])
                    if not isinstance(payload, list) or not payload or not isinstance(payload[-1], dict):
                        continue
                    if "state" not in payload[-1]:
                        continue
                    state = payload[-1]["state"]
                    room_info = state["roomStore"]["roomInfo"]
                    odin = state["userStore"]["odin"]

                    if "roomId" not in room_info:
                        err = state.get("detailExtra", {}).get("errorPrompts")
                        if err:
                            logger.info(err)
                        return {}, state

                    room = room_info.get("room", {}) or {}
                    anchor = room_info.get("anchor", {}) or {}
                    owner = room.get("owner", {}) or anchor
                    view_stats = room.get("room_view_stats", {}) or {}
                    avatar_urls = (owner.get("avatar_thumb") or {}).get("url_list") or []

                    return {
                        "room_id": str(room_info["roomId"]),
                        "anchor_id": str(anchor.get("id_str") or owner.get("id_str") or ""),
                        "anchor_name": str(owner.get("nickname") or anchor.get("nickname") or f"主播 {live_id}"),
                        "anchor_avatar": avatar_urls[0] if avatar_urls else "",
                        "sec_uid": str(anchor.get("sec_uid") or ""),
                        "room_status": int(room.get("status", 0) or 0),
                        "room_title": str(room.get("title") or ""),
                        "display_short": str(view_stats.get("display_short") or ""),
                        "display_long": str(view_stats.get("display_long_anchor") or view_stats.get("display_long") or ""),
                        "ttwid": ttwid,
                        "user_id": str(odin["user_unique_id"]),
                        "user_unique_id": str(odin["user_unique_id"]),
                    }, state
                except Exception:
                    logger.debug(traceback.format_exc())

            # Regex fallback
            if "roomId" in page_text:
                text_ = page_text.replace(r'\"', '"')

                def _first(pattern):
                    m = re.search(pattern, text_)
                    return m.groups() if m else ("",)

                try:
                    room_id = _first(r'"roomId": *"(\d+)"')[0]
                    user_id = _first(r'"user_unique_id": *"(\d+)"')[0]
                    anchor_id = _first(r'"anchor": *\{[^{}]*?"id_str": *"(\d+)"')[0]
                    anchor_name = _first(r'"anchor": *\{[^{}]*?"nickname": *"([^"]+)"')[0]
                    sec_uid = _first(r'"sec_uid": *"([^"]+)"')[0]
                    rm = _first(r'"roomInfo":\{"room":\{"id_str":".*?","status":(\d+),"status_str":".*?","title":"(.*?)"')
                    if room_id and user_id:
                        return {
                            "room_id": room_id,
                            "anchor_id": anchor_id,
                            "anchor_name": anchor_name or f"主播 {live_id}",
                            "anchor_avatar": "",
                            "sec_uid": sec_uid,
                            "room_status": int(rm[0]) if rm[0].isdigit() else 2,
                            "room_title": rm[1] if len(rm) >= 2 else "",
                            "display_short": "",
                            "display_long": "",
                            "ttwid": ttwid,
                            "user_id": user_id,
                            "user_unique_id": user_id,
                        }, {}
                except Exception:
                    logger.debug(f"Regex fallback failed: {traceback.format_exc()}")

            return {}, {}

        result, state = parse_response(text)
        if result:
            auth.live_rest_verified = True
        return result, state

    @staticmethod
    def get_webcast_detail(auth, user_id: str, room_id: str, url: str, timeout: int = 6) -> bytes:
        """Fetch initial webcast IM cursor/internal_ext protobuf payload (best-effort)."""
        api = "/webcast/im/fetch/"
        headers = HeaderBuilder().build(HeaderType.FORM)
        headers.set_header("origin", DouyinAPI.live_url)
        headers.set_referer(url)
        headers.with_csrf(auth.cookie_str)

        params = Params()
        params.add_param("resp_content_type", "protobuf")
        params.add_param("did_rule", "3")
        params.add_param("device_id", "")
        params.add_param("app_name", "douyin_web")
        params.add_param("endpoint", "live_pc")
        params.add_param("support_wrds", "1")
        params.add_param("user_unique_id", str(user_id))
        params.add_param("identity", "audience")
        params.add_param("need_persist_msg_count", "15")
        params.add_param("insert_task_id", "")
        params.add_param("live_reason", "")
        params.add_param("room_id", str(room_id))
        params.add_param("version_code", "180800")
        params.add_param("last_rtt", "0")
        params.add_param("live_id", "1")
        params.add_param("aid", "6383")
        params.add_param("fetch_rule", "1")
        params.add_param("cursor", "")
        params.add_param("internal_ext", "")
        params.add_param("device_platform", "web")
        params.add_param("cookie_enabled", "true")
        params.add_param("screen_width", get_profile()["screen_width"])
        params.add_param("screen_height", get_profile()["screen_height"])
        params.add_param("browser_language", "zh-CN")
        params.add_param("browser_platform", get_profile()["platform"])
        params.add_param("browser_name", "Mozilla")
        params.add_param("browser_version", get_profile()["ua"].replace("Mozilla/", "", 1))
        params.add_param("browser_online", "true")
        params.add_param("tz_name", "Asia/Shanghai")
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus(host=LIVE_HOST)

        res = auth.request(
            "GET",
            f"{DouyinAPI.live_url}{api}",
            headers=headers.get(),
            params=params.get(),
            verify=False,
            timeout=timeout,
        )
        return res.content

    @staticmethod
    def _get_live_web(auth, api: str, endpoint_params, web_rid: str = "",
                      enter_from: str = "web_live", timeout: int = 12) -> dict:
        """Common signed GET helper for Douyin live web REST endpoints."""
        headers = HeaderBuilder().build(HeaderType.GET)
        referer = f"{DouyinAPI.live_url}/{web_rid}" if web_rid else DouyinAPI.live_url
        headers.set_referer(referer)

        profile = get_profile()
        params = Params()
        for key, value in (
            ("aid", "6383"),
            ("app_name", "douyin_web"),
            ("live_id", "1"),
            ("device_platform", "web"),
            ("language", "zh-CN"),
            ("enter_from", enter_from),
            ("cookie_enabled", "true"),
            ("screen_width", profile["screen_width"]),
            ("screen_height", profile["screen_height"]),
            ("browser_language", "zh-CN"),
            ("browser_platform", profile["platform"]),
            ("browser_name", profile["browser_name"]),
            ("browser_version", profile["browser_version"]),
            ("os_name", "Windows"),
            ("os_version", "10"),
        ):
            params.add_param(key, value)
        for key, value in endpoint_params:
            if value is not None:
                params.add_param(key, value)
        params.add_param("msToken", auth.msToken)
        params.with_a_bogus(host=LIVE_HOST)

        url = f"{DouyinAPI.live_url}{api}"
        resp = auth.request(
            "GET",
            url,
            headers=headers.get(),
            params=params.get(),
            verify=False,
            timeout=timeout,
        )
        check_risk_response(resp)
        return resp.json()

    @staticmethod
    def get_live_contribution_rank(
        auth,
        room_id: str,
        anchor_id: str,
        sec_anchor_id: str = "",
        web_rid: str = "",
        rank_type: str = "30",
        timeout: int = 12,
    ) -> dict:
        """Fetch live room audience contributor ranklist (/webcast/ranklist/audience/)."""
        return DouyinAPI._get_live_web(
            auth,
            "/webcast/ranklist/audience/",
            (
                ("webcast_sdk_version", "2450"),
                ("room_id", str(room_id)),
                ("anchor_id", str(anchor_id)),
                ("sec_anchor_id", str(sec_anchor_id or "")),
                ("ignoreToast", "true"),
                ("rank_type", str(rank_type)),
            ),
            web_rid=web_rid,
            enter_from="web_live",
            timeout=timeout,
        )
