# -*- coding: utf-8 -*-
"""
Local loopback HTTP + WebSocket server (aiohttp) for Multi-Room Douyin Live Pulse (v2.0.0).
Features:
- Multi-room REST & active-room selective WS push (250ms batched feed, 800ms multi-room tick)
- Zero-deadlock Win32 SWP_ASYNCWINDOWPOS window pin endpoint
- Native Win32 UTF-16 clipboard read/write endpoint for bulletproof right-click Copy/Paste
- FFmpeg recording control & folder/binary diagnostics
"""

from __future__ import annotations

import asyncio
import csv
import ctypes
import ctypes.wintypes
import io
import json
import os
import socket
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web
from loguru import logger

from app import APP_TITLE, APP_VERSION
from app.config import ConfigManager
from app.live_engine import MultiRoomManager, auto_fetch_guest_cookie, validate_cookie_string
from app.paths import get_default_recordings_dir, get_resource_path
from app.recorder import check_ffmpeg_status


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def win32_set_topmost(title: str, enabled: bool) -> dict[str, Any]:
    """Zero-deadlock async Win32 TopMost toggle (never calls blocking WinForms Control.Invoke)."""
    if sys.platform != "win32":
        return {"ok": False, "error": "Windows only"}
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, title)
        if not hwnd:
            return {"ok": False, "error": "未找到主窗口句柄"}
        # SWP_NOSIZE(0x1) | SWP_NOMOVE(0x2) | SWP_NOACTIVATE(0x10) | SWP_ASYNCWINDOWPOS(0x4000)
        flags = 0x0001 | 0x0002 | 0x0010 | 0x4000
        insert_after = ctypes.wintypes.HWND(-1 if enabled else -2)
        ok = bool(user32.SetWindowPos(ctypes.wintypes.HWND(hwnd), insert_after, 0, 0, 0, 0, flags))
        return {"ok": ok, "on_top": bool(enabled)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def win32_clipboard_read() -> str:
    """Read UTF-16 text from Windows clipboard safely."""
    if sys.platform != "win32":
        return ""
    CF_UNICODETEXT = 13
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.GetClipboardData.restype = ctypes.c_void_p
    if not user32.OpenClipboard(None):
        return ""
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def win32_clipboard_write(text: str) -> bool:
    """Write UTF-16 text to Windows clipboard safely."""
    if sys.platform != "win32":
        return False
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p

    raw = (str(text or "") + "\0").encode("utf-16-le")
    if not user32.OpenClipboard(None):
        return False
    try:
        user32.EmptyClipboard()
        hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
        if not hmem:
            return False
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            return False
        try:
            ctypes.memmove(ptr, raw, len(raw))
        finally:
            kernel32.GlobalUnlock(hmem)
        return bool(user32.SetClipboardData(CF_UNICODETEXT, hmem))
    finally:
        user32.CloseClipboard()


class LocalAppServer:
    """Runs an aiohttp server on 127.0.0.1:<port> coordinating multi-room telemetry & UI."""

    def __init__(self, config: ConfigManager | None = None, port: int = 0, window_title: str = APP_TITLE) -> None:
        self.config = config or ConfigManager()
        self.port = port or _find_free_port()
        self.window_title = window_title

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._runner: web.AppRunner | None = None
        self._started = threading.Event()
        self._stop_requested = threading.Event()

        # ws_client -> selected room_id
        self._ws_clients: dict[web.WebSocketResponse, str] = {}
        # per-room pending UI event queue
        self._pending_by_room: dict[str, deque[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._rooms_dirty = False

        self.manager = MultiRoomManager(
            config=self.config,
            on_event=self._on_room_event,
            on_status=self._on_room_status,
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def _on_room_event(self, live_id: str, ev: dict[str, Any]) -> None:
        with self._pending_lock:
            q = self._pending_by_room.get(live_id)
            if q is None:
                q = deque(maxlen=600)
                self._pending_by_room[live_id] = q
            q.append(ev)

    def _on_room_status(self, live_id: str, summary: dict[str, Any]) -> None:
        with self._pending_lock:
            self._rooms_dirty = True

    def start(self) -> str:
        self._started.clear()
        self._stop_requested.clear()
        self._thread = threading.Thread(target=self._run_loop, name="LocalAppServer", daemon=True)
        self._thread.start()
        if not self._started.wait(timeout=10.0):
            raise RuntimeError("本地服务启动超时")
        return self.url

    def stop(self) -> None:
        self._stop_requested.set()
        self.manager.stop_all()
        loop = self._loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.5)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        def _ignore_win_reset(ev_loop, ctx):
            exc = ctx.get("exception")
            if isinstance(exc, ConnectionResetError):
                return
            ev_loop.default_exception_handler(ctx)

        loop.set_exception_handler(_ignore_win_reset)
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
            logger.error(f"本地服务线程异常: {exc}")
            self._started.set()
        finally:
            loop.close()

    async def _start_aiohttp(self) -> None:
        app = web.Application()
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/ws", self._handle_ws)
        app.router.add_get("/api/state", self._handle_state)

        # Multi-room management
        app.router.add_get("/api/rooms", self._handle_list_rooms)
        app.router.add_post("/api/rooms/add", self._handle_add_room)
        app.router.add_post("/api/rooms/{live_id}/start", self._handle_room_start)
        app.router.add_post("/api/rooms/{live_id}/stop", self._handle_room_stop)
        app.router.add_post("/api/rooms/{live_id}/update", self._handle_room_update)
        app.router.add_post("/api/rooms/{live_id}/remove", self._handle_room_remove)
        app.router.add_post("/api/rooms/{live_id}/clear", self._handle_room_clear)
        app.router.add_post("/api/rooms/{live_id}/record/start", self._handle_record_start)
        app.router.add_post("/api/rooms/{live_id}/record/stop", self._handle_record_stop)
        app.router.add_get("/api/rooms/{live_id}/ranklist", self._handle_room_ranklist)
        app.router.add_get("/api/rooms/{live_id}/export.csv", self._handle_export_csv)
        app.router.add_get("/api/rooms/{live_id}/export_ranklist.csv", self._handle_export_ranklist_csv)

        # Global settings, Cookie, FFmpeg, Window Pin & Native Clipboard
        app.router.add_post("/api/switches", self._handle_switches)
        app.router.add_post("/api/config", self._handle_config)
        app.router.add_post("/api/validate_cookie", self._handle_validate_cookie)
        app.router.add_post("/api/auto_guest_cookie", self._handle_auto_guest_cookie)
        app.router.add_get("/api/ffmpeg/check", self._handle_ffmpeg_check)
        app.router.add_post("/api/recorder/open_dir", self._handle_open_rec_dir)
        app.router.add_post("/api/window/pin", self._handle_window_pin)
        app.router.add_get("/api/clipboard", self._handle_clipboard_read)
        app.router.add_post("/api/clipboard", self._handle_clipboard_write)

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
        logger.info(f"Local UI server listening at {self.url}")

    async def _shutdown_aiohttp(self) -> None:
        for ws in list(self._ws_clients.keys()):
            try:
                await ws.close()
            except Exception:
                pass
        self._ws_clients.clear()
        if self._runner:
            await self._runner.cleanup()

    def notify_cookie_event(self, payload: dict[str, Any]) -> None:
        loop = self._loop
        if loop and loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._broadcast_json({"kind": "cookie_auto", "data": payload}),
                loop,
            )

    async def _broadcast_json(self, message: dict[str, Any]) -> None:
        if not self._ws_clients:
            return
        text = json.dumps(message, ensure_ascii=False)
        dead: list[web.WebSocketResponse] = []
        for ws in list(self._ws_clients.keys()):
            try:
                await ws.send_str(text)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._ws_clients.pop(ws, None)

    async def _broadcast_loop(self) -> None:
        """
        Flush batched events every 250ms (max 50/batch ONLY for each client's active room)
        and push compact multi-room tick + active full state every 800ms.
        """
        last_tick_ts = 0.0
        while not self._stop_requested.is_set():
            await asyncio.sleep(0.25)
            if not self._ws_clients:
                with self._pending_lock:
                    self._pending_by_room.clear()
                    self._rooms_dirty = False
                continue

            # Drain per-room pending event queues (capped at 50 per flush so UI never stalls!)
            drained: dict[str, list[dict[str, Any]]] = {}
            status_dirty = False
            with self._pending_lock:
                for lid, q in list(self._pending_by_room.items()):
                    if not q:
                        continue
                    items = []
                    while q and len(items) < 50:
                        items.append(q.popleft())
                    if len(q) > 200:
                        # Under extreme 2M+ room bursts, drop stale oldest display items while stats remain 100% exact
                        while len(q) > 80:
                            q.popleft()
                    if items:
                        drained[lid] = items
                status_dirty = self._rooms_dirty
                self._rooms_dirty = False

            # Send events only to clients viewing that room
            if drained:
                dead: list[web.WebSocketResponse] = []
                for ws, active_rid in list(self._ws_clients.items()):
                    batch = drained.get(active_rid)
                    if not batch:
                        continue
                    try:
                        await ws.send_str(json.dumps({"kind": "events", "room_id": active_rid, "data": batch}, ensure_ascii=False))
                    except Exception:
                        dead.append(ws)
                for ws in dead:
                    self._ws_clients.pop(ws, None)

            now = time.time()
            if status_dirty or (now - last_tick_ts >= 0.8):
                last_tick_ts = now
                self.manager.sample_trends()
                summaries = self.manager.get_all_summaries()
                state_cache: dict[str, dict[str, Any] | None] = {}
                dead = []
                for ws, active_rid in list(self._ws_clients.items()):
                    if active_rid not in state_cache:
                        state_cache[active_rid] = self.manager.get_room_state(active_rid) if active_rid else None
                    payload = {
                        "kind": "tick",
                        "data": {
                            "rooms": summaries,
                            "active_room_id": active_rid,
                            "active": state_cache[active_rid],
                        },
                    }
                    try:
                        await ws.send_str(json.dumps(payload, ensure_ascii=False))
                    except Exception:
                        dead.append(ws)
                for ws in dead:
                    self._ws_clients.pop(ws, None)

    # ---------- HTTP & WS Handlers ----------

    async def _handle_index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(get_resource_path("frontend", "index.html"))

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=25.0)
        await ws.prepare(request)
        active_rid = self.manager.get_first_room_id()
        self._ws_clients[ws] = active_rid
        try:
            sess = self.manager.get_room(active_rid) if active_rid else None
            init_payload = {
                "kind": "init",
                "data": {
                    "app": {"title": APP_TITLE, "version": APP_VERSION},
                    "config": self.config.public_snapshot(),
                    "rooms": self.manager.get_all_summaries(),
                    "active_room_id": active_rid,
                    "active": sess.get_state() if sess else None,
                    "history": sess.get_history(limit=250) if sess else [],
                },
            }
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
                        self._ws_clients[ws] = new_rid
                        sel_sess = self.manager.get_room(new_rid) if new_rid else None
                        await ws.send_str(json.dumps({
                            "kind": "room_selected",
                            "data": {
                                "active_room_id": new_rid,
                                "active": sel_sess.get_state() if sel_sess else None,
                                "history": sel_sess.get_history(limit=250) if sel_sess else [],
                            },
                        }, ensure_ascii=False))
                elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        finally:
            self._ws_clients.pop(ws, None)
        return ws

    async def _handle_state(self, request: web.Request) -> web.Response:
        rid = str(request.query.get("room_id") or "").strip() or self.manager.get_first_room_id()
        sess = self.manager.get_room(rid) if rid else None
        return web.json_response({
            "ok": True,
            "app": {"title": APP_TITLE, "version": APP_VERSION},
            "config": self.config.public_snapshot(),
            "rooms": self.manager.get_all_summaries(),
            "active_room_id": rid,
            "active": sess.get_state() if sess else None,
        })

    async def _handle_list_rooms(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "rooms": self.manager.get_all_summaries()})

    async def _handle_add_room(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        raw_room = str(body.get("room") or body.get("live_id") or "").strip()
        auto_start = bool(body.get("auto_start", True))
        task_patch = {
            k: body[k]
            for k in (
                "alias", "schedule_enabled", "schedule_start", "schedule_end",
                "schedule_daily", "offline_stop_minutes", "auto_record",
                "record_quality", "record_format",
            )
            if k in body
        }
        try:
            room_state = await asyncio.to_thread(self.manager.add_room, raw_room, task_patch, auto_start)
            return web.json_response({
                "ok": True,
                "room": room_state,
                "rooms": self.manager.get_all_summaries(),
            })
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def _handle_room_start(self, request: web.Request) -> web.Response:
        lid = request.match_info["live_id"]
        sess = self.manager.get_room(lid)
        if not sess:
            return web.json_response({"ok": False, "error": f"未找到直播间 {lid}"}, status=404)
        st = await asyncio.to_thread(sess.start, True, False)
        return web.json_response({"ok": True, "room": st, "rooms": self.manager.get_all_summaries()})

    async def _handle_room_stop(self, request: web.Request) -> web.Response:
        lid = request.match_info["live_id"]
        sess = self.manager.get_room(lid)
        if not sess:
            return web.json_response({"ok": False, "error": f"未找到直播间 {lid}"}, status=404)
        try:
            body = await request.json()
        except Exception:
            body = {}
        disarm = bool(body.get("disarm_schedule", True))
        st = await asyncio.to_thread(sess.stop, "已手动停止监控", "idle", disarm)
        return web.json_response({"ok": True, "room": st, "rooms": self.manager.get_all_summaries()})

    async def _handle_room_update(self, request: web.Request) -> web.Response:
        lid = request.match_info["live_id"]
        sess = self.manager.get_room(lid)
        if not sess:
            return web.json_response({"ok": False, "error": f"未找到直播间 {lid}"}, status=404)
        try:
            body = await request.json()
        except Exception:
            body = {}
        st = sess.update_task(body)
        return web.json_response({"ok": True, "room": st, "rooms": self.manager.get_all_summaries()})

    async def _handle_room_remove(self, request: web.Request) -> web.Response:
        lid = request.match_info["live_id"]
        removed = await asyncio.to_thread(self.manager.remove_room, lid)
        with self._pending_lock:
            self._pending_by_room.pop(lid, None)
        return web.json_response({
            "ok": removed,
            "rooms": self.manager.get_all_summaries(),
            "next_room_id": self.manager.get_first_room_id(),
        })

    async def _handle_room_clear(self, request: web.Request) -> web.Response:
        lid = request.match_info["live_id"]
        sess = self.manager.get_room(lid)
        if sess:
            sess.clear_history()
        return web.json_response({"ok": True})

    async def _handle_record_start(self, request: web.Request) -> web.Response:
        lid = request.match_info["live_id"]
        sess = self.manager.get_room(lid)
        if not sess:
            return web.json_response({"ok": False, "error": f"未找到直播间 {lid}"}, status=404)
        try:
            body = await request.json()
        except Exception:
            body = {}
        res = await asyncio.to_thread(
            sess.start_recording,
            body.get("quality"),
            body.get("format"),
        )
        return web.json_response(res, status=200 if res.get("ok") else 400)

    async def _handle_record_stop(self, request: web.Request) -> web.Response:
        lid = request.match_info["live_id"]
        sess = self.manager.get_room(lid)
        if not sess:
            return web.json_response({"ok": False, "error": f"未找到直播间 {lid}"}, status=404)
        res = await asyncio.to_thread(sess.stop_recording)
        return web.json_response(res)

    async def _handle_room_ranklist(self, request: web.Request) -> web.Response:
        lid = request.match_info["live_id"]
        sess = self.manager.get_room(lid)
        if not sess:
            return web.json_response({"ok": False, "error": f"未找到直播间 {lid}"}, status=404)
        refresh = request.query.get("refresh", "0") in ("1", "true", "yes")
        data = await asyncio.to_thread(sess.refresh_ranklist) if refresh else sess.stats.get_full_ranklist()
        return web.json_response({"ok": True, "ranklist": data})

    async def _handle_switches(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        patch: dict[str, Any] = {}
        if isinstance(body.get("switches"), dict):
            patch["switches"] = body["switches"]
        if isinstance(body.get("options"), dict):
            patch["options"] = body["options"]
        cfg = self.config.update(patch)
        await self._broadcast_json({"kind": "config", "data": cfg})
        return web.json_response({"ok": True, "config": cfg})

    async def _handle_config(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        cfg = self.config.update(body)
        if "cookie" in body:
            self.manager.reload_cookie(cfg.get("cookie") or "")
        await self._broadcast_json({"kind": "config", "data": cfg})
        return web.json_response({"ok": True, "config": cfg})

    async def _handle_validate_cookie(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        cookie_str = str(body.get("cookie") if body.get("cookie") is not None else self.config.get_cookie())
        test_network = bool(body.get("test_network", True))
        use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
        result = await asyncio.to_thread(validate_cookie_string, cookie_str, test_network, use_proxy)
        return web.json_response({"ok": True, "result": result})

    async def _handle_auto_guest_cookie(self, request: web.Request) -> web.Response:
        use_proxy = bool(self.config.get_options().get("use_system_proxy", False))
        try:
            res = await asyncio.to_thread(auto_fetch_guest_cookie, use_proxy)
            ck = res.get("cookie") or ""
            if ck:
                cfg = self.config.update({"cookie": ck})
                self.manager.reload_cookie(ck)
                await self._broadcast_json({"kind": "config", "data": cfg})
            else:
                cfg = self.config.public_snapshot()
            return web.json_response({"ok": True, "result": res, "config": cfg})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def _handle_ffmpeg_check(self, request: web.Request) -> web.Response:
        preferred = str(request.query.get("path") or self.config.get_recorder_config().get("ffmpeg_path") or "")
        info = await asyncio.to_thread(check_ffmpeg_status, preferred)
        return web.json_response({"ok": True, "ffmpeg": info})

    async def _handle_open_rec_dir(self, request: web.Request) -> web.Response:
        save_dir = self.config.get_recorder_config().get("save_dir") or str(get_default_recordings_dir())
        p = Path(save_dir)
        p.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform == "win32":
                os.startfile(str(p))
            return web.json_response({"ok": True, "path": str(p)})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def _handle_window_pin(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        enabled = bool(body.get("enabled", False))
        res = win32_set_topmost(self.window_title, enabled)
        return web.json_response(res)

    async def _handle_clipboard_read(self, request: web.Request) -> web.Response:
        text = await asyncio.to_thread(win32_clipboard_read)
        return web.json_response({"ok": True, "text": text})

    async def _handle_clipboard_write(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        ok = await asyncio.to_thread(win32_clipboard_write, str(body.get("text") or ""))
        return web.json_response({"ok": ok})

    async def _handle_export_csv(self, request: web.Request) -> web.Response:
        lid = request.match_info["live_id"]
        sess = self.manager.get_room(lid)
        history = sess.get_history(limit=sess.MAX_HISTORY) if sess else []
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(["ID", "时间", "类型", "用户昵称", "财富等级", "粉丝团等级", "内容"])
        type_names = {
            "chat": "聊天弹幕", "gift": "礼物", "like": "点赞", "member": "进场",
            "fansclub": "粉丝团", "stats": "观看统计", "social": "关注/分享", "system": "系统",
        }
        for ev in history:
            u = ev.get("user") or {}
            writer.writerow([
                ev.get("id", ""), ev.get("time", ""),
                type_names.get(ev.get("type", ""), ev.get("type", "")),
                u.get("nickname", ""), u.get("pay_level", 0), u.get("fans_level", 0),
                ev.get("content", ""),
            ])
        filename = f"douyin_live_{lid}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        return web.Response(
            text=buf.getvalue(),
            headers={
                "Content-Type": "text/csv; charset=utf-8",
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    async def _handle_export_ranklist_csv(self, request: web.Request) -> web.Response:
        lid = request.match_info["live_id"]
        sess = self.manager.get_room(lid)
        rk = sess.stats.get_full_ranklist() if sess else {"items": []}
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(["排名", "抖音昵称", "抖音号", "用户ID", "财富等级", "贡献值(音浪)", "占比(%)", "估算流水(元)"])
        for item in rk.get("items") or []:
            sc = int(item.get("score") or 0)
            writer.writerow([
                item.get("display_rank", ""), item.get("nickname", ""), item.get("display_id", ""),
                item.get("user_id", ""), item.get("pay_level", 0), sc,
                item.get("share_pct", 0.0), f"{sc / 10.0:.1f}",
            ])
        filename = f"douyin_ranklist_{lid}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        return web.Response(
            text=buf.getvalue(),
            headers={
                "Content-Type": "text/csv; charset=utf-8",
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )
