# -*- coding: utf-8 -*-
"""Per-user isolated ConfigManager backed by SQLite users.config_json."""

from __future__ import annotations

import copy
import threading
from typing import Any

from app.config import (
    DEFAULT_CONFIG,
    DEFAULT_OPTIONS,
    DEFAULT_SWITCHES,
    ConfigManager,
    normalize_room_task,
)
from app.database import Database
from app.paths import detect_ffmpeg_binary


class UserConfigManager:
    """Drop-in replacement for ConfigManager isolated strictly to one user_id."""

    def __init__(self, db: Database, user_id: int) -> None:
        self._db = db
        self.user_id = int(user_id)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        self.load()

    def load(self) -> dict[str, Any]:
        with self._lock:
            self._data = copy.deepcopy(DEFAULT_CONFIG)
            raw = self._db.get_user_config(self.user_id)
            if isinstance(raw, dict) and raw:
                ConfigManager._merge_into(self._data, raw)
            # Always lock save_dir to this user's isolated recordings folder on multi-tenant web
            self._data["recorder"]["save_dir"] = str(self._db.get_user_recordings_dir(self.user_id))
            return self.snapshot()

    def save(self) -> None:
        with self._lock:
            self._data["recorder"]["save_dir"] = str(self._db.get_user_recordings_dir(self.user_id))
            self._db.save_user_config(self.user_id, self._data)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def public_snapshot(self) -> dict[str, Any]:
        snap = self.snapshot()
        ck = (snap.get("cookie") or "").strip()
        tt_ck = (snap.get("tiktok_cookie") or "").strip()
        snap["has_cookie"] = bool(ck)
        snap["cookie_length"] = len(ck)
        snap["has_douyin_login"] = any(k in ck for k in ("sessionid=", "sessionid_ss=", "sid_tt=", "uid_tt="))
        snap["has_tiktok_cookie"] = bool(tt_ck)
        snap["tiktok_cookie_length"] = len(tt_ck)
        snap["has_tiktok_login"] = any(k in tt_ck for k in ("sessionid=", "sessionid_ss=", "sid_tt=", "sid_guard=", "uid_tt=", "uid_tt_ss="))
        detected_ff = detect_ffmpeg_binary(snap["recorder"].get("ffmpeg_path", ""))
        snap["recorder"]["resolved_ffmpeg"] = detected_ff
        snap["recorder"]["ffmpeg_available"] = bool(detected_ff)
        snap["recorder"]["save_dir"] = str(self._db.get_user_recordings_dir(self.user_id))
        return snap

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            safe_patch = copy.deepcopy(patch or {})
            # Do not allow tenants to escape their isolated save_dir or override ffmpeg binary path
            if isinstance(safe_patch.get("recorder"), dict):
                safe_patch["recorder"].pop("save_dir", None)
                safe_patch["recorder"].pop("ffmpeg_path", None)
            ConfigManager._merge_into(self._data, safe_patch)
            self._data["recorder"]["save_dir"] = str(self._db.get_user_recordings_dir(self.user_id))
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
            rec["save_dir"] = str(self._db.get_user_recordings_dir(self.user_id))
            rec["resolved_ffmpeg"] = detect_ffmpeg_binary("")
            rec["ffmpeg_path"] = ""
            return rec

    def get_cookie(self) -> str:
        with self._lock:
            return str(self._data.get("cookie") or "")

    def get_tiktok_cookie(self) -> str:
        with self._lock:
            return str(self._data.get("tiktok_cookie") or "")

    def get_saved_rooms(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._data.get("saved_rooms") or [])

    def upsert_saved_room(self, task: dict[str, Any]) -> None:
        norm = normalize_room_task(task)
        if not norm["live_id"]:
            return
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
