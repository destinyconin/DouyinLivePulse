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


def detect_ffmpeg_binary(preferred: str = "") -> str:
    """Locate ffmpeg.exe from user config, bundled dir, PATH, or common Windows install locations."""
    candidates: list[Path] = []
    if preferred and preferred.strip():
        candidates.append(Path(preferred.strip()))
    candidates.append(get_resource_path("ffmpeg", "ffmpeg.exe"))
    if is_frozen():
        candidates.append(Path(sys.executable).resolve().parent / "ffmpeg.exe")
        candidates.append(Path(sys.executable).resolve().parent / "ffmpeg" / "ffmpeg.exe")

    for c in candidates:
        if c.is_file():
            return str(c)

    in_path = shutil.which("ffmpeg")
    if in_path:
        return in_path

    common = [
        Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"),
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
        Path(r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"),
    ]
    for c in common:
        if c.is_file():
            return str(c)
    return ""
