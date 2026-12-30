# -*- coding: utf-8 -*-
"""
External Tools & Runtime Environment Manager (工具环境检测与一键自动部署引擎).

Handles detection & one-click zero-config installation of external tools needed for
local Windows desktop (.exe) and self-hosted deployments:
- ffmpeg + ffprobe (required for live lossless recording, TS->MP4 remux, highlight clipping)
- aria2c (optional 16-thread high-speed cloud video downloader)
- Microsoft Edge WebView2 Runtime (Windows desktop window engine)
- Cookie login runtime (built-in WebView2 window on Desktop; Playwright Chromium on server)
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from app.paths import (
    detect_aria2_binary,
    detect_ffmpeg_binary,
    detect_ffprobe_binary,
    detect_ytdlp_binary,
    get_tools_dir,
    get_writable_data_root,
    is_frozen,
)

USER_AGENT = "DouyinLivePulse-ToolsInstaller/5.1 (Windows NT 10.0; Win64; x64)"

YTDLP_WIN64_MIRRORS: tuple[str, ...] = (
    "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe",
    "https://gh-proxy.com/https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe",
)

YTDLP_LINUX_X64_MIRRORS: tuple[str, ...] = (
    "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux",
    "https://gh-proxy.com/https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux",
)

YTDLP_LINUX_ARM64_MIRRORS: tuple[str, ...] = (
    "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux_aarch64",
    "https://gh-proxy.com/https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux_aarch64",
)

YTDLP_SHA256_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/SHA2-256SUMS"

FFMPEG_WIN64_MIRRORS: tuple[str, ...] = (
    "https://gh-proxy.com/https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
)

FFMPEG_LINUX_X64_MIRRORS: tuple[str, ...] = (
    "https://gh-proxy.com/https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz",
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz",
)

FFMPEG_LINUX_ARM64_MIRRORS: tuple[str, ...] = (
    "https://gh-proxy.com/https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linuxarm64-gpl.tar.xz",
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linuxarm64-gpl.tar.xz",
)

ARIA2_WIN64_MIRRORS: tuple[str, ...] = (
    "https://gh-proxy.com/https://github.com/aria2/aria2/releases/download/release-1.37.0/aria2-1.37.0-win-64bit-build1.zip",
    "https://github.com/aria2/aria2/releases/download/release-1.37.0/aria2-1.37.0-win-64bit-build1.zip",
)

WEBVIEW2_BOOTSTRAPPER_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"


def _creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _run_version(binary: str, flag: str = "-version") -> tuple[bool, str]:
    if not binary:
        return False, ""
    try:
        proc = subprocess.run(
            [binary, flag],
            capture_output=True,
            text=True,
            timeout=6,
            creationflags=_creation_flags(),
        )
        out = (proc.stdout or proc.stderr or "").strip()
        first = out.splitlines()[0].strip() if out else ""
        return proc.returncode == 0, first
    except Exception:
        return False, ""


def _detect_windows_webview2() -> tuple[bool, str]:
    """Detect Microsoft Edge WebView2 Runtime on Windows via Registry."""
    if sys.platform != "win32":
        return True, "非 Windows 平台无需安装"
    try:
        import winreg  # type: ignore

        guid = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
        keys = [
            (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{guid}"),
            (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"),
            (winreg.HKEY_CURRENT_USER, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"),
        ]
        for hive, sub in keys:
            try:
                with winreg.OpenKey(hive, sub) as k:
                    ver, _ = winreg.QueryValueEx(k, "pv")
                    if ver and str(ver) not in ("", "0.0.0.0"):
                        return True, f"WebView2 {ver}"
            except OSError:
                continue
    except Exception:
        pass
    return False, ""


def _detect_playwright_status(desktop_mode: bool) -> dict[str, Any]:
    if desktop_mode:
        return {
            "id": "cookie_login",
            "name": "抖音 / TikTok 登录抓 Cookie",
            "category": "核心功能",
            "required": False,
            "available": True,
            "deployable": False,
            "version": "桌面内置 WebView2 登录窗口",
            "path": "内置组件（无需额外下载）",
            "desc": "桌面端已内置官方网页登录窗口，打开登录抖音或 TikTok 后自动捕获完整 Cookie，无需安装 Playwright。",
            "impact": "",
        }
    has_pkg = False
    has_browser = False
    ver_str = ""
    try:
        import playwright  # noqa: F401
        has_pkg = True
        ver_str = "Playwright 已安装"
        cache_candidates = [
            Path.home() / ".cache" / "ms-playwright",
            Path(os.environ.get("LOCALAPPDATA") or "") / "ms-playwright",
        ]
        for root in cache_candidates:
            if root.is_dir() and any(p.name.startswith("chromium") for p in root.iterdir()):
                has_browser = True
                break
    except Exception:
        has_pkg = False

    return {
        "id": "playwright",
        "name": "云端扫码浏览器 (Playwright Chromium)",
        "category": "可选增强",
        "required": False,
        "available": has_pkg and has_browser,
        "deployable": has_pkg and (not has_browser) and (not is_frozen()),
        "version": f"{ver_str} · Chromium 就绪" if (has_pkg and has_browser) else ("缺少 Chromium 浏览器内核" if has_pkg else "未安装 Playwright（可用手动粘贴 cURL/Cookie）"),
        "path": "",
        "desc": "用于云端网页版手机扫码一键登录获取抖音/TikTok Cookie（不安装也可直接粘贴 Cookie/cURL 使用）。",
        "impact": "影响网页端手机扫码登录功能",
    }


class ToolsManager:
    """Thread-safe tool detector and background one-click installer with live progress telemetry."""

    def __init__(self, on_progress: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._on_progress = on_progress

    def _emit_job(self, tool_id: str, **patch: Any) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.setdefault(
                tool_id,
                {
                    "tool": tool_id,
                    "running": True,
                    "done": False,
                    "ok": False,
                    "stage": "init",
                    "percent": 0.0,
                    "downloaded_mb": 0.0,
                    "total_mb": 0.0,
                    "speed_mbs": 0.0,
                    "message": "准备中...",
                    "error": "",
                    "updated_at": time.time(),
                },
            )
            job.update(patch)
            job["updated_at"] = time.time()
            snap = dict(job)
        if self._on_progress:
            try:
                self._on_progress(snap)
            except Exception:
                pass
        return snap

    def get_jobs_snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._jobs.items()}

    def get_status(self, desktop_mode: bool = False, preferred_ffmpeg: str = "") -> dict[str, Any]:
        ff_path = detect_ffmpeg_binary(preferred_ffmpeg)
        ff_ok, ff_ver = _run_version(ff_path, "-version")
        fp_path = detect_ffprobe_binary(ff_path)
        fp_ok, _ = _run_version(fp_path, "-version")

        aria_path = detect_aria2_binary()
        aria_ok, aria_ver = _run_version(aria_path, "--version")

        ytdlp_path = detect_ytdlp_binary()
        ytdlp_ok, ytdlp_ver = _run_version(ytdlp_path, "--version")

        wv2_ok, wv2_ver = _detect_windows_webview2()

        can_deploy_ffmpeg = sys.platform == "win32" or (sys.platform.startswith("linux") and platform.machine().lower() in ("x86_64", "amd64", "aarch64", "arm64"))
        can_deploy_aria2 = sys.platform == "win32"
        can_deploy_ytdlp = can_deploy_ffmpeg

        tools: list[dict[str, Any]] = [
            {
                "id": "ffmpeg",
                "name": "FFmpeg + FFprobe 音视频录制引擎",
                "category": "必需工具",
                "required": True,
                "available": ff_ok,
                "deployable": can_deploy_ffmpeg,
                "version": ff_ver[:80] if ff_ok else ("已检测到但无法运行" if ff_path else "未安装"),
                "path": ff_path,
                "extra": "FFprobe 已就绪" if fp_ok else ("缺少 FFprobe" if ff_ok else ""),
                "desc": "用于 24h 直播流无损录制、TS→MP4 抗花屏封装、以及录屏高光片段无损切片导出。",
                "impact": "缺少后无法启动直播录制与视频切片功能",
                "est_size": "约 85 MB",
            },
            {
                "id": "ytdlp",
                "name": "yt-dlp 直播流增强解析器 (YouTube)",
                "category": "推荐增强",
                "required": False,
                "available": ytdlp_ok,
                "deployable": can_deploy_ytdlp,
                "version": f"yt-dlp {ytdlp_ver[:40]}" if ytdlp_ok else "未安装（默认使用内置直连解析）",
                "path": ytdlp_path,
                "desc": "当 YouTube 更新网页播放器接口导致内置直连受限时，自动作为高可靠备用引擎提取高清直播 HLS 流供 FFmpeg 录制（含官方 SHA-256 完整性校验）。",
                "impact": "纯可选增强，不安装不影响 Twitch 及大部分 YouTube 直播间监控与录制",
                "est_size": "约 18 MB",
            },
            {
                "id": "aria2",
                "name": "Aria2 多线程下载引擎 (aria2c)",
                "category": "可选扩展" if desktop_mode else "推荐工具",
                "required": False,
                "available": aria_ok,
                "deployable": can_deploy_aria2,
                "version": aria_ver[:60] if aria_ok else "未安装",
                "path": aria_path,
                "desc": (
                    "本地桌面版录制文件已直接保存在本机硬盘，无需使用 Aria2；仅在连接远程云端拉取外部高速直链时按需安装。"
                    if desktop_mode
                    else "用于配合云端录像「高速直链」执行 16 线程断点续传高速拉取（浏览器本身也已内置 8 线程下载）。"
                ),
                "impact": "纯可选扩展，不安装不影响本地录制、播放与切片",
                "est_size": "约 2.5 MB",
            },
        ]

        if sys.platform == "win32":
            tools.append({
                "id": "webview2",
                "name": "Microsoft Edge WebView2 桌面内核",
                "category": "桌面必需" if desktop_mode else "可选组件",
                "required": bool(desktop_mode),
                "available": wv2_ok,
                "deployable": True,
                "version": wv2_ver if wv2_ok else "未检测到运行时",
                "path": "Windows 系统组件",
                "desc": "用于呈现独立桌面应用窗口与内置抖音/TikTok 登录窗口（Windows 11 默认自带，部分 Win10 需安装）。",
                "impact": "缺少时将自动退回系统默认浏览器打开工作台",
                "est_size": "约 1.8 MB（官方在线引导安装）",
            })

        tools.append(_detect_playwright_status(desktop_mode=desktop_mode))

        jobs = self.get_jobs_snapshot()
        for t in tools:
            t["job"] = jobs.get(t["id"])

        missing_req = [t["id"] for t in tools if t["required"] and not t["available"]]
        missing_opt = [t["id"] for t in tools if (not t["required"]) and (not t["available"]) and t.get("deployable")]

        return {
            "platform": sys.platform,
            "arch": platform.machine(),
            "desktop_mode": bool(desktop_mode),
            "is_frozen": is_frozen(),
            "data_dir": str(get_writable_data_root()),
            "tools_dir": str(get_tools_dir()),
            "all_required_ready": len(missing_req) == 0,
            "missing_required": missing_req,
            "missing_optional": missing_opt,
            "tools": tools,
            "jobs": jobs,
        }

    def start_deploy(
        self,
        tool_id: str,
        desktop_mode: bool = False,
        preferred_ffmpeg: str = "",
    ) -> dict[str, Any]:
        tid = str(tool_id or "").strip().lower()
        if tid == "all_missing":
            st = self.get_status(desktop_mode=desktop_mode, preferred_ffmpeg=preferred_ffmpeg)
            queue = [t["id"] for t in st["tools"] if (not t["available"]) and t.get("deployable")]
            if not queue:
                return {"ok": True, "already_ready": True, "message": "所有可部署工具均已就绪！"}
            started = []
            for item_id in queue:
                res = self.start_deploy(item_id, desktop_mode=desktop_mode, preferred_ffmpeg=preferred_ffmpeg)
                if res.get("ok"):
                    started.append(item_id)
            return {"ok": True, "started": started, "message": f"已启动一键部署：{', '.join(started)}"}

        if tid not in ("ffmpeg", "aria2", "ytdlp", "webview2", "playwright"):
            return {"ok": False, "error": f"不支持自动部署的工具：{tid}"}

        with self._lock:
            existing = self._jobs.get(tid)
            if existing and existing.get("running"):
                return {"ok": True, "already_running": True, "job": dict(existing)}
            job = {
                "tool": tid,
                "running": True,
                "done": False,
                "ok": False,
                "stage": "connecting",
                "percent": 1.0,
                "downloaded_mb": 0.0,
                "total_mb": 0.0,
                "speed_mbs": 0.0,
                "message": "正在连接下载源...",
                "error": "",
                "updated_at": time.time(),
            }
            self._jobs[tid] = job
            snap = dict(job)
        if self._on_progress:
            try:
                self._on_progress(snap)
            except Exception:
                pass
        threading.Thread(
            target=self._run_deploy_worker,
            args=(tid,),
            name=f"ToolDeploy-{tid}",
            daemon=True,
        ).start()
        return {"ok": True, "job": snap}

    @staticmethod
    def _build_ssl_context() -> ssl.SSLContext:
        try:
            import certifi
            return ssl.create_default_context(cafile=certifi.where())
        except Exception:
            return ssl.create_default_context()

    def _download_with_mirrors(
        self,
        tool_id: str,
        urls: tuple[str, ...],
        dest_path: Path,
        label: str,
        magic_bytes: bytes = b"",
    ) -> None:
        last_err = ""
        ctx = self._build_ssl_context()
        openers = [
            urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=ctx),
            ),
        ]
        if urllib.request.getproxies():
            openers.append(
                urllib.request.build_opener(
                    urllib.request.HTTPSHandler(context=ctx),
                )
            )
        for idx, url in enumerate(urls, 1):
            host_hint = url.split("/")[2] if "://" in url else url
            self._emit_job(
                tool_id,
                stage="connecting",
                message=f"正在连接下载源 ({idx}/{len(urls)})：{host_hint}...",
            )
            for opener in openers:
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                    with opener.open(req, timeout=25) as resp:
                        total = int(resp.headers.get("Content-Length") or 0)
                        total_mb = round(total / 1048576.0, 1) if total > 0 else 0.0
                        downloaded = 0
                        t0 = time.time()
                        last_emit = 0.0
                        with open(dest_path, "wb") as f:
                            while True:
                                chunk = resp.read(262144)
                                if not chunk:
                                    break
                                f.write(chunk)
                                downloaded += len(chunk)
                                now = time.time()
                                if (now - last_emit) >= 0.35 or (total > 0 and downloaded >= total):
                                    last_emit = now
                                    elapsed = max(0.1, now - t0)
                                    speed = downloaded / 1048576.0 / elapsed
                                    dl_mb = downloaded / 1048576.0
                                    pct = min(88.0, (downloaded / total) * 85.0) if total > 0 else min(80.0, dl_mb * 0.9)
                                    size_txt = f"{dl_mb:.1f} / {total_mb:.1f} MB" if total_mb > 0 else f"{dl_mb:.1f} MB"
                                    self._emit_job(
                                        tool_id,
                                        stage="downloading",
                                        percent=round(pct, 1),
                                        downloaded_mb=round(dl_mb, 2),
                                        total_mb=total_mb,
                                        speed_mbs=round(speed, 2),
                                        message=f"正在下载 {label}：{size_txt} ({speed:.2f} MB/s)",
                                    )
                    if not dest_path.is_file() or dest_path.stat().st_size <= 100_000:
                        raise RuntimeError("下载文件体积过小")
                    if total > 0 and downloaded < total:
                        raise RuntimeError(f"下载流被中途截断 ({downloaded}/{total} bytes)")
                    if magic_bytes:
                        with open(dest_path, "rb") as chk_f:
                            head = chk_f.read(len(magic_bytes))
                        if head != magic_bytes:
                            raise RuntimeError("镜像返回内容不是有效压缩/安装包（可能为错误页）")
                    return
                except Exception as exc:
                    last_err = f"{host_hint}: {exc}"
                    logger.warning(f"[ToolsManager] {tool_id} 下载源 {idx} 失败: {last_err}")
                    try:
                        dest_path.unlink(missing_ok=True)
                    except Exception:
                        pass
        raise RuntimeError(f"所有下载源均失败（{last_err}），请检查网络连接或代理设置后重试")

    def _deploy_ffmpeg(self) -> str:
        tools_dir = get_tools_dir()
        target_bin_dir = tools_dir / "ffmpeg" / "bin"
        target_bin_dir.mkdir(parents=True, exist_ok=True)

        if sys.platform == "win32":
            fd, tmp_zip = tempfile.mkstemp(prefix="dlp_ffmpeg_", suffix=".zip")
            os.close(fd)
            tmp_path = Path(tmp_zip)
            try:
                self._download_with_mirrors("ffmpeg", FFMPEG_WIN64_MIRRORS, tmp_path, "FFmpeg Windows x64", magic_bytes=b"PK")
                self._emit_job("ffmpeg", stage="extracting", percent=90.0, message="正在解压 ffmpeg.exe 与 ffprobe.exe...")
                extracted: list[str] = []
                with zipfile.ZipFile(tmp_path, "r") as zf:
                    for info in zf.infolist():
                        base = Path(info.filename).name.lower()
                        if base in ("ffmpeg.exe", "ffprobe.exe"):
                            out_p = target_bin_dir / base
                            tmp_out = out_p.with_suffix(".tmp.exe")
                            try:
                                with zf.open(info, "r") as src, open(tmp_out, "wb") as dst:
                                    shutil.copyfileobj(src, dst)
                                os.replace(str(tmp_out), str(out_p))
                            except PermissionError as exc:
                                tmp_out.unlink(missing_ok=True)
                                raise RuntimeError("当前 FFmpeg 正在录制中无法替换文件，请先停止录制后再重新部署") from exc
                            except Exception:
                                tmp_out.unlink(missing_ok=True)
                                raise
                            extracted.append(base)
                if "ffmpeg.exe" not in extracted:
                    raise RuntimeError("压缩包内未找到 ffmpeg.exe")
                ff_exe = str(target_bin_dir / "ffmpeg.exe")
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
        elif sys.platform.startswith("linux"):
            arch = platform.machine().lower()
            mirrors = FFMPEG_LINUX_ARM64_MIRRORS if arch in ("aarch64", "arm64") else FFMPEG_LINUX_X64_MIRRORS
            fd, tmp_tar = tempfile.mkstemp(prefix="dlp_ffmpeg_", suffix=".tar.xz")
            os.close(fd)
            tmp_path = Path(tmp_tar)
            try:
                self._download_with_mirrors("ffmpeg", mirrors, tmp_path, "FFmpeg Linux 静态版", magic_bytes=b"\xfd7zXZ\x00")
                self._emit_job("ffmpeg", stage="extracting", percent=90.0, message="正在解压 ffmpeg 与 ffprobe...")
                extracted = []
                with tarfile.open(tmp_path, "r:xz") as tf:
                    for m in tf.getmembers():
                        if not m.isfile():
                            continue
                        base = Path(m.name).name
                        if base in ("ffmpeg", "ffprobe"):
                            out_p = target_bin_dir / base
                            tmp_out = out_p.with_suffix(".tmp")
                            src = tf.extractfile(m)
                            if src is not None:
                                with src, open(tmp_out, "wb") as dst:
                                    shutil.copyfileobj(src, dst)
                                os.chmod(tmp_out, 0o755)
                                os.replace(str(tmp_out), str(out_p))
                                extracted.append(base)
                if "ffmpeg" not in extracted:
                    raise RuntimeError("压缩包内未找到 ffmpeg")
                ff_exe = str(target_bin_dir / "ffmpeg")
            finally:
                tmp_path.unlink(missing_ok=True)
        else:
            raise RuntimeError(f"当前系统 ({sys.platform}) 请通过包管理器安装 FFmpeg")

        self._emit_job("ffmpeg", stage="verifying", percent=96.0, message="正在校验 FFmpeg 可执行状态...")
        ok, ver = _run_version(ff_exe, "-version")
        if not ok:
            raise RuntimeError("解压后的 FFmpeg 校验运行失败")
        return f"FFmpeg 已自动部署就绪：{ver[:60]}"

    def _deploy_aria2(self) -> str:
        if sys.platform != "win32":
            raise RuntimeError("Linux 系统请运行 sudo apt install -y aria2 安装")
        tools_dir = get_tools_dir()
        target_dir = tools_dir / "aria2"
        target_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_zip = tempfile.mkstemp(prefix="dlp_aria2_", suffix=".zip")
        os.close(fd)
        tmp_path = Path(tmp_zip)
        try:
            self._download_with_mirrors("aria2", ARIA2_WIN64_MIRRORS, tmp_path, "Aria2 16线程引擎", magic_bytes=b"PK")
            self._emit_job("aria2", stage="extracting", percent=90.0, message="正在解压 aria2c.exe...")
            found = False
            with zipfile.ZipFile(tmp_path, "r") as zf:
                for info in zf.infolist():
                    if Path(info.filename).name.lower() == "aria2c.exe":
                        out_p = target_dir / "aria2c.exe"
                        tmp_out = out_p.with_suffix(".tmp.exe")
                        try:
                            with zf.open(info, "r") as src, open(tmp_out, "wb") as dst:
                                shutil.copyfileobj(src, dst)
                            os.replace(str(tmp_out), str(out_p))
                        except Exception:
                            tmp_out.unlink(missing_ok=True)
                            raise
                        found = True
                        break
            if not found:
                raise RuntimeError("压缩包内未找到 aria2c.exe")
            exe_p = str(target_dir / "aria2c.exe")
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass
        self._emit_job("aria2", stage="verifying", percent=96.0, message="正在校验 aria2c.exe...")
        ok, ver = _run_version(exe_p, "--version")
        if not ok:
            raise RuntimeError("aria2c.exe 校验运行失败")
        return f"Aria2 已部署完成：{ver[:50]}"

    def _deploy_webview2(self) -> str:
        if sys.platform != "win32":
            raise RuntimeError("仅 Windows 系统需要安装 Edge WebView2")
        fd, tmp_exe = tempfile.mkstemp(prefix="MicrosoftEdgeWebview2Setup_", suffix=".exe")
        os.close(fd)
        tmp_path = Path(tmp_exe)
        try:
            self._download_with_mirrors("webview2", (WEBVIEW2_BOOTSTRAPPER_URL,), tmp_path, "Edge WebView2 官方引导程序", magic_bytes=b"MZ")
            self._emit_job("webview2", stage="extracting", percent=88.0, message="正在静默安装 Microsoft Edge WebView2 运行时（约 30~60 秒）...")
            proc = subprocess.run(
                [str(tmp_path), "/silent", "/install"],
                capture_output=True,
                timeout=300,
                creationflags=_creation_flags(),
            )
            ok, ver = _detect_windows_webview2()
            if not ok and proc.returncode != 0:
                raise RuntimeError(f"WebView2 安装程序返回码 {proc.returncode}，请尝试右键以管理员身份运行")
            return f"WebView2 部署成功：{ver or '重启桌面端即可生效'}"
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass

    def _deploy_playwright(self) -> str:
        if is_frozen():
            raise RuntimeError("桌面打包版请直接使用内置 WebView2 窗口登录，无需安装 Playwright")
        self._emit_job("playwright", stage="downloading", percent=25.0, message="正在执行 playwright install chromium（请稍候）...")
        proc = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            capture_output=True,
            text=True,
            timeout=600,
            creationflags=_creation_flags(),
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()[-240:]
            raise RuntimeError(f"Playwright Chromium 安装失败：{err}")
        return "Playwright Chromium 已部署完成，扫码登录现已可用！"

    def _fetch_official_sha256(self, sums_url: str, asset_name: str) -> str:
        """Fetch official SHA-256 checksum directly from GitHub (never via untrusted third-party mirror)."""
        ctx = self._build_ssl_context()
        openers = [
            urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx)),
        ]
        if urllib.request.getproxies():
            openers.append(urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx)))
        for opener in openers:
            try:
                req = urllib.request.Request(sums_url, headers={"User-Agent": USER_AGENT})
                with opener.open(req, timeout=15) as resp:
                    body = resp.read(262144).decode("utf-8", errors="replace")
                for ln in body.splitlines():
                    parts = ln.strip().split()
                    if len(parts) >= 2 and parts[1].lstrip("*") == asset_name and len(parts[0]) == 64:
                        return parts[0].lower()
            except Exception:
                continue
        return ""

    @staticmethod
    def _sha256_file(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                blk = f.read(262144)
                if not blk:
                    break
                h.update(blk)
        return h.hexdigest().lower()

    def _deploy_ytdlp(self) -> str:
        tools_dir = get_tools_dir()
        target_dir = tools_dir / "yt-dlp"
        target_dir.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            mirrors = YTDLP_WIN64_MIRRORS
            asset_name = "yt-dlp.exe"
            out_p = target_dir / "yt-dlp.exe"
            tmp_p = target_dir / "yt-dlp.tmp.exe"
            magic = b"MZ"
            label = "yt-dlp Windows x64"
        elif sys.platform.startswith("linux"):
            arch = platform.machine().lower()
            is_arm = arch in ("aarch64", "arm64")
            mirrors = YTDLP_LINUX_ARM64_MIRRORS if is_arm else YTDLP_LINUX_X64_MIRRORS
            asset_name = "yt-dlp_linux_aarch64" if is_arm else "yt-dlp_linux"
            out_p = target_dir / "yt-dlp"
            tmp_p = target_dir / "yt-dlp.tmp"
            magic = b"\x7fELF"
            label = "yt-dlp Linux"
        else:
            raise RuntimeError(f"当前系统 ({sys.platform}) 请通过包管理器安装 yt-dlp")

        try:
            self._download_with_mirrors("ytdlp", mirrors, tmp_p, label, magic_bytes=magic)
            self._emit_job("ytdlp", stage="verifying", percent=92.0, message="正在从 GitHub 官方校验 SHA-256 哈希完整性...")
            expected_sha = self._fetch_official_sha256(YTDLP_SHA256_URL, asset_name)
            if not expected_sha:
                raise RuntimeError("无法获取 GitHub 官方 SHA2-256SUMS 校验文件，出于安全考虑已拒绝执行未校验的二进制文件")
            actual_sha = self._sha256_file(tmp_p)
            if actual_sha != expected_sha:
                raise RuntimeError(f"yt-dlp SHA-256 校验不匹配（期望 {expected_sha[:12]}…，实际 {actual_sha[:12]}…），已中止安装")
            if sys.platform != "win32":
                os.chmod(tmp_p, 0o755)
            try:
                os.replace(str(tmp_p), str(out_p))
            except PermissionError as exc:
                raise RuntimeError("当前 yt-dlp 正在运行中无法替换文件，请稍候片刻重试") from exc
        except Exception:
            try:
                tmp_p.unlink(missing_ok=True)
            except Exception:
                pass
            raise

        self._emit_job("ytdlp", stage="verifying", percent=96.0, message="正在校验 yt-dlp 可执行状态...")
        ok, ver = _run_version(str(out_p), "--version")
        if not ok:
            raise RuntimeError("下载后的 yt-dlp 校验运行失败")
        return f"yt-dlp 已部署并通过 SHA-256 校验：{ver[:40]}"

    def _run_deploy_worker(self, tool_id: str) -> None:
        try:
            if tool_id == "ffmpeg":
                msg = self._deploy_ffmpeg()
            elif tool_id == "aria2":
                msg = self._deploy_aria2()
            elif tool_id == "ytdlp":
                msg = self._deploy_ytdlp()
            elif tool_id == "webview2":
                msg = self._deploy_webview2()
            elif tool_id == "playwright":
                msg = self._deploy_playwright()
            else:
                raise RuntimeError(f"未知工具：{tool_id}")
            logger.info(f"[ToolsManager] 一键部署成功 ({tool_id}): {msg}")
            self._emit_job(
                tool_id,
                running=False,
                done=True,
                ok=True,
                stage="done",
                percent=100.0,
                message=msg,
                error="",
            )
        except Exception as exc:
            err = str(exc) or exc.__class__.__name__
            logger.warning(f"[ToolsManager] 一键部署失败 ({tool_id}): {err}")
            self._emit_job(
                tool_id,
                running=False,
                done=True,
                ok=False,
                stage="error",
                message=f"部署失败：{err}",
                error=err,
            )
