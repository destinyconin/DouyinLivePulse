# -*- coding: utf-8 -*-
"""
Desktop application entry point for Douyin Live Pulse (v2.0.0).
Launches the multi-room telemetry server, FFmpeg recorder coordinator,
and native Edge WebView2 desktop window via pywebview.
"""

from __future__ import annotations

import argparse
import ctypes
import re
import sys
import urllib.parse
import webbrowser
from pathlib import Path

from loguru import logger

from app import APP_NAME, APP_TITLE, APP_VERSION
from app.paths import (
    get_data_dir,
    get_logs_dir,
    get_resource_path,
    get_writable_data_root,
    is_valid_ffmpeg_path,
    win32_reveal_file,
)
from app.web_server import LocalAppServer, win32_set_topmost

ALLOWED_VIDEO_EXTS = {".mp4", ".ts", ".flv", ".mkv"}


def _acquire_single_instance_mutex(window_title: str):
    """Prevent launching duplicate desktop instances on Windows; focus existing window if already open."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\DouyinLivePulse_Desktop_Mutex_v5")
        if handle and kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            try:
                user32 = ctypes.windll.user32
                hwnd = user32.FindWindowW(None, window_title)
                if hwnd:
                    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                    user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
            kernel32.CloseHandle(handle)
            return False
        return handle
    except Exception:
        return None


def _configure_logging(verbose: bool = False) -> None:
    logger.remove()
    if sys.stderr is not None:
        logger.add(
            sys.stderr,
            level="DEBUG" if verbose else "INFO",
            format="<green>{time:HH:mm:ss}</green> | <level>{level:<7}</level> | {message}",
        )
    log_file = get_logs_dir() / "app.log"
    logger.add(
        str(log_file),
        level="INFO",
        rotation="5 MB",
        retention="7 days",
        encoding="utf-8",
    )


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(f"DouyinLivePulse.Desktop.{APP_VERSION}")
    except Exception:
        pass


class DesktopApi:
    """Bridge exposed to window.pywebview.api inside WebView2."""

    LOGIN_COOKIE_KEYS = {"sessionid", "sessionid_ss", "sid_tt", "sid_guard", "uid_tt", "uid_tt_ss"}
    YT_SAPISID_KEYS = {"SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID"}
    PLATFORM_DOMAIN_SUFFIX = {
        "douyin": "douyin.com",
        "tiktok": "tiktok.com",
        "youtube": "youtube.com",
    }

    def __init__(self, server: LocalAppServer) -> None:
        self._server = server
        self._window = None
        self._login_win = None
        self._login_stop = None
        self._login_platform = "douyin"
        self._login_bound_uid: int | None = None
        self._login_captured = False
        self._last_login_uid: int | None = None

    def close_login_window(self) -> None:
        """Forcibly close any active built-in login window and clear cached browser cookies on logout/switch."""
        if self._login_stop is not None:
            try:
                self._login_stop.set()
            except Exception:
                pass
        win = self._login_win
        self._login_win = None
        self._login_bound_uid = None
        self._login_captured = False
        if win is not None:
            try:
                if hasattr(win, "clear_cookies"):
                    win.clear_cookies()
            except Exception:
                pass
            try:
                win.destroy()
            except Exception:
                pass

    def _validate_user_video_path(self, tenant, raw_path: str) -> Path:
        raw = str(raw_path or "").strip()
        if not raw or raw.startswith("\\\\") or raw.startswith("//"):
            raise ValueError("文件路径无效或不允许访问网络共享路径")
        p = Path(raw).expanduser().resolve()
        if not p.is_file():
            # Live MP4 recording staging file fallback
            staging = p.with_suffix(".recording.ts")
            if staging.is_file():
                p = staging
            else:
                raise FileNotFoundError("磁盘视频文件不存在")
        if p.suffix.lower() not in ALLOWED_VIDEO_EXTS:
            raise PermissionError("出于安全限制，仅允许打开本地录制视频文件 (.mp4/.ts/.flv/.mkv)")
        allowed_dirs = set(self._server.db.list_user_recording_dirs(tenant.user_id))
        save_dir = str(tenant.config.get_recorder_config().get("save_dir") or "").strip()
        if save_dir:
            try:
                allowed_dirs.add(Path(save_dir).resolve())
            except Exception:
                pass
        if not any(p.parent == d or d in p.parents for d in allowed_dirs):
            raise PermissionError("该文件不属于当前账号的录制目录，拒绝访问")
        return p

    def attach_window(self, window) -> None:
        self._window = window

    def toggle_on_top(self, enabled: bool) -> dict:
        """Non-blocking Win32 SWP_ASYNCWINDOWPOS toggle (fixes freeze on Windows WinForms)."""
        return win32_set_topmost(self._server.window_title, bool(enabled))

    def open_live_page(self, live_id: str) -> dict:
        clean = str(live_id or "").strip()
        low = clean.lower()
        if low.startswith("tw:"):
            login = clean[3:].strip().lower()
            if re.fullmatch(r"[a-z0-9_]{2,25}", login):
                webbrowser.open(f"https://www.twitch.tv/{urllib.parse.quote(login, safe='')}")
                return {"ok": True}
        if low.startswith("yt:"):
            rest = clean[3:].strip()
            if rest.lower().startswith("v:") and re.fullmatch(r"[A-Za-z0-9_\-]{11}", rest[2:]):
                webbrowser.open(f"https://www.youtube.com/watch?v={urllib.parse.quote(rest[2:], safe='')}")
                return {"ok": True}
            if rest.startswith("@") and re.fullmatch(r"@[A-Za-z0-9_.\-]{2,60}", rest):
                webbrowser.open(f"https://www.youtube.com/{urllib.parse.quote(rest, safe='@._-')}/live")
                return {"ok": True}
            if re.fullmatch(r"UC[A-Za-z0-9_\-]{22}", rest):
                webbrowser.open(f"https://www.youtube.com/channel/{urllib.parse.quote(rest, safe='')}/live")
                return {"ok": True}
        if low.startswith("tt:"):
            uid = clean[3:].strip().lstrip("@")
            if re.fullmatch(r"[A-Za-z0-9_.]{2,32}", uid):
                webbrowser.open(f"https://www.tiktok.com/@{urllib.parse.quote(uid, safe='._')}/live")
                return {"ok": True}
        if clean and clean.isdigit():
            webbrowser.open(f"https://live.douyin.com/{clean}")
            return {"ok": True}
        webbrowser.open("https://live.douyin.com/")
        return {"ok": True}

    @classmethod
    def _domain_matches_platform(cls, domain_or_host: str, platform: str) -> bool:
        suffix = cls.PLATFORM_DOMAIN_SUFFIX.get(platform, "douyin.com")
        d = str(domain_or_host or "").strip().lower().lstrip(".")
        return d == suffix or d.endswith("." + suffix)

    @classmethod
    def _is_window_on_platform(cls, win, platform: str) -> bool:
        try:
            cur_url = str(win.get_current_url() or "").strip()
        except Exception:
            cur_url = ""
        if not cur_url:
            return False
        host = (urllib.parse.urlparse(cur_url).hostname or "").strip().lower()
        return cls._domain_matches_platform(host, platform)

    @classmethod
    def _extract_cookies_from_window(cls, win, platform: str = "douyin") -> tuple[dict[str, str], str]:
        """Strictly harvest cookies belonging ONLY to the target platform domain (never accounts.google.com or 127.0.0.1)."""
        raw_list = win.get_cookies() or []
        suffix = cls.PLATFORM_DOMAIN_SUFFIX.get(platform, "douyin.com")
        scored: list[tuple[int, str, str]] = []
        for item in raw_list:
            for name, morsel in item.items():
                val = re.sub(r"[\r\n\x00]+", "", str(getattr(morsel, "value", "") or ""))
                if not name or not val:
                    continue
                dom = ""
                try:
                    dom = str(morsel["domain"] or "").strip().lower()
                except Exception:
                    dom = ""
                # Strictly require matching domain attribute when present (or verify current page host matches)
                if dom:
                    if not cls._domain_matches_platform(dom, platform):
                        continue
                    d_clean = dom.lstrip(".")
                    prio = 2 if d_clean == suffix else (1 if d_clean == f"www.{suffix}" else 0)
                else:
                    if not cls._is_window_on_platform(win, platform):
                        continue
                    prio = 0
                scored.append((prio, str(name), val))
        scored.sort(key=lambda x: x[0])
        merged: dict[str, str] = {}
        for _, k, v in scored:
            merged[k] = v
        cookie_str = "; ".join(f"{k}={v}" for k, v in merged.items() if v != "")
        return merged, cookie_str

    @classmethod
    def _has_platform_login(cls, merged: dict[str, str], platform: str) -> bool:
        if platform == "youtube":
            # Require BOTH YouTube's LOGIN_INFO and SAPISID on .youtube.com (never trigger mid-redirect on accounts.google.com!)
            return bool(merged.get("LOGIN_INFO")) and any(merged.get(k) for k in cls.YT_SAPISID_KEYS)
        return any(merged.get(k) for k in cls.LOGIN_COOKIE_KEYS)

    def _tenant(self):
        t = self._server.get_desktop_tenant()
        if t is None:
            raise RuntimeError("请先登录账号后再使用此功能")
        return t

    def _save_captured_cookie(
        self,
        merged: dict[str, str],
        cookie_str: str,
        is_logged_in: bool,
        platform: str = "douyin",
    ) -> dict:
        tenant = self._tenant()
        raw_p = str(platform or "").lower()
        plat = raw_p if raw_p in ("tiktok", "youtube") else "douyin"
        if plat == "tiktok":
            cfg = tenant.config.update({"tiktok_cookie": cookie_str})
            if hasattr(tenant.manager, "reload_tiktok_cookie"):
                tenant.manager.reload_tiktok_cookie(cookie_str)
        elif plat == "youtube":
            cfg = tenant.config.update({"youtube_cookie": cookie_str})
            if hasattr(tenant.manager, "reload_youtube_cookie"):
                tenant.manager.reload_youtube_cookie(cookie_str)
        else:
            cfg = tenant.config.update({"cookie": cookie_str})
            tenant.manager.reload_cookie(cookie_str)
        payload = {
            "status": "captured",
            "platform": plat,
            "is_logged_in": is_logged_in,
            "token_count": len(merged),
            "has_ttwid": bool(merged.get("ttwid")),
            "cookie": cookie_str,
            "config": cfg,
        }
        self._server.notify_cookie_event(payload)
        return payload

    def auto_fetch_cookie_login(self, live_id: str = "", platform: str = "douyin") -> dict:
        """Open a built-in isolated WebView2 Douyin/TikTok/YouTube login window and auto-capture full Cookies."""
        import threading
        import webview

        try:
            tenant = self._tenant()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        bound_uid = int(tenant.user_id)

        raw_p = str(platform or "").lower()
        plat = raw_p if raw_p in ("tiktok", "youtube") else "douyin"
        if self._login_win is not None:
            if self._login_platform == plat and self._login_bound_uid == bound_uid:
                try:
                    self._login_win.restore()
                except Exception:
                    pass
                return {"ok": True, "status": "already_open", "platform": plat}
            self.close_login_window()

        clean_id = str(live_id or "").strip()
        if plat == "tiktok":
            target_url = "https://www.tiktok.com/login"
            win_title = "登录 TikTok · 自动获取 Cookie（登录成功后自动捕获）"
        elif plat == "youtube":
            target_url = "https://www.youtube.com/"
            win_title = "登录 YouTube · 自动获取 Cookie（登录成功后自动捕获）"
        else:
            target_url = f"https://live.douyin.com/{clean_id}" if (clean_id and clean_id.isdigit()) else "https://live.douyin.com/"
            win_title = "登录抖音 · 自动获取 Cookie（登录成功后自动捕获）"

        stop_evt = threading.Event()
        self._login_stop = stop_evt
        self._login_platform = plat
        self._login_bound_uid = bound_uid
        self._login_captured = False

        switched_account = (self._last_login_uid is not None and self._last_login_uid != bound_uid)
        self._last_login_uid = bound_uid

        login_win = webview.create_window(
            title=win_title,
            url=target_url,
            width=1020,
            height=720,
            resizable=True,
        )
        self._login_win = login_win

        def _on_login_closed():
            stop_evt.set()
            if self._login_win is login_win:
                self._login_win = None
                self._login_bound_uid = None
            if not self._login_captured:
                self._server.notify_cookie_event({"status": "closed", "platform": plat})

        login_win.events.closed += _on_login_closed

        def _poll_cookies():
            self._server.notify_cookie_event({"status": "waiting", "platform": plat})
            if stop_evt.wait(1.8):
                return
            if switched_account:
                try:
                    if hasattr(login_win, "clear_cookies"):
                        login_win.clear_cookies()
                        login_win.load_url(target_url)
                        stop_evt.wait(1.5)
                except Exception:
                    pass
            while not stop_evt.is_set():
                try:
                    cur_t = self._server.get_desktop_tenant()
                    if cur_t is None or int(cur_t.user_id) != bound_uid:
                        # Account logged out or switched -> abort immediately without leaking Cookie!
                        self.close_login_window()
                        return
                    # Strictly wait until the window has redirected back to the target platform domain
                    if not self._is_window_on_platform(login_win, plat):
                        stop_evt.wait(1.0)
                        continue
                    merged, cookie_str = self._extract_cookies_from_window(login_win, plat)
                    has_login = self._has_platform_login(merged, plat)
                    if has_login and cookie_str:
                        stop_evt.wait(1.5)
                        try:
                            if self._is_window_on_platform(login_win, plat):
                                merged2, cookie_str2 = self._extract_cookies_from_window(login_win, plat)
                                if len(cookie_str2) >= len(cookie_str):
                                    merged, cookie_str = merged2, cookie_str2
                        except Exception:
                            pass
                        cur_t2 = self._server.get_desktop_tenant()
                        if cur_t2 is None or int(cur_t2.user_id) != bound_uid:
                            self.close_login_window()
                            return
                        self._save_captured_cookie(merged, cookie_str, is_logged_in=True, platform=plat)
                        self._login_captured = True
                        logger.info(f"内置登录自动捕获 {plat} Cookie 成功（uid={bound_uid}，共 {len(merged)} 个字段）")
                        try:
                            login_win.destroy()
                        except Exception:
                            pass
                        return
                except Exception as exc:
                    logger.debug(f"轮询登录窗口 Cookie 异常: {exc}")
                stop_evt.wait(1.0)

        threading.Thread(target=_poll_cookies, name="AutoCookiePoller", daemon=True).start()
        return {"ok": True, "status": "opened", "platform": plat}

    def capture_login_window_now(self, expected_platform: str = "") -> dict:
        win = self._login_win
        if win is None:
            return {"ok": False, "error": "当前未打开内置登录窗口"}
        try:
            tenant = self._tenant()
            if self._login_bound_uid is not None and int(tenant.user_id) != int(self._login_bound_uid):
                self.close_login_window()
                return {"ok": False, "error": "账号已切换，请重新打开内置登录窗口"}
            plat = self._login_platform
            exp = str(expected_platform or "").strip().lower()
            if exp and exp != plat:
                return {"ok": False, "error": f"当前打开的是【{plat}】登录窗口，请先切换回对应标签或重新打开【{exp}】登录窗口"}
            if not self._is_window_on_platform(win, plat):
                return {"ok": False, "error": f"请等待登录跳转回到 {self.PLATFORM_DOMAIN_SUFFIX.get(plat, plat)} 主站后再抓取"}
            merged, cookie_str = self._extract_cookies_from_window(win, plat)
            if not cookie_str:
                return {"ok": False, "error": "暂未读取到目标平台 Cookie，请等待页面加载完成"}
            has_login = self._has_platform_login(merged, plat)
            if self._login_stop:
                self._login_stop.set()
            payload = self._save_captured_cookie(merged, cookie_str, is_logged_in=has_login, platform=plat)
            self._login_captured = True
            try:
                win.destroy()
            except Exception:
                pass
            return {"ok": True, **payload}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_data_dir(self) -> dict:
        """Open local recordings/logs folder safely (requires active login)."""
        try:
            tenant = self._tenant()
            user = self._server.db.get_user_by_id(tenant.user_id) or {}
            # In cloud-auth mode, open logs dir for non-admins so .cloud_session / full DB stay out of sight
            if self._server.cloud_auth is not None and user.get("role") != "admin":
                d = get_logs_dir()
            else:
                d = get_writable_data_root()
            if sys.platform == "win32":
                import os
                os.startfile(str(d))
            else:
                webbrowser.open(d.as_uri())
            return {"ok": True, "path": str(d)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_recordings_folder(self, folder: str = "") -> dict:
        """Open the authenticated user's local recordings folder in Windows Explorer."""
        try:
            tenant = self._tenant()
            default_dir = tenant.config.get_recorder_config().get("save_dir", "")
            cand = str(folder or "").strip()
            if cand:
                if cand.startswith("\\\\") or cand.startswith("//"):
                    return {"ok": False, "error": "不支持打开网络共享 UNC 路径"}
                p = Path(cand).expanduser().resolve()
                if not p.is_dir():
                    p = Path(default_dir).expanduser().resolve()
            else:
                p = Path(default_dir).expanduser().resolve()
            p.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                import os
                os.startfile(str(p))
            else:
                webbrowser.open(p.as_uri())
            return {"ok": True, "path": str(p)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def reveal_file(self, file_path: str) -> dict:
        """Open OS file manager and highlight the exact video/clip file (strictly scoped to user recordings)."""
        try:
            tenant = self._tenant()
            p = self._validate_user_video_path(tenant, file_path)
            win32_reveal_file(p)
            return {"ok": True, "path": str(p)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_file_external(self, file_path: str) -> dict:
        """Play a recorded video using default OS media player (strictly video files inside user recording dirs)."""
        try:
            tenant = self._tenant()
            p = self._validate_user_video_path(tenant, file_path)
            if sys.platform == "win32":
                import os
                os.startfile(str(p))
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(["open", str(p)])
            else:
                webbrowser.open(p.as_uri())
            return {"ok": True, "path": str(p)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def pick_folder_dialog(self, initial_dir: str = "") -> dict:
        """Open native OS folder picker without modifying global config (requires active login)."""
        if self._window is None:
            return {"ok": False, "error": "window_unavailable"}
        import webview
        try:
            tenant = self._tenant()
            dialog_type = getattr(webview, "FileDialog", None)
            folder_mode = dialog_type.FOLDER if dialog_type else webview.FOLDER_DIALOG
            init_d = str(initial_dir or "").strip()
            if not init_d or not Path(init_d).is_dir():
                init_d = tenant.config.get_recorder_config().get("save_dir", "")
            kwargs = {"directory": init_d} if init_d and Path(init_d).is_dir() else {}
            target = self._window.create_file_dialog(folder_mode, **kwargs)
            if not target:
                return {"ok": False, "cancelled": True}
            path_str = target[0] if isinstance(target, (list, tuple)) else str(target)
            return {"ok": True, "path": str(Path(path_str).resolve())}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def pick_recordings_folder(self) -> dict:
        if self._window is None:
            return {"ok": False, "error": "window_unavailable"}
        res = self.pick_folder_dialog()
        if not res.get("ok"):
            return res
        path_str = res["path"]
        try:
            cfg = self._tenant().config.update({"recorder": {"save_dir": path_str}})
            self._server.notify_config_updated(cfg)
            return {"ok": True, "path": path_str, "config": cfg}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def pick_ffmpeg_exe(self) -> dict:
        if self._window is None:
            return {"ok": False, "error": "window_unavailable"}
        import webview
        try:
            tenant = self._tenant()
            dialog_type = getattr(webview, "FileDialog", None)
            open_mode = dialog_type.OPEN if dialog_type else webview.OPEN_DIALOG
            target = self._window.create_file_dialog(
                open_mode,
                file_types=("FFmpeg 可执行程序 (ffmpeg.exe)", "All files (*.*)"),
            )
            if not target:
                return {"ok": False, "cancelled": True}
            path_str = target[0] if isinstance(target, (list, tuple)) else str(target)
            if not is_valid_ffmpeg_path(path_str):
                return {"ok": False, "error": "请选择有效的 ffmpeg.exe 可执行文件"}
            cfg = tenant.config.update({"recorder": {"ffmpeg_path": path_str}})
            self._server.notify_config_updated(cfg)
            return {"ok": True, "path": path_str, "config": cfg}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_ranklist_csv_dialog(self, live_id: str = "") -> dict:
        if self._window is None:
            return {"ok": False, "error": "window_unavailable"}
        import csv
        import time
        import webview

        mgr = self._tenant().manager
        rid = str(live_id or "").strip() or mgr.get_first_room_id()
        sess = mgr.get_room(rid) if rid else None
        if not sess:
            return {"ok": False, "error": "当前未选中直播间"}

        safe_rid = re.sub(r"[^A-Za-z0-9_.\-]", "_", rid).strip("._") or "room"
        default_name = f"douyin_ranklist_{safe_rid}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        try:
            dialog_type = getattr(webview, "FileDialog", None)
            save_mode = dialog_type.SAVE if dialog_type else webview.SAVE_DIALOG
            target = self._window.create_file_dialog(
                save_mode,
                save_filename=default_name,
                file_types=("CSV 表格 (*.csv)", "All files (*.*)"),
            )
            if not target:
                return {"ok": False, "cancelled": True}
            path_str = target[0] if isinstance(target, (list, tuple)) else str(target)
            out_path = Path(path_str)
            rk = sess.stats.get_full_ranklist()
            items = rk.get("items") or []
            with out_path.open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["排名", "抖音昵称", "抖音号", "用户ID", "财富等级", "贡献值(音浪)", "占比(%)", "估算流水(元)"])
                for item in items:
                    sc = int(item.get("score") or 0)
                    writer.writerow([
                        item.get("display_rank", ""), item.get("nickname", ""), item.get("display_id", ""),
                        item.get("user_id", ""), item.get("pay_level", 0), sc,
                        item.get("share_pct", 0.0), f"{sc / 10.0:.1f}",
                    ])
            return {"ok": True, "path": str(out_path), "count": len(items)}
        except Exception as exc:
            logger.error(f"导出贡献榜 CSV 失败: {exc}")
            return {"ok": False, "error": str(exc)}

    def save_csv_dialog(self, live_id: str = "") -> dict:
        if self._window is None:
            return {"ok": False, "error": "window_unavailable"}
        import csv
        import time
        import webview

        mgr = self._tenant().manager
        rid = str(live_id or "").strip() or mgr.get_first_room_id()
        sess = mgr.get_room(rid) if rid else None
        if not sess:
            return {"ok": False, "error": "当前未选中直播间"}

        safe_rid = re.sub(r"[^A-Za-z0-9_.\-]", "_", rid).strip("._") or "room"
        default_name = f"douyin_live_{safe_rid}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        try:
            dialog_type = getattr(webview, "FileDialog", None)
            save_mode = dialog_type.SAVE if dialog_type else webview.SAVE_DIALOG
            target = self._window.create_file_dialog(
                save_mode,
                save_filename=default_name,
                file_types=("CSV 表格 (*.csv)", "All files (*.*)"),
            )
            if not target:
                return {"ok": False, "cancelled": True}
            path_str = target[0] if isinstance(target, (list, tuple)) else str(target)
            out_path = Path(path_str)
            history = sess.get_history(limit=sess.MAX_HISTORY)
            type_names = {
                "chat": "聊天弹幕", "gift": "礼物", "like": "点赞", "member": "进场",
                "fansclub": "粉丝团", "stats": "观看统计", "social": "关注/分享", "system": "系统",
            }
            with out_path.open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["ID", "时间", "类型", "用户昵称", "财富等级", "粉丝团等级", "内容"])
                for ev in history:
                    u = ev.get("user") or {}
                    writer.writerow([
                        ev.get("id", ""), ev.get("time", ""),
                        type_names.get(ev.get("type", ""), ev.get("type", "")),
                        u.get("nickname", ""), u.get("pay_level", 0), u.get("fans_level", 0),
                        ev.get("content", ""),
                    ])
            return {"ok": True, "path": str(out_path), "count": len(history)}
        except Exception as exc:
            logger.error(f"导出 CSV 失败: {exc}")
            return {"ok": False, "error": str(exc)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--server-only", action="store_true", help="仅启动本地 Web 服务（用于浏览器调试或 VPS 服务端）")
    parser.add_argument("--port", type=int, default=0, help="指定本地服务端口（默认自动分配）")
    parser.add_argument("--cloud-auth-url", type=str, default=None, help="桌面版云端用户认证服务器地址（默认 https://wuliao.xxbot.org）")
    parser.add_argument("--debug", action="store_true", help="开启 WebView DevTools 与详细日志")
    args = parser.parse_args(argv)

    _configure_logging(verbose=args.debug)
    _set_windows_app_id()

    mutex_handle = None
    if not args.server_only:
        mutex_handle = _acquire_single_instance_mutex(APP_TITLE)
        if mutex_handle is False:
            return 0

    server = LocalAppServer(
        port=args.port,
        window_title=APP_TITLE,
        desktop_mode=not args.server_only,
        cloud_auth_url=args.cloud_auth_url,
    )
    url = server.start()

    if args.server_only:
        import faulthandler
        import signal
        import time

        if hasattr(signal, "SIGUSR1"):
            try:
                faulthandler.register(signal.SIGUSR1, file=sys.stderr, all_threads=True, chain=False)
            except Exception:
                pass

        stop_evt = False
        stop_sig = 0

        def _on_signal(signum, _frame):
            nonlocal stop_evt, stop_sig
            # Never call logger inside a POSIX signal handler (can deadlock on loguru's internal lock)
            stop_sig = signum
            stop_evt = True

        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)
        if getattr(server, "bootstrap_info", None):
            bi = server.bootstrap_info
            logger.info(f"初始管理员账号: {bi['username']} | 密码: {bi['password']} | 初始邀请码: {', '.join(bi['invite_codes'])}")
        logger.info(f"Running in server-only mode: {url} (Press Ctrl+C to stop)")
        try:
            while not stop_evt:
                time.sleep(0.5)
            if stop_sig:
                logger.info(f"收到停止信号 ({stop_sig})，正在优雅保存历史数据与录制文件...")
        except KeyboardInterrupt:
            pass
        finally:
            server.stop()
        return 0

    import webview

    api = DesktopApi(server)
    server.set_on_desktop_logout_hook(api.close_login_window)
    bg_color = "#1E222B" if server.db.get_latest_theme() == "dark" else "#FAF9F5"
    win_w, win_h = 1400, 900
    if sys.platform == "win32":
        try:
            sw = ctypes.windll.user32.GetSystemMetrics(0)
            sh = ctypes.windll.user32.GetSystemMetrics(1)
            if sw > 0 and sh > 0:
                win_w = max(1080, min(1440, int(sw * 0.88)))
                win_h = max(720, min(920, int(sh * 0.88)))
        except Exception:
            pass
    window = webview.create_window(
        title=APP_TITLE,
        url=url,
        js_api=api,
        width=win_w,
        height=win_h,
        min_size=(1040, 680),
        resizable=True,
        text_select=True,
        background_color=bg_color,
    )
    api.attach_window(window)

    def _on_closing():
        """Guard against accidental window close while active recordings or live monitors are running."""
        try:
            tenant = server.get_desktop_tenant()
            if tenant is None:
                return True
            rooms = tenant.manager.get_all_summaries()
            rec_cnt = sum(
                1 for r in rooms
                if (r.get("recording") or {}).get("recording") or (r.get("recording") or {}).get("finalizing")
            )
            mon_cnt = sum(1 for r in rooms if r.get("running"))
            if rec_cnt <= 0 and mon_cnt <= 0:
                return True
            if sys.platform == "win32":
                parts = []
                if rec_cnt > 0:
                    parts.append(f"{rec_cnt} 个直播间正在录制视频")
                if mon_cnt > 0:
                    parts.append(f"{mon_cnt} 个直播间正在实时监控")
                tip = (
                    f"当前有 {'、'.join(parts)}。\n\n"
                    "关闭软件将停止所有后台监控并封装保存正在录制的视频。\n"
                    "如需继续后台录制，请点击「否」并最小化窗口。\n\n"
                    "确定要退出软件吗？"
                )
                # MB_YESNO (0x4) | MB_ICONWARNING (0x30) | MB_DEFBUTTON2 (0x100) | MB_TOPMOST (0x40000)
                ans = ctypes.windll.user32.MessageBoxW(0, tip, f"{APP_TITLE} · 确认退出", 0x40134)
                return ans == 6  # IDYES == 6
        except Exception as exc:
            logger.debug(f"关闭前状态检查异常: {exc}")
        return True

    def _on_closed():
        logger.info("主窗口已关闭，正在停止所有直播监控与 FFmpeg 录制进程...")
        server.stop()

    window.events.closing += _on_closing
    window.events.closed += _on_closed

    icon_path = get_resource_path("assets", "icon.ico")
    if not icon_path.is_file():
        icon_path = get_resource_path("assets", "icon.png")

    webview_cache = get_data_dir() / "webview_cache"
    webview_cache.mkdir(parents=True, exist_ok=True)

    try:
        webview.start(
            gui="edgechromium",
            debug=args.debug,
            private_mode=False,
            storage_path=str(webview_cache),
            icon=str(icon_path) if icon_path.is_file() else None,
        )
    except Exception as exc:
        logger.warning(f"桌面 WebView2 窗口启动失败（可能未安装 Edge WebView2 运行时），已自动切换默认浏览器打开: {exc}")
        webbrowser.open(url)
        if sys.platform == "win32":
            try:
                ctypes.windll.user32.MessageBoxW(
                    0,
                    f"未检测到 Edge WebView2 桌面内核，已为您在默认浏览器打开工作台：\n{url}\n\n"
                    "您可在页面左侧「工具环境」中一键部署 WebView2 与 FFmpeg。\n"
                    "点击「确定」将关闭本地后台服务。",
                    APP_TITLE,
                    0x40,
                )
            except Exception:
                import time
                try:
                    while True:
                        time.sleep(1.0)
                except KeyboardInterrupt:
                    pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
