# -*- coding: utf-8 -*-
"""Per-user isolated ConfigManager backed by SQLite users.config_json."""

from __future__ import annotations

import copy
import shutil
import threading
from pathlib import Path
from typing import Any

from app.config import (
    DEFAULT_CONFIG,
    DEFAULT_OPTIONS,
    DEFAULT_SWITCHES,
    ConfigManager,
    normalize_room_task,
)
from app.database import Database
from app.paths import detect_ffmpeg_binary, get_default_recordings_dir, is_valid_ffmpeg_path


class UserConfigManager:
    """Drop-in replacement for ConfigManager isolated strictly to one user_id."""

    def __init__(self, db: Database, user_id: int, desktop_mode: bool = False) -> None:
        self._db = db
        self.user_id = int(user_id)
        self.desktop_mode = bool(desktop_mode)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        self.load()

    def _resolve_save_dir(self, raw_dir: str = "") -> str:
        """
        Resolve active recordings directory:
        - Cloud multi-tenant mode: strictly locked to per-user isolated folder.
        - Local Windows Desktop mode: user's chosen local folder, defaulting to Videos\\DouyinLivePulse.
        """
        if not self.desktop_mode:
            return str(self._db.get_user_recordings_dir(self.user_id))
        cand = str(raw_dir or "").strip()
        if cand:
            try:
                p = Path(cand).expanduser()
                p.mkdir(parents=True, exist_ok=True)
                return str(p.resolve())
            except Exception:
                pass
        return str(get_default_recordings_dir().resolve())

    @staticmethod
    def _disk_stats(folder: str) -> tuple[float, float]:
        try:
            usage = shutil.disk_usage(folder)
            return round(usage.free / (1024 ** 3), 2), round(usage.total / (1024 ** 3), 2)
        except Exception:
            return 0.0, 0.0

    def load(self) -> dict[str, Any]:
        with self._lock:
            self._data = copy.deepcopy(DEFAULT_CONFIG)
            raw = self._db.get_user_config(self.user_id)
            if isinstance(raw, dict) and raw:
                ConfigManager._merge_into(self._data, raw)
            self._data["recorder"]["save_dir"] = self._resolve_save_dir(
                self._data["recorder"].get("save_dir", "")
            )
            if not self.desktop_mode:
                self._data["recorder"]["ffmpeg_path"] = ""
            return self.snapshot()

    def save(self) -> None:
        with self._lock:
            self._data["recorder"]["save_dir"] = self._resolve_save_dir(
                self._data["recorder"].get("save_dir", "")
            )
            self._db.save_user_config(self.user_id, self._data)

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
        ff_pref = snap["recorder"].get("ffmpeg_path", "") if self.desktop_mode else ""
        detected_ff = detect_ffmpeg_binary(ff_pref)
        snap["recorder"]["resolved_ffmpeg"] = detected_ff
        snap["recorder"]["ffmpeg_available"] = bool(detected_ff)
        resolved_dir = self._resolve_save_dir(snap["recorder"].get("save_dir", ""))
        snap["recorder"]["save_dir"] = resolved_dir
        if self.desktop_mode:
            free_gb, total_gb = self._disk_stats(resolved_dir)
            snap["recorder"]["disk_free_gb"] = free_gb
            snap["recorder"]["disk_total_gb"] = total_gb
            snap["recorder"]["ask_dir_before_record"] = bool(snap["recorder"].get("ask_dir_before_record", False))
        return snap

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            safe_patch = copy.deepcopy(patch or {})
            if isinstance(safe_patch.get("recorder"), dict):
                if not self.desktop_mode:
                    # Cloud multi-tenant: do not allow tenants to escape isolated save_dir or override ffmpeg path
                    safe_patch["recorder"].pop("save_dir", None)
                    safe_patch["recorder"].pop("ffmpeg_path", None)
                    safe_patch["recorder"].pop("ask_dir_before_record", None)
                else:
                    if "ffmpeg_path" in safe_patch["recorder"]:
                        raw_ff = str(safe_patch["recorder"].get("ffmpeg_path") or "").strip()
                        if raw_ff and not is_valid_ffmpeg_path(raw_ff):
                            raise ValueError("自定义 FFmpeg 路径无效：必须指向存在的 ffmpeg.exe 文件或包含它的目录")
                        safe_patch["recorder"]["ffmpeg_path"] = raw_ff
                    if "save_dir" in safe_patch["recorder"]:
                        raw_sd = str(safe_patch["recorder"].get("save_dir") or "").strip()
                        if raw_sd:
                            if raw_sd.startswith("\\\\") or raw_sd.startswith("//"):
                                raise ValueError("暂不支持网络共享 UNC 路径作为默认录制目录，请选择本地磁盘文件夹")
                            try:
                                p = Path(raw_sd).expanduser()
                                p.mkdir(parents=True, exist_ok=True)
                                probe = p / ".dlp_write_probe"
                                probe.touch(exist_ok=True)
                                probe.unlink(missing_ok=True)
                                safe_patch["recorder"]["save_dir"] = str(p.resolve())
                            except OSError as exc:
                                raise ValueError(f"所选录制保存目录不可写或磁盘未就绪（{exc}），请重新选择本地文件夹") from exc
                        else:
                            safe_patch["recorder"]["save_dir"] = str(get_default_recordings_dir().resolve())
            ConfigManager._merge_into(self._data, safe_patch)
            self._data["recorder"]["save_dir"] = self._resolve_save_dir(
                self._data["recorder"].get("save_dir", "")
            )
            self.save()
            return self.public_snapshot()

    def get_switches(self) -> dict[str, bool]:
        with self._lock:
            return dict(self._data.get("switches") or DEFAULT_SWITCHES)

    def get_options(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data.get("options") or DEFAULT_OPTIONS)

    def get_recorder_config(self) -> dict[str, Any]:
        with self._lock:
            rec = dict(self._data["recorder"])
            rec["save_dir"] = self._resolve_save_dir(rec.get("save_dir", ""))
            ff_pref = str(rec.get("ffmpeg_path") or "").strip() if self.desktop_mode else ""
            rec["ffmpeg_path"] = ff_pref
            rec["resolved_ffmpeg"] = detect_ffmpeg_binary(ff_pref)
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
        if not self.desktop_mode:
            norm["record_save_dir"] = ""
        with self._lock:
            # Preserve auto_monitor flag when updating existing room
            prev = next((r for r in self._data["saved_rooms"] if r.get("live_id") == norm["live_id"]), None)
            if "auto_monitor" in task:
                norm["auto_monitor"] = bool(task["auto_monitor"])
            elif prev and "auto_monitor" in prev:
                norm["auto_monitor"] = bool(prev["auto_monitor"])
            else:
                norm["auto_monitor"] = False
            rooms = [r for r in self._data["saved_rooms"] if r.get("live_id") != norm["live_id"]]
            rooms.append(norm)
            self._data["saved_rooms"] = rooms[:50]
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

    def remove_saved_room(self, live_id: str) -> None:
        lid = str(live_id or "").strip()
        with self._lock:
            self._data["saved_rooms"] = [
                r for r in self._data["saved_rooms"] if r.get("live_id") != lid
            ]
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
            self._data["recent_rooms"] = recents[:50]
            for sr in self._data["saved_rooms"]:
                if sr.get("live_id") == live_id:
                    if anchor_name:
                        sr["anchor_name"] = anchor_name
                    if room_title:
                        sr["room_title"] = room_title
            self.save()
