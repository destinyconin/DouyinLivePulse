# -*- coding: utf-8 -*-
"""Runtime path helpers compatible with both source execution and PyInstaller bundles."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from app import APP_NAME


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_bundle_root() -> Path:
    if is_frozen() and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent.parent


def get_resource_path(*parts: str) -> Path:
    return get_bundle_root().joinpath(*parts)


def get_vendor_dir() -> Path:
    return get_resource_path("vendor", "douyin_spider")


def ensure_vendor_on_path() -> Path:
    vendor = get_vendor_dir()
    vendor_str = str(vendor)
    if vendor_str not in sys.path:
        sys.path.insert(0, vendor_str)
    return vendor


def get_data_dir() -> Path:
    """Always use a writable per-user AppData directory (safe when installed in Program Files)."""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
    data_dir = Path(base) / APP_NAME
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_writable_data_root() -> Path:
    """
    Writable data root for SQLite DB, recordings, and auto-deployed tools:
    - PyInstaller frozen desktop (.exe): always %LOCALAPPDATA%\\DouyinLivePulse (never Program Files\\_internal!).
    - Explicit PULSE_DATA_DIR env var: use that directory.
    - Source / Linux server deployment: use <repo>/data (falling back to get_data_dir() if read-only).
    """
    env_dir = (os.environ.get("PULSE_DATA_DIR") or "").strip()
    if env_dir:
        p = Path(env_dir).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p
    if is_frozen():
        return get_data_dir()
    repo_data = get_bundle_root() / "data"
    try:
        repo_data.mkdir(parents=True, exist_ok=True)
        probe = repo_data / ".write_probe"
        probe.touch(exist_ok=True)
        probe.unlink(missing_ok=True)
        return repo_data
    except OSError:
        return get_data_dir()


def get_tools_dir() -> Path:
    """Writable directory for one-click auto-deployed external tools (ffmpeg, ffprobe, aria2c, etc.)."""
    tools_dir = get_writable_data_root() / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    return tools_dir


def get_logs_dir() -> Path:
    logs_dir = get_data_dir() / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    return logs_dir


def get_default_recordings_dir() -> Path:
    """Default folder for FFmpeg live stream recordings."""
    videos = Path.home() / "Videos"
    base = videos if videos.exists() else get_data_dir()
    rec_dir = base / APP_NAME
    rec_dir.mkdir(parents=True, exist_ok=True)
    return rec_dir


def _exe(name: str) -> str:
    return f"{name}.exe" if sys.platform == "win32" else name


def is_valid_ffmpeg_path(raw: str) -> bool:
    """Validate custom ffmpeg_path so arbitrary executables cannot be injected."""
    s = str(raw or "").strip()
    if not s:
        return True
    p = Path(s)
    fname = _exe("ffmpeg").lower()
    if p.is_dir():
        return (p / fname).is_file() or (p / "bin" / fname).is_file()
    return p.name.lower() in ("ffmpeg", "ffmpeg.exe") and p.is_file()


def win32_reveal_file(path: Path) -> None:
    """Open OS file manager and highlight the exact file (handles spaces, commas & CJK on Windows)."""
    import subprocess
    p = Path(path).resolve()
    if sys.platform == "win32":
        norm = os.path.normpath(str(p))
        try:
            import ctypes
            shell32 = ctypes.windll.shell32
            ole32 = ctypes.windll.ole32
            ole32.CoInitialize(None)
            try:
                shell32.ILCreateFromPathW.restype = ctypes.c_void_p
                shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
                shell32.SHOpenFolderAndSelectItems.argtypes = [
                    ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_ulong,
                ]
                shell32.ILFree.argtypes = [ctypes.c_void_p]
                pidl = shell32.ILCreateFromPathW(norm)
                if pidl:
                    try:
                        hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
                        if hr == 0:
                            return
                    finally:
                        shell32.ILFree(pidl)
            finally:
                ole32.CoUninitialize()
        except Exception:
            pass
        subprocess.Popen(f'explorer.exe /select,"{norm}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(p)])
    else:
        subprocess.Popen(["xdg-open", str(p.parent)])


def detect_ffmpeg_binary(preferred: str = "") -> str:
    """Locate ffmpeg binary from user config, auto-deployed tools dir, bundle, PATH, or common install dirs."""
    fname = _exe("ffmpeg")
    tools = get_tools_dir()
    candidates: list[Path] = []
    if preferred and preferred.strip():
        pref_p = Path(preferred.strip())
        if pref_p.is_dir():
            candidates.extend([pref_p / fname, pref_p / "bin" / fname])
        elif pref_p.name.lower() in ("ffmpeg", "ffmpeg.exe"):
            candidates.append(pref_p)
    candidates.extend([
        tools / "ffmpeg" / "bin" / fname,
        tools / "ffmpeg" / fname,
        get_resource_path("ffmpeg", fname),
        get_resource_path("tools", "ffmpeg", "bin", fname),
    ])
    if is_frozen():
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend([
            exe_dir / fname,
            exe_dir / "ffmpeg" / fname,
            exe_dir / "tools" / "ffmpeg" / "bin" / fname,
        ])

    for c in candidates:
        if c.is_file():
            return str(c)

    in_path = shutil.which("ffmpeg")
    if in_path:
        return in_path

    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA") or "")
        common = [
            Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"),
            Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
            Path(r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"),
            Path.home() / "scoop" / "shims" / "ffmpeg.exe",
        ]
        if local_app.is_dir():
            winget_pkgs = local_app / "Microsoft" / "WinGet" / "Packages"
            if winget_pkgs.is_dir():
                for found in winget_pkgs.glob("*FFmpeg*/*/bin/ffmpeg.exe"):
                    common.append(found)
        for c in common:
            if c.is_file():
                return str(c)
    return ""


def detect_ffprobe_binary(ffmpeg_path: str = "") -> str:
    """Locate ffprobe alongside ffmpeg, in tools dir, or in PATH."""
    fname = _exe("ffprobe")
    if ffmpeg_path:
        sib = Path(ffmpeg_path).with_name(fname)
        if sib.is_file():
            return str(sib)
    tools = get_tools_dir()
    for c in (tools / "ffmpeg" / "bin" / fname, tools / "ffmpeg" / fname):
        if c.is_file():
            return str(c)
    in_path = shutil.which("ffprobe")
    return in_path or ""


def detect_aria2_binary() -> str:
    """Locate aria2c binary from auto-deployed tools dir or system PATH."""
    fname = _exe("aria2c")
    tools = get_tools_dir()
    for c in (tools / "aria2" / fname, tools / "aria2" / "bin" / fname):
        if c.is_file():
            return str(c)
    in_path = shutil.which("aria2c")
    if in_path:
        return in_path
    if sys.platform == "win32":
        for c in (
            Path(r"C:\ProgramData\chocolatey\bin\aria2c.exe"),
            Path.home() / "scoop" / "shims" / "aria2c.exe",
        ):
            if c.is_file():
                return str(c)
    return ""


def detect_ytdlp_binary() -> str:
    """Locate yt-dlp standalone binary from auto-deployed tools dir, bundle, or system PATH."""
    fname = _exe("yt-dlp")
    tools = get_tools_dir()
    candidates = [
        tools / "yt-dlp" / fname,
        tools / "yt-dlp" / "bin" / fname,
        get_resource_path("tools", "yt-dlp", fname),
    ]
    if is_frozen():
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend([
            exe_dir / fname,
            exe_dir / "tools" / "yt-dlp" / fname,
        ])
    for c in candidates:
        if c.is_file():
            return str(c)
    in_path = shutil.which("yt-dlp")
    if in_path:
        return in_path
    if sys.platform == "win32":
        for c in (
            Path(r"C:\ProgramData\chocolatey\bin\yt-dlp.exe"),
            Path.home() / "scoop" / "shims" / "yt-dlp.exe",
        ):
            if c.is_file():
                return str(c)
    return ""
