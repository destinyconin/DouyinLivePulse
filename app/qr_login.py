# -*- coding: utf-8 -*-
"""
Ephemeral Playwright Chromium QR-code login service for Douyin & TikTok.

Design guarantees:
- Strict platform isolation:
  * "douyin": opens https://creator.douyin.com/, captures official QR code,
    warms https://live.douyin.com/ after login, harvests ONLY *.douyin.com cookies.
  * "tiktok": opens https://www.tiktok.com/login/qrcode, captures official QR code,
    harvests ONLY *.tiktok.com cookies.
- Strict per-user isolation:
  * Every session runs in a brand-new ephemeral BrowserContext (no shared profile).
  * Max 1 active QR session per user (new session cancels the previous one).
  * Hard 150s TTL + guaranteed browser/context teardown (zero orphan Chromium processes).
- Zero anti-bot / CAPTCHA bypass:
  * If either platform triggers an interactive CAPTCHA / verification challenge,
    immediately transitions to status="captcha", closes the browser, and advises
    the user to paste F12 cURL manually instead.
"""

from __future__ import annotations

import asyncio
import base64
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from loguru import logger

from app.live_engine import validate_cookie_string
from app.tiktok_engine import validate_tiktok_cookie

QR_SESSION_TTL_SEC = 150
MAX_GLOBAL_SESSIONS = 6

_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_DOUYIN_LOGIN_KEYS = ("sessionid", "sessionid_ss", "sid_tt", "sid_guard")
_TIKTOK_LOGIN_KEYS = ("sessionid", "sessionid_ss", "sid_tt", "sid_guard", "uid_tt", "uid_tt_ss")


def _domain_matches(domain: str, suffix: str) -> bool:
    d = (domain or "").strip().lower().lstrip(".")
    s = suffix.strip().lower().lstrip(".")
    return d == s or d.endswith("." + s)


def _format_cookies_for_domain(cookies: list[dict[str, Any]], suffix: str) -> tuple[str, dict[str, str]]:
    """Keep only cookies belonging strictly to `suffix` (douyin.com or tiktok.com).
    Prefer root/www domain cookies if the same cookie name appears on multiple subdomains.
    """
    sfx = suffix.strip().lower().lstrip(".")
    filtered = []
    for c in cookies:
        dom = str(c.get("domain") or "").strip().lower()
        name = str(c.get("name") or "").strip()
        val = str(c.get("value") or "").strip()
        if not name or not val:
            continue
        if not _domain_matches(dom, sfx):
            continue
        d_clean = dom.lstrip(".")
        prio = 2 if d_clean == sfx else (1 if d_clean == f"www.{sfx}" else 0)
        filtered.append((prio, name, val))
    filtered.sort(key=lambda x: x[0])
    merged: dict[str, str] = {}
    for _, name, val in filtered:
        merged[name] = val
    cookie_str = "; ".join(f"{k}={v}" for k, v in merged.items())
    return cookie_str, merged


def _render_url_qr_data_uri(url_text: str) -> str:
    """Encode a universal login URL (e.g. TikTok qrcode_index_url) into a crisp PNG data URI."""
    txt = str(url_text or "").strip()
    if not txt:
        return ""
    try:
        import io
        import qrcode
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=6,
            border=3,
        )
        qr.add_data(txt)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""


def _ensure_data_uri(b64_or_uri: str) -> str:
    s = (b64_or_uri or "").strip()
    if not s:
        return ""
    if s.startswith("data:image/"):
        return s
    return f"data:image/png;base64,{s}"


def _parse_qr_status(raw_status: Any) -> str:
    """Normalize Douyin & TikTok check_qrconnect status values."""
    s = str(raw_status or "").strip().lower()
    if s in ("new", "1", "waiting", "pending"):
        return "waiting_scan"
    if s in ("scanned", "2", "confirming"):
        return "scanned"
    if s in ("confirmed", "3", "success", "ok"):
        return "confirmed"
    if s in ("refused", "4", "canceled", "cancelled"):
        return "cancelled"
    if s in ("expired", "5", "timeout"):
        return "expired"
    return ""


@dataclass
class QRLoginSession:
    session_id: str
    user_id: int
    platform: str  # "douyin" | "tiktok"
    created_at: float = field(default_factory=time.time)
    expire_at: float = field(default_factory=lambda: time.time() + QR_SESSION_TTL_SEC)
    status: str = "starting"  # starting | waiting_scan | scanned | confirmed | expired | captcha | error | cancelled
    message: str = "正在启动安全云端扫码会话..."
    qr_image: str = ""
    account_name: str = ""
    cookie_count: int = 0
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    qr_ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None

    def snapshot(self) -> dict[str, Any]:
        remain = max(0, int(self.expire_at - time.time()))
        if self.status in ("confirmed", "expired", "captcha", "error", "cancelled"):
            remain = 0
        return {
            "session_id": self.session_id,
            "platform": self.platform,
            "status": self.status,
            "message": self.message,
            "qr_image": self.qr_image,
            "remain_sec": remain,
            "account_name": self.account_name,
            "cookie_count": self.cookie_count,
        }


class QRLoginManager:
    """Manages isolated ephemeral Playwright QR login sessions for Douyin and TikTok."""

    def __init__(self) -> None:
        self._sessions: dict[str, QRLoginSession] = {}
        self._user_active: dict[int, str] = {}
        self._lock = asyncio.Lock()

    async def start_session(
        self,
        user_id: int,
        platform: str,
        on_success: Callable[[str, str, dict[str, Any]], Awaitable[None]],
    ) -> dict[str, Any]:
        plat = str(platform or "").strip().lower()
        if plat not in ("douyin", "tiktok"):
            raise ValueError("不支持的平台类型，仅支持 douyin 或 tiktok")

        uid = int(user_id)
        async with self._lock:
            # Cancel any existing session for this user so tabs never overlap or leak Chromium
            prev_sid = self._user_active.pop(uid, None)
            if prev_sid and prev_sid in self._sessions:
                self._sessions[prev_sid].cancel_event.set()
                self._sessions[prev_sid].status = "cancelled"
                self._sessions[prev_sid].message = "已切换新会话，旧二维码已作废"

            # Evict finished sessions older than 60s
            now = time.time()
            for sid in list(self._sessions.keys()):
                s = self._sessions[sid]
                if s.done_event.is_set() and (now - s.created_at) > 60:
                    self._sessions.pop(sid, None)

            active_cnt = sum(1 for s in self._sessions.values() if not s.done_event.is_set())
            if active_cnt >= MAX_GLOBAL_SESSIONS:
                raise RuntimeError("当前扫码会话较多，请稍候 10 秒重试")

            sid = uuid.uuid4().hex[:16]
            sess = QRLoginSession(
                session_id=sid,
                user_id=uid,
                platform=plat,
                message=f"正在向 {'抖音创作者中心' if plat == 'douyin' else 'TikTok 官方'} 请求登录二维码...",
            )
            self._sessions[sid] = sess
            self._user_active[uid] = sid
            sess.task = asyncio.create_task(
                self._run_session(sess, on_success),
                name=f"qr-{plat}-{uid}-{sid[:6]}",
            )

        # Wait up to 20s for QR code image (or early terminal state like error/captcha)
        try:
            await asyncio.wait_for(sess.qr_ready_event.wait(), timeout=20.0)
        except asyncio.TimeoutError:
            if sess.status == "starting":
                sess.message = "正在等待官方二维码渲染，请稍候..."
        return sess.snapshot()

    async def get_status(self, user_id: int, session_id: str) -> dict[str, Any] | None:
        sess = self._sessions.get(str(session_id or "").strip())
        if not sess or sess.user_id != int(user_id):
            return None
        return sess.snapshot()

    async def cancel_session(self, user_id: int, session_id: str) -> bool:
        uid = int(user_id)
        sid = str(session_id or "").strip()
        sess = self._sessions.get(sid)
        if not sess or sess.user_id != uid:
            return False
        if not sess.done_event.is_set():
            sess.status = "cancelled"
            sess.message = "已取消本次扫码"
            sess.cancel_event.set()
            sess.qr_ready_event.set()
        if self._user_active.get(uid) == sid:
            self._user_active.pop(uid, None)
        return True

    async def close_all(self) -> None:
        tasks = []
        for sess in list(self._sessions.values()):
            sess.cancel_event.set()
            sess.qr_ready_event.set()
            if sess.task and not sess.task.done():
                tasks.append(sess.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._sessions.clear()
        self._user_active.clear()

    async def _run_session(
        self,
        sess: QRLoginSession,
        on_success: Callable[[str, str, dict[str, Any]], Awaitable[None]],
    ) -> None:
        browser = None
        context = None
        try:
            from playwright.async_api import async_playwright
        except Exception:
            sess.status = "error"
            sess.message = "当前环境未内置 Playwright 扫码内核；桌面版请直接点击上方「🖥 桌面内置窗口登录」一键自动抓 Cookie，或粘贴 cURL/Cookie。"
            sess.qr_ready_event.set()
            sess.done_event.set()
            return

        plat = sess.platform
        target_suffix = "douyin.com" if plat == "douyin" else "tiktok.com"
        login_keys = _DOUYIN_LOGIN_KEYS if plat == "douyin" else _TIKTOK_LOGIN_KEYS

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                    ],
                )
                context = await browser.new_context(
                    viewport={"width": 1280, "height": 820},
                    locale="zh-CN" if plat == "douyin" else "en-US",
                    user_agent=_DESKTOP_UA,
                )
                page = await context.new_page()

                from urllib.parse import urlparse

                confirmed_by_api = asyncio.Event()
                captcha_triggered = asyncio.Event()
                seen_qr_hosts: set[str] = set()
                expired_qr_hosts: set[str] = set()
                qr_meta: dict[str, str] = {
                    "index_url": "",
                    "short_url": "",
                    "raw_b64": "",
                    "redirect_url": "",
                    "last_token": "",
                    "verify_reason": "",
                }

                async def _capture_tiktok_canvas() -> str:
                    try:
                        return await page.evaluate("""() => {
                            const cvs = [...document.querySelectorAll('canvas')];
                            for (const c of cvs) {
                                const r = c.getBoundingClientRect();
                                if (r.width >= 120 && r.height >= 120 && r.width <= 360 && Math.abs(r.width - r.height) < 30) {
                                    try {
                                        const ctx2 = c.getContext('2d');
                                        const px = ctx2.getImageData(0, 0, c.width, c.height).data;
                                        let dark = 0;
                                        for (let i = 0; i < px.length; i += 4) {
                                            if (px[i] < 100 && px[i + 3] > 100) dark++;
                                        }
                                        if (dark > 400) return c.toDataURL('image/png');
                                    } catch (e) {}
                                }
                            }
                            return '';
                        }""") or ""
                    except Exception:
                        return ""

                async def _on_response(resp) -> None:
                    u = resp.url
                    host = (urlparse(u).hostname or "").lower()
                    if plat == "tiktok" and "/shorten/" in u:
                        try:
                            payload = await resp.json()
                            arr = payload.get("data") or []
                            if isinstance(arr, list) and arr:
                                s_url = str((arr[0] or {}).get("short_url") or "").strip()
                                if s_url.startswith("http"):
                                    qr_meta["short_url"] = s_url
                                    rendered = _render_url_qr_data_uri(s_url)
                                    if rendered:
                                        sess.qr_image = rendered
                                        if sess.status in ("starting", "waiting_scan"):
                                            sess.status = "waiting_scan"
                                            sess.message = "请直接用手机「系统自带相机」扫描二维码 → 跳转 TikTok App 后点击确认登录"
                                        sess.qr_ready_event.set()
                                        logger.info(f"QR [tiktok] ready via official /shorten/ short_url (host={host}, has_t={'/t/' in s_url})")
                        except Exception:
                            pass
                    elif "get_qrcode" in u:
                        try:
                            payload = await resp.json()
                            d = payload.get("data") or {}
                            err_code = int(d.get("error_code") or 0)
                            if err_code in (1105, 1106, 1109, 10002) or str(d.get("captcha") or "").strip():
                                captcha_triggered.set()
                                return
                            qr_raw = str(d.get("qrcode") or "").strip()
                            qr_idx = str(d.get("qrcode_index_url") or "").strip()
                            tok = str(d.get("token") or "").strip()
                            exp_ts = float(d.get("expire_time") or 0)
                            if exp_ts > time.time() + 10:
                                sess.expire_at = max(sess.expire_at if sess.status == "scanned" else 0.0, min(time.time() + QR_SESSION_TTL_SEC, exp_ts))
                            expired_qr_hosts.clear()

                            if plat == "tiktok":
                                # IMPORTANT: Do NOT render `qrcode` or `qrcode_index_url` directly for TikTok!
                                # TikTok's web JS attaches a random `client_secret` + `app_type=m` and calls
                                # `https://www.tiktok.com/shorten/` to mint the `https://www.tiktok.com/t/...`
                                # Universal Link painted onto <canvas>. Without `client_secret`, tapping Confirm
                                # in TikTok App is silently rejected; without `/t/`, phone cameras show
                                # "Use TikTok to scan" instead of opening the app.
                                qr_meta["index_url"] = qr_idx
                                qr_meta["raw_b64"] = qr_raw
                                qr_meta["last_token"] = tok
                            elif qr_raw:
                                sess.qr_image = _ensure_data_uri(qr_raw)
                                if sess.status == "starting":
                                    sess.status = "waiting_scan"
                                    sess.message = "请打开手机「抖音 App」扫一扫确认登录"
                                sess.qr_ready_event.set()
                        except Exception:
                            pass
                    elif "check_qrconnect" in u:
                        try:
                            payload = await resp.json()
                            d = payload.get("data") or {}
                            if host:
                                seen_qr_hosts.add(host)
                            raw_st = d.get("status")
                            err_code = int(d.get("error_code") or 0)
                            desc_txt = str(d.get("description") or "").strip()
                            if str(raw_st or "").strip().lower() not in ("new", "1", "") or err_code != 0 or d.get("redirect_url") or d.get("client_secret"):
                                logger.info(
                                    f"QR [{plat}] check_qrconnect host={host} http={resp.status} "
                                    f"status={raw_st!r} err={err_code} desc={desc_txt[:80]!r} "
                                    f"has_redir={bool(d.get('redirect_url'))} has_secret={bool(d.get('client_secret'))} keys={sorted(d.keys())}"
                                )
                            # TikTok account SDK official error codes:
                            # 2135 = IDV_REQUIRED (2FA / cross-region new-device identity verification)
                            # 2022 = CAPTCHA_REQUIRED, 2032 = VERIFY_REQUIRED
                            if err_code in (1105, 1106, 1109, 2022, 2032, 2135, 10002) or str(d.get("captcha") or "").strip():
                                if not confirmed_by_api.is_set():
                                    if plat == "tiktok" and err_code == 2135:
                                        region_hint = f"（账号所在区 {host}）" if host else ""
                                        qr_meta["verify_reason"] = (
                                            f"TikTok 触发了二次身份验证 (IDV / 错误码 2135){region_hint}："
                                            "您在 App 点击确定后，TikTok 要求在浏览器内完成额外核验（如短信验证码或密码验证）。"
                                            "为保障账号安全，云端无痕浏览器不会代您收集密码或绕过 2FA 验证；"
                                            "请点击下方「打开 TikTok 网页版」在您本人浏览器完成登录，再复制 cURL (bash) 或 sessionid 粘贴导入。"
                                        )
                                    else:
                                        extra_desc = f"：{desc_txt}" if desc_txt else ""
                                        qr_meta["verify_reason"] = (
                                            f"{'抖音' if plat == 'douyin' else 'TikTok'} 触发了安全验证（错误码 {err_code}{extra_desc}），"
                                            "系统不会自动绕过验证；请改用下方「打开网页版 → 复制 cURL / sessionid 粘贴」导入。"
                                        )
                                    logger.warning(f"QR [{plat}] verification required err_code={err_code} host={host}")
                                    captcha_triggered.set()
                                return
                            st = _parse_qr_status(raw_st)
                            if st == "scanned" and sess.status in ("starting", "waiting_scan"):
                                sess.status = "scanned"
                                sess.expire_at = max(sess.expire_at, time.time() + 90.0)
                                sess.message = (
                                    "已扫码！请在手机「抖音 App」中点击确认登录..."
                                    if plat == "douyin"
                                    else "已扫码！请在手机「TikTok App」中点击「是 / 确认登录」..."
                                )
                            elif st == "confirmed":
                                redir = str(d.get("redirect_url") or d.get("next_url") or "").strip()
                                if redir and not qr_meta["redirect_url"]:
                                    qr_meta["redirect_url"] = redir
                                sess.expire_at = max(sess.expire_at, time.time() + 90.0)
                                sess.status = "scanned"
                                sess.message = "手机端已确认！正在完成跨区登录同步，请稍候..."
                                confirmed_by_api.set()
                            elif st == "expired" and sess.status not in ("confirmed", "cancelled") and not confirmed_by_api.is_set():
                                if host:
                                    expired_qr_hosts.add(host)
                                if plat != "tiktok" or (len(seen_qr_hosts) >= 2 and len(expired_qr_hosts) >= len(seen_qr_hosts)) or (len(seen_qr_hosts) <= 1 and time.time() >= sess.expire_at - 2):
                                    sess.status = "expired"
                                    sess.message = "二维码已过期，请点击「刷新二维码」重新生成"
                                    sess.cancel_event.set()
                            elif st == "cancelled" and sess.status not in ("confirmed",) and not confirmed_by_api.is_set():
                                sess.status = "cancelled"
                                sess.message = "已在手机端取消本次登录"
                                sess.cancel_event.set()
                        except Exception:
                            pass

                page.on("response", _on_response)

                if plat == "tiktok":
                    await page.goto("https://www.tiktok.com/login/qrcode", wait_until="domcontentloaded", timeout=22000)
                else:
                    await page.goto("https://creator.douyin.com/", wait_until="domcontentloaded", timeout=22000)

                # Wait briefly for QR API response or DOM fallback
                wait_deadline = time.time() + 16.0
                while time.time() < wait_deadline and not sess.qr_image and not sess.cancel_event.is_set():
                    if captcha_triggered.is_set():
                        break
                    # For Douyin creator page, ensure "扫码登录" tab is active if visible
                    if plat == "douyin":
                        try:
                            qr_img_src = await page.evaluate("""() => {
                                const imgs = [...document.querySelectorAll('img')];
                                for (const img of imgs) {
                                    const src = img.src || '';
                                    const r = img.getBoundingClientRect();
                                    if (src.startsWith('data:image/png;base64,') && r.width >= 120 && r.height >= 120 && r.width <= 360) {
                                        return src;
                                    }
                                }
                                return '';
                            }""")
                            if qr_img_src:
                                sess.qr_image = qr_img_src
                                sess.status = "waiting_scan"
                                sess.message = "请打开手机「抖音 App」扫一扫确认登录"
                                sess.qr_ready_event.set()
                                break
                        except Exception:
                            pass
                    else:
                        # TikTok: wait for /shorten/ listener or official painted <canvas> (both contain the /t/ link + client_secret!)
                        if not sess.qr_image:
                            canvas_data = await _capture_tiktok_canvas()
                            if canvas_data and len(canvas_data) > 500:
                                sess.qr_image = canvas_data
                                sess.status = "waiting_scan"
                                sess.message = "请直接用手机「系统自带相机」扫描二维码 → 跳转 TikTok App 后点击确认登录"
                                sess.qr_ready_event.set()
                                logger.info("QR [tiktok] ready via official painted <canvas>")
                                break
                    await asyncio.sleep(0.4)

                if captcha_triggered.is_set():
                    sess.status = "captcha"
                    sess.message = qr_meta.get("verify_reason") or (
                        f"{'抖音' if plat == 'douyin' else 'TikTok'} 触发了安全图形验证，系统不会自动绕过验证；"
                        "请改用下方「F12 复制 cURL 粘贴」方式手动导入 Cookie。"
                    )
                    sess.qr_ready_event.set()
                    return

                if not sess.qr_image and not sess.cancel_event.is_set():
                    sess.status = "error"
                    sess.message = (
                        f"未能获取到 {'抖音' if plat == 'douyin' else 'TikTok'} 二维码（可能网络波动或风控限制），"
                        "可点击「刷新二维码」重试或改用下方 cURL 粘贴。"
                    )
                    sess.qr_ready_event.set()
                    return

                sess.qr_ready_event.set()

                # Poll for scan confirmation & actual authenticated cookies until expire or cancel.
                # Note: Always call context.cookies() with NO URL filter so regional subdomains
                # (login-us.www.tiktok.com, login-eu.www.tiktok.com, web-sg.tiktok.com, webcast.tiktok.com)
                # are all captured; `_format_cookies_for_domain` strictly filters to `target_suffix`.
                redirect_followed = False
                confirm_started_at = 0.0

                while time.time() < sess.expire_at and not sess.cancel_event.is_set():
                    if captcha_triggered.is_set():
                        sess.status = "captcha"
                        sess.message = qr_meta.get("verify_reason") or (
                            f"{'抖音' if plat == 'douyin' else 'TikTok'} 扫码后触发二次安全验证，系统不绕过验证；"
                            "请改用下方 F12 cURL 粘贴方式导入。"
                        )
                        return

                    # Check visible CAPTCHA modal in DOM (never bypass!)
                    try:
                        has_vis_captcha = await page.evaluate("""() => {
                            const sels = [
                                '#captcha_container', '.captcha_verify_container',
                                '[class*="captcha-verify"]', '[id*="secsdk-captcha"]',
                                'iframe[src*="captcha"]'
                            ];
                            for (const sel of sels) {
                                const el = document.querySelector(sel);
                                if (el) {
                                    const r = el.getBoundingClientRect();
                                    const st = getComputedStyle(el);
                                    if (r.width >= 150 && r.height >= 150 && st.display !== 'none' && st.visibility !== 'hidden') {
                                        return true;
                                    }
                                }
                            }
                            return false;
                        }""")
                        if has_vis_captcha:
                            sess.status = "captcha"
                            sess.message = (
                                f"{'抖音' if plat == 'douyin' else 'TikTok'} 弹出了人机滑块/安全验证，系统不绕过验证；"
                                "请改用下方 F12 cURL 粘贴方式导入 Cookie。"
                            )
                            return
                    except Exception:
                        pass

                    raw_cookies = await context.cookies()
                    ck_str, ck_map = _format_cookies_for_domain(raw_cookies, target_suffix)
                    has_login = any(ck_map.get(k) for k in login_keys)

                    if confirmed_by_api.is_set() or has_login:
                        if confirm_started_at <= 0:
                            confirm_started_at = time.time()
                        sess.status = "scanned"
                        sess.message = "手机端已确认！正在同步完整登录态 Cookie（请勿关闭窗口）..."

                        # Let TikTok's own multi-region JS redirect settle first before forcing navigation
                        if plat == "tiktok" and not has_login:
                            elapsed_c = time.time() - confirm_started_at
                            if elapsed_c >= 3.5 and not redirect_followed and qr_meta["redirect_url"]:
                                redirect_followed = True
                                redir_u = qr_meta["redirect_url"]
                                try:
                                    logger.info(f"QR [tiktok] following redirect_url to complete SSO: {urlparse(redir_u).hostname}")
                                    await page.goto(redir_u, wait_until="domcontentloaded", timeout=18000)
                                    await asyncio.sleep(2.5)
                                except Exception as exc:
                                    logger.debug(f"TikTok redirect_url goto skipped: {exc}")
                            elif elapsed_c >= 9.0 and not redirect_followed:
                                redirect_followed = True
                                try:
                                    await page.goto("https://www.tiktok.com/", wait_until="domcontentloaded", timeout=15000)
                                    await asyncio.sleep(2.0)
                                except Exception:
                                    pass
                            else:
                                await asyncio.sleep(0.9)
                                continue

                        # Wait briefly for redirect & SSO cookie sync across subdomains
                        await asyncio.sleep(2.0)

                        if plat == "douyin":
                            # Visit live.douyin.com in same authenticated context so ttwid / s_v_web_id / live cookies are populated
                            try:
                                await page.goto("https://live.douyin.com/", wait_until="domcontentloaded", timeout=15000)
                                await asyncio.sleep(2.5)
                            except Exception as exc:
                                logger.debug(f"Douyin live warmup after QR login skipped: {exc}")
                        else:
                            # If tt-target-idc or webcast cookies aren't populated yet, touch tiktok.com/live once
                            raw_check = await context.cookies()
                            _, check_map = _format_cookies_for_domain(raw_check, target_suffix)
                            if not check_map.get("tt-target-idc") or not check_map.get("sessionid"):
                                try:
                                    await page.goto("https://www.tiktok.com/live", wait_until="domcontentloaded", timeout=15000)
                                    await asyncio.sleep(2.2)
                                except Exception as exc:
                                    logger.debug(f"TikTok live warmup after QR login skipped: {exc}")

                        final_cookies = await context.cookies()
                        final_str, final_map = _format_cookies_for_domain(final_cookies, target_suffix)
                        if not any(final_map.get(k) for k in login_keys):
                            await asyncio.sleep(2.0)
                            final_cookies = await context.cookies()
                            final_str, final_map = _format_cookies_for_domain(final_cookies, target_suffix)

                        if any(final_map.get(k) for k in login_keys):
                            logger.info(f"QR [{plat}] harvested {len(final_map)} cookies, keys={sorted(final_map.keys())}")
                            if plat == "douyin":
                                diag = await asyncio.to_thread(validate_cookie_string, final_str, False, False)
                            else:
                                diag = await asyncio.to_thread(validate_tiktok_cookie, final_str, True)
                            sess.account_name = str(diag.get("account_name") or "")
                            sess.cookie_count = len(final_map)
                            await on_success(plat, final_str, diag)
                            sess.status = "confirmed"
                            acct_part = f"（账号：{sess.account_name}）" if sess.account_name else ""
                            sess.message = (
                                f"✅ {'抖音' if plat == 'douyin' else 'TikTok'} 扫码登录成功{acct_part}！"
                                f"已自动保存 {len(final_map)} 个 Cookie 字段并热重载当前平台房间。"
                            )
                            return

                        # If confirmed by API for > 25s with still no session cookie, surface a clear explanation instead of silently hanging
                        if confirmed_by_api.is_set() and (time.time() - confirm_started_at) > 25.0:
                            logger.warning(f"QR [{plat}] confirmed but no session cookie arrived; url={page.url} keys={sorted(final_map.keys())}")
                            sess.status = "error"
                            sess.message = (
                                f"手机端已确认，但 {'抖音' if plat == 'douyin' else 'TikTok'} 未下发登录会话 Cookie"
                                "（可能触发了跨区风控或需二次验证）；请点击刷新重试，或改用下方 F12 复制 cURL 粘贴。"
                            )
                            return

                    await asyncio.sleep(1.0)

                if sess.status not in ("confirmed", "cancelled", "expired", "captcha", "error"):
                    sess.status = "expired"
                    sess.message = "二维码已超时失效，请点击「刷新二维码」重新生成"

        except asyncio.CancelledError:
            sess.status = "cancelled"
            sess.message = "扫码会话已取消"
        except Exception as exc:
            logger.warning(f"QR login [{plat}] error: {exc}")
            if sess.status not in ("confirmed", "cancelled", "captcha"):
                sess.status = "error"
                sess.message = f"扫码会话异常：{exc}"
        finally:
            sess.qr_ready_event.set()
            sess.done_event.set()
            try:
                if context is not None:
                    await context.close()
            except Exception:
                pass
            try:
                if browser is not None:
                    await browser.close()
            except Exception:
                pass
            if self._user_active.get(sess.user_id) == sess.session_id:
                self._user_active.pop(sess.user_id, None)
