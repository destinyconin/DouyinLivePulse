# -*- coding: utf-8 -*-
"""Persistent user settings & multi-room task profiles stored in %LOCALAPPDATA%\\DouyinLivePulse\\config.json."""

from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import Any

from loguru import logger

from app.paths import detect_ffmpeg_binary, get_data_dir, get_default_recordings_dir

DEFAULT_SWITCHES: dict[str, bool] = {
    "chat": True,       # 聊天弹幕（含表情/飘屏）
    "gift": True,       # 礼物动态
    "like": True,       # 点赞动态
    "member": True,     # 进场动态
    "fansclub": True,   # 粉丝团动态（总人数/入团/升级/点亮）
    "pk": True,         # PK 战况与比分动态
    "ecom": True,       # 直播小黄车卖货动态
    "stats": True,      # 当前观看人数 / 累计观看人数统计与看板
    "social": True,     # 关注 / 分享动态
}

DEFAULT_OPTIONS: dict[str, Any] = {
    "deep_mute": False,         # 开启后在底层跳过已关闭开关的 Protobuf 解析
    "auto_reconnect": True,     # 断线自动重连
    "split_panel": True,        # 右侧独立高亮礼物与粉丝团动态
    "compact_rows": False,      # 紧凑列表密度
    "use_system_proxy": False,  # 默认直连国内抖音节点，避免系统代理导致超时
}

DEFAULT_RECORDER_CONFIG: dict[str, Any] = {
    "ffmpeg_path": "",          # 留空自动检测 PATH / 内置目录
    "save_dir": "",             # 留空默认使用 Videos\DouyinLivePulse
    "quality": "FULL_HD1",      # FULL_HD1 (原画) | HD1 (超清) | SD1 (高清) | SD2 (标清)
    "format": "mp4",            # mp4 (防损坏分段封装) | ts | flv
    "ask_dir_before_record": False,  # 桌面端：每次手动开始录制前弹出文件夹选择框
}

DEFAULT_ROOM_TASK: dict[str, Any] = {
    "live_id": "",
    "alias": "",
    "anchor_name": "",
    "room_title": "",
    "schedule_enabled": False,
    "schedule_start": "20:00",     # HH:MM
    "schedule_end": "",            # HH:MM (可选，留空表示不限结束时间，仅按“下播超时”停止)
    "schedule_daily": True,        # True=每日定时时段循环，False=仅执行一次
    "offline_stop_minutes": 30,    # 下播后超过 N 分钟仍未再次开播则自动停止监控（0=关闭此规则）
    "auto_record": False,          # 开播/连接成功自动使用 FFmpeg 录制
    "record_quality": "FULL_HD1",  # 本房间画质
    "record_format": "mp4",        # 本房间封装格式
    "record_save_dir": "",         # 桌面端：本房间独立录制保存文件夹（留空使用全局默认）
    "auto_monitor": False,         # 启动时是否自动恢复实时监控
}

DEFAULT_CONFIG: dict[str, Any] = {
    "cookie": "",
    "tiktok_cookie": "",
    "youtube_cookie": "",
    "last_room": "",
    "recent_rooms": [],
    "theme": "light",
    "switches": copy.deepcopy(DEFAULT_SWITCHES),
    "options": copy.deepcopy(DEFAULT_OPTIONS),
    "recorder": copy.deepcopy(DEFAULT_RECORDER_CONFIG),
    "saved_rooms": [],
}


def normalize_room_task(raw: dict[str, Any]) -> dict[str, Any]:
    task = copy.deepcopy(DEFAULT_ROOM_TASK)
    if not isinstance(raw, dict):
        return task
    task["live_id"] = str(raw.get("live_id") or "").strip()
    task["alias"] = str(raw.get("alias") or "").strip()
    task["anchor_name"] = str(raw.get("anchor_name") or "").strip()
    task["room_title"] = str(raw.get("room_title") or "").strip()
    task["schedule_enabled"] = bool(raw.get("schedule_enabled", False))
    task["schedule_start"] = str(raw.get("schedule_start") or "20:00").strip()[:5]
    task["schedule_end"] = str(raw.get("schedule_end") or "").strip()[:5]
    task["schedule_daily"] = bool(raw.get("schedule_daily", True))
    try:
        mins = int(raw.get("offline_stop_minutes", 30))
        task["offline_stop_minutes"] = max(0, min(1440, mins))
    except Exception:
        task["offline_stop_minutes"] = 30
    task["auto_record"] = bool(raw.get("auto_record", False))
    q = str(raw.get("record_quality") or "FULL_HD1").upper()
    task["record_quality"] = q if q in ("FULL_HD1", "HD1", "SD1", "SD2") else "FULL_HD1"
    fmt = str(raw.get("record_format") or "mp4").lower()
    task["record_format"] = fmt if fmt in ("mp4", "ts", "flv") else "mp4"
    task["record_save_dir"] = str(raw.get("record_save_dir") or "").strip()
    task["auto_monitor"] = bool(raw.get("auto_monitor", False))
    return task


class ConfigManager:
    def __init__(self, path: Path | None = None):
        self._path = path or (get_data_dir() / "config.json")
        self._lock = threading.RLock()
        self._data: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        self.load()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> dict[str, Any]:
        with self._lock:
            self._data = copy.deepcopy(DEFAULT_CONFIG)
            if self._path.is_file():
                try:
                    raw = json.loads(self._path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        self._merge_into(self._data, raw)
                except Exception as exc:
                    logger.warning(f"读取配置文件失败，已回退默认配置: {exc}")
            # Fill runtime defaults for recorder paths if empty
            if not self._data["recorder"].get("save_dir"):
                self._data["recorder"]["save_dir"] = str(get_default_recordings_dir())
            return self.snapshot()

    @staticmethod
    def _merge_into(target: dict[str, Any], incoming: dict[str, Any]) -> None:
        for key in ("cookie", "tiktok_cookie", "youtube_cookie", "last_room", "theme"):
            if isinstance(incoming.get(key), str):
                target[key] = incoming[key]
        if target["theme"] not in ("light", "dark"):
            target["theme"] = "light"
        if isinstance(incoming.get("recent_rooms"), list):
            cleaned = []
            for item in incoming["recent_rooms"][:50]:
                if isinstance(item, dict) and item.get("live_id"):
                    cleaned.append({
                        "live_id": str(item["live_id"]),
                        "anchor_name": str(item.get("anchor_name") or ""),
                        "room_title": str(item.get("room_title") or ""),
                    })
            target["recent_rooms"] = cleaned
        if isinstance(incoming.get("switches"), dict):
            for k in DEFAULT_SWITCHES:
                if k in incoming["switches"]:
                    target["switches"][k] = bool(incoming["switches"][k])
        if isinstance(incoming.get("options"), dict):
            for k in DEFAULT_OPTIONS:
                if k in incoming["options"]:
                    target["options"][k] = bool(incoming["options"][k])
        if isinstance(incoming.get("recorder"), dict):
            rec = incoming["recorder"]
            if isinstance(rec.get("ffmpeg_path"), str):
                target["recorder"]["ffmpeg_path"] = rec["ffmpeg_path"].strip()
            if isinstance(rec.get("save_dir"), str):
                target["recorder"]["save_dir"] = rec["save_dir"].strip()
            if rec.get("quality") in ("FULL_HD1", "HD1", "SD1", "SD2"):
                target["recorder"]["quality"] = rec["quality"]
            if rec.get("format") in ("mp4", "ts", "flv"):
                target["recorder"]["format"] = rec["format"]
            if "ask_dir_before_record" in rec:
                target["recorder"]["ask_dir_before_record"] = bool(rec["ask_dir_before_record"])
        if isinstance(incoming.get("saved_rooms"), list):
            rooms = []
            seen = set()
            for r in incoming["saved_rooms"][:50]:
                norm = normalize_room_task(r)
                if norm["live_id"] and norm["live_id"] not in seen:
                    seen.add(norm["live_id"])
                    rooms.append(norm)
            target["saved_rooms"] = rooms

    def save(self) -> None:
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(self._path)
            except Exception as exc:
                logger.error(f"保存配置失败: {exc}")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def public_snapshot(self) -> dict[str, Any]:
        snap = self.snapshot()
        ck = (snap.get("cookie") or "").strip()
        tt_ck = (snap.get("tiktok_cookie") or "").strip()
        yt_ck = (snap.get("youtube_cookie") or "").strip()
        snap["has_cookie"] = bool(ck)
        snap["cookie_length"] = len(ck)
        snap["has_douyin_login"] = any(k in ck for k in ("sessionid=", "sessionid_ss=", "sid_tt=", "uid_tt="))
        snap["has_tiktok_cookie"] = bool(tt_ck)
        snap["tiktok_cookie_length"] = len(tt_ck)
        snap["has_tiktok_login"] = any(k in tt_ck for k in ("sessionid=", "sessionid_ss=", "sid_tt=", "sid_guard=", "uid_tt=", "uid_tt_ss="))
        yt_keys = {seg.split("=", 1)[0].strip() for seg in yt_ck.split(";") if "=" in seg}
        snap["has_youtube_cookie"] = bool(yt_ck)
        snap["youtube_cookie_length"] = len(yt_ck)
        snap["has_youtube_login"] = bool(yt_keys.intersection({"SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID", "SID", "__Secure-3PSID", "LOGIN_INFO"}))
        detected_ff = detect_ffmpeg_binary(snap["recorder"].get("ffmpeg_path", ""))
        snap["recorder"]["resolved_ffmpeg"] = detected_ff
        snap["recorder"]["ffmpeg_available"] = bool(detected_ff)
        return snap

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._merge_into(self._data, patch)
            self.save()
            return self.public_snapshot()

    def get_switches(self) -> dict[str, bool]:
        with self._lock:
            return dict(self._data["switches"])

    def get_options(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data["options"])

    def get_recorder_config(self) -> dict[str, Any]:
        with self._lock:
            rec = dict(self._data["recorder"])
            if not rec.get("save_dir"):
                rec["save_dir"] = str(get_default_recordings_dir())
            rec["resolved_ffmpeg"] = detect_ffmpeg_binary(rec.get("ffmpeg_path", ""))
            return rec

    def get_cookie(self) -> str:
        with self._lock:
            return str(self._data.get("cookie") or "")

    def get_tiktok_cookie(self) -> str:
        with self._lock:
            return str(self._data.get("tiktok_cookie") or "")

    def get_youtube_cookie(self) -> str:
        with self._lock:
            return str(self._data.get("youtube_cookie") or "")

    def get_saved_rooms(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._data.get("saved_rooms") or [])

    def upsert_saved_room(self, task: dict[str, Any]) -> None:
        norm = normalize_room_task(task)
        if not norm["live_id"]:
            return
        with self._lock:
            rooms = [r for r in self._data["saved_rooms"] if r.get("live_id") != norm["live_id"]]
            rooms.append(norm)
            self._data["saved_rooms"] = rooms[:20]
            self.save()

    def remove_saved_room(self, live_id: str) -> None:
        lid = str(live_id or "").strip()
        with self._lock:
            self._data["saved_rooms"] = [
                r for r in self._data["saved_rooms"] if r.get("live_id") != lid
            ]
            self.save()

    def set_room_auto_monitor(self, live_id: str, enabled: bool) -> None:
        lid = str(live_id or "").strip()
        if not lid:
            return
        with self._lock:
            changed = False
            for r in self._data["saved_rooms"]:
                if r.get("live_id") == lid:
                    r["auto_monitor"] = bool(enabled)
                    changed = True
            if changed:
                self.save()

    def remove_recent_room(self, live_id: str) -> bool:
        lid = str(live_id or "").strip()
        if not lid:
            return False
        with self._lock:
            before = len(self._data.get("recent_rooms") or [])
            self._data["recent_rooms"] = [
                r for r in (self._data.get("recent_rooms") or []) if r.get("live_id") != lid
            ]
            if self._data.get("last_room") == lid:
                self._data["last_room"] = ""
            changed = len(self._data["recent_rooms"]) != before
            if changed:
                self.save()
            return changed

    def clear_recent_rooms(self) -> int:
        with self._lock:
            cnt = len(self._data.get("recent_rooms") or [])
            self._data["recent_rooms"] = []
            self._data["last_room"] = ""
            if cnt > 0:
                self.save()
            return cnt

    def remember_room(self, live_id: str, anchor_name: str = "", room_title: str = "") -> None:
        live_id = str(live_id).strip()
        if not live_id:
            return
        with self._lock:
            self._data["last_room"] = live_id
            recents = [r for r in self._data["recent_rooms"] if r.get("live_id") != live_id]
            recents.insert(0, {
                "live_id": live_id,
                "anchor_name": anchor_name or f"直播间 {live_id}",
                "room_title": room_title or "",
            })
            self._data["recent_rooms"] = recents[:15]
            for sr in self._data["saved_rooms"]:
                if sr.get("live_id") == live_id:
                    if anchor_name:
                        sr["anchor_name"] = anchor_name
                    if room_title:
                        sr["room_title"] = room_title
            self.save()
