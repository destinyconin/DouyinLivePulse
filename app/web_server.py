# -*- coding: utf-8 -*-
"""
Multi-Tenant HTTP + WebSocket server (aiohttp) for Douyin Live Pulse Web Edition.
Features:
- Invite-code user registration, PBKDF2-SHA256 login, HttpOnly DB sessions
- Per-user strictly isolated MultiRoomManager, config, Cookie, recordings folder & WebSocket push
- Background 24x7 scheduled monitoring & auto-recording (runs even when all browsers are closed)
- Membership tier quotas (normal: max 1 saved recording, pro: 10, vip/admin: unlimited)
- User recording management (list, online Range playback, download, delete)
- 7-day live room monitoring analytics (time-series, daily rollup, sessions & CSV export)
- Admin dashboard (user management, tier upgrades, enable/disable, password reset, invite codes)
"""

from __future__ import annotations

import asyncio
import csv
import ctypes
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    import ctypes.wintypes

from aiohttp import WSMsgType, web
from loguru import logger

from app import APP_TITLE, APP_VERSION
from app.cloud_auth import CloudAuthClient, DEFAULT_CLOUD_AUTH_URL
from app.database import TIER_CONFIG, Database
from app.live_engine import (
    DIRECT_PROXIES,
    DouyinAuth,
    MultiRoomManager,
    auto_fetch_guest_cookie,
    lookup_douyin_user_profile,
    normalize_cookie_input,
    validate_cookie_string,
)
from app.paths import detect_ffmpeg_binary, get_logs_dir, get_resource_path, get_writable_data_root, win32_reveal_file
from app.product_analyzer import analyze_product_link
from app.product_boards import (
    fetch_live_ecom_rooms_board,
    fetch_product_hot_and_sales_board,
    fetch_product_search_board,
    fetch_product_seeding_board,
    refresh_site_wide_product_boards,
)
from app.qr_login import QRLoginManager
from app.short_video import (
    analyze_creator_and_videos,
    analyze_short_video_deep,
    fetch_hot_search_board,
    fetch_hot_video_board,
    fetch_rising_combined_board,
)
from app.recorder import check_ffmpeg_status
from app.tenant_config import UserConfigManager
from app.tiktok_engine import validate_tiktok_cookie
from app.tools_manager import ToolsManager
from app.youtube_engine import normalize_youtube_cookie_input, validate_youtube_cookie

SESSION_COOKIE_NAME = "pulse_session"


def _safe_filename_part(val: Any, default: str = "room") -> str:
    s = re.sub(r"[^A-Za-z0-9_.\-]", "_", str(val or "").strip())
    s = s.strip("._")
    return (s[:64] if s else default)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def win32_set_topmost(title: str, enabled: bool) -> dict[str, Any]:
    if sys.platform != "win32":
        return {"ok": False, "error": "仅桌面端支持"}
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, title)
        if not hwnd:
            return {"ok": False, "error": "未找到主窗口句柄"}
        flags = 0x0001 | 0x0002 | 0x0010 | 0x4000
        insert_after = ctypes.wintypes.HWND(-1 if enabled else -2)
        ok = bool(user32.SetWindowPos(ctypes.wintypes.HWND(hwnd), insert_after, 0, 0, 0, 0, flags))
        return {"ok": ok, "on_top": bool(enabled)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


class UserTenant:
    """Strictly isolated runtime state (config, monitors, WS clients, event buffers) for one user."""

    def __init__(self, db: Database, user_id: int, desktop_mode: bool = False) -> None:
        self.db = db
        self.user_id = int(user_id)
        self.desktop_mode = bool(desktop_mode)
        self.config = UserConfigManager(db, self.user_id, desktop_mode=self.desktop_mode)
        self.ws_clients: dict[web.WebSocketResponse, str] = {}
        self.pending_by_room: dict[str, deque[dict[str, Any]]] = {}
        self.pending_lock = threading.Lock()
        self.rooms_dirty = False

        self.manager = MultiRoomManager(
            config=self.config,
            on_event=self._on_room_event,
            on_status=self._on_room_status,
            db=db,
            user_id=self.user_id,
        )

    def _on_room_event(self, live_id: str, ev: dict[str, Any]) -> None:
        with self.pending_lock:
            q = self.pending_by_room.get(live_id)
            if q is None:
                q = deque(maxlen=600)
                self.pending_by_room[live_id] = q
            q.append(ev)

    def _on_room_status(self, live_id: str, summary: dict[str, Any]) -> None:
        with self.pending_lock:
            self.rooms_dirty = True

    def stop_all(self) -> None:
        self.manager.stop_all()

    async def broadcast_json(self, message: dict[str, Any]) -> None:
        if not self.ws_clients:
            return
        text = json.dumps(message, ensure_ascii=False)
        dead: list[web.WebSocketResponse] = []
        for ws in list(self.ws_clients.keys()):
            try:
                await asyncio.wait_for(ws.send_str(text), timeout=3.0)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.ws_clients.pop(ws, None)


class LocalAppServer:
    """Multi-tenant aiohttp server coordinating isolated per-user monitors, DB, auth & UI."""

    def __init__(
        self,
        config: Any = None,
        port: int = 0,
        window_title: str = APP_TITLE,
        db: Database | None = None,
        desktop_mode: bool = False,
        cloud_auth_url: str | None = None,
    ) -> None:
        self.db = db or Database()
        self.port = port or _find_free_port()
        self.window_title = window_title
        self.desktop_mode = bool(desktop_mode)

        # Hybrid Desktop Mode: authenticate users & invite codes against VPS (`wuliao.xxbot.org`),
        # while keeping ALL monitoring, history, PK, recordings, Cookies, & tools strictly local!
        if cloud_auth_url is None:
            resolved_cloud_url = (
                os.environ.get("PULSE_CLOUD_AUTH_URL", DEFAULT_CLOUD_AUTH_URL).strip()
                if self.desktop_mode
                else ""
            )
        else:
            resolved_cloud_url = str(cloud_auth_url or "").strip()

        self.cloud_auth_url = resolved_cloud_url.rstrip("/")
        self.cloud_auth: CloudAuthClient | None = (
            CloudAuthClient(self.cloud_auth_url) if self.cloud_auth_url else None
        )
        self._active_desktop_user_id: int | None = None
        self._active_desktop_token: str = ""
        self._desktop_logout_hook: Any = None
        self._stop_lock = threading.Lock()
        self._stopped_once = False

        # Only bootstrap a local admin account when NOT delegating auth to cloud VPS
        self.bootstrap_info = None if self.cloud_auth is not None else self.db.ensure_default_admin()

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._runner: web.AppRunner | None = None
        self._started = threading.Event()
        self._stop_requested = threading.Event()

        self._tenants_lock = threading.RLock()
        self._tenants: dict[int, UserTenant] = {}
        self.qr_manager = QRLoginManager()
        self.tools_manager = ToolsManager(on_progress=self._on_tool_deploy_progress)
        self._site_ecom_scan_task: asyncio.Task[Any] | None = None

        # Restore background tenants on server boot ONLY when running authoritative server mode;
        # in cloud-auth desktop mode, restore user's rooms AFTER cloud account verification succeeds!
        if self.cloud_auth is None:
            self._restore_background_tenants()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def _restore_background_tenants(self) -> None:
        for uid in self.db.list_active_user_ids():
            cfg = self.db.get_user_config(uid)
            if cfg.get("saved_rooms"):
                self.get_tenant(uid)

    def get_tenant(self, user_id: int) -> UserTenant:
        uid = int(user_id)
        with self._tenants_lock:
            tenant = self._tenants.get(uid)
            if tenant is None:
                tenant = UserTenant(self.db, uid, desktop_mode=self.desktop_mode)
                self._tenants[uid] = tenant
            return tenant

    def _get_quota(self, user_id: int) -> dict[str, Any]:
        return self.db.get_user_recording_quota(user_id, unlimited_local=self.desktop_mode)

    def get_desktop_tenant(self) -> UserTenant | None:
        """Return the currently authenticated desktop UserTenant (never bypasses cloud auth!)."""
        if self.cloud_auth is not None:
            uid = self._active_desktop_user_id
            if uid is None:
                return None
            return self.get_tenant(uid)
        admin = self.db.get_primary_admin_user()
        if not admin:
            return None
        return self.get_tenant(admin["id"])

    def notify_cookie_event(self, payload: dict[str, Any]) -> None:
        """Broadcast a desktop WebView2 cookie capture status event to the local desktop tenant."""
        tenant = self.get_desktop_tenant()
        loop = self._loop
        if tenant is None or loop is None or not loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(
                tenant.broadcast_json({"kind": "cookie_event", "data": payload}),
                loop,
            )
        except Exception:
            pass

    def notify_config_updated(self, cfg: dict[str, Any]) -> None:
        """Broadcast updated config to desktop WebView2 clients."""
        tenant = self.get_desktop_tenant()
        loop = self._loop
        if tenant is None or loop is None or not loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(
                tenant.broadcast_json({"kind": "config", "data": cfg}),
                loop,
            )
        except Exception:
            pass

    async def teardown_tenant(self, user_id: int) -> None:
        uid = int(user_id)
        with self._tenants_lock:
            tenant = self._tenants.pop(uid, None)
        if tenant is None:
            return
        for ws in list(tenant.ws_clients.keys()):
            try:
                await ws.close()
            except Exception:
                pass
        tenant.ws_clients.clear()
        await asyncio.to_thread(tenant.stop_all)

    def start(self) -> str:
        self._started.clear()
        self._stop_requested.clear()
        self._thread = threading.Thread(target=self._run_loop, name="MultiTenantAppServer", daemon=True)
        self._thread.start()
        if not self._started.wait(timeout=15.0):
            raise RuntimeError("Web 服务启动超时")
        return self.url

    def set_on_desktop_logout_hook(self, hook: Any) -> None:
        self._desktop_logout_hook = hook

    def _run_desktop_logout_hook(self) -> None:
        hook = self._desktop_logout_hook
        if callable(hook):
            try:
                hook()
            except Exception:
                pass

    async def _revoke_desktop_session(self, expected_token: str = "", reason: str = "") -> None:
        """Unified revocation handler: clears active desktop identity, closes login window, broadcasts & tears down tenant."""
        if expected_token and self._active_desktop_token and self._active_desktop_token != expected_token:
            return
        uid_snap = self._active_desktop_user_id
        tok_snap = self._active_desktop_token
        self._active_desktop_user_id = None
        self._active_desktop_token = ""
        if self.cloud_auth is not None and tok_snap:
            self.cloud_auth.evict_token(tok_snap)
            self.cloud_auth.clear_saved_token(expected_token=tok_snap)
        self._run_desktop_logout_hook()
        if uid_snap is not None:
            try:
                await asyncio.to_thread(self.db.set_user_active_local, uid_snap, False)
            except Exception:
                pass
            with self._tenants_lock:
                t_rev = self._tenants.get(uid_snap)
            if t_rev is not None:
                await t_rev.broadcast_json({
                    "kind": "auth_revoked",
                    "error": reason or "账号登录态已失效或已被管理员停用，请重新登录",
                })
            await self.teardown_tenant(uid_snap)

    def stop(self) -> None:
        with self._stop_lock:
            if self._stopped_once:
                return
            self._stopped_once = True
        self._stop_requested.set()
        self._run_desktop_logout_hook()
        with self._tenants_lock:
            tenants = list(self._tenants.values())
        for t in tenants:
            try:
                t.stop_all()
            except Exception:
                pass
        loop = self._loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=4.0)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        def _ignore_reset(ev_loop, ctx):
            exc = ctx.get("exception")
            if isinstance(exc, ConnectionResetError):
                return
            ev_loop.default_exception_handler(ctx)

        loop.set_exception_handler(_ignore_reset)
        self._loop = loop
        try:
            loop.run_until_complete(self._start_aiohttp())
            broadcaster = loop.create_task(self._broadcast_loop())
            self._started.set()
            loop.run_forever()
            broadcaster.cancel()
            try:
                loop.run_until_complete(broadcaster)
            except asyncio.CancelledError:
                pass
            loop.run_until_complete(self._shutdown_aiohttp())
        except Exception as exc:
            logger.error(f"Web 服务线程异常: {exc}")
            self._started.set()
        finally:
            loop.close()

    @web.middleware
    async def _security_and_auth_middleware(self, request: web.Request, handler):
        # 1) Desktop CSWSH / CSRF / DNS-Rebinding defense on local loopback server
        if self.desktop_mode:
            allowed_hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}", "127.0.0.1", "localhost"}
            host_hdr = (request.host or "").strip().lower()
            if host_hdr and host_hdr not in allowed_hosts:
                return web.json_response({"ok": False, "error": "非法 Host 请求"}, status=403)
            origin = (request.headers.get("Origin") or "").strip().lower().rstrip("/")
            allowed_origins = {f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"}
            if request.path == "/ws":
                if not origin or origin not in allowed_origins:
                    return web.json_response({"ok": False, "error": "拒绝跨站 WebSocket 连接"}, status=403)
            elif request.method not in ("GET", "HEAD", "OPTIONS"):
                if origin and origin not in allowed_origins:
                    return web.json_response({"ok": False, "error": "拒绝跨站请求"}, status=403)
                if request.path.startswith("/api/") and (request.content_length or 0) > 0:
                    ct = (request.headers.get("Content-Type") or "").lower()
                    if "application/json" not in ct:
                        return web.json_response({"ok": False, "error": "仅接受 application/json 请求体"}, status=415)

        # 2) Non-blocking async cloud session resolution for all non-auth API/WS routes
        # (Strictly NO `.cloud_session` fallback here — prevents SameSite bypass!)
        if (
            self.cloud_auth is not None
            and (request.path.startswith("/api/") or request.path == "/ws")
            and request.path not in ("/api/auth/me", "/api/auth/login", "/api/auth/register", "/api/auth/logout")
        ):
            tok = self._extract_request_token(request, allow_saved_fallback=False)
            if tok:
                cached = self.cloud_auth.get_cached_user(tok)
                if cached is not None:
                    request["_cloud_user"] = cached
                    request["_cloud_token"] = tok
                else:
                    chk = await asyncio.to_thread(self.cloud_auth.verify_session, tok, False, True)
                    if chk.get("authenticated") and isinstance(chk.get("user"), dict):
                        user = await asyncio.to_thread(self._activate_cloud_user, chk["user"], tok)
                        request["_cloud_user"] = user
                        request["_cloud_token"] = tok
                    elif chk.get("revoked"):
                        await self._revoke_desktop_session(tok, "账号登录态已失效或已被管理员停用，请重新登录")

        return await handler(request)

    async def _start_aiohttp(self) -> None:
        app = web.Application(middlewares=[self._security_and_auth_middleware])

        # Public pages, PWA manifest & Auth
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/manifest.json", self._handle_manifest)
        app.router.add_get("/apple-touch-icon.png", self._handle_touch_icon)
        app.router.add_get("/api/auth/me", self._handle_auth_me)
        app.router.add_post("/api/auth/login", self._handle_auth_login)
        app.router.add_post("/api/auth/register", self._handle_auth_register)
        app.router.add_post("/api/auth/logout", self._handle_auth_logout)
        app.router.add_post("/api/auth/password", self._handle_auth_password)

        # Real-time WebSocket & User State
        app.router.add_get("/ws", self._handle_ws)
        app.router.add_get("/api/state", self._handle_state)

        # Multi-room management (strictly per-user isolated)
        app.router.add_get("/api/rooms", self._handle_list_rooms)
        app.router.add_post("/api/rooms/add", self._handle_add_room)
        app.router.add_post("/api/rooms/{live_id}/start", self._handle_room_start)
        app.router.add_post("/api/rooms/{live_id}/stop", self._handle_room_stop)
        app.router.add_post("/api/rooms/{live_id}/update", self._handle_room_update)
        app.router.add_get("/api/rooms/{live_id}/data_summary", self._handle_room_data_summary)
        app.router.add_post("/api/rooms/{live_id}/remove", self._handle_room_remove)
        app.router.add_delete("/api/rooms/{live_id}", self._handle_room_remove)
        app.router.add_post("/api/rooms/{live_id}/clear", self._handle_room_clear)
        app.router.add_post("/api/rooms/{live_id}/record/start", self._handle_record_start)
        app.router.add_post("/api/rooms/{live_id}/record/stop", self._handle_record_stop)
        app.router.add_get("/api/rooms/{live_id}/ranklist", self._handle_room_ranklist)
        app.router.add_get("/api/rooms/{live_id}/pk_history", self._handle_room_pk_history)
        app.router.add_get("/api/rooms/{live_id}/pk_battle/{battle_id}/detail", self._handle_room_pk_battle_detail)
        app.router.add_post("/api/rooms/{live_id}/pk_clear", self._handle_room_pk_clear)
        app.router.add_post("/api/rooms/{live_id}/pk_resolve_names", self._handle_room_pk_resolve_names)
        app.router.add_get("/api/pk_battles/{pk_id}/detail", self._handle_pk_battle_detail)
        app.router.add_get("/api/pk_battles/{pk_id}/export.csv", self._handle_pk_battle_detail_csv)
        app.router.add_delete("/api/pk_battles/{pk_id}", self._handle_pk_battle_delete)
        app.router.add_get("/api/pk/query", self._handle_pk_query)
        app.router.add_get("/api/pk/export.csv", self._handle_pk_query_export_csv)
        app.router.add_get("/api/rooms/{live_id}/export_pk.csv", self._handle_export_pk_csv)
        app.router.add_get("/api/rooms/{live_id}/ecom", self._handle_room_ecom)
        app.router.add_post("/api/rooms/{live_id}/ecom/{promotion_id}/price", self._handle_room_ecom_set_price)
        app.router.add_post("/api/rooms/{live_id}/ecom_clear", self._handle_room_ecom_clear)
        app.router.add_get("/api/rooms/{live_id}/export_ecom.csv", self._handle_export_ecom_csv)
        app.router.add_get("/api/img_proxy", self._handle_img_proxy)
        app.router.add_get("/api/rooms/{live_id}/analytics", self._handle_room_analytics)
        app.router.add_get("/api/rooms/{live_id}/export_analytics.csv", self._handle_export_analytics_csv)
        app.router.add_get("/api/rooms/{live_id}/export.csv", self._handle_export_csv)
        app.router.add_get("/api/rooms/{live_id}/export_ranklist.csv", self._handle_export_ranklist_csv)

        # Per-user config, switches, Cookie (Douyin & TikTok isolated), QR Login, FFmpeg
        app.router.add_post("/api/switches", self._handle_switches)
        app.router.add_post("/api/config", self._handle_config)
        app.router.add_post("/api/validate_cookie", self._handle_validate_cookie)
        app.router.add_post("/api/auto_guest_cookie", self._handle_auto_guest_cookie)
        app.router.add_post("/api/cookie/qr/start", self._handle_qr_start)
        app.router.add_get("/api/cookie/qr/status/{session_id}", self._handle_qr_status)
        app.router.add_post("/api/cookie/qr/cancel/{session_id}", self._handle_qr_cancel)
        app.router.add_get("/api/ffmpeg/check", self._handle_ffmpeg_check)
        app.router.add_get("/api/tools/status", self._handle_tools_status)
        app.router.add_post("/api/tools/deploy", self._handle_tools_deploy)
        app.router.add_get("/api/tools/jobs", self._handle_tools_jobs)
        app.router.add_post("/api/desktop/open_path", self._handle_desktop_open_path)
        app.router.add_get("/api/clipboard", self._handle_clipboard_read)
        app.router.add_post("/api/clipboard", self._handle_clipboard_write)

        # Per-user Recordings Management (list, quota, stream, download, delete)
        app.router.add_get("/api/recordings", self._handle_list_recordings)
        app.router.add_get("/api/recordings/", self._handle_list_recordings)
        app.router.add_get("/api/recordings/{rec_id}/download", self._handle_download_recording)
        app.router.add_get("/api/recordings/{rec_id}/stream", self._handle_stream_recording)
        app.router.add_post("/api/recordings/{rec_id}/clip", self._handle_recording_clip)
        app.router.add_get("/api/recordings/{rec_id}/direct_link", self._handle_recording_direct_link)
        app.router.add_get("/api/recordings/{rec_id}/highlights", self._handle_recording_highlights)
        app.router.add_delete("/api/recordings/{rec_id}", self._handle_delete_recording)

        # Short-Video & Audience Portrait Analytics + Real-Time Douyin Hot Boards
        app.router.add_post("/api/shortvideo/analyze_creator", self._handle_sv_analyze_creator)
        app.router.add_post("/api/shortvideo/analyze_video", self._handle_sv_analyze_video)
        app.router.add_get("/api/shortvideo/reports", self._handle_sv_list_reports)
        app.router.add_get("/api/shortvideo/reports/{report_id}", self._handle_sv_get_report)
        app.router.add_delete("/api/shortvideo/reports/{report_id}", self._handle_sv_delete_report)
        app.router.add_get("/api/boards/hot_search", self._handle_board_hot_search)
        app.router.add_get("/api/boards/hot_videos", self._handle_board_hot_videos)
        app.router.add_get("/api/boards/rising", self._handle_board_rising)

        # Product Link Analysis & Multi-Dimensional Product Rankings (商品榜单与商品分析)
        app.router.add_post("/api/product/analyze", self._handle_product_analyze)
        app.router.add_get("/api/product/reports", self._handle_product_list_reports)
        app.router.add_get("/api/product/reports/{report_id}", self._handle_sv_get_report)
        app.router.add_delete("/api/product/reports/{report_id}", self._handle_product_delete_report)
        app.router.add_get("/api/product_boards/hot_24h", self._handle_pboard_hot_or_sales)
        app.router.add_get("/api/product_boards/sales", self._handle_pboard_hot_or_sales)
        app.router.add_get("/api/product_boards/search", self._handle_pboard_search)
        app.router.add_get("/api/product_boards/live_ecom", self._handle_pboard_live_ecom)
        app.router.add_get("/api/product_boards/seeding", self._handle_pboard_seeding)
        app.router.add_get("/api/product_boards/export.csv", self._handle_pboard_export_csv)

        # 7-Day Monitoring History Analytics & Historical Room Management
        app.router.add_get("/api/history/rooms", self._handle_history_rooms)
        app.router.add_get("/api/history/rooms/{live_id}", self._handle_history_room_detail)
        app.router.add_delete("/api/history/rooms/{live_id}", self._handle_history_room_delete)
        app.router.add_delete("/api/history/sessions/{session_id}", self._handle_history_session_delete)
        app.router.add_get("/api/history/rooms/{live_id}/export.csv", self._handle_history_export_csv)
        app.router.add_delete("/api/recent_rooms/{live_id}", self._handle_recent_room_delete)
        app.router.add_delete("/api/recent_rooms", self._handle_recent_rooms_clear)

        # Admin Management (role == 'admin' strictly enforced)
        app.router.add_get("/api/admin/overview", self._handle_admin_overview)
        app.router.add_get("/api/admin/users", self._handle_admin_list_users)
        app.router.add_post("/api/admin/users/{user_id}/update", self._handle_admin_update_user)
        app.router.add_post("/api/admin/users/{user_id}/reset_password", self._handle_admin_reset_password)
        app.router.add_delete("/api/admin/users/{user_id}", self._handle_admin_delete_user)
        app.router.add_get("/api/admin/invites", self._handle_admin_list_invites)
        app.router.add_post("/api/admin/invites/create", self._handle_admin_create_invites)
        app.router.add_post("/api/admin/invites/{code_id}/toggle", self._handle_admin_toggle_invite)
        app.router.add_delete("/api/admin/invites/{code_id}", self._handle_admin_delete_invite)

        frontend_dir = get_resource_path("frontend")
        assets_dir = get_resource_path("assets")
        if frontend_dir.is_dir():
            app.router.add_static("/static", frontend_dir, show_index=False)
        if assets_dir.is_dir():
            app.router.add_static("/assets", assets_dir, show_index=False)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", self.port)
        await site.start()
        logger.info(f"Multi-tenant UI server listening at {self.url}")

    async def _shutdown_aiohttp(self) -> None:
        if self._site_ecom_scan_task and not self._site_ecom_scan_task.done():
            self._site_ecom_scan_task.cancel()
        try:
            await self.qr_manager.close_all()
        except Exception:
            pass
        with self._tenants_lock:
            tenants = list(self._tenants.values())
        for t in tenants:
            for ws in list(t.ws_clients.keys()):
                try:
                    await ws.close()
                except Exception:
                    pass
            t.ws_clients.clear()
        if self._runner:
            await self._runner.cleanup()

    async def _run_bg_site_ecom_scan(self) -> None:
        """Periodically refresh public Douyin site-wide product boards off the event loop."""
        try:
            if self.cloud_auth is not None:
                uid = self._active_desktop_user_id
                if uid is None:
                    return
                # Strictly use ONLY the currently logged-in desktop user's own Cookie (never steal another account's Cookie!)
                cfg = await asyncio.to_thread(self.db.get_user_config, uid)
                ck = str(cfg.get("cookie") or "").strip()
                cookie = ck if (ck and any(tok in ck for tok in ("sessionid=", "sessionid_ss=", "sid_tt="))) else ""
            else:
                cookie = await asyncio.to_thread(self.db.get_admin_douyin_cookie, self.desktop_mode)
            if not cookie:
                return
            await asyncio.to_thread(
                refresh_site_wide_product_boards,
                self.db,
                cookie,
                100,
                False,
                540.0,
            )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug(f"后台全站商品榜单采集异常: {exc}")

    async def _broadcast_loop(self) -> None:
        last_tick_ts = 0.0
        last_cleanup_ts = time.time()
        last_cloud_recheck_ts = time.time()
        # Trigger first site-wide catalog warm-up ~15s after boot (if empty/stale), then every 10 minutes
        last_site_ecom_ts = time.time() - 585.0
        while not self._stop_requested.is_set():
            await asyncio.sleep(0.25)
            try:
                now = time.time()
                # Periodically force-recheck active desktop cloud session against VPS every 60s
                # (enforces disable/delete/tier updates promptly, while tolerating transient VPS restarts!)
                if (
                    self.cloud_auth is not None
                    and self._active_desktop_token
                    and (now - last_cloud_recheck_ts) >= 60.0
                ):
                    last_cloud_recheck_ts = now
                    tok_snap = self._active_desktop_token
                    chk = await asyncio.to_thread(self.cloud_auth.verify_session, tok_snap, True, True)
                    # Guard against account switch race while verify_session was in flight
                    if self._active_desktop_token != tok_snap:
                        continue
                    if chk.get("revoked"):
                        logger.warning("云端账号登录态已失效或已被管理员停用，已自动停止本地监控并退回登录页")
                        await self._revoke_desktop_session(
                            tok_snap,
                            "账号登录态已失效或已被管理员停用，请重新登录",
                        )
                    elif chk.get("authenticated") and isinstance(chk.get("user"), dict):
                        await asyncio.to_thread(self.db.upsert_cloud_user_shadow, chk["user"])
                # Daily retention cleanup (keep 30 days of snapshots; 7 days of site_ecom_products)
                if now - last_cleanup_ts >= 6 * 3600:
                    last_cleanup_ts = now
                    try:
                        await asyncio.to_thread(self.db.cleanup_old_history, 30)
                    except Exception:
                        pass

                # Non-blocking background scan of official site-wide 带货总榜 TOP 100 every 10 minutes
                if now - last_site_ecom_ts >= 600.0:
                    last_site_ecom_ts = now
                    if self._site_ecom_scan_task is None or self._site_ecom_scan_task.done():
                        self._site_ecom_scan_task = asyncio.create_task(self._run_bg_site_ecom_scan())

                with self._tenants_lock:
                    tenants = list(self._tenants.values())

                do_tick = (now - last_tick_ts) >= 1.5
                if do_tick:
                    last_tick_ts = now

                for t in tenants:
                    if not t.ws_clients:
                        with t.pending_lock:
                            t.pending_by_room.clear()
                            t.rooms_dirty = False
                        # Even without browser clients, keep sampling trend in memory for active rooms
                        if do_tick:
                            await asyncio.to_thread(t.manager.sample_trends)
                        continue

                    drained: dict[str, list[dict[str, Any]]] = {}
                    status_dirty = False
                    with t.pending_lock:
                        for lid, q in list(t.pending_by_room.items()):
                            if not q:
                                continue
                            items = []
                            while q and len(items) < 50:
                                items.append(q.popleft())
                            if len(q) > 200:
                                while len(q) > 80:
                                    q.popleft()
                            if items:
                                drained[lid] = items
                        status_dirty = t.rooms_dirty
                        t.rooms_dirty = False

                    if drained:
                        dead: list[web.WebSocketResponse] = []
                        for ws, active_rid in list(t.ws_clients.items()):
                            batch = drained.get(active_rid)
                            if not batch:
                                continue
                            try:
                                await asyncio.wait_for(
                                    ws.send_str(json.dumps({"kind": "events", "room_id": active_rid, "data": batch}, ensure_ascii=False)),
                                    timeout=3.0,
                                )
                            except Exception:
                                dead.append(ws)
                        for ws in dead:
                            t.ws_clients.pop(ws, None)

                    if status_dirty or do_tick:
                        active_rids = {rid for rid in t.ws_clients.values() if rid}
                        def _collect_tick_data(mgr=t.manager, rids=active_rids):
                            mgr.sample_trends()
                            summs = mgr.get_all_summaries()
                            sc = {rid: mgr.get_room_state(rid) for rid in rids}
                            return summs, sc
                        summaries, state_cache = await asyncio.to_thread(_collect_tick_data)
                        dead = []
                        for ws, active_rid in list(t.ws_clients.items()):
                            payload = {
                                "kind": "tick",
                                "data": {
                                    "rooms": summaries,
                                    "active_room_id": active_rid,
                                    "active": state_cache.get(active_rid) if active_rid else None,
                                },
                            }
                            try:
                                await asyncio.wait_for(
                                    ws.send_str(json.dumps(payload, ensure_ascii=False)),
                                    timeout=3.0,
                                )
                            except Exception:
                                dead.append(ws)
                        for ws in dead:
                            t.ws_clients.pop(ws, None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"广播循环单次异常（已恢复继续）: {exc}")

    # ---------- Auth Helpers ----------

    def _extract_request_token(self, request: web.Request, allow_saved_fallback: bool = True) -> str:
        token = (request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
        if not token:
            auth_h = request.headers.get("Authorization", "")
            if auth_h.startswith("Bearer "):
                token = auth_h[7:].strip()
        if (
            not token
            and allow_saved_fallback
            and self.cloud_auth is not None
            and request.remote in ("127.0.0.1", "::1", "localhost")
        ):
            token = self.cloud_auth.load_saved_token()
        return token

    def _activate_cloud_user(self, cloud_user: dict[str, Any], token: str) -> dict[str, Any]:
        """Mirror verified VPS user into local SQLite shadow row & bind active desktop identity."""
        local_user = self.db.upsert_cloud_user_shadow(cloud_user)
        merged = dict(local_user)
        for k in ("username", "role", "tier", "tier_label", "tier_limits", "is_active", "created_at", "last_login_at"):
            if k in cloud_user:
                merged[k] = cloud_user[k]
        if self.desktop_mode:
            self._active_desktop_user_id = int(merged["id"])
            self._active_desktop_token = token
        return merged

    def _get_current_user(self, request: web.Request) -> dict[str, Any] | None:
        if self.cloud_auth is not None:
            # Resolved asynchronously in `_security_and_auth_middleware` (non-blocking O(1), no SameSite fallback!)
            pre = request.get("_cloud_user")
            if isinstance(pre, dict):
                return pre
            return None

        token = self._extract_request_token(request, allow_saved_fallback=False)
        if token:
            user = self.db.get_session_user(token)
            if user:
                return user
        # Standalone desktop mode without cloud auth (testing/offline fallback only)
        if self.desktop_mode and request.remote in ("127.0.0.1", "::1", "localhost"):
            return self.db.get_primary_admin_user()
        return None

    def _require_user(self, request: web.Request) -> tuple[dict[str, Any], UserTenant]:
        user = self._get_current_user(request)
        if not user:
            raise web.HTTPUnauthorized(
                text=json.dumps({"ok": False, "error": "请先登录账号", "auth_required": True}, ensure_ascii=False),
                content_type="application/json",
            )
        return user, self.get_tenant(user["id"])

    def _require_admin(self, request: web.Request) -> dict[str, Any]:
        user, _ = self._require_user(request)
        if user.get("role") != "admin":
            raise web.HTTPForbidden(
                text=json.dumps({"ok": False, "error": "需要管理员权限"}, ensure_ascii=False),
                content_type="application/json",
            )
        return user

    @staticmethod
    def _set_session_cookie(resp: web.Response, request: web.Request, token: str) -> None:
        is_https = request.headers.get("X-Forwarded-Proto", "").lower() == "https" or request.scheme == "https"
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            max_age=Database.SESSION_TTL_SEC,
            httponly=True,
            samesite="Lax",
            secure=is_https,
            path="/",
        )

    # ---------- Index & Auth Handlers ----------

    async def _handle_index(self, request: web.Request) -> web.StreamResponse:
        resp = web.FileResponse(get_resource_path("frontend", "index.html"))
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp

    async def _handle_manifest(self, request: web.Request) -> web.StreamResponse:
        p = get_resource_path("frontend", "manifest.json")
        if p.is_file():
            resp = web.FileResponse(p)
            resp.headers["Content-Type"] = "application/manifest+json; charset=utf-8"
            resp.headers["Cache-Control"] = "public, max-age=3600"
            return resp
        return web.json_response({"name": APP_TITLE, "short_name": "抖韵看板", "display": "standalone", "start_url": "/"})

    async def _handle_touch_icon(self, request: web.Request) -> web.StreamResponse:
        p = get_resource_path("assets", "icon.png")
        if p.is_file():
            resp = web.FileResponse(p)
            resp.headers["Cache-Control"] = "public, max-age=86400"
            return resp
        raise web.HTTPNotFound()

    async def _handle_auth_me(self, request: web.Request) -> web.Response:
        if self.cloud_auth is not None:
            token = self._extract_request_token(request, allow_saved_fallback=True)
            if not token:
                return web.json_response({
                    "ok": True,
                    "authenticated": False,
                    "desktop_mode": self.desktop_mode,
                    "cloud_auth": True,
                    "cloud_auth_url": self.cloud_auth_url,
                    "user": None,
                    "tiers": TIER_CONFIG,
                })
            chk = await asyncio.to_thread(self.cloud_auth.verify_session, token, True, False)
            if not chk.get("authenticated") or not isinstance(chk.get("user"), dict):
                if chk.get("revoked"):
                    await self._revoke_desktop_session(token, "账号登录态已失效或已被管理员停用，请重新登录")
                resp = web.json_response({
                    "ok": True,
                    "authenticated": False,
                    "desktop_mode": self.desktop_mode,
                    "cloud_auth": True,
                    "cloud_auth_url": self.cloud_auth_url,
                    "cloud_error": chk.get("network_error") or "",
                    "user": None,
                    "tiers": TIER_CONFIG,
                })
                if chk.get("revoked"):
                    resp.del_cookie(SESSION_COOKIE_NAME, path="/")
                return resp

            user = await asyncio.to_thread(self._activate_cloud_user, chk["user"], token)
            self.get_tenant(user["id"])
            quota = await asyncio.to_thread(self._get_quota, user["id"])
            resp = web.json_response({
                "ok": True,
                "authenticated": True,
                "desktop_mode": self.desktop_mode,
                "cloud_auth": True,
                "cloud_auth_url": self.cloud_auth_url,
                "user": user,
                "quota": quota,
                "tiers": chk.get("tiers") or TIER_CONFIG,
            })
            if request.cookies.get(SESSION_COOKIE_NAME) != token:
                self._set_session_cookie(resp, request, token)
            return resp

        user = self._get_current_user(request)
        if not user:
            return web.json_response({
                "ok": True,
                "authenticated": False,
                "desktop_mode": self.desktop_mode,
                "cloud_auth": False,
                "user": None,
                "tiers": TIER_CONFIG,
            })
        self.get_tenant(user["id"])
        quota = self._get_quota(user["id"])
        resp = web.json_response({
            "ok": True,
            "authenticated": True,
            "desktop_mode": self.desktop_mode,
            "cloud_auth": False,
            "user": user,
            "quota": quota,
            "tiers": TIER_CONFIG,
        })
        if self.desktop_mode and not request.cookies.get(SESSION_COOKIE_NAME):
            tok = self.db.create_session(user["id"])
            self._set_session_cookie(resp, request, tok)
        return resp

    async def _handle_auth_login(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")

        if self.cloud_auth is not None:
            prev_uid = self._active_desktop_user_id
            prev_tok = self._active_desktop_token
            status, data, token = await asyncio.to_thread(self.cloud_auth.login, username, password)
            if status != 200 or not data.get("ok") or not isinstance(data.get("user"), dict):
                return web.json_response(data, status=status if status >= 400 else 401)
            if prev_tok and prev_tok != token:
                self.cloud_auth.evict_token(prev_tok)
            user = await asyncio.to_thread(self._activate_cloud_user, data["user"], token)
            if prev_uid is not None and prev_uid != int(user["id"]):
                self._run_desktop_logout_hook()
                await self.teardown_tenant(prev_uid)
            self.get_tenant(user["id"])
            quota = await asyncio.to_thread(self._get_quota, user["id"])
            resp = web.json_response({
                "ok": True,
                "desktop_mode": self.desktop_mode,
                "cloud_auth": True,
                "user": user,
                "quota": quota,
            })
            self._set_session_cookie(resp, request, token)
            return resp

        try:
            user = await asyncio.to_thread(self.db.authenticate, username, password)
        except PermissionError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=403)
        if not user:
            return web.json_response({"ok": False, "error": "用户名或密码错误"}, status=401)
        token = self.db.create_session(user["id"])
        self.get_tenant(user["id"])
        quota = self._get_quota(user["id"])
        resp = web.json_response({"ok": True, "user": user, "quota": quota})
        self._set_session_cookie(resp, request, token)
        return resp

    async def _handle_auth_register(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        invite_code = str(body.get("invite_code") or "").strip()

        if self.cloud_auth is not None:
            prev_uid = self._active_desktop_user_id
            prev_tok = self._active_desktop_token
            status, data, token = await asyncio.to_thread(
                self.cloud_auth.register, username, password, invite_code
            )
            if status != 200 or not data.get("ok") or not isinstance(data.get("user"), dict):
                return web.json_response(data, status=status if status >= 400 else 400)
            if prev_tok and prev_tok != token:
                self.cloud_auth.evict_token(prev_tok)
            user = await asyncio.to_thread(self._activate_cloud_user, data["user"], token)
            if prev_uid is not None and prev_uid != int(user["id"]):
                self._run_desktop_logout_hook()
                await self.teardown_tenant(prev_uid)
            self.get_tenant(user["id"])
            quota = await asyncio.to_thread(self._get_quota, user["id"])
            resp = web.json_response({
                "ok": True,
                "desktop_mode": self.desktop_mode,
                "cloud_auth": True,
                "user": user,
                "quota": quota,
            })
            self._set_session_cookie(resp, request, token)
            return resp

        try:
            user = await asyncio.to_thread(self.db.register_with_invite, username, password, invite_code)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        token = self.db.create_session(user["id"])
        self.get_tenant(user["id"])
        quota = self._get_quota(user["id"])
        resp = web.json_response({"ok": True, "user": user, "quota": quota})
        self._set_session_cookie(resp, request, token)
        return resp

    async def _handle_auth_logout(self, request: web.Request) -> web.Response:
        if self.cloud_auth is not None:
            token = self._extract_request_token(request, allow_saved_fallback=True)
            uid_to_stop = self._active_desktop_user_id
            self._active_desktop_user_id = None
            self._active_desktop_token = ""
            self._run_desktop_logout_hook()
            await asyncio.to_thread(self.cloud_auth.logout, token)
            if uid_to_stop is not None:
                await self.teardown_tenant(uid_to_stop)
            resp = web.json_response({"ok": True})
            resp.del_cookie(SESSION_COOKIE_NAME, path="/")
            return resp

        token = request.cookies.get(SESSION_COOKIE_NAME) or ""
        if token:
            self.db.delete_session(token)
        resp = web.json_response({"ok": True})
        resp.del_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    async def _handle_auth_password(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if self.cloud_auth is not None:
            token = self._extract_request_token(request, allow_saved_fallback=False)
            status, data = await asyncio.to_thread(
                self.cloud_auth.change_password,
                token,
                str(body.get("old_password") or ""),
                str(body.get("new_password") or ""),
            )
            return web.json_response(data, status=status)
        try:
            await asyncio.to_thread(
                self.db.change_password,
                user["id"],
                str(body.get("old_password") or ""),
                str(body.get("new_password") or ""),
            )
            return web.json_response({"ok": True})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    # ---------- WebSocket & Room Handlers (Per-User Isolated) ----------

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        user = self._get_current_user(request)
        if not user:
            raise web.HTTPUnauthorized(text="Unauthorized")
        tenant = self.get_tenant(user["id"])
        ws = web.WebSocketResponse(heartbeat=25.0)
        await ws.prepare(request)
        req_rid = str(request.query.get("room_id") or "").strip()
        active_rid = (
            req_rid
            if (req_rid and tenant.manager.get_room(req_rid) is not None)
            else tenant.manager.get_first_room_id()
        )
        tenant.ws_clients[ws] = active_rid
        try:
            def _build_init():
                sess = tenant.manager.get_room(active_rid) if active_rid else None
                return {
                    "kind": "init",
                    "data": {
                        "app": {
                            "title": APP_TITLE,
                            "version": APP_VERSION,
                            "desktop_mode": self.desktop_mode,
                            "cloud_auth": self.cloud_auth is not None,
                            "cloud_auth_url": self.cloud_auth_url,
                        },
                        "user": user,
                        "quota": self._get_quota(user["id"]),
                        "config": tenant.config.public_snapshot(),
                        "rooms": tenant.manager.get_all_summaries(),
                        "active_room_id": active_rid,
                        "active": sess.get_state() if sess else None,
                        "history": sess.get_history(limit=150) if sess else [],
                    },
                }
            init_payload = await asyncio.to_thread(_build_init)
            await ws.send_str(json.dumps(init_payload, ensure_ascii=False))

            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    if msg.data == "ping":
                        await ws.send_str("pong")
                        continue
                    try:
                        cmd = json.loads(msg.data)
                    except Exception:
                        continue
                    if isinstance(cmd, dict) and cmd.get("action") == "select_room":
                        new_rid = str(cmd.get("room_id") or "").strip()
                        tenant.ws_clients[ws] = new_rid
                        def _load_selected(rid: str):
                            s = tenant.manager.get_room(rid) if rid else None
                            return (s.get_state() if s else None, s.get_history(limit=150) if s else [])
                        sel_state, sel_hist = await asyncio.to_thread(_load_selected, new_rid)
                        await ws.send_str(json.dumps({
                            "kind": "room_selected",
                            "data": {
                                "active_room_id": new_rid,
                                "active": sel_state,
                                "history": sel_hist,
                            },
                        }, ensure_ascii=False))
                elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        finally:
            tenant.ws_clients.pop(ws, None)
        return ws

    async def _handle_state(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        rid = str(request.query.get("room_id") or "").strip() or tenant.manager.get_first_room_id()
        sess = tenant.manager.get_room(rid) if rid else None
        return web.json_response({
            "ok": True,
            "app": {"title": APP_TITLE, "version": APP_VERSION},
            "user": user,
            "quota": self._get_quota(user["id"]),
            "config": tenant.config.public_snapshot(),
            "rooms": tenant.manager.get_all_summaries(),
            "active_room_id": rid,
            "active": sess.get_state() if sess else None,
        })

    async def _handle_list_rooms(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        return web.json_response({"ok": True, "rooms": tenant.manager.get_all_summaries()})

    async def _handle_add_room(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        raw_room = str(body.get("room") or body.get("live_id") or "").strip()
        auto_start = bool(body.get("auto_start", True))
        allowed_keys = (
            "alias", "schedule_enabled", "schedule_start", "schedule_end",
            "schedule_daily", "offline_stop_minutes", "auto_record",
            "record_quality", "record_format",
        ) + (("record_save_dir",) if self.desktop_mode else ())
        task_patch = {k: body[k] for k in allowed_keys if k in body}
        try:
            room_state = await asyncio.to_thread(tenant.manager.add_room, raw_room, task_patch, auto_start)
            return web.json_response({
                "ok": True,
                "room": room_state,
                "rooms": tenant.manager.get_all_summaries(),
            })
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_room_start(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        if not sess:
            return web.json_response({"ok": False, "error": f"未找到直播间 {lid}"}, status=404)
        st = await asyncio.to_thread(sess.start, True, False)
        return web.json_response({"ok": True, "room": st, "rooms": tenant.manager.get_all_summaries()})

    async def _handle_room_stop(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        if not sess:
            return web.json_response({"ok": False, "error": f"未找到直播间 {lid}"}, status=404)
        try:
            body = await request.json()
        except Exception:
            body = {}
        disarm = bool(body.get("disarm_schedule", True))
        st = await asyncio.to_thread(sess.stop, "已手动停止监控", "idle", disarm)
        return web.json_response({"ok": True, "room": st, "rooms": tenant.manager.get_all_summaries()})

    async def _handle_room_update(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        if not sess:
            return web.json_response({"ok": False, "error": f"未找到直播间 {lid}"}, status=404)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not self.desktop_mode and isinstance(body, dict):
            body.pop("record_save_dir", None)
        st = sess.update_task(body)
        return web.json_response({"ok": True, "room": st, "rooms": tenant.manager.get_all_summaries()})

    async def _handle_room_data_summary(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = str(request.match_info["live_id"] or "").strip()
        if not lid:
            return web.json_response({"ok": False, "error": "无效的房间号"}, status=400)
        summary = await asyncio.to_thread(self.db.get_room_data_summary, user["id"], lid)
        sess = tenant.manager.get_room(lid)
        saved_ids = {r.get("live_id") for r in tenant.config.get_saved_rooms()}
        rec_state = sess.recorder.status() if sess is not None else {}
        return web.json_response({
            "ok": True,
            "live_id": lid,
            "summary": summary,
            "is_saved": lid in saved_ids or sess is not None,
            "is_running": bool(sess is not None and sess._running),
            "is_recording": bool(rec_state.get("recording")),
        })

    async def _handle_room_remove(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = str(request.match_info["live_id"] or "").strip()
        if not lid:
            return web.json_response({"ok": False, "error": "无效的房间号"}, status=400)

        body: dict[str, Any] = {}
        try:
            if request.can_read_body:
                raw = await request.json()
                if isinstance(raw, dict):
                    body = raw
        except Exception:
            body = {}

        def _parse_bool(key: str, default: bool) -> bool:
            if key in body:
                v = body[key]
                if isinstance(v, bool):
                    return v
                return str(v).strip().lower() not in ("0", "false", "no", "")
            if key in request.query:
                return str(request.query.get(key) or "").strip().lower() not in ("0", "false", "no", "")
            return default

        delete_data = _parse_bool("delete_data", True)
        delete_recordings = _parse_bool("delete_recordings", False)

        removed = await asyncio.to_thread(tenant.manager.remove_room, lid, delete_data)
        with tenant.pending_lock:
            tenant.pending_by_room.pop(lid, None)

        deleted = {"sessions": 0, "snapshots": 0, "pk_battles": 0, "ecom_products": 0}
        removed_recent = False
        if delete_data:
            deleted = await asyncio.to_thread(self.db.delete_room_history, user["id"], lid, None)
            removed_recent = tenant.config.remove_recent_room(lid)

        deleted_recordings = {"recordings": 0, "freed_bytes": 0}
        if delete_recordings:
            deleted_recordings = await asyncio.to_thread(
                self.db.delete_room_recordings, user["id"], lid, self.desktop_mode
            )

        # Defensive guarantee: ensure saved_rooms never retains this room
        tenant.config.remove_saved_room(lid)

        rooms = tenant.manager.get_all_summaries()
        next_room_id = tenant.manager.get_first_room_id()
        cfg = tenant.config.public_snapshot()
        quota = await asyncio.to_thread(self._get_quota, user["id"])

        await tenant.broadcast_json({"kind": "config", "data": cfg})
        await tenant.broadcast_json({
            "kind": "rooms",
            "rooms": rooms,
            "removed_room_id": lid,
            "next_room_id": next_room_id,
        })

        return web.json_response({
            "ok": True,
            "removed": removed,
            "live_id": lid,
            "delete_data": delete_data,
            "delete_recordings": delete_recordings,
            "deleted": deleted,
            "deleted_recordings": deleted_recordings,
            "removed_recent": removed_recent,
            "rooms": rooms,
            "next_room_id": next_room_id,
            "config": cfg,
            "quota": quota,
        })

    async def _handle_room_clear(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        if sess:
            sess.clear_history()
        return web.json_response({"ok": True})

    async def _handle_record_start(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        if not sess:
            return web.json_response({"ok": False, "error": f"未找到直播间 {lid}"}, status=404)
        try:
            body = await request.json()
        except Exception:
            body = {}
        custom_save_dir = str(body.get("save_dir") or "").strip() if self.desktop_mode else ""
        res = await asyncio.to_thread(
            sess.start_recording,
            body.get("quality"),
            body.get("format"),
            custom_save_dir or None,
        )
        res["quota"] = self._get_quota(user["id"])
        return web.json_response(res, status=200 if res.get("ok") else 400)

    async def _handle_record_stop(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        if not sess:
            return web.json_response({"ok": False, "error": f"未找到直播间 {lid}"}, status=404)
        res = await asyncio.to_thread(sess.stop_recording)
        res["quota"] = self._get_quota(user["id"])
        return web.json_response(res)

    async def _handle_room_ranklist(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        if not sess:
            return web.json_response({"ok": False, "error": f"未找到直播间 {lid}"}, status=404)
        refresh = request.query.get("refresh", "0") in ("1", "true", "yes")
        data = await asyncio.to_thread(sess.refresh_ranklist) if refresh else sess.stats.get_full_ranklist()
        return web.json_response({"ok": True, "ranklist": data})

    async def _handle_room_pk_history(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        if sess:
            return web.json_response({"ok": True, "pk": sess.pk.snapshot()})
        matches = await asyncio.to_thread(self.db.get_room_pk_battles, user["id"], lid, 100)
        wins = sum(1 for m in matches if m.get("status") == "finished" and m.get("result") == "win")
        losses = sum(1 for m in matches if m.get("status") == "finished" and m.get("result") == "lose")
        draws = sum(1 for m in matches if m.get("status") == "finished" and m.get("result") == "draw")
        return web.json_response({
            "ok": True,
            "pk": {
                "active": None,
                "is_pk_active": False,
                "matches": matches,
                "total_matches": len(matches),
                "wins": wins,
                "losses": losses,
                "draws": draws,
            },
        })

    async def _handle_room_pk_clear(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        if sess:
            deleted = await asyncio.to_thread(sess.pk.clear_history)
            pk_snap = sess.pk.snapshot()
        else:
            deleted = await asyncio.to_thread(self.db.clear_room_pk_battles, user["id"], lid)
            pk_snap = {"active": None, "is_pk_active": False, "matches": [], "total_matches": 0, "wins": 0, "losses": 0, "draws": 0}
        return web.json_response({"ok": True, "deleted": deleted, "pk": pk_snap})

    async def _handle_pk_battle_detail(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        try:
            pk_id = int(request.match_info["pk_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的 PK 记录 ID"}, status=400)
        detail = await asyncio.to_thread(self.db.get_pk_battle_detail, user["id"], pk_id)
        if not detail:
            return web.json_response({"ok": False, "error": "未找到该场 PK 记录"}, status=404)
        # Prefer fresher live in-memory contributors if this battle is currently active
        b = detail["battle"]
        sess = tenant.manager.get_room(b["live_id"])
        if sess is not None and b.get("status") in ("active", "punish"):
            live_d = sess.pk.get_live_battle_detail(b["battle_id"])
            if live_d and live_d["total_contributors"] >= detail["total_contributors"]:
                live_d["battle"]["id"] = b["id"]
                detail = live_d
        return web.json_response({"ok": True, **detail})

    async def _handle_room_pk_battle_detail(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = str(request.match_info["live_id"] or "").strip()
        bid = str(request.match_info["battle_id"] or "").strip()
        sess = tenant.manager.get_room(lid)
        live_d = sess.pk.get_live_battle_detail(bid) if sess is not None else None
        db_d = await asyncio.to_thread(self.db.get_pk_battle_detail_by_battle_id, user["id"], lid, bid)
        if live_d and (not db_d or live_d["total_contributors"] >= db_d["total_contributors"]):
            if db_d and not live_d["battle"].get("id"):
                live_d["battle"]["id"] = db_d["battle"]["id"]
            return web.json_response({"ok": True, **live_d})
        if db_d:
            return web.json_response({"ok": True, **db_d})
        return web.json_response({"ok": False, "error": "未找到该场 PK 详情"}, status=404)

    async def _handle_pk_battle_detail_csv(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        try:
            pk_id = int(request.match_info["pk_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的 PK 记录 ID"}, status=400)
        detail = await asyncio.to_thread(self.db.get_pk_battle_detail, user["id"], pk_id)
        if not detail:
            return web.json_response({"ok": False, "error": "未找到该场 PK 记录"}, status=404)
        b = detail["battle"]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["阵营", "名次", "所属主播", "贡献观众", "观众UID", "财富等级", "本场PK上分", "占本方比(%)", "估算金额(元)", "礼物明细", "数据来源"])
        src_cn = {"ws_gift": "实时送礼全量", "pk_army": "官方PK军团", "merged": "双源融合"}
        for side_lbl, arr in (("我方", detail["self_contributors"]), ("对方", detail["opp_contributors"])):
            for c in arr:
                w.writerow([
                    side_lbl, c.get("rank", ""), c.get("anchor_name", ""),
                    c.get("nickname", ""), c.get("contributor_uid", ""), c.get("pay_level", 0),
                    c.get("score", 0), c.get("share_pct", 0.0), c.get("est_rmb", 0.0),
                    c.get("gifts_text", ""), src_cn.get(c.get("source", ""), c.get("source", "")),
                ])
        fname = f"pk_detail_{_safe_filename_part(b.get('anchor_name') or b.get('live_id'))}_{pk_id}.csv"
        return web.Response(
            body=("\ufeff" + buf.getvalue()).encode("utf-8"),
            content_type="text/csv",
            charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    async def _handle_pk_query(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        room = str(request.query.get("room") or "").strip()
        try:
            days = int(request.query.get("days") or 30)
        except ValueError:
            days = 30
        result = str(request.query.get("result") or "").strip()
        opponent = str(request.query.get("opponent") or "").strip()
        contributor = str(request.query.get("contributor") or "").strip()
        try:
            min_score = max(0, int(request.query.get("min_score") or 0))
        except ValueError:
            min_score = 0
        try:
            limit = max(1, min(500, int(request.query.get("limit") or 200)))
        except ValueError:
            limit = 200
        data = await asyncio.to_thread(
            self.db.query_pk_battles,
            user["id"],
            room,
            days,
            result,
            opponent,
            contributor,
            min_score,
            limit,
        )
        rooms = await asyncio.to_thread(self.db.get_user_all_history_rooms, user["id"], 30)
        pk_rooms = [
            {"live_id": r["live_id"], "anchor_name": r["anchor_name"], "pk_count": r.get("pk_count", 0)}
            for r in rooms
            if int(r.get("pk_count") or 0) > 0
        ]
        return web.json_response({"ok": True, **data, "rooms": pk_rooms})

    async def _handle_pk_query_export_csv(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        room = str(request.query.get("room") or "").strip()
        try:
            days = int(request.query.get("days") or 30)
        except ValueError:
            days = 30
        result = str(request.query.get("result") or "").strip()
        opponent = str(request.query.get("opponent") or "").strip()
        contributor = str(request.query.get("contributor") or "").strip()
        mode = str(request.query.get("mode") or "battles").strip()
        try:
            min_score = max(0, int(request.query.get("min_score") or 0))
        except ValueError:
            min_score = 0
        data = await asyncio.to_thread(
            self.db.query_pk_battles,
            user["id"], room, days, result, opponent, contributor, min_score, 500,
        )
        buf = io.StringIO()
        w = csv.writer(buf)
        if mode == "contributors":
            w.writerow(["名次", "阵营", "贡献观众", "财富等级", "累计PK上分", "估算金额(元)", "参与PK场次", "场均上分", "单场最高", "参战胜率(%)", "主要礼物", "最近出场"])
            for idx, c in enumerate(data.get("top_contributors") or [], 1):
                w.writerow([
                    idx, "我方" if c["team_side"] == "self" else "对方",
                    c["nickname"], c["pay_level"], c["total_score"], c["est_rmb"],
                    c["battle_count"], c["avg_score"], c["max_single_score"],
                    c["win_rate"], c["gifts_text"], c["last_battle_at"],
                ])
            fname = "pk_contributors_rank.csv"
        else:
            w.writerow(["开始时间", "结束时间", "模式", "我方阵容", "对手阵容", "我方PK值", "对手PK值", "分差", "结果", "我方Top3上分", "对手Top3上分"])
            res_cn = {"win": "胜", "lose": "负", "draw": "平", "live": "进行中"}
            for b in data.get("battles") or []:
                ts_str = " / ".join(f"{x['nickname']}:{x['score']}" for x in (b.get("top_self_contributors") or []))
                to_str = " / ".join(f"{x['nickname']}:{x['score']}" for x in (b.get("top_opp_contributors") or []))
                w.writerow([
                    b["started_at"], b["ended_at"], b["mode_label"],
                    b["self_team_label"], b["opponent_name"],
                    b["self_score"], b["opponent_score"], b["diff"],
                    res_cn.get(b["result"], b["result"]), ts_str, to_str,
                ])
            fname = "pk_battles_query.csv"
        return web.Response(
            body=("\ufeff" + buf.getvalue()).encode("utf-8"),
            content_type="text/csv",
            charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    async def _handle_pk_battle_delete(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        try:
            pk_id = int(request.match_info["pk_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的 PK 记录 ID"}, status=400)
        removed = await asyncio.to_thread(self.db.delete_pk_battle, user["id"], pk_id)
        if not removed:
            return web.json_response({"ok": False, "error": "未找到该 PK 记录"}, status=404)
        sess = tenant.manager.get_room(removed["live_id"])
        pk_snap = None
        if sess is not None:
            sess.pk.remove_match_by_battle_id(removed["battle_id"])
            pk_snap = sess.pk.snapshot()
        return web.json_response({"ok": True, "deleted": removed, "pk": pk_snap})

    async def _handle_room_pk_resolve_names(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = str(request.match_info["live_id"] or "").strip()
        use_proxy = bool(tenant.config.get_options().get("use_system_proxy", False))
        sess = tenant.manager.get_room(lid)

        def _do_resolve() -> int:
            rows = self.db.get_room_pk_battles(user["id"], lid, limit=200)
            resolved_cnt = 0
            for r in rows:
                parts = list(r.get("participants") or [])
                changed = False
                opp_names: list[str] = []
                for p in parts:
                    if not isinstance(p, dict) or p.get("is_self"):
                        continue
                    uid = str(p.get("uid") or "").strip()
                    nick = str(p.get("nickname") or "").strip()
                    if uid.isdigit() and (not nick or nick.startswith("主播#") or nick in ("未知对手", "等待识别对手")):
                        prof = lookup_douyin_user_profile(uid, use_system_proxy=use_proxy)
                        if prof.get("nickname"):
                            p["nickname"] = prof["nickname"]
                            if prof.get("display_id"):
                                p["display_id"] = prof["display_id"]
                            changed = True
                            if sess is not None:
                                sess.pk.register_anchor(uid=uid, nickname=prof["nickname"], display_id=prof.get("display_id", ""))
                    if p.get("nickname"):
                        opp_names.append(p["nickname"])
                # Also handle rows where participants was empty but opponent_id is numeric
                oid = str(r.get("opponent_id") or "").strip()
                cur_oname = str(r.get("opponent_name") or "").strip()
                new_oname = " / ".join(opp_names) if opp_names else cur_oname
                if not changed and oid.isdigit() and (not cur_oname or cur_oname.startswith("主播#") or cur_oname in ("未知对手", "等待识别对手")):
                    prof = lookup_douyin_user_profile(oid, use_system_proxy=use_proxy)
                    if prof.get("nickname"):
                        new_oname = prof["nickname"]
                        changed = True
                        if sess is not None:
                            sess.pk.register_anchor(uid=oid, nickname=prof["nickname"], display_id=prof.get("display_id", ""))
                if changed and new_oname:
                    self.db.update_pk_battle_resolved_names(user["id"], lid, r["battle_id"], new_oname, parts if parts else None)
                    resolved_cnt += 1
            return resolved_cnt

        cnt = await asyncio.to_thread(_do_resolve)
        pk_snap = sess.pk.snapshot() if sess is not None else {
            "active": None,
            "is_pk_active": False,
            "matches": self.db.get_room_pk_battles(user["id"], lid, limit=100),
        }
        return web.json_response({"ok": True, "resolved": cnt, "pk": pk_snap})

    async def _handle_export_pk_csv(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        matches = sess.pk.snapshot().get("matches", []) if sess else await asyncio.to_thread(self.db.get_room_pk_battles, user["id"], lid, 300)
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(["场次", "开始时间(北京时间)", "结束时间", "模式", "我方主播", "我方PK值", "对手主播", "对手PK值", "分差", "状态", "结果", "时长(秒)", "PK主题", "BattleID"])
        st_map = {"active": "PK进行中", "punish": "惩罚阶段", "finished": "已结束"}
        res_map = {"live": "进行中", "win": "胜", "lose": "负", "draw": "平"}
        for m in matches:
            writer.writerow([
                f"#{m.get('match_no', '')}",
                m.get("started_at", ""),
                m.get("ended_at", "") or ("进行中" if m.get("status") != "finished" else ""),
                m.get("mode_label", "1v1 PK"),
                m.get("anchor_name", ""),
                int(m.get("self_score") or 0),
                m.get("opponent_name", ""),
                int(m.get("opponent_score") or 0),
                int(m.get("diff") or 0),
                st_map.get(m.get("status", ""), m.get("status", "")),
                res_map.get(m.get("result", ""), m.get("result", "")),
                int(m.get("duration_sec") or 0),
                m.get("theme", ""),
                m.get("battle_id", ""),
            ])
        filename = f"douyin_pk_{_safe_filename_part(lid)}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        return web.Response(
            text=buf.getvalue(),
            headers={
                "Content-Type": "text/csv; charset=utf-8",
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    async def _handle_room_ecom(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        refresh = request.query.get("refresh", "0") in ("1", "true", "yes")
        sess = tenant.manager.get_room(lid)
        if sess:
            data = await asyncio.to_thread(sess.refresh_ecom_cart, True) if refresh else sess.ecom.snapshot()
            return web.json_response({"ok": True, "ecom": data})
        rows = await asyncio.to_thread(self.db.get_room_ecom_products, user["id"], lid, 150)
        return web.json_response({
            "ok": True,
            "ecom": {
                "has_cart": bool(rows),
                "cart_total": len(rows),
                "tracked_count": len(rows),
                "sold_out_count": sum(1 for x in rows if x.get("sold_out")),
                "need_login_cookie": False,
                "explaining": None,
                "session_sales_units": sum(int(x.get("session_sales_delta") or 0) for x in rows),
                "session_est_gmv": round(sum(float(x.get("session_gmv") or 0.0) for x in rows), 2),
                "observed_total_sales": sum(int(x.get("sales_total") or 0) for x in rows),
                "observed_total_gmv": round(sum(float(x.get("total_est_gmv") or 0.0) for x in rows), 2),
                "order_event_count": 0,
                "buy_intention_total": 0,
                "shelf_top_metrics": [],
                "last_sync_at": "",
                "products": rows,
            },
        })

    async def _handle_room_ecom_set_price(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = str(request.match_info.get("live_id") or "").strip()
        pid = str(request.match_info.get("promotion_id") or "").strip()
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            price = max(0.0, round(float(body.get("price") or 0.0), 2))
            reg_price = max(0.0, round(float(body.get("regular_price") or 0.0), 2))
        except (TypeError, ValueError):
            return web.json_response({"ok": False, "error": "价格格式无效，请输入有效数字"}, status=400)
        if price > 1_000_000 or reg_price > 1_000_000:
            return web.json_response({"ok": False, "error": "价格超出合理范围"}, status=400)

        sess = tenant.manager.get_room(lid)
        if sess and hasattr(sess, "ecom"):
            ok = await asyncio.to_thread(sess.ecom.set_manual_price, pid, price, reg_price)
            snap = sess.ecom.snapshot()
        else:
            ok = await asyncio.to_thread(self.db.update_ecom_product_price, user["id"], lid, pid, price, reg_price)
            snap = None
        if not ok:
            return web.json_response({"ok": False, "error": "未找到该商品记录"}, status=404)
        return web.json_response({"ok": True, "ecom": snap})

    async def _handle_img_proxy(self, request: web.Request) -> web.Response:
        """
        Safe CDN image proxy with on-the-fly HEIC/HEIF -> JPEG transcoding
        (needed because Douyin local-life groupon images like Starbucks are served as .heic,
        which Chrome/Edge/Firefox/Android cannot natively render).
        """
        from urllib.parse import urlparse
        import curl_cffi.requests as creq

        self._require_user(request)
        raw_url = str(request.query.get("url") or "").strip()
        if not raw_url:
            raise web.HTTPBadRequest(text="missing url")
        parsed = urlparse(raw_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise web.HTTPBadRequest(text="invalid url")
        host = parsed.hostname.lower().rstrip(".")
        allowed_suffixes = (
            "byteimg.com",
            "douyinpic.com",
            "ibytedtos.com",
            "snssdk.com",
            "bytegecko.com",
            "douyinstatic.com",
            "tiktokcdn.com",
            "tiktokcdn-us.com",
            "tiktokcdn-eu.com",
            "yt3.ggpht.com",
            "i.ytimg.com",
            "static-cdn.jtvnw.net",
        )
        if not any(host == sfx or host.endswith("." + sfx) for sfx in allowed_suffixes):
            raise web.HTTPForbidden(text="disallowed image host")

        cache = getattr(self, "_img_proxy_cache", None)
        if cache is None:
            cache = {}
            self._img_proxy_cache = cache

        now = time.time()
        hit = cache.get(raw_url)
        if hit and (now - hit[0]) < 1800:
            return web.Response(
                body=hit[1],
                content_type=hit[2],
                headers={"Cache-Control": "public, max-age=1800"},
            )

        def _fetch_and_convert(u: str) -> tuple[bytes, str] | None:
            try:
                with creq.Session(impersonate="chrome124") as s:
                    # Strictly disable redirects so allowlisted CDN hosts cannot redirect to private/arbitrary URLs
                    r = s.get(u, headers={"User-Agent": "Mozilla/5.0"}, allow_redirects=False, timeout=8)
                    if r.status_code != 200 or not r.content or len(r.content) > 4 * 1024 * 1024:
                        return None
                    data = r.content
                    ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
                is_heic = (
                    "heic" in ct
                    or "heif" in ct
                    or ".heic" in u.lower()
                    or ".heif" in u.lower()
                    or (len(data) > 12 and data[4:8] == b"ftyp" and any(tag in data[8:24] for tag in (b"heic", b"heix", b"mif1", b"msf1", b"hevc")))
                )
                if is_heic:
                    try:
                        import pillow_heif
                        from PIL import Image
                        pillow_heif.register_heif_opener()
                        with Image.open(io.BytesIO(data)) as im:
                            out = io.BytesIO()
                            im.convert("RGB").save(out, format="JPEG", quality=86, optimize=True)
                            return out.getvalue(), "image/jpeg"
                    except Exception as exc:
                        logger.debug(f"HEIC decode failed for {u[:80]}: {exc}")
                        return None
                if not ct.startswith("image/"):
                    ct = "image/jpeg"
                return data, ct
            except Exception:
                return None

        res = await asyncio.to_thread(_fetch_and_convert, raw_url)
        if not res:
            raise web.HTTPNotFound(text="image unavailable")
        body_bytes, content_type = res
        if len(cache) >= 256:
            # Evict oldest 64 entries
            oldest = sorted(cache.items(), key=lambda kv: kv[1][0])[:64]
            for k, _ in oldest:
                cache.pop(k, None)
        cache[raw_url] = (now, body_bytes, content_type)
        return web.Response(
            body=body_bytes,
            content_type=content_type,
            headers={"Cache-Control": "public, max-age=1800"},
        )

    async def _handle_room_ecom_clear(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        if sess:
            deleted = await asyncio.to_thread(sess.ecom.clear_history)
            snap = sess.ecom.snapshot()
        else:
            deleted = await asyncio.to_thread(self.db.clear_room_ecom_products, user["id"], lid)
            snap = {"has_cart": False, "cart_total": 0, "tracked_count": 0, "sold_out_count": 0, "products": [], "session_sales_units": 0, "session_est_gmv": 0.0, "observed_total_sales": 0, "observed_total_gmv": 0.0}
        return web.json_response({"ok": True, "deleted": deleted, "ecom": snap})

    async def _handle_export_ecom_csv(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        products = sess.ecom.snapshot().get("products", []) if sess else await asyncio.to_thread(self.db.get_room_ecom_products, user["id"], lid, 300)
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(["橱窗序号", "商品标题", "核心卖点", "售价(元)", "原价(元)", "状态", "累计已售(件)", "本场新增销量(件)", "本场估算GMV(元)", "累计估算GMV(元)", "购买意向", "讲解次数", "最近更新", "商品PromotionID"])
        for p in products:
            st_lbl = "讲解中" if p.get("is_explaining") else ("已售罄" if p.get("sold_out") else "在售")
            writer.writerow([
                p.get("index", 0) or "-",
                p.get("title", ""),
                p.get("elastic_title", ""),
                f"{float(p.get('price') or 0):.2f}",
                f"{float(p.get('regular_price') or 0):.2f}",
                st_lbl,
                int(p.get("sales_total") or 0),
                int(p.get("session_sales_delta") or 0),
                f"{float(p.get('session_gmv') or 0):.2f}",
                f"{float(p.get('total_est_gmv') or 0):.2f}",
                int(p.get("buy_intention") or 0),
                int(p.get("explain_count") or 0),
                p.get("updated_at", ""),
                p.get("promotion_id", ""),
            ])
        filename = f"douyin_ecom_{_safe_filename_part(lid)}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        return web.Response(
            text=buf.getvalue(),
            headers={
                "Content-Type": "text/csv; charset=utf-8",
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    async def _handle_switches(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        patch: dict[str, Any] = {}
        if isinstance(body.get("switches"), dict):
            patch["switches"] = body["switches"]
        if isinstance(body.get("options"), dict):
            patch["options"] = body["options"]
        cfg = tenant.config.update(patch)
        await tenant.broadcast_json({"kind": "config", "data": cfg})
        return web.json_response({"ok": True, "config": cfg})

    async def _handle_config(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        cookie_diag = None
        tiktok_cookie_diag = None
        youtube_cookie_diag = None

        if "cookie" in body:
            raw_dy = str(body.get("cookie") or "")
            if raw_dy.strip():
                cookie_diag = validate_cookie_string(raw_dy, test_network=False)
                if cookie_diag.get("wrong_platform"):
                    return web.json_response(
                        {"ok": False, "error": cookie_diag.get("message") or "平台不匹配：请切换到对应标签页保存", "cookie_diag": cookie_diag},
                        status=400,
                    )
                norm_dy = cookie_diag.get("normalized_cookie") or normalize_cookie_input(raw_dy)
                if not norm_dy:
                    return web.json_response(
                        {"ok": False, "error": cookie_diag.get("message") or "未能从粘贴内容中提取到有效的抖音 Cookie", "cookie_diag": cookie_diag},
                        status=400,
                    )
                body["cookie"] = norm_dy
            else:
                body["cookie"] = ""
                cookie_diag = {"ok": True, "has_login": False, "token_count": 0, "message": "已清空抖音 Cookie"}

        if "tiktok_cookie" in body:
            raw_tt = str(body.get("tiktok_cookie") or "")
            if raw_tt.strip():
                tiktok_cookie_diag = validate_tiktok_cookie(raw_tt, test_network=False)
                if tiktok_cookie_diag.get("wrong_platform"):
                    return web.json_response(
                        {"ok": False, "error": tiktok_cookie_diag.get("message") or "平台不匹配：请切换到对应标签页保存", "tiktok_cookie_diag": tiktok_cookie_diag},
                        status=400,
                    )
                norm_tt = tiktok_cookie_diag.get("normalized_cookie") or normalize_cookie_input(raw_tt)
                if not norm_tt:
                    return web.json_response(
                        {"ok": False, "error": tiktok_cookie_diag.get("message") or "未能从粘贴内容中提取到有效的 TikTok Cookie", "tiktok_cookie_diag": tiktok_cookie_diag},
                        status=400,
                    )
                body["tiktok_cookie"] = norm_tt
            else:
                body["tiktok_cookie"] = ""
                tiktok_cookie_diag = {"ok": True, "has_login": False, "token_count": 0, "message": "已清空 TikTok Cookie"}

        if "youtube_cookie" in body:
            raw_yt = str(body.get("youtube_cookie") or "")
            if raw_yt.strip():
                youtube_cookie_diag = validate_youtube_cookie(raw_yt, test_network=False)
                if youtube_cookie_diag.get("wrong_platform"):
                    return web.json_response(
                        {"ok": False, "error": youtube_cookie_diag.get("message") or "平台不匹配：请切换到对应标签页保存", "youtube_cookie_diag": youtube_cookie_diag},
                        status=400,
                    )
                norm_yt = youtube_cookie_diag.get("normalized_cookie") or normalize_youtube_cookie_input(raw_yt)
                if not norm_yt:
                    return web.json_response(
                        {"ok": False, "error": youtube_cookie_diag.get("message") or "未能从粘贴内容中提取到有效的 YouTube Cookie", "youtube_cookie_diag": youtube_cookie_diag},
                        status=400,
                    )
                body["youtube_cookie"] = norm_yt
            else:
                body["youtube_cookie"] = ""
                youtube_cookie_diag = {"ok": True, "has_login": False, "token_count": 0, "message": "已清空 YouTube Cookie"}

        try:
            cfg = tenant.config.update(body)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        if "cookie" in body:
            tenant.manager.reload_cookie(cfg.get("cookie") or "")
        if "tiktok_cookie" in body:
            tenant.manager.reload_tiktok_cookie(cfg.get("tiktok_cookie") or "")
        if "youtube_cookie" in body:
            tenant.manager.reload_youtube_cookie(cfg.get("youtube_cookie") or "")
        await tenant.broadcast_json({"kind": "config", "data": cfg})
        return web.json_response({
            "ok": True,
            "config": cfg,
            "cookie_diag": cookie_diag,
            "tiktok_cookie_diag": tiktok_cookie_diag,
            "youtube_cookie_diag": youtube_cookie_diag,
        })

    async def _handle_validate_cookie(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        platform = str(body.get("platform") or "douyin").strip().lower()
        test_network = bool(body.get("test_network", True))
        use_proxy = bool(tenant.config.get_options().get("use_system_proxy", False))
        if platform == "tiktok":
            cookie_str = str(body.get("cookie") if body.get("cookie") is not None else tenant.config.get_tiktok_cookie())
            result = await asyncio.to_thread(validate_tiktok_cookie, cookie_str, test_network)
            return web.json_response({"ok": True, "platform": "tiktok", "result": result})
        if platform == "youtube":
            cookie_str = str(body.get("cookie") if body.get("cookie") is not None else tenant.config.get_youtube_cookie())
            result = await asyncio.to_thread(validate_youtube_cookie, cookie_str, test_network, use_proxy)
            return web.json_response({"ok": True, "platform": "youtube", "result": result})

        cookie_str = str(body.get("cookie") if body.get("cookie") is not None else tenant.config.get_cookie())
        result = await asyncio.to_thread(validate_cookie_string, cookie_str, test_network, use_proxy)
        return web.json_response({"ok": True, "platform": "douyin", "result": result})

    async def _handle_qr_start(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        platform = str(body.get("platform") or "douyin").strip().lower()
        if platform not in ("douyin", "tiktok"):
            return web.json_response({"ok": False, "error": "平台参数无效（仅支持 douyin / tiktok）"}, status=400)

        async def _on_qr_success(plat: str, cookie_str: str, _diag: dict[str, Any]) -> None:
            if plat == "douyin":
                cfg = tenant.config.update({"cookie": cookie_str})
                tenant.manager.reload_cookie(cookie_str)
            else:
                cfg = tenant.config.update({"tiktok_cookie": cookie_str})
                tenant.manager.reload_tiktok_cookie(cookie_str)
            await tenant.broadcast_json({"kind": "config", "data": cfg})

        try:
            snap = await self.qr_manager.start_session(user["id"], platform, _on_qr_success)
            return web.json_response({"ok": True, "session": snap})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def _handle_qr_status(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        sid = str(request.match_info.get("session_id") or "").strip()
        snap = await self.qr_manager.get_status(user["id"], sid)
        if not snap:
            return web.json_response({"ok": False, "error": "扫码会话不存在或已过期"}, status=404)
        payload: dict[str, Any] = {"ok": True, "session": snap}
        if snap.get("status") == "confirmed":
            payload["config"] = tenant.config.public_snapshot()
        return web.json_response(payload)

    async def _handle_qr_cancel(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        sid = str(request.match_info.get("session_id") or "").strip()
        cancelled = await self.qr_manager.cancel_session(user["id"], sid)
        return web.json_response({"ok": True, "cancelled": cancelled})

    async def _handle_auto_guest_cookie(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        use_proxy = bool(tenant.config.get_options().get("use_system_proxy", False))
        try:
            res = await asyncio.to_thread(auto_fetch_guest_cookie, use_proxy)
            ck = res.get("cookie") or ""
            if ck:
                cfg = tenant.config.update({"cookie": ck})
                tenant.manager.reload_cookie(ck)
                await tenant.broadcast_json({"kind": "config", "data": cfg})
            else:
                cfg = tenant.config.public_snapshot()
            return web.json_response({"ok": True, "result": res, "config": cfg})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    def _on_tool_deploy_progress(self, job: dict[str, Any]) -> None:
        """Broadcast live one-click tool deployment progress to connected UI clients."""
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        with self._tenants_lock:
            tenants = list(self._tenants.values())
        for t in tenants:
            if not t.ws_clients:
                continue
            try:
                asyncio.run_coroutine_threadsafe(
                    t.broadcast_json({"kind": "tool_progress", "data": job}),
                    loop,
                )
                if job.get("done") and job.get("ok"):
                    asyncio.run_coroutine_threadsafe(
                        t.broadcast_json({"kind": "config", "data": t.config.public_snapshot()}),
                        loop,
                    )
            except Exception:
                pass

    async def _handle_ffmpeg_check(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        ff_pref = tenant.config.get_recorder_config().get("ffmpeg_path", "") if self.desktop_mode else ""
        info = await asyncio.to_thread(check_ffmpeg_status, ff_pref)
        return web.json_response({"ok": True, "ffmpeg": info})

    async def _handle_tools_status(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        ff_pref = tenant.config.get_recorder_config().get("ffmpeg_path", "") if self.desktop_mode else ""
        status = await asyncio.to_thread(self.tools_manager.get_status, self.desktop_mode, ff_pref)
        return web.json_response({"ok": True, **status})

    async def _handle_tools_deploy(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        if not self.desktop_mode and user.get("role") != "admin":
            return web.json_response({"ok": False, "error": "云端多租户模式下仅管理员可部署服务器组件"}, status=403)
        try:
            body = await request.json()
        except Exception:
            body = {}
        tool_id = str(body.get("tool") or "").strip()
        if not tool_id:
            return web.json_response({"ok": False, "error": "请指定需要部署的工具 ID"}, status=400)
        ff_pref = tenant.config.get_recorder_config().get("ffmpeg_path", "") if self.desktop_mode else ""
        res = await asyncio.to_thread(self.tools_manager.start_deploy, tool_id, self.desktop_mode, ff_pref)
        return web.json_response(res, status=200 if res.get("ok") else 400)

    async def _handle_tools_jobs(self, request: web.Request) -> web.Response:
        self._require_user(request)
        jobs = self.tools_manager.get_jobs_snapshot()
        return web.json_response({"ok": True, "jobs": jobs})

    async def _handle_clipboard_read(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": False, "error": "browser_clipboard"})

    async def _handle_clipboard_write(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": False, "error": "browser_clipboard"})

    async def _handle_desktop_open_path(self, request: web.Request) -> web.Response:
        """Desktop-only local OS shell helper (open recording folder, reveal file in Explorer, open in default media player)."""
        if not self.desktop_mode or request.remote not in ("127.0.0.1", "::1", "localhost"):
            return web.json_response({"ok": False, "error": "仅本地桌面端支持打开本机文件"}, status=403)
        user, tenant = self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = str(body.get("action") or "").strip()

        def _open_folder_os(folder: Path) -> None:
            folder.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(folder))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])

        def _reveal_file_os(f: Path) -> None:
            win32_reveal_file(f)

        def _play_file_os(f: Path) -> None:
            if sys.platform == "win32":
                os.startfile(str(f))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(f)])
            else:
                subprocess.Popen(["xdg-open", str(f)])

        try:
            if action == "open_recordings_dir":
                sd = Path(tenant.config.get_recorder_config().get("save_dir") or "").resolve()
                await asyncio.to_thread(_open_folder_os, sd)
                return web.json_response({"ok": True, "path": str(sd)})
            if action == "open_data_dir":
                dd = (
                    get_logs_dir().resolve()
                    if (self.cloud_auth is not None and user.get("role") != "admin")
                    else get_writable_data_root().resolve()
                )
                await asyncio.to_thread(_open_folder_os, dd)
                return web.json_response({"ok": True, "path": str(dd)})
            if action in ("reveal_recording", "play_recording"):
                rec_id = str(body.get("rec_id") or "").strip()
                _, target = self._resolve_user_recording_file(user["id"], rec_id)
                if action == "reveal_recording":
                    await asyncio.to_thread(_reveal_file_os, target)
                else:
                    await asyncio.to_thread(_play_file_os, target)
                return web.json_response({"ok": True, "path": str(target)})
            if action in ("reveal_clip", "play_clip"):
                raw_fp = str(body.get("file_path") or "").strip()
                if not raw_fp or raw_fp.startswith("\\\\") or raw_fp.startswith("//"):
                    return web.json_response({"ok": False, "error": "无效的文件路径"}, status=400)
                fp = Path(raw_fp).resolve()
                if not fp.is_file() or fp.suffix.lower() not in (".mp4", ".ts", ".flv", ".mkv"):
                    return web.json_response({"ok": False, "error": "切片文件不存在"}, status=404)
                allowed_dirs = set(await asyncio.to_thread(self.db.list_user_recording_dirs, user["id"]))
                sd_str = str(tenant.config.get_recorder_config().get("save_dir") or "").strip()
                if sd_str:
                    allowed_dirs.add(Path(sd_str).resolve())
                if not any(fp.parent == d or d in fp.parents for d in allowed_dirs):
                    return web.json_response({"ok": False, "error": "拒绝访问非当前账号录制目录中的文件"}, status=403)
                if action == "play_clip":
                    await asyncio.to_thread(_play_file_os, fp)
                else:
                    await asyncio.to_thread(_reveal_file_os, fp)
                return web.json_response({"ok": True, "path": str(fp)})
            return web.json_response({"ok": False, "error": f"不支持的操作: {action}"}, status=400)
        except web.HTTPException:
            raise
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    # ---------- User Recordings Management ----------

    async def _handle_list_recordings(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        items = await asyncio.to_thread(
            self.db.sync_user_recordings, user["id"], self.desktop_mode, self.desktop_mode
        )
        quota = await asyncio.to_thread(self._get_quota, user["id"])
        payload: dict[str, Any] = {
            "ok": True,
            "recordings": items,
            "quota": quota,
            "desktop_mode": self.desktop_mode,
        }
        if self.desktop_mode:
            rec_snap = tenant.config.public_snapshot().get("recorder") or {}
            payload["storage"] = {
                "save_dir": rec_snap.get("save_dir", ""),
                "disk_free_gb": rec_snap.get("disk_free_gb", 0.0),
                "disk_total_gb": rec_snap.get("disk_total_gb", 0.0),
                "ask_dir_before_record": bool(rec_snap.get("ask_dir_before_record", False)),
            }
        return web.json_response(payload)

    def _resolve_user_recording_file(self, user_id: int, rec_id_str: str) -> tuple[dict[str, Any], Path]:
        try:
            rec_id = int(rec_id_str)
        except ValueError:
            raise web.HTTPBadRequest(text="无效的录制 ID")
        row = self.db.get_user_recording_row(user_id, rec_id)
        if not row:
            raise web.HTTPNotFound(text="录制文件不存在或无权访问")
        target = Path(row["file_path"]).resolve()
        if not target.is_file() and row.get("status") == "recording":
            staging = target.with_suffix(".recording.ts")
            if staging.is_file():
                target = staging
        if not target.is_file():
            raise web.HTTPNotFound(text="磁盘文件已不存在（若保存在外接硬盘，请检查硬盘是否已连接）")
        if self.desktop_mode:
            if target.suffix.lower() not in (".mp4", ".ts", ".flv", ".mkv"):
                raise web.HTTPForbidden(text="非有效视频文件")
            return row, target
        rec_dir = self.db.get_user_recordings_dir(user_id)
        if target.parent != rec_dir:
            raise web.HTTPNotFound(text="磁盘文件已不存在")
        return row, target

    @staticmethod
    def _mime_for_video(fmt: str, filename: str) -> str:
        ext = (fmt or Path(filename).suffix.lstrip(".")).lower()
        if ext == "mp4":
            return "video/mp4"
        if ext == "ts":
            return "video/mp2t"
        if ext == "flv":
            return "video/x-flv"
        return "application/octet-stream"

    # ---------- Signed direct download links (IDM / Aria2 / 迅雷 / Motrix multi-connection) ----------

    DL_TOKEN_TTL_SEC = 24 * 3600

    def _dl_secret(self) -> bytes:
        sec = getattr(self, "_dl_secret_cache", None)
        if sec:
            return sec
        import secrets as _secrets
        p = Path(self.db.db_path).with_name(".download_secret")
        try:
            if p.is_file() and p.stat().st_size >= 32:
                sec = p.read_bytes().strip()
            else:
                sec = _secrets.token_hex(32).encode("ascii")
                p.write_bytes(sec)
                try:
                    os.chmod(p, 0o600)
                except Exception:
                    pass
        except Exception:
            sec = _secrets.token_hex(32).encode("ascii")
        self._dl_secret_cache = sec
        return sec

    def _sign_download(self, user_id: int, rec_id: int, exp: int) -> str:
        import hashlib
        import hmac as _hmac
        msg = f"{int(user_id)}:{int(rec_id)}:{int(exp)}".encode("ascii")
        return _hmac.new(self._dl_secret(), msg, hashlib.sha256).hexdigest()[:40]

    def make_download_token(self, user_id: int, rec_id: int, ttl: int | None = None) -> tuple[str, int]:
        exp = int(time.time()) + int(ttl or self.DL_TOKEN_TTL_SEC)
        return f"{int(user_id)}.{exp}.{self._sign_download(user_id, rec_id, exp)}", exp

    def _verify_download_token(self, token: str, rec_id_str: str) -> int | None:
        import hmac as _hmac
        try:
            uid_s, exp_s, sig = str(token or "").split(".", 2)
            uid, exp, rid = int(uid_s), int(exp_s), int(rec_id_str)
        except (ValueError, TypeError):
            return None
        if exp < time.time():
            return None
        if not _hmac.compare_digest(sig, self._sign_download(uid, rid, exp)):
            return None
        if self.cloud_auth is not None and uid != self._active_desktop_user_id:
            return None
        user = self.db.get_user_by_id(uid)
        if not user or not user.get("is_active", True):
            return None
        return uid

    def _recording_user_id(self, request: web.Request) -> int:
        tok = request.query.get("dl") or ""
        if tok:
            uid = self._verify_download_token(tok, request.match_info["rec_id"])
            if uid is None:
                raise web.HTTPForbidden(text="下载链接已失效或签名无效，请在「我的录制」重新复制高速直链")
            return uid
        user, _ = self._require_user(request)
        return int(user["id"])

    def _serve_recording(self, request: web.Request, uid: int, row: dict[str, Any], target: Path, disposition: str) -> web.StreamResponse:
        from urllib.parse import quote
        mime = self._mime_for_video(row.get("fmt", ""), target.name)
        # Zero-copy kernel sendfile via Nginx X-Accel-Redirect (Nginx handles Range/206 + HEAD natively)
        if request.headers.get("X-Accel-Supported") == "1":
            internal_uri = f"/_internal_recordings/user_{uid}/{quote(target.name)}"
            return web.Response(
                status=200,
                headers={
                    "X-Accel-Redirect": internal_uri,
                    "X-Accel-Buffering": "yes",
                    "Content-Type": mime,
                    "Content-Disposition": disposition,
                },
            )
        return web.FileResponse(
            target,
            chunk_size=1024 * 1024,
            headers={"Content-Disposition": disposition, "Content-Type": mime, "Accept-Ranges": "bytes"},
        )

    async def _handle_download_recording(self, request: web.Request) -> web.StreamResponse:
        uid = self._recording_user_id(request)
        row, target = self._resolve_user_recording_file(uid, request.match_info["rec_id"])
        from urllib.parse import quote
        fname = row["filename"]
        ascii_fallback = _safe_filename_part(Path(fname).stem, "recording") + (Path(fname).suffix or ".mp4")
        disp = f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(fname)}"
        return self._serve_recording(request, uid, row, target, disp)

    async def _handle_stream_recording(self, request: web.Request) -> web.StreamResponse:
        uid = self._recording_user_id(request)
        row, target = self._resolve_user_recording_file(uid, request.match_info["rec_id"])
        return self._serve_recording(request, uid, row, target, "inline")

    async def _handle_recording_direct_link(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        row, target = self._resolve_user_recording_file(user["id"], request.match_info["rec_id"])
        tok, exp = self.make_download_token(user["id"], int(row["id"]))
        proto = request.headers.get("X-Forwarded-Proto") or request.scheme
        host = request.headers.get("X-Forwarded-Host") or request.host
        url = f"{proto}://{host}/api/recordings/{int(row['id'])}/download?dl={tok}"
        from urllib.parse import quote as _q
        shell_safe_name = re.sub(r'[\\/:*?"<>|$`\r\n\t]+', "_", str(row["filename"] or "recording.mp4"))
        return web.json_response({
            "ok": True,
            "url": url,
            "expires_at": exp,
            "filename": row["filename"],
            "size_bytes": target.stat().st_size,
            "aria2c": f"aria2c -x 16 -s 16 -k 4M --file-allocation=none -o \"{shell_safe_name}\" \"{url}\"",
            "curl": f"curl -L -C - -o \"{shell_safe_name}\" \"{url}\"",
            "filename_q": _q(row["filename"]),
        })

    async def _handle_recording_highlights(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        try:
            rec_id = int(request.match_info["rec_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的录制 ID"}, status=400)
        items = await asyncio.to_thread(self.db.get_recording_time_highlights, user["id"], rec_id)
        return web.json_response({"ok": True, "highlights": items})

    async def _handle_delete_recording(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        try:
            rec_id = int(request.match_info["rec_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的录制 ID"}, status=400)
        try:
            res = await asyncio.to_thread(self.db.delete_user_recording, user["id"], rec_id, self.desktop_mode)
            quota = await asyncio.to_thread(self._get_quota, user["id"])
            return web.json_response({**res, "quota": quota})
        except FileNotFoundError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=404)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    # ---------- Deep Live Analytics, Recording Highlights & Lossless FFmpeg Clip ----------

    async def _handle_room_analytics(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = str(request.match_info["live_id"] or "").strip()
        sess = tenant.manager.get_room(lid)
        if sess is not None:
            def _snap_analytics():
                st_s = sess.stats.snapshot()
                ec_s = sess.ecom.snapshot()
                return sess.analytics.snapshot(stats_snap=st_s, ecom_snap=ec_s), ec_s
            an_s, ecom_s = await asyncio.to_thread(_snap_analytics)
            return web.json_response({
                "ok": True,
                "live_id": lid,
                "analytics": an_s,
                "ecom": ecom_s,
            })
        lots = await asyncio.to_thread(self.db.get_room_lotteries, user["id"], lid, 30)
        evs = await asyncio.to_thread(self.db.get_room_timeline_events, user["id"], lid, 80)
        return web.json_response({
            "ok": True,
            "live_id": lid,
            "analytics": {
                "rankings": [],
                "best_rank": "",
                "derived": {},
                "lotteries": {"active": None, "history": lots, "total_count": len(lots)},
                "portrait": {},
                "barrage_nlp": {},
                "timeline_events": evs,
                "group_live": {"active": False, "members": []},
            },
        })

    async def _handle_export_analytics_csv(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = str(request.match_info["live_id"] or "").strip()
        sess = tenant.manager.get_room(lid)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["类型", "时间", "标题/词条", "详情/指标", "数值/拉流/GMV"])
        if sess is not None:
            def _snap_csv():
                ec_s = sess.ecom.snapshot()
                return sess.analytics.snapshot(sess.stats.snapshot(), ec_s), ec_s
            snap, ecom_snap = await asyncio.to_thread(_snap_csv)
            for seg in (ecom_snap.get("explain_segments") or []):
                w.writerow([
                    "讲解切片", seg.get("start_str", ""),
                    f"#{seg.get('index', '')} {seg.get('title', '')}".strip(),
                    f"时长 {seg.get('duration_sec', 0)}s · 均在线 {seg.get('viewers_avg', 0)}",
                    f"销量 +{seg.get('sales_delta', 0)} · GMV ¥{seg.get('gmv_delta', 0):.2f} (¥{seg.get('gmv_per_min', 0):.1f}/分)",
                ])
            for lot in (snap.get("lotteries", {}).get("history") or []):
                w.writerow([
                    "福袋记录", lot.get("start_str", ""),
                    lot.get("award_name", "福袋"),
                    f"参与 {lot.get('candidates', 0)} 人 · 中奖 {lot.get('winners_count', 0)} 人",
                    f"拉流 {lot.get('viewer_lift', 0):+d} 人 (起 {lot.get('viewers_start', 0)} -> 峰 {lot.get('viewers_peak', 0)})",
                ])
            for wd in (snap.get("barrage_nlp", {}).get("top_words") or []):
                w.writerow(["弹幕热词", "", wd.get("word", ""), "频次", wd.get("count", 0)])
            for ev in (snap.get("timeline_events") or []):
                w.writerow(["节奏节点", ev.get("time_str", ""), ev.get("label", ""), ev.get("detail", ""), f"在线 {ev.get('viewers', 0)}"])
        else:
            for ev in await asyncio.to_thread(self.db.get_room_timeline_events, user["id"], lid, 100):
                w.writerow(["节奏节点", ev.get("time_str", ""), ev.get("label", ""), ev.get("detail", ""), f"在线 {ev.get('viewers', 0)}"])
        return web.Response(
            body=("\ufeff" + buf.getvalue()).encode("utf-8"),
            content_type="text/csv",
            charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="douyin_analytics_{_safe_filename_part(lid)}.csv"'},
        )

    async def _handle_recording_clip(self, request: web.Request) -> web.StreamResponse:
        user, tenant = self._require_user(request)
        row, target = self._resolve_user_recording_file(user["id"], request.match_info["rec_id"])
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            start_sec = max(0.0, float(body.get("start_sec") or 0.0))
            duration_sec = max(3.0, min(600.0, float(body.get("duration_sec") or 45.0)))
        except (TypeError, ValueError):
            return web.json_response({"ok": False, "error": "起止时间参数无效"}, status=400)
        ff_pref = tenant.config.get_recorder_config().get("ffmpeg_path", "") if self.desktop_mode else ""
        ff = detect_ffmpeg_binary(ff_pref)
        if not ff:
            return web.json_response(
                {"ok": False, "missing_tool": "ffmpeg", "error": "本机尚未安装 FFmpeg，请点击「一键部署 FFmpeg」后再切片"},
                status=400,
            )

        save_local = bool(self.desktop_mode and body.get("save_local", False))
        stem = target.stem[:48]
        fname = f"{stem}_clip_{int(start_sec)}s_{int(duration_sec)}s.mp4"
        final_local_path: Path | None = None

        try:
            if save_local:
                out_dir = target.parent
                out_dir.mkdir(parents=True, exist_ok=True)
                out_path = out_dir / fname
                idx = 1
                while out_path.exists() and idx < 100:
                    out_path = out_dir / f"{stem}_clip_{int(start_sec)}s_{int(duration_sec)}s_{idx}.mp4"
                    idx += 1
                final_local_path = out_path
                dest_path = str(out_path.with_suffix(".tmp.mp4"))
            else:
                fd, dest_path = tempfile.mkstemp(prefix="dlp_clip_", suffix=".mp4")
                os.close(fd)
        except OSError as exc:
            return web.json_response({"ok": False, "error": f"目标目录不可写或磁盘未就绪：{exc}"}, status=400)

        def _do_clip() -> int:
            cmd = [
                ff, "-y", "-hide_banner", "-loglevel", "error",
                "-ss", f"{start_sec:.2f}",
                "-i", str(target),
                "-t", f"{duration_sec:.2f}",
                "-c", "copy",
                "-movflags", "+faststart",
                "-avoid_negative_ts", "make_zero",
                dest_path,
            ]
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
            clip_timeout = int(max(60, 45 + duration_sec * 0.5))
            proc = subprocess.run(cmd, capture_output=True, timeout=clip_timeout, creationflags=creation_flags)
            if proc.returncode != 0 or not os.path.isfile(dest_path) or os.path.getsize(dest_path) == 0:
                err = proc.stderr.decode("utf-8", errors="ignore").strip()
                raise RuntimeError(err or "FFmpeg 切片失败，请确认起止时间在视频总时长范围内")
            if save_local and final_local_path is not None:
                os.replace(dest_path, str(final_local_path))
                return final_local_path.stat().st_size
            return os.path.getsize(dest_path)

        resp: web.StreamResponse | None = None
        try:
            clip_size = await asyncio.to_thread(_do_clip)
            if save_local and final_local_path is not None:
                p_out = final_local_path
                return web.json_response({
                    "ok": True,
                    "saved_local": True,
                    "filename": p_out.name,
                    "file_path": str(p_out),
                    "parent_dir": str(p_out.parent),
                    "size_bytes": clip_size,
                    "size_mb": round(clip_size / (1024 * 1024), 2),
                })
            from urllib.parse import quote
            disp = f"attachment; filename=\"clip.mp4\"; filename*=UTF-8''{quote(fname)}"
            resp = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": "video/mp4",
                    "Content-Length": str(clip_size),
                    "Content-Disposition": disp,
                },
            )
            await resp.prepare(request)
            with open(dest_path, "rb") as f:
                while True:
                    chunk = await asyncio.to_thread(f.read, 262144)
                    if not chunk:
                        break
                    await resp.write(chunk)
            await resp.write_eof()
            return resp
        except Exception as exc:
            try:
                if os.path.exists(dest_path):
                    os.unlink(dest_path)
            except Exception:
                pass
            if resp is not None and resp.prepared:
                return resp
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        finally:
            if not save_local:
                try:
                    if os.path.exists(dest_path):
                        os.unlink(dest_path)
                except Exception:
                    pass

    # ---------- Short-Video & Audience Portrait Analytics ----------

    def _build_sv_auth(self, tenant: UserTenant) -> DouyinAuth:
        auth = DouyinAuth()
        use_proxy = bool(tenant.config.get_options().get("use_system_proxy", False))
        auth._proxies = None if use_proxy else dict(DIRECT_PROXIES)
        auth.perepare_auth(tenant.config.get_cookie())
        return auth

    async def _handle_sv_analyze_creator(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        query = str(body.get("query") or "").strip()
        sec_uid = str(body.get("sec_uid") or "").strip()
        if not query and not sec_uid:
            return web.json_response({"ok": False, "error": "请输入达人昵称、抖音号或关键词"}, status=400)
        try:
            auth = await asyncio.to_thread(self._build_sv_auth, tenant)
            report = await asyncio.to_thread(analyze_creator_and_videos, auth, query, sec_uid)
            title = (report.get("creator") or {}).get("nickname") or query
            rep_id = await asyncio.to_thread(
                self.db.save_short_video_report,
                user["id"],
                "creator",
                query or sec_uid,
                f"达人/关键词：{title}",
                report,
            )
            reports_list = await asyncio.to_thread(self.db.list_short_video_reports, user["id"], 30, "video_only")
            return web.json_response({"ok": True, "report_id": rep_id, "report": report, "reports": reports_list})
        except Exception as exc:
            logger.warning(f"短视频达人分析异常: {exc}")
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_sv_analyze_video(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        raw_input = str(body.get("input") or body.get("aweme_id") or "").strip()
        video_meta = body.get("video_meta") if isinstance(body.get("video_meta"), dict) else None
        sample_profiles = max(4, min(30, int(body.get("sample_profiles") or 24)))
        if not raw_input:
            return web.json_response({"ok": False, "error": "请粘贴抖音短视频链接、分享文案或视频 ID"}, status=400)
        try:
            auth = await asyncio.to_thread(self._build_sv_auth, tenant)
            report = await asyncio.to_thread(
                analyze_short_video_deep,
                auth,
                raw_input,
                video_meta,
                80,
                sample_profiles,
            )
            v = report.get("video") or {}
            title = str(v.get("desc") or f"视频 {report.get('aweme_id')}")[:50]
            rep_id = await asyncio.to_thread(
                self.db.save_short_video_report,
                user["id"],
                "video",
                str(report.get("aweme_id") or raw_input),
                f"视频深度拆解：{title}",
                report,
            )
            reports_list = await asyncio.to_thread(self.db.list_short_video_reports, user["id"], 30, "video_only")
            return web.json_response({"ok": True, "report_id": rep_id, "report": report, "reports": reports_list})
        except Exception as exc:
            logger.warning(f"短视频深度拆解异常: {exc}")
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_sv_list_reports(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        reports = await asyncio.to_thread(self.db.list_short_video_reports, user["id"], 30, "video_only")
        return web.json_response({"ok": True, "reports": reports})

    async def _handle_product_analyze(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        raw_input = str(body.get("input") or body.get("url") or body.get("query") or "").strip()
        product_meta = body.get("product_meta") if isinstance(body.get("product_meta"), dict) else None
        if not raw_input:
            return web.json_response({"ok": False, "error": "请输入抖音商品链接、商品 ID 或商品名称"}, status=400)
        try:
            auth = await asyncio.to_thread(self._build_sv_auth, tenant)
            report = await asyncio.to_thread(
                analyze_product_link,
                auth,
                raw_input,
                product_meta,
                self.db,
                user["id"],
            )
            prod = report.get("product") or {}
            title = str(prod.get("title") or raw_input)[:56]
            qkey = str(prod.get("product_id") or raw_input)[:80]
            rep_id = await asyncio.to_thread(
                self.db.save_short_video_report,
                user["id"],
                "product",
                qkey,
                f"商品分析：{title}",
                report,
            )
            reports_list = await asyncio.to_thread(self.db.list_short_video_reports, user["id"], 30, "product")
            return web.json_response({"ok": True, "report_id": rep_id, "report": report, "reports": reports_list})
        except Exception as exc:
            logger.warning(f"商品链接分析异常: {exc}")
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_product_list_reports(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        reports = await asyncio.to_thread(self.db.list_short_video_reports, user["id"], 30, "product")
        return web.json_response({"ok": True, "reports": reports})

    async def _handle_product_delete_report(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        try:
            rid = int(request.match_info["report_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的报告 ID"}, status=400)
        ok = await asyncio.to_thread(self.db.delete_short_video_report, user["id"], rid)
        reports = await asyncio.to_thread(self.db.list_short_video_reports, user["id"], 30, "product")
        return web.json_response({"ok": ok, "reports": reports})

    async def _handle_sv_get_report(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        try:
            rid = int(request.match_info["report_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的报告 ID"}, status=400)
        rec = await asyncio.to_thread(self.db.get_short_video_report, user["id"], rid)
        if not rec:
            return web.json_response({"ok": False, "error": "未找到该分析报告"}, status=404)
        return web.json_response({"ok": True, **rec})

    async def _handle_sv_delete_report(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        try:
            rid = int(request.match_info["report_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的报告 ID"}, status=400)
        ok = await asyncio.to_thread(self.db.delete_short_video_report, user["id"], rid)
        reports = await asyncio.to_thread(self.db.list_short_video_reports, user["id"], 30, "video_only")
        return web.json_response({"ok": ok, "reports": reports})

    async def _handle_board_hot_search(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        sub = str(request.query.get("sub") or "total").strip()
        force = str(request.query.get("refresh") or "0") in ("1", "true", "yes")
        try:
            auth = await asyncio.to_thread(self._build_sv_auth, tenant)
            data = await asyncio.to_thread(fetch_hot_search_board, auth, sub, force)
            return web.json_response({"ok": True, **data})
        except Exception as exc:
            logger.warning(f"获取抖音实时热点榜异常: {exc}")
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def _handle_board_hot_videos(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        channel = str(request.query.get("channel") or "all").strip()
        mode = str(request.query.get("mode") or "hot").strip()
        force = str(request.query.get("refresh") or "0") in ("1", "true", "yes")
        try:
            auth = await asyncio.to_thread(self._build_sv_auth, tenant)
            data = await asyncio.to_thread(fetch_hot_video_board, auth, channel, mode, force)
            return web.json_response({"ok": True, **data})
        except Exception as exc:
            logger.warning(f"获取抖音实时视频热度榜异常: {exc}")
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def _handle_board_rising(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        force = str(request.query.get("refresh") or "0") in ("1", "true", "yes")
        try:
            auth = await asyncio.to_thread(self._build_sv_auth, tenant)
            data = await asyncio.to_thread(fetch_rising_combined_board, auth, force)
            return web.json_response({"ok": True, **data})
        except Exception as exc:
            logger.warning(f"获取抖音上升热度榜异常: {exc}")
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    # ---------- Product Rankings / E-Commerce Boards (抖音全站商品榜单) ----------

    async def _handle_pboard_hot_or_sales(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        is_sales = request.path.endswith("/sales")
        board_mode = "sales" if is_sales else "hot_24h"
        sort_by = str(request.query.get("sort") or ("sales" if is_sales else "hot")).strip()
        category = str(request.query.get("category") or "all").strip()
        price_band = str(request.query.get("price_band") or "all").strip()
        force = str(request.query.get("refresh") or "0") in ("1", "true", "yes")
        try:
            cookie = tenant.config.get_cookie()
            data = await asyncio.to_thread(
                fetch_product_hot_and_sales_board,
                self.db,
                cookie,
                board_mode,
                sort_by,
                category,
                price_band,
                force,
            )
            return web.json_response({"ok": True, **data})
        except Exception as exc:
            logger.warning(f"获取商品{board_mode}榜单异常: {exc}")
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def _handle_pboard_search(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        category = str(request.query.get("category") or "all").strip()
        keyword = str(request.query.get("keyword") or "").strip()
        force = str(request.query.get("refresh") or "0") in ("1", "true", "yes")
        try:
            auth = await asyncio.to_thread(self._build_sv_auth, tenant)
            data = await asyncio.to_thread(fetch_product_search_board, auth, category, keyword, force)
            return web.json_response({"ok": True, **data})
        except Exception as exc:
            logger.warning(f"获取商品搜索榜异常: {exc}")
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def _handle_pboard_live_ecom(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        force = str(request.query.get("refresh") or "0") in ("1", "true", "yes")
        try:
            cookie = tenant.config.get_cookie()
            data = await asyncio.to_thread(fetch_live_ecom_rooms_board, cookie, force, self.db)
            return web.json_response({"ok": True, **data})
        except Exception as exc:
            logger.warning(f"获取实时带货直播间榜异常: {exc}")
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def _handle_pboard_seeding(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        force = str(request.query.get("refresh") or "0") in ("1", "true", "yes")
        try:
            auth = await asyncio.to_thread(self._build_sv_auth, tenant)
            data = await asyncio.to_thread(fetch_product_seeding_board, auth, force)
            return web.json_response({"ok": True, **data})
        except Exception as exc:
            logger.warning(f"获取官方种草榜异常: {exc}")
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def _handle_pboard_export_csv(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        board = str(request.query.get("board") or "hot_24h").strip()
        category = str(request.query.get("category") or "all").strip()
        price_band = str(request.query.get("price_band") or "all").strip()
        sort_by = str(request.query.get("sort") or ("sales" if board == "sales" else "hot")).strip()
        keyword = str(request.query.get("keyword") or "").strip()

        buf = io.StringIO()
        buf.write("\ufeff")
        w = csv.writer(buf)

        if board == "search":
            auth = await asyncio.to_thread(self._build_sv_auth, tenant)
            data = await asyncio.to_thread(fetch_product_search_board, auth, category, keyword, False)
            w.writerow(["排名", "商品热搜词", "品类", "综合搜索指数", "电商转化指数(CVR)", "商业竞价(eCPM)", "电商曝光权重", "商品卡曝光", "直播曝光", "搜索热度", "意图标签"])
            for it in (data.get("items") or []):
                w.writerow([
                    it.get("rank"), it.get("keyword"), it.get("category_label"),
                    it.get("composite_score"), it.get("ecom_cvr_index"), it.get("ecpm_score"),
                    it.get("ecom_shw_index"), it.get("shw_good_index"), it.get("shw_live_index"),
                    it.get("rough_score"), " / ".join(it.get("intent_tags") or []),
                ])
        elif board == "live_ecom":
            data = await asyncio.to_thread(fetch_live_ecom_rooms_board, tenant.config.get_cookie(), False, self.db)
            w.writerow(["官方排名", "带货主播", "抖音号", "识别品类", "官方带货热度", "当前主推商品", "主推售价(元)", "主推热卖件数", "RoomID", "主页链接"])
            for it in (data.get("items") or []):
                w.writerow([
                    it.get("rank"), it.get("anchor_name"), it.get("display_id"), it.get("category_label"),
                    it.get("score_str"), it.get("top_product_title"), it.get("top_product_price"),
                    it.get("top_product_sales"), it.get("room_id"), it.get("room_url"),
                ])
        elif board == "seeding":
            auth = await asyncio.to_thread(self._build_sv_auth, tenant)
            data = await asyncio.to_thread(fetch_product_seeding_board, auth, False)
            w.writerow(["排名", "种草热词", "标签", "品类", "官方热度值", "在看人数", "相关视频", "上榜时间"])
            for it in (data.get("items") or []):
                w.writerow([
                    it.get("rank"), it.get("word"), it.get("label_text"), it.get("category_label"),
                    it.get("hot_value"), it.get("view_count"), it.get("video_count"), it.get("event_time_str"),
                ])
        else:
            mode = "sales" if board == "sales" else "hot_24h"
            data = await asyncio.to_thread(
                fetch_product_hot_and_sales_board,
                self.db, tenant.config.get_cookie(),
                mode, sort_by, category, price_band, False,
            )
            w.writerow(["排名", "商品名称", "品类", "售价(元)", "原价(元)", "折扣", "直播热卖件数", "峰值销量(件)", "估算GMV(元)", "热卖热度指数", "官方带货榜排名", "官方带货热度", "上榜直播间", "捕获轮次", "商品ID"])
            for it in (data.get("items") or []):
                w.writerow([
                    it.get("rank"), it.get("title"), it.get("category_label"),
                    it.get("price"), it.get("regular_price"), it.get("discount_label"),
                    it.get("sales_24h"), it.get("sales_total"), it.get("total_est_gmv"),
                    it.get("hot_score"), it.get("anchor_rank") or "", it.get("anchor_score_str") or "",
                    it.get("anchor_name"), it.get("explain_count"), it.get("product_id"),
                ])

        fname = f"douyin_product_board_{_safe_filename_part(board, 'hot_24h')}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        return web.Response(
            text=buf.getvalue(),
            headers={
                "Content-Type": "text/csv; charset=utf-8",
                "Content-Disposition": f'attachment; filename="{fname}"',
            },
        )

    # ---------- 7-Day Monitoring History Analytics ----------

    async def _handle_history_rooms(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        max_days = int(user["tier_limits"].get("history_days", 7))
        try:
            days = max(1, min(max_days, int(request.query.get("days") or 7)))
        except ValueError:
            days = 7
        # Flush active running sessions off the event loop so the user sees up-to-the-minute data!
        def _flush_and_list():
            summs = {r["live_id"]: r for r in tenant.manager.get_all_summaries()}
            for lid, summ in summs.items():
                if summ.get("running"):
                    s = tenant.manager.get_room(lid)
                    if s:
                        s._flush_history_to_db(write_snapshot=False, ended=False)
            return summs, self.db.get_user_all_history_rooms(user["id"], days)

        active_summaries, db_rooms = await asyncio.to_thread(_flush_and_list)
        saved_map = {r["live_id"]: r for r in tenant.config.get_saved_rooms() if r.get("live_id")}
        recent_list = tenant.config.snapshot().get("recent_rooms") or []
        recent_map = {r["live_id"]: r for r in recent_list if isinstance(r, dict) and r.get("live_id")}

        by_id: dict[str, dict[str, Any]] = {}
        for r in db_rooms:
            lid = r["live_id"]
            summ = active_summaries.get(lid) or {}
            by_id[lid] = {
                **r,
                "is_saved": lid in saved_map,
                "is_running": bool(summ.get("running", False)),
                "status": summ.get("status", "history") if lid in saved_map else "history",
                "in_recent": lid in recent_map,
            }

        # Merge recent historical rooms that might have been monitored earlier or have no DB rows yet
        for r in recent_list:
            lid = str(r.get("live_id") or "").strip()
            if not lid:
                continue
            if lid not in by_id:
                summ = active_summaries.get(lid) or {}
                by_id[lid] = {
                    "live_id": lid,
                    "anchor_name": r.get("anchor_name") or f"直播间 {lid}",
                    "room_title": r.get("room_title") or "",
                    "session_count": 0,
                    "total_sessions": 0,
                    "snapshot_count": 0,
                    "pk_count": 0,
                    "pk_wins": 0,
                    "pk_losses": 0,
                    "pk_draws": 0,
                    "pk_max_score": 0,
                    "pk_total_score": 0,
                    "max_peak_viewers": 0,
                    "max_soundwave": 0,
                    "sum_session_diamonds": 0,
                    "total_session_diamonds": 0,
                    "max_gifters": 0,
                    "sum_chats": 0,
                    "total_uptime_sec": 0,
                    "last_ts": 0.0,
                    "last_started_at": "历史记录",
                    "has_history_data": False,
                    "is_saved": lid in saved_map,
                    "is_running": bool(summ.get("running", False)),
                    "status": summ.get("status", "history") if lid in saved_map else "history",
                    "in_recent": True,
                }
            else:
                if by_id[lid]["anchor_name"].startswith("直播间 ") and r.get("anchor_name"):
                    by_id[lid]["anchor_name"] = r["anchor_name"]

        # Merge currently saved rooms
        for lid, sr in saved_map.items():
            if lid not in by_id:
                summ = active_summaries.get(lid) or {}
                by_id[lid] = {
                    "live_id": lid,
                    "anchor_name": sr.get("anchor_name") or sr.get("alias") or f"直播间 {lid}",
                    "room_title": sr.get("room_title") or "",
                    "session_count": 0,
                    "total_sessions": 0,
                    "snapshot_count": 0,
                    "pk_count": 0,
                    "pk_wins": 0,
                    "pk_losses": 0,
                    "pk_draws": 0,
                    "pk_max_score": 0,
                    "pk_total_score": 0,
                    "max_peak_viewers": 0,
                    "max_soundwave": 0,
                    "sum_session_diamonds": 0,
                    "total_session_diamonds": 0,
                    "max_gifters": 0,
                    "sum_chats": 0,
                    "total_uptime_sec": 0,
                    "last_ts": 0.0,
                    "last_started_at": "暂无记录",
                    "has_history_data": False,
                    "is_saved": True,
                    "is_running": bool(summ.get("running", False)),
                    "status": summ.get("status", "idle"),
                    "in_recent": lid in recent_map,
                }

        all_rooms = list(by_id.values())
        all_rooms.sort(key=lambda x: (
            0 if x["is_running"] else (1 if x["has_history_data"] else 2),
            -float(x.get("last_ts") or 0.0),
        ))
        return web.json_response({"ok": True, "days": days, "rooms": all_rooms})

    async def _handle_history_room_delete(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = str(request.match_info["live_id"] or "").strip()
        if not lid:
            return web.json_response({"ok": False, "error": "无效的房间号"}, status=400)
        scope = str(request.query.get("scope") or "all").strip().lower()
        days_arg: int | None = None
        if scope == "window":
            try:
                days_arg = max(1, min(30, int(request.query.get("days") or 7)))
            except ValueError:
                days_arg = 7
        remove_recent = request.query.get("remove_recent", "1") not in ("0", "false", "no")
        remove_room_flag = request.query.get("remove_room", "0") in ("1", "true", "yes")
        delete_recs_flag = request.query.get("delete_recordings", "0") in ("1", "true", "yes")

        removed_room = False
        if days_arg is None and remove_room_flag:
            removed_room = await asyncio.to_thread(tenant.manager.remove_room, lid, True)
            with tenant.pending_lock:
                tenant.pending_by_room.pop(lid, None)
        else:
            # If this room is currently loaded in memory, reset its active DB session pointer & PK/Ecom history cleanly
            sess = tenant.manager.get_room(lid)
            if sess is not None:
                with sess._lock:
                    sess._db_session_id = None
                if days_arg is None:
                    await asyncio.to_thread(sess.pk.clear_history)
                    await asyncio.to_thread(sess.ecom.clear_history)

        deleted = await asyncio.to_thread(self.db.delete_room_history, user["id"], lid, days_arg)
        deleted_recordings = {"recordings": 0, "freed_bytes": 0}
        if days_arg is None and delete_recs_flag:
            deleted_recordings = await asyncio.to_thread(
                self.db.delete_room_recordings, user["id"], lid, self.desktop_mode
            )

        removed_recent = False
        if days_arg is None and remove_recent:
            removed_recent = tenant.config.remove_recent_room(lid)
        if days_arg is None and remove_room_flag:
            tenant.config.remove_saved_room(lid)

        cfg = tenant.config.public_snapshot()
        rooms = tenant.manager.get_all_summaries()
        next_room_id = tenant.manager.get_first_room_id()
        if removed_recent or remove_room_flag:
            await tenant.broadcast_json({"kind": "config", "data": cfg})
        if remove_room_flag:
            await tenant.broadcast_json({
                "kind": "rooms",
                "rooms": rooms,
                "removed_room_id": lid,
                "next_room_id": next_room_id,
            })

        return web.json_response({
            "ok": True,
            "live_id": lid,
            "scope": scope,
            "deleted": deleted,
            "deleted_recordings": deleted_recordings,
            "removed_recent": removed_recent,
            "removed_room": removed_room,
            "rooms": rooms,
            "next_room_id": next_room_id,
            "config": cfg,
        })

    async def _handle_history_session_delete(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        try:
            sid = int(request.match_info["session_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的场次 ID"}, status=400)
        # Ensure any live session holding this sid resets it cleanly
        for r in tenant.manager.get_all_summaries():
            s = tenant.manager.get_room(r["live_id"])
            if s is not None:
                with s._lock:
                    if s._db_session_id == sid:
                        s._db_session_id = None
        deleted = await asyncio.to_thread(self.db.delete_monitor_session, user["id"], sid)
        return web.json_response({"ok": True, "session_id": sid, "deleted": deleted})

    async def _handle_recent_room_delete(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = str(request.match_info["live_id"] or "").strip()
        also_history = request.query.get("delete_history", "0") in ("1", "true", "yes")
        removed = tenant.config.remove_recent_room(lid)
        deleted = None
        if also_history and lid:
            sess = tenant.manager.get_room(lid)
            if sess is not None:
                with sess._lock:
                    sess._db_session_id = None
                await asyncio.to_thread(sess.pk.clear_history)
            deleted = await asyncio.to_thread(self.db.delete_room_history, user["id"], lid, None)
        cfg = tenant.config.public_snapshot()
        await tenant.broadcast_json({"kind": "config", "data": cfg})
        return web.json_response({"ok": True, "removed": removed, "deleted": deleted, "config": cfg})

    async def _handle_recent_rooms_clear(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        cnt = tenant.config.clear_recent_rooms()
        cfg = tenant.config.public_snapshot()
        await tenant.broadcast_json({"kind": "config", "data": cfg})
        return web.json_response({"ok": True, "cleared": cnt, "config": cfg})

    async def _handle_history_room_detail(self, request: web.Request) -> web.Response:
        user, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        max_days = int(user["tier_limits"].get("history_days", 7))
        try:
            days = max(1, min(max_days, int(request.query.get("days") or 7)))
        except ValueError:
            days = 7
        def _flush_and_detail():
            sess = tenant.manager.get_room(lid)
            if sess and sess.get_summary().get("running"):
                sess._flush_history_to_db(write_snapshot=False, ended=False)
            return self.db.get_room_history(user["id"], lid, days)
        data = await asyncio.to_thread(_flush_and_detail)
        return web.json_response({"ok": True, **data})

    async def _handle_history_export_csv(self, request: web.Request) -> web.Response:
        user, _ = self._require_user(request)
        lid = request.match_info["live_id"]
        max_days = int(user["tier_limits"].get("history_days", 7))
        try:
            days = max(1, min(max_days, int(request.query.get("days") or 7)))
        except ValueError:
            days = min(7, max_days)
        data = await asyncio.to_thread(self.db.get_room_history, user["id"], lid, days)
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(["日期", "监控场次", "最高在线", "峰值总音浪", "本场新增音浪", "估算新增流水(元)", "峰值送礼人数", "累计弹幕", "累计新增点赞", "监控时长(秒)"])
        for d in data.get("daily") or []:
            writer.writerow([
                d["date"], d["sessions"], d["peak_viewers"], d["max_soundwave"],
                d["session_diamonds"], f"{d['session_diamonds'] / 10.0:.1f}",
                d["max_gifters"], d["chat_count"], d["session_likes"], d["uptime_sec"],
            ])
        filename = f"douyin_history_{_safe_filename_part(lid)}_{days}d.csv"
        return web.Response(
            text=buf.getvalue(),
            headers={
                "Content-Type": "text/csv; charset=utf-8",
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    # ---------- Admin Management Handlers ----------

    async def _proxy_cloud_admin(self, request: web.Request) -> web.Response:
        assert self.cloud_auth is not None
        self._require_admin(request)
        token = self._extract_request_token(request, allow_saved_fallback=False)
        raw_body = await request.read() if request.can_read_body else None
        status, data = await asyncio.to_thread(
            self.cloud_auth.proxy_request,
            request.method,
            request.path,
            token,
            raw_body if raw_body else None,
            request.query_string,
        )
        resp = web.json_response(data, status=status)
        if status == 401:
            await self._revoke_desktop_session(token, "管理员登录态已失效，请重新登录")
            resp.del_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    async def _handle_admin_overview(self, request: web.Request) -> web.Response:
        if self.cloud_auth is not None:
            return await self._proxy_cloud_admin(request)
        self._require_admin(request)
        stats = await asyncio.to_thread(self.db.get_admin_stats)
        with self._tenants_lock:
            tenants_snap = list(self._tenants.values())

        def _count_active():
            am = 0
            ar = 0
            for t in tenants_snap:
                for r in t.manager.get_all_summaries():
                    if r.get("running"):
                        am += 1
                    if (r.get("recording") or {}).get("recording"):
                        ar += 1
            return am, ar

        active_monitors, active_recordings = await asyncio.to_thread(_count_active)
        stats["active_monitors"] = active_monitors
        stats["active_recordings"] = active_recordings
        return web.json_response({"ok": True, "stats": stats, "tiers": TIER_CONFIG})

    async def _handle_admin_list_users(self, request: web.Request) -> web.Response:
        if self.cloud_auth is not None:
            return await self._proxy_cloud_admin(request)
        self._require_admin(request)
        users = await asyncio.to_thread(self.db.list_users_admin)
        with self._tenants_lock:
            tenants_map = dict(self._tenants)

        def _attach_counts():
            for u in users:
                t = tenants_map.get(u["id"])
                running_cnt = 0
                rec_cnt = 0
                if t:
                    for r in t.manager.get_all_summaries():
                        if r.get("running"):
                            running_cnt += 1
                        if (r.get("recording") or {}).get("recording"):
                            rec_cnt += 1
                u["running_monitors"] = running_cnt
                u["active_recordings"] = rec_cnt

        await asyncio.to_thread(_attach_counts)
        return web.json_response({"ok": True, "users": users, "tiers": TIER_CONFIG})

    async def _handle_admin_update_user(self, request: web.Request) -> web.Response:
        if self.cloud_auth is not None:
            return await self._proxy_cloud_admin(request)
        admin = self._require_admin(request)
        try:
            target_uid = int(request.match_info["user_id"])
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "参数无效"}, status=400)
        try:
            updated = await asyncio.to_thread(
                self.db.admin_update_user,
                target_uid,
                body.get("tier"),
                body.get("role"),
                body.get("is_active") if "is_active" in body else None,
                admin["id"],
            )
            if not updated["is_active"]:
                await self.teardown_tenant(target_uid)
            return web.json_response({"ok": True, "user": updated})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_admin_reset_password(self, request: web.Request) -> web.Response:
        if self.cloud_auth is not None:
            return await self._proxy_cloud_admin(request)
        self._require_admin(request)
        try:
            target_uid = int(request.match_info["user_id"])
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "参数无效"}, status=400)
        try:
            await asyncio.to_thread(self.db.admin_reset_password, target_uid, str(body.get("new_password") or ""))
            return web.json_response({"ok": True})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_admin_delete_user(self, request: web.Request) -> web.Response:
        if self.cloud_auth is not None:
            return await self._proxy_cloud_admin(request)
        admin = self._require_admin(request)
        try:
            target_uid = int(request.match_info["user_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的用户 ID"}, status=400)
        try:
            await self.teardown_tenant(target_uid)
            await asyncio.to_thread(self.db.admin_delete_user, target_uid, admin["id"])
            return web.json_response({"ok": True})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_admin_list_invites(self, request: web.Request) -> web.Response:
        if self.cloud_auth is not None:
            return await self._proxy_cloud_admin(request)
        self._require_admin(request)
        codes = await asyncio.to_thread(self.db.list_invite_codes)
        return web.json_response({"ok": True, "invites": codes})

    async def _handle_admin_create_invites(self, request: web.Request) -> web.Response:
        if self.cloud_auth is not None:
            return await self._proxy_cloud_admin(request)
        admin = self._require_admin(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        codes = await asyncio.to_thread(
            self.db.create_invite_codes,
            admin["id"],
            int(body.get("count") or 1),
            int(body.get("max_uses") or 1),
            str(body.get("grant_tier") or "normal"),
            str(body.get("note") or ""),
            int(body.get("expires_days") or 0),
        )
        return web.json_response({"ok": True, "created": codes, "invites": self.db.list_invite_codes()})

    async def _handle_admin_toggle_invite(self, request: web.Request) -> web.Response:
        if self.cloud_auth is not None:
            return await self._proxy_cloud_admin(request)
        self._require_admin(request)
        try:
            cid = int(request.match_info["code_id"])
            body = await request.json()
            item = await asyncio.to_thread(self.db.toggle_invite_code, cid, bool(body.get("is_active")))
            return web.json_response({"ok": True, "invite": item})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_admin_delete_invite(self, request: web.Request) -> web.Response:
        if self.cloud_auth is not None:
            return await self._proxy_cloud_admin(request)
        self._require_admin(request)
        try:
            cid = int(request.match_info["code_id"])
            await asyncio.to_thread(self.db.delete_invite_code, cid)
            return web.json_response({"ok": True})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    # ---------- CSV Exports (Per-User Isolated) ----------

    async def _handle_export_csv(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        history = sess.get_history(limit=sess.MAX_HISTORY) if sess else []
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(["ID", "时间", "类型", "用户昵称", "财富等级", "粉丝团等级", "内容"])
        type_names = {
            "chat": "聊天弹幕", "gift": "礼物", "like": "点赞", "member": "进场",
            "fansclub": "粉丝团", "pk": "PK战况", "ecom": "小黄车", "stats": "观看统计", "social": "关注/分享", "system": "系统",
        }
        for ev in history:
            u = ev.get("user") or {}
            writer.writerow([
                ev.get("id", ""), ev.get("time", ""),
                type_names.get(ev.get("type", ""), ev.get("type", "")),
                u.get("nickname", ""), u.get("pay_level", 0), u.get("fans_level", 0),
                ev.get("content", ""),
            ])
        filename = f"douyin_live_{_safe_filename_part(lid)}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        return web.Response(
            text=buf.getvalue(),
            headers={
                "Content-Type": "text/csv; charset=utf-8",
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    async def _handle_export_ranklist_csv(self, request: web.Request) -> web.Response:
        _, tenant = self._require_user(request)
        lid = request.match_info["live_id"]
        sess = tenant.manager.get_room(lid)
        rk = sess.stats.get_full_ranklist() if sess else {"items": []}
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(["排名", "抖音昵称", "抖音号", "用户ID", "财富等级", "贡献值(音浪)", "本场实时新增(音浪)", "占比(%)", "估算流水(元)"])
        for item in rk.get("items") or []:
            sc = int(item.get("score") or 0)
            sd = int(item.get("session_diamonds") or 0)
            writer.writerow([
                item.get("display_rank", ""), item.get("nickname", ""), item.get("display_id", ""),
                item.get("user_id", ""), item.get("pay_level", 0), sc, sd,
                item.get("share_pct", 0.0), f"{sc / 10.0:.1f}",
            ])
        filename = f"douyin_ranklist_{_safe_filename_part(lid)}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        return web.Response(
            text=buf.getvalue(),
            headers={
                "Content-Type": "text/csv; charset=utf-8",
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )
