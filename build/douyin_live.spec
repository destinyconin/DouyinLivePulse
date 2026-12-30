# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller specification for Douyin Live Pulse (--onedir mode for fast launch & Inno Setup).
Run from repository root:
    pyinstaller --clean --noconfirm build/douyin_live.spec
"""

import os
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
VENDOR_DIR = os.path.join(ROOT, "vendor", "douyin_spider")
if VENDOR_DIR not in sys.path:
    sys.path.insert(0, VENDOR_DIR)

datas = [
    (os.path.join(ROOT, "frontend"), "frontend"),
    (os.path.join(ROOT, "assets"), "assets"),
    (VENDOR_DIR, os.path.join("vendor", "douyin_spider")),
]
binaries = []
hiddenimports = [
    "app",
    "app.main",
    "app.cloud_auth",
    "app.config",
    "app.tenant_config",
    "app.database",
    "app.paths",
    "app.live_engine",
    "app.tiktok_engine",
    "app.twitch_engine",
    "app.youtube_engine",
    "app.pk_tracker",
    "app.ecom_tracker",
    "app.analytics_engine",
    "app.short_video",
    "app.product_boards",
    "app.product_analyzer",
    "app.qr_login",
    "app.recorder",
    "app.stats_aggregator",
    "app.tools_manager",
    "app.web_server",
    "sqlite3",
    "zoneinfo",
    "tzdata",
    "websocket",
    "google.protobuf",
    "google.protobuf.json_format",
    "google.protobuf.descriptor",
    "google.protobuf.runtime_version",
    "cryptography",
    "ecdsa",
    "dotenv",
    "loguru",
    "aiohttp",
    "multidict",
    "yarl",
    "frozenlist",
    "aiosignal",
    "propcache",
    "PIL",
    "PIL.Image",
    "pillow_heif",
    "qrcode",
    "TikTokLive",
]

# Collect native/data runtime packages required by WebView2 (pywebview), Chrome TLS (curl_cffi),
# CA certs (certifi), timezone DB (tzdata), HEIC decoding (pillow_heif), and TikTokLive
for pkg in ("webview", "curl_cffi", "certifi", "tzdata", "TikTokLive"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

for opt_pkg in ("pythonnet", "clr_loader", "cffi", "pillow_heif"):
    try:
        d, b, h = collect_all(opt_pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        pass

# Ensure vendored DouYin_Spider submodules are discoverable (VENDOR_DIR is already on sys.path)
for sub in ("builder", "dy_apis", "dy_live", "utils"):
    hiddenimports += collect_submodules(sub)

# Strip unrelated heavy packages that may exist in the global Python environment
excludes = [
    "tkinter",
    "PySide6",
    "PySide6_Essentials",
    "PyQt5",
    "PyQt6",
    "playwright",
    "matplotlib",
    "scipy",
    "numpy",
    "pandas",
    "cv2",
    "av",
    "torch",
    "tensorflow",
    "IPython",
    "jupyter",
    "pytest",
    "blackboxprotobuf",
    "lxml",
    "rocksdict",
]

a = Analysis(
    [os.path.join(ROOT, "run_app.py")],
    pathex=[ROOT, VENDOR_DIR],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DouyinLivePulse",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(ROOT, "assets", "icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="DouyinLivePulse",
)
