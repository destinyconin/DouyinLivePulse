# -*- coding: utf-8 -*-
"""
SQLite (WAL) database layer for Douyin Live Pulse Multi-Tenant Web Edition.
Handles:
- User accounts, PBKDF2-SHA256 password hashing, persistent DB sessions
- Admin-only invite codes (single/multi-use, expiry, granted tier)
- Membership tier quotas (normal: max 1 saved recording, pro: 10, vip/admin: unlimited)
- Per-user isolated recordings metadata & disk cleanup
- 7-day live room monitoring sessions & 1-minute time-series snapshots
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger

from app.paths import get_writable_data_root

BJ_TZ = ZoneInfo("Asia/Shanghai")

TIER_CONFIG: dict[str, dict[str, Any]] = {
    "normal": {
        "key": "normal",
        "label": "普通会员",
        "max_recordings": 1,
        "max_rooms": 3,
        "history_days": 7,
        "desc": "最多保存 1 个录制视频（删旧录新）、同时监控 3 个直播间、查看近 7 天数据",
    },
    "pro": {
        "key": "pro",
        "label": "专业会员",
        "max_recordings": 10,
        "max_rooms": 10,
        "history_days": 7,
        "desc": "最多保存 10 个录制视频、同时监控 10 个直播间、查看近 7 天数据",
    },
    "vip": {
        "key": "vip",
        "label": "尊享会员",
        "max_recordings": -1,
        "max_rooms": -1,
        "history_days": 30,
        "desc": "不限录制视频保存数量、不限并发监控房间数、全功能开放",
    },
}


def now_bj() -> datetime:
    return datetime.now(BJ_TZ)


def now_bj_str() -> str:
    return now_bj().strftime("%Y-%m-%d %H:%M:%S")


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000)
    return f"pbkdf2_sha256$200000${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        parts = str(stored or "").split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        iters = int(parts[1])
        salt = parts[2]
        expected = parts[3]
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iters)
        return hmac.compare_digest(dk.hex(), expected)
    except Exception:
        return False


def get_tier_info(tier: str, role: str = "user") -> dict[str, Any]:
    if role == "admin":
        return {
            "key": "admin",
            "label": "管理员",
            "max_recordings": -1,
            "max_rooms": -1,
            "history_days": 30,
            "desc": "系统管理员 · 不限录制与监控配额",
        }
    return dict(TIER_CONFIG.get(tier, TIER_CONFIG["normal"]))


class Database:
    """Thread-safe SQLite WAL database manager."""

    SESSION_TTL_SEC = 14 * 86400

    def __init__(self, db_path: Path | None = None, recordings_root: Path | None = None) -> None:
        base_data = get_writable_data_root()
        base_data.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path or (base_data / "pulse.db")
        self.recordings_root = recordings_root or (base_data / "recordings")
        self.recordings_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=20.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=15000;")
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user',
                    tier TEXT NOT NULL DEFAULT 'normal',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    config_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    last_login_at REAL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

                CREATE TABLE IF NOT EXISTS invite_codes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    created_by INTEGER,
                    max_uses INTEGER NOT NULL DEFAULT 1,
                    used_count INTEGER NOT NULL DEFAULT 0,
                    grant_tier TEXT NOT NULL DEFAULT 'normal',
                    note TEXT NOT NULL DEFAULT '',
                    expires_at REAL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS recordings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    live_id TEXT NOT NULL,
                    anchor_name TEXT NOT NULL DEFAULT '',
                    filename TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    fmt TEXT NOT NULL DEFAULT 'mp4',
                    quality TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    duration_sec INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'recording',
                    started_at REAL NOT NULL,
                    ended_at REAL DEFAULT 0,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_rec_user_time ON recordings(user_id, started_at DESC);

                CREATE TABLE IF NOT EXISTS monitor_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    live_id TEXT NOT NULL,
                    anchor_name TEXT NOT NULL DEFAULT '',
                    room_title TEXT NOT NULL DEFAULT '',
                    started_at REAL NOT NULL,
                    ended_at REAL DEFAULT 0,
                    peak_viewers INTEGER NOT NULL DEFAULT 0,
                    total_viewers INTEGER NOT NULL DEFAULT 0,
                    total_likes INTEGER NOT NULL DEFAULT 0,
                    session_likes INTEGER NOT NULL DEFAULT 0,
                    total_soundwave INTEGER NOT NULL DEFAULT 0,
                    session_diamonds INTEGER NOT NULL DEFAULT 0,
                    gifter_count INTEGER NOT NULL DEFAULT 0,
                    session_gifter_count INTEGER NOT NULL DEFAULT 0,
                    gift_units INTEGER NOT NULL DEFAULT 0,
                    chat_count INTEGER NOT NULL DEFAULT 0,
                    fansclub_count INTEGER NOT NULL DEFAULT 0,
                    uptime_sec INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_msess_user_room ON monitor_sessions(user_id, live_id, started_at DESC);

                CREATE TABLE IF NOT EXISTS monitor_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    live_id TEXT NOT NULL,
                    session_id INTEGER,
                    ts REAL NOT NULL,
                    viewers INTEGER NOT NULL DEFAULT 0,
                    total_viewers INTEGER NOT NULL DEFAULT 0,
                    total_likes INTEGER NOT NULL DEFAULT 0,
                    soundwave INTEGER NOT NULL DEFAULT 0,
                    session_diamonds INTEGER NOT NULL DEFAULT 0,
                    gifter_count INTEGER NOT NULL DEFAULT 0,
                    danmu_rate REAL NOT NULL DEFAULT 0,
                    gift_units INTEGER NOT NULL DEFAULT 0,
                    chat_count INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_msnap_user_room_ts ON monitor_snapshots(user_id, live_id, ts);

                CREATE TABLE IF NOT EXISTS pk_battles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    live_id TEXT NOT NULL,
                    battle_id TEXT NOT NULL,
                    channel_id TEXT NOT NULL DEFAULT '',
                    mode_label TEXT NOT NULL DEFAULT '1v1 PK',
                    theme TEXT NOT NULL DEFAULT '',
                    anchor_id TEXT NOT NULL DEFAULT '',
                    anchor_name TEXT NOT NULL DEFAULT '',
                    opponent_id TEXT NOT NULL DEFAULT '',
                    opponent_name TEXT NOT NULL DEFAULT '',
                    self_score INTEGER NOT NULL DEFAULT 0,
                    opponent_score INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active',
                    result TEXT NOT NULL DEFAULT 'live',
                    duration_sec INTEGER NOT NULL DEFAULT 0,
                    started_at REAL NOT NULL,
                    ended_at REAL DEFAULT 0,
                    participants_json TEXT NOT NULL DEFAULT '[]',
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    UNIQUE(user_id, live_id, battle_id)
                );
                CREATE INDEX IF NOT EXISTS idx_pk_user_room_time ON pk_battles(user_id, live_id, started_at DESC);

                CREATE TABLE IF NOT EXISTS pk_contributors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    live_id TEXT NOT NULL,
                    battle_id TEXT NOT NULL,
                    anchor_uid TEXT NOT NULL DEFAULT '',
                    anchor_name TEXT NOT NULL DEFAULT '',
                    team_side TEXT NOT NULL DEFAULT 'self',
                    contributor_key TEXT NOT NULL,
                    contributor_uid TEXT NOT NULL DEFAULT '',
                    contributor_name TEXT NOT NULL DEFAULT '',
                    display_id TEXT NOT NULL DEFAULT '',
                    pay_level INTEGER NOT NULL DEFAULT 0,
                    score INTEGER NOT NULL DEFAULT 0,
                    gift_diamonds INTEGER NOT NULL DEFAULT 0,
                    gift_count INTEGER NOT NULL DEFAULT 0,
                    gifts_json TEXT NOT NULL DEFAULT '{}',
                    source TEXT NOT NULL DEFAULT 'ws_gift',
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    UNIQUE(user_id, live_id, battle_id, anchor_uid, contributor_key)
                );
                CREATE INDEX IF NOT EXISTS idx_pkc_battle ON pk_contributors(user_id, live_id, battle_id, score DESC);
                CREATE INDEX IF NOT EXISTS idx_pkc_user_name ON pk_contributors(user_id, contributor_name, score DESC);
                CREATE INDEX IF NOT EXISTS idx_pkc_live_time ON pk_contributors(user_id, live_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS ecom_products (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    live_id TEXT NOT NULL,
                    promotion_id TEXT NOT NULL,
                    product_id TEXT NOT NULL DEFAULT '',
                    cart_index INTEGER NOT NULL DEFAULT 0,
                    title TEXT NOT NULL DEFAULT '',
                    elastic_title TEXT NOT NULL DEFAULT '',
                    cover TEXT NOT NULL DEFAULT '',
                    price REAL NOT NULL DEFAULT 0,
                    regular_price REAL NOT NULL DEFAULT 0,
                    price_header TEXT NOT NULL DEFAULT '',
                    in_stock INTEGER NOT NULL DEFAULT 1,
                    sales_total INTEGER NOT NULL DEFAULT 0,
                    session_sales INTEGER NOT NULL DEFAULT 0,
                    session_gmv REAL NOT NULL DEFAULT 0,
                    buy_intention INTEGER NOT NULL DEFAULT 0,
                    explain_count INTEGER NOT NULL DEFAULT 0,
                    detail_url TEXT NOT NULL DEFAULT '',
                    first_seen_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    UNIQUE(user_id, live_id, promotion_id)
                );
                CREATE INDEX IF NOT EXISTS idx_ecom_user_room_time ON ecom_products(user_id, live_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS room_lotteries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    live_id TEXT NOT NULL,
                    lottery_id TEXT NOT NULL,
                    award_name TEXT NOT NULL DEFAULT '',
                    prize_count INTEGER NOT NULL DEFAULT 0,
                    lucky_count INTEGER NOT NULL DEFAULT 0,
                    candidates INTEGER NOT NULL DEFAULT 0,
                    start_ts REAL NOT NULL DEFAULT 0,
                    draw_ts REAL NOT NULL DEFAULT 0,
                    viewers_start INTEGER NOT NULL DEFAULT 0,
                    viewers_peak INTEGER NOT NULL DEFAULT 0,
                    viewers_draw INTEGER NOT NULL DEFAULT 0,
                    viewer_lift INTEGER NOT NULL DEFAULT 0,
                    winners_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'drawn',
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    UNIQUE(user_id, live_id, lottery_id)
                );
                CREATE INDEX IF NOT EXISTS idx_lottery_user_room ON room_lotteries(user_id, live_id, start_ts DESC);

                CREATE TABLE IF NOT EXISTS room_timeline_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    live_id TEXT NOT NULL,
                    ts REAL NOT NULL,
                    kind TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    viewers INTEGER NOT NULL DEFAULT 0,
                    rec_id INTEGER,
                    rec_offset_sec INTEGER NOT NULL DEFAULT -1,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_tline_user_room_ts ON room_timeline_events(user_id, live_id, ts DESC);
                CREATE INDEX IF NOT EXISTS idx_tline_rec ON room_timeline_events(user_id, rec_id, rec_offset_sec ASC);

                CREATE TABLE IF NOT EXISTS short_video_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'creator',
                    query_key TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    summary_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_sv_user_time ON short_video_reports(user_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS site_ecom_products (
                    product_id TEXT PRIMARY KEY,
                    promotion_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    cover TEXT NOT NULL DEFAULT '',
                    price REAL NOT NULL DEFAULT 0,
                    regular_price REAL NOT NULL DEFAULT 0,
                    price_header TEXT NOT NULL DEFAULT '',
                    sales_live INTEGER NOT NULL DEFAULT 0,
                    sales_total INTEGER NOT NULL DEFAULT 0,
                    category TEXT NOT NULL DEFAULT 'other',
                    raw_category TEXT NOT NULL DEFAULT '',
                    benefit_tags_json TEXT NOT NULL DEFAULT '[]',
                    detail_url TEXT NOT NULL DEFAULT '',
                    anchor_name TEXT NOT NULL DEFAULT '',
                    anchor_id TEXT NOT NULL DEFAULT '',
                    anchor_rank INTEGER NOT NULL DEFAULT 0,
                    anchor_score_str TEXT NOT NULL DEFAULT '',
                    room_id TEXT NOT NULL DEFAULT '',
                    web_rid TEXT NOT NULL DEFAULT '',
                    anchors_json TEXT NOT NULL DEFAULT '[]',
                    room_ids_json TEXT NOT NULL DEFAULT '[]',
                    seen_count INTEGER NOT NULL DEFAULT 1,
                    is_explaining INTEGER NOT NULL DEFAULT 1,
                    first_seen_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_site_ecom_last_seen ON site_ecom_products(last_seen_at DESC);
                CREATE INDEX IF NOT EXISTS idx_site_ecom_sales ON site_ecom_products(sales_live DESC, sales_total DESC);
                CREATE INDEX IF NOT EXISTS idx_site_ecom_room ON site_ecom_products(room_id, last_seen_at DESC);
                """
            )
            # Mark any leftover 'recording' rows from an unclean previous crash as completed/failed cleanly
            rows = conn.execute("SELECT id, file_path, started_at FROM recordings WHERE status='recording'").fetchall()
            now = time.time()
            bg_remux_jobs: list[tuple[int, Path, Path]] = []
            for r in rows:
                p = Path(r["file_path"])
                ts_temp = p.with_suffix(".recording.ts")
                if not p.is_file() and ts_temp.is_file() and ts_temp.stat().st_size > 0:
                    # Interrupted MP4 capture (crash / restart mid-remux): keep the playable TS immediately,
                    # then losslessly remux it to MP4 in a background thread (never blocks server startup).
                    fallback_ts = p.with_suffix(".ts")
                    try:
                        ts_temp.replace(fallback_ts)
                        conn.execute(
                            "UPDATE recordings SET file_path=?, filename=?, fmt='ts' WHERE id=?",
                            (str(fallback_ts), fallback_ts.name, r["id"]),
                        )
                        if p.suffix.lower() == ".mp4":
                            bg_remux_jobs.append((int(r["id"]), fallback_ts, p))
                        p = fallback_ts
                    except Exception:
                        pass
                if p.is_file() and p.stat().st_size > 0:
                    sz = p.stat().st_size
                    dur = max(1, int(p.stat().st_mtime - float(r["started_at"] or now)))
                    conn.execute(
                        "UPDATE recordings SET status='completed', size_bytes=?, duration_sec=?, ended_at=? WHERE id=?",
                        (sz, dur, p.stat().st_mtime, r["id"]),
                    )
                else:
                    conn.execute("DELETE FROM recordings WHERE id=?", (r["id"],))
            # Finalize any stale active PK battles left over from an earlier shutdown
            stale_pks = conn.execute(
                "SELECT id, self_score, opponent_score, started_at, updated_at FROM pk_battles WHERE status IN ('active', 'punish') AND updated_at < ?",
                (now - 600,),
            ).fetchall()
            for pr in stale_pks:
                ss = int(pr["self_score"] or 0)
                os_ = int(pr["opponent_score"] or 0)
                res = "win" if ss > os_ else ("lose" if ss < os_ else "draw")
                end_ts = float(pr["updated_at"] or now)
                dur_s = max(0, int(end_ts - float(pr["started_at"] or end_ts)))
                conn.execute(
                    "UPDATE pk_battles SET status='finished', result=?, ended_at=?, duration_sec=CASE WHEN duration_sec>0 THEN duration_sec ELSE ? END WHERE id=?",
                    (res, end_ts, dur_s, pr["id"]),
                )
            # Idempotently repair historical multi-anchor team PK battles that had multi_pk_team_id=0
            self._repair_historical_team_pk_battles(conn)
            # Close any stale open monitor_sessions left over from an unclean shutdown (ended_at=0)
            stale_ms = conn.execute(
                "SELECT id, started_at, uptime_sec FROM monitor_sessions WHERE ended_at=0 AND started_at < ?",
                (now - 300,),
            ).fetchall()
            for ms in stale_ms:
                last_snap = conn.execute(
                    "SELECT MAX(ts) AS mts FROM monitor_snapshots WHERE session_id=?",
                    (ms["id"],),
                ).fetchone()
                end_ts = float((last_snap["mts"] if last_snap and last_snap["mts"] else 0) or (float(ms["started_at"] or now) + float(ms["uptime_sec"] or 0)))
                end_ts = max(float(ms["started_at"] or now), end_ts)
                conn.execute("UPDATE monitor_sessions SET ended_at=? WHERE id=?", (end_ts, ms["id"]))
            conn.commit()
        for job in bg_remux_jobs:
            threading.Thread(target=self._bg_remux_recovered, args=job, name=f"RecoverRemux-{job[0]}", daemon=True).start()

    def _bg_remux_recovered(self, rec_id: int, ts_path: Path, mp4_path: Path) -> None:
        """Losslessly remux a crash-recovered .ts recording back into faststart MP4, then repoint the DB row."""
        try:
            from app.paths import detect_ffmpeg_binary
            from app.recorder import FFmpegRecorder
            ff_pref = ""
            try:
                with self._lock, self._connect() as conn:
                    u_row = conn.execute(
                        "SELECT u.config_json FROM recordings r JOIN users u ON u.id=r.user_id WHERE r.id=? LIMIT 1",
                        (int(rec_id),),
                    ).fetchone()
                if u_row and u_row["config_json"]:
                    ff_pref = str((json.loads(u_row["config_json"]).get("recorder") or {}).get("ffmpeg_path") or "")
            except Exception:
                pass
            ff = detect_ffmpeg_binary(ff_pref)
            if not ff or not ts_path.is_file():
                return
            if FFmpegRecorder._remux_ts_to_mp4(ff, ts_path, mp4_path) and mp4_path.is_file():
                with self._lock, self._connect() as conn:
                    conn.execute(
                        "UPDATE recordings SET file_path=?, filename=?, fmt='mp4', size_bytes=? WHERE id=?",
                        (str(mp4_path), mp4_path.name, mp4_path.stat().st_size, int(rec_id)),
                    )
                    conn.commit()
        except Exception:
            pass

    def get_user_recordings_dir(self, user_id: int) -> Path:
        d = (self.recordings_root / f"user_{int(user_id)}").resolve()
        d.mkdir(parents=True, exist_ok=True)
        return d

    def ensure_default_admin(self, password: str | None = None) -> dict[str, Any] | None:
        """Create initial admin account + 3 invite codes if no admin exists yet."""
        with self._lock, self._connect() as conn:
            existing = conn.execute("SELECT id, username FROM users WHERE role='admin' LIMIT 1").fetchone()
            if existing:
                return None
            pw = password or os.environ.get("PULSE_ADMIN_PASSWORD") or secrets.token_urlsafe(10)
            now = time.time()
            cur = conn.execute(
                "INSERT INTO users(username, password_hash, role, tier, is_active, config_json, created_at) "
                "VALUES(?, ?, 'admin', 'vip', 1, '{}', ?)",
                ("admin", hash_password(pw), now),
            )
            admin_id = int(cur.lastrowid)
            codes: list[str] = []
            for _ in range(3):
                code = "PULSE-" + secrets.token_hex(4).upper()
                conn.execute(
                    "INSERT INTO invite_codes(code, created_by, max_uses, used_count, grant_tier, note, expires_at, is_active, created_at) "
                    "VALUES(?, ?, 1, 0, 'normal', '初始邀请码', 0, 1, ?)",
                    (code, admin_id, now),
                )
                codes.append(code)
            conn.commit()
            self.get_user_recordings_dir(admin_id)
            logger.info(f"初始化默认管理员账号: admin (id={admin_id})，并生成 {len(codes)} 个初始邀请码")
            return {"username": "admin", "password": pw, "invite_codes": codes}

    # ---------- User & Session Auth ----------

    def _row_to_user_public(self, row: sqlite3.Row) -> dict[str, Any]:
        tier_info = get_tier_info(row["tier"], row["role"])
        return {
            "id": int(row["id"]),
            "username": row["username"],
            "role": row["role"],
            "tier": row["tier"],
            "tier_label": tier_info["label"],
            "tier_limits": tier_info,
            "is_active": bool(row["is_active"]),
            "created_at": datetime.fromtimestamp(row["created_at"], BJ_TZ).strftime("%Y-%m-%d %H:%M"),
            "last_login_at": (
                datetime.fromtimestamp(row["last_login_at"], BJ_TZ).strftime("%Y-%m-%d %H:%M")
                if row["last_login_at"]
                else "从未登录"
            ),
        }

    def register_with_invite(self, username: str, password: str, invite_code: str) -> dict[str, Any]:
        uname = str(username or "").strip()
        pw = str(password or "")
        code = str(invite_code or "").strip().upper()
        if len(uname) < 2 or len(uname) > 32:
            raise ValueError("用户名长度需在 2~32 个字符之间")
        if any(c in uname for c in " \t\r\n/\\"):
            raise ValueError("用户名不能包含空格或斜杠")
        if len(pw) < 6 or len(pw) > 128:
            raise ValueError("密码长度需在 6~128 位之间")
        if not code:
            raise ValueError("请输入管理员发放的邀请码")

        now = time.time()
        with self._lock, self._connect() as conn:
            inv = conn.execute(
                "SELECT * FROM invite_codes WHERE UPPER(code)=? LIMIT 1", (code,)
            ).fetchone()
            if not inv or not inv["is_active"]:
                raise ValueError("邀请码无效或已停用")
            if inv["expires_at"] and float(inv["expires_at"]) > 0 and now > float(inv["expires_at"]):
                raise ValueError("该邀请码已过期")
            if int(inv["max_uses"]) > 0 and int(inv["used_count"]) >= int(inv["max_uses"]):
                raise ValueError("该邀请码已达最大使用次数")

            dup = conn.execute("SELECT id FROM users WHERE username=? LIMIT 1", (uname,)).fetchone()
            if dup:
                raise ValueError("该用户名已被注册")

            grant_tier = inv["grant_tier"] if inv["grant_tier"] in TIER_CONFIG else "normal"
            cur = conn.execute(
                "INSERT INTO users(username, password_hash, role, tier, is_active, config_json, created_at, last_login_at) "
                "VALUES(?, ?, 'user', ?, 1, '{}', ?, ?)",
                (uname, hash_password(pw), grant_tier, now, now),
            )
            uid = int(cur.lastrowid)
            conn.execute(
                "UPDATE invite_codes SET used_count = used_count + 1 WHERE id=?",
                (inv["id"],),
            )
            conn.commit()
            self.get_user_recordings_dir(uid)
            row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            return self._row_to_user_public(row)

    def authenticate(self, username: str, password: str) -> dict[str, Any] | None:
        uname = str(username or "").strip()
        if not uname or not password:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE username=? LIMIT 1", (uname,)).fetchone()
            if not row:
                return None
            if not verify_password(password, row["password_hash"]):
                return None
            if not row["is_active"]:
                raise PermissionError("该账号已被管理员禁用")
            now = time.time()
            conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (now, row["id"]))
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone()
            return self._row_to_user_public(row)

    def create_session(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        exp = now + self.SESSION_TTL_SEC
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            conn.execute(
                "INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES(?, ?, ?, ?)",
                (token, int(user_id), now, exp),
            )
            conn.commit()
        return token

    def get_session_user(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.* FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token = ? AND s.expires_at > ?
                LIMIT 1
                """,
                (token, now),
            ).fetchone()
            if not row or not row["is_active"]:
                return None
            return self._row_to_user_public(row)

    def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id=? LIMIT 1", (int(user_id),)).fetchone()
            return self._row_to_user_public(row) if row else None

    def get_primary_admin_user(self) -> dict[str, Any] | None:
        """Return the primary active admin user (used when running standalone without cloud auth)."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE role='admin' AND is_active=1 ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if not row:
                row = conn.execute("SELECT * FROM users WHERE is_active=1 ORDER BY id ASC LIMIT 1").fetchone()
            return self._row_to_user_public(row) if row else None

    def upsert_cloud_user_shadow(self, cloud_user: dict[str, Any]) -> dict[str, Any]:
        """
        Mirror a cloud-verified VPS user into local SQLite `users` table while strictly
        preserving their local `config_json` (Cookie, saved rooms, recorder save_dir, etc.).
        Handles legacy local username collisions cleanly without raising IntegrityError.
        """
        cid = int(cloud_user["id"])
        uname = str(cloud_user.get("username") or f"user_{cid}").strip()
        role = str(cloud_user.get("role") or "user").strip()
        if role not in ("admin", "user"):
            role = "user"
        tier = str(cloud_user.get("tier") or "normal").strip()
        if tier not in TIER_CONFIG:
            tier = "normal"
        is_active = 1 if cloud_user.get("is_active", True) else 0
        now = time.time()

        with self._lock, self._connect() as conn:
            # Resolve any stale local username collision on a different ID (e.g. legacy local admin id=1)
            conflict = conn.execute(
                "SELECT id FROM users WHERE username=? AND id!=? LIMIT 1",
                (uname, cid),
            ).fetchone()
            if conflict:
                stale_id = int(conflict["id"])
                conn.execute(
                    "UPDATE users SET username=? WHERE id=?",
                    (f"__local_stale_{stale_id}_{int(now)}_{uname}"[:64], stale_id),
                )
            existing = conn.execute("SELECT id FROM users WHERE id=? LIMIT 1", (cid,)).fetchone()
            if existing:
                conn.execute(
                    "UPDATE users SET username=?, role=?, tier=?, is_active=?, last_login_at=? WHERE id=?",
                    (uname, role, tier, is_active, now, cid),
                )
            else:
                conn.execute(
                    "INSERT INTO users(id, username, password_hash, role, tier, is_active, config_json, created_at, last_login_at) "
                    "VALUES(?, ?, '!cloud-auth!', ?, ?, ?, '{}', ?, ?)",
                    (cid, uname, role, tier, is_active, now, now),
                )
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id=?", (cid,)).fetchone()
            return self._row_to_user_public(row)

    def set_user_active_local(self, user_id: int, is_active: bool) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE users SET is_active=? WHERE id=?", (1 if is_active else 0, int(user_id)))
            conn.commit()

    def get_latest_theme(self) -> str:
        """Read the theme preference of the most recently active user (prevents dark-mode flash on boot)."""
        try:
            with self._lock, self._connect() as conn:
                row = conn.execute(
                    "SELECT config_json FROM users WHERE is_active=1 ORDER BY last_login_at DESC, id ASC LIMIT 1"
                ).fetchone()
            if row and row["config_json"]:
                t = str(json.loads(row["config_json"]).get("theme") or "light")
                if t in ("light", "dark"):
                    return t
        except Exception:
            pass
        return "light"

    def list_user_recording_dirs(self, user_id: int) -> set[Path]:
        """Return all parent directories of recordings owned by `user_id` (for desktop path-boundary validation)."""
        dirs: set[Path] = set()
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT DISTINCT file_path FROM recordings WHERE user_id=?", (int(user_id),)).fetchall()
        for r in rows:
            try:
                dirs.add(Path(r["file_path"]).resolve().parent)
            except Exception:
                pass
        return dirs

    def delete_session(self, token: str) -> None:
        if not token:
            return
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token=?", (token,))
            conn.commit()

    def change_password(self, user_id: int, old_password: str, new_password: str) -> None:
        if len(str(new_password or "")) < 6:
            raise ValueError("新密码长度至少 6 位")
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT password_hash FROM users WHERE id=?", (int(user_id),)).fetchone()
            if not row or not verify_password(old_password, row["password_hash"]):
                raise ValueError("原密码不正确")
            conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new_password), int(user_id)))
            conn.commit()

    # ---------- User Config Persistence ----------

    def get_user_config(self, user_id: int) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT config_json FROM users WHERE id=?", (int(user_id),)).fetchone()
            if not row or not row["config_json"]:
                return {}
            try:
                val = json.loads(row["config_json"])
                return val if isinstance(val, dict) else {}
            except Exception:
                return {}

    def save_user_config(self, user_id: int, cfg: dict[str, Any]) -> None:
        payload = json.dumps(cfg, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE users SET config_json=? WHERE id=?", (payload, int(user_id)))
            conn.commit()

    def list_active_user_ids(self) -> list[int]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT id FROM users WHERE is_active=1 ORDER BY id ASC").fetchall()
            return [int(r["id"]) for r in rows]

    def get_admin_douyin_cookie(self, fallback_any_user: bool = False) -> str:
        """Return the first active admin account's logged-in Douyin cookie (optional local-user fallback on desktop)."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT config_json FROM users WHERE is_active=1 AND role='admin' ORDER BY id ASC"
            ).fetchall()
            if fallback_any_user and not rows:
                rows = conn.execute(
                    "SELECT config_json FROM users WHERE is_active=1 ORDER BY last_login_at DESC, id ASC"
                ).fetchall()
        for r in rows:
            try:
                cfg = json.loads(r["config_json"] or "{}")
            except Exception:
                continue
            ck = str(cfg.get("cookie") or "").strip()
            if ck and any(tok in ck for tok in ("sessionid=", "sessionid_ss=", "sid_tt=")):
                return ck
        if fallback_any_user:
            with self._lock, self._connect() as conn:
                rows2 = conn.execute(
                    "SELECT config_json FROM users WHERE is_active=1 ORDER BY last_login_at DESC, id ASC"
                ).fetchall()
            for r in rows2:
                try:
                    cfg = json.loads(r["config_json"] or "{}")
                except Exception:
                    continue
                ck = str(cfg.get("cookie") or "").strip()
                if ck and any(tok in ck for tok in ("sessionid=", "sessionid_ss=", "sid_tt=")):
                    return ck
        return ""

    # ---------- Recording Quota & Management ----------

    def sync_user_recordings(
        self,
        user_id: int,
        include_paths: bool = False,
        desktop_mode: bool = False,
    ) -> list[dict[str, Any]]:
        """Return user's recordings list, keeping live sizes updated & safely handling offline drives."""
        uid = int(user_id)
        now = time.time()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM recordings WHERE user_id=? ORDER BY started_at DESC",
                (uid,),
            ).fetchall()
            result: list[dict[str, Any]] = []
            removed_ids: list[int] = []
            for r in rows:
                p = Path(r["file_path"])
                status = r["status"]
                size_bytes = int(r["size_bytes"] or 0)
                dur = int(r["duration_sec"] or 0)
                missing = False
                active_path = p
                try:
                    if status == "recording":
                        # MP4 recordings write to `.recording.ts` staging file until stop/remux
                        if p.is_file():
                            size_bytes = p.stat().st_size
                        else:
                            staging = p.with_suffix(".recording.ts")
                            if staging.is_file():
                                size_bytes = staging.stat().st_size
                                active_path = staging
                        dur = max(0, int(now - float(r["started_at"] or now)))
                    else:
                        if not p.is_file() or p.stat().st_size <= 0:
                            if desktop_mode:
                                # Never auto-delete DB rows on desktop (e.g. external USB drive temporarily unplugged!)
                                missing = True
                                status = "offline"
                            else:
                                removed_ids.append(int(r["id"]))
                                continue
                        else:
                            size_bytes = p.stat().st_size
                            if size_bytes != int(r["size_bytes"] or 0):
                                conn.execute("UPDATE recordings SET size_bytes=? WHERE id=?", (size_bytes, r["id"]))
                except OSError:
                    if desktop_mode:
                        missing = True
                        status = "offline"
                    else:
                        continue
                item = {
                    "id": int(r["id"]),
                    "user_id": uid,
                    "live_id": r["live_id"],
                    "anchor_name": r["anchor_name"] or f"直播间 {r['live_id']}",
                    "filename": r["filename"],
                    "format": r["fmt"],
                    "quality": r["quality"],
                    "size_bytes": size_bytes,
                    "size_mb": round(size_bytes / (1024 * 1024), 2),
                    "duration_sec": dur,
                    "status": status,
                    "missing": missing,
                    "started_at": datetime.fromtimestamp(r["started_at"], BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                    "ended_at": (
                        datetime.fromtimestamp(r["ended_at"], BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
                        if r["ended_at"]
                        else ""
                    ),
                }
                if include_paths:
                    item["file_path"] = str(active_path)
                    item["parent_dir"] = str(active_path.parent)
                result.append(item)
            if removed_ids:
                conn.executemany("DELETE FROM recordings WHERE id=?", [(i,) for i in removed_ids])
            conn.commit()
            return result

    def get_user_recording_quota(self, user_id: int, unlimited_local: bool = False) -> dict[str, Any]:
        user = self.get_user_by_id(user_id)
        if not user:
            return {"allowed": False, "used": 0, "limit": 0, "tier_label": "未知", "error": "用户不存在"}
        recs = self.sync_user_recordings(user_id, desktop_mode=unlimited_local)
        used = len(recs)
        limit = -1 if unlimited_local else int(user["tier_limits"]["max_recordings"])
        allowed = (limit < 0) or (used < limit)
        err = ""
        if not allowed:
            err = f"{user['tier_label']}最多仅可保存 {limit} 个录制视频（当前已有 {used} 个），请先在「我的录制」中删除旧视频后再录制。"
        return {
            "allowed": allowed,
            "used": used,
            "limit": limit,
            "unlimited": limit < 0,
            "tier": user["tier"],
            "tier_label": user["tier_label"],
            "total_bytes": sum(int(x["size_bytes"] or 0) for x in recs),
            "error": err,
        }

    def create_recording_record(
        self,
        user_id: int,
        live_id: str,
        anchor_name: str,
        file_path: str,
        fmt: str,
        quality: str,
    ) -> int:
        p = Path(file_path)
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO recordings(user_id, live_id, anchor_name, filename, file_path, fmt, quality, size_bytes, duration_sec, status, started_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, 0, 0, 'recording', ?)",
                (int(user_id), str(live_id), str(anchor_name or ""), p.name, str(p), str(fmt or "mp4"), str(quality or ""), now),
            )
            conn.commit()
            return int(cur.lastrowid)

    def finish_recording_record(
        self,
        rec_id: int,
        size_bytes: int,
        duration_sec: int,
        file_path: str = "",
    ) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            if size_bytes <= 0:
                conn.execute("DELETE FROM recordings WHERE id=?", (int(rec_id),))
            else:
                fp_str = str(file_path or "").strip()
                if fp_str:
                    p = Path(fp_str)
                    ext = p.suffix.lstrip(".").lower() or "mp4"
                    conn.execute(
                        "UPDATE recordings SET status='completed', file_path=?, filename=?, fmt=?, size_bytes=?, duration_sec=?, ended_at=? WHERE id=?",
                        (str(p), p.name, ext, int(size_bytes), max(1, int(duration_sec or 0)), now, int(rec_id)),
                    )
                else:
                    conn.execute(
                        "UPDATE recordings SET status='completed', size_bytes=?, duration_sec=?, ended_at=? WHERE id=?",
                        (int(size_bytes), max(1, int(duration_sec or 0)), now, int(rec_id)),
                    )
            conn.commit()

    def get_user_recording_row(self, user_id: int, rec_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            r = conn.execute(
                "SELECT * FROM recordings WHERE id=? AND user_id=? LIMIT 1",
                (int(rec_id), int(user_id)),
            ).fetchone()
            return dict(r) if r else None

    def delete_user_recording(self, user_id: int, rec_id: int, allow_custom_dir: bool = False) -> dict[str, Any]:
        uid = int(user_id)
        rec_dir = self.get_user_recordings_dir(uid)
        with self._lock, self._connect() as conn:
            r = conn.execute(
                "SELECT * FROM recordings WHERE id=? AND user_id=? LIMIT 1",
                (int(rec_id), uid),
            ).fetchone()
            if not r:
                raise FileNotFoundError("未找到该录制文件或无权删除")
            if r["status"] == "recording":
                raise RuntimeError("该视频正在录制中，请先停止对应直播间的录制后再删除")
            p = Path(r["file_path"]).resolve()
            allowed_file = (
                p.is_file() and (
                    p.parent == rec_dir
                    or (allow_custom_dir and p.suffix.lower() in (".mp4", ".ts", ".flv", ".mkv"))
                )
            )
            if allowed_file:
                try:
                    p.unlink()
                except OSError as exc:
                    raise RuntimeError(f"删除磁盘文件失败: {exc}") from exc
            conn.execute("DELETE FROM recordings WHERE id=? AND user_id=?", (int(rec_id), uid))
            conn.commit()
            return {"ok": True, "deleted_id": int(rec_id), "filename": r["filename"]}

    def get_room_data_summary(self, user_id: int, live_id: str) -> dict[str, Any]:
        """Return counts of all persisted data belonging to a specific room of a user."""
        uid = int(user_id)
        lid = str(live_id or "").strip()
        if not lid:
            return {
                "sessions": 0,
                "snapshots": 0,
                "pk_battles": 0,
                "ecom_products": 0,
                "recordings_count": 0,
                "recordings_bytes": 0,
            }
        with self._lock, self._connect() as conn:
            sessions = int(conn.execute(
                "SELECT COUNT(*) FROM monitor_sessions WHERE user_id=? AND live_id=?",
                (uid, lid),
            ).fetchone()[0] or 0)
            snapshots = int(conn.execute(
                "SELECT COUNT(*) FROM monitor_snapshots WHERE user_id=? AND live_id=?",
                (uid, lid),
            ).fetchone()[0] or 0)
            pk_battles = int(conn.execute(
                "SELECT COUNT(*) FROM pk_battles WHERE user_id=? AND live_id=?",
                (uid, lid),
            ).fetchone()[0] or 0)
            ecom_products = int(conn.execute(
                "SELECT COUNT(*) FROM ecom_products WHERE user_id=? AND live_id=?",
                (uid, lid),
            ).fetchone()[0] or 0)
            rec_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS total_bytes FROM recordings WHERE user_id=? AND live_id=?",
                (uid, lid),
            ).fetchone()
        return {
            "sessions": sessions,
            "snapshots": snapshots,
            "pk_battles": pk_battles,
            "ecom_products": ecom_products,
            "recordings_count": int(rec_row["cnt"] or 0) if rec_row else 0,
            "recordings_bytes": int(rec_row["total_bytes"] or 0) if rec_row else 0,
        }

    def delete_room_recordings(self, user_id: int, live_id: str, allow_custom_dir: bool = False) -> dict[str, Any]:
        """Delete all saved recordings & video files on disk for a specific room of a user."""
        uid = int(user_id)
        lid = str(live_id or "").strip()
        if not lid:
            return {"recordings": 0, "freed_bytes": 0}
        rec_dir = self.get_user_recordings_dir(uid)
        deleted_cnt = 0
        freed_bytes = 0
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, file_path, size_bytes, status FROM recordings WHERE user_id=? AND live_id=?",
                (uid, lid),
            ).fetchall()
            for r in rows:
                try:
                    p = Path(r["file_path"]).resolve()
                    allowed_file = p.is_file() and (
                        p.parent == rec_dir
                        or (allow_custom_dir and p.suffix.lower() in (".mp4", ".ts", ".flv", ".mkv"))
                    )
                    if allowed_file:
                        sz = p.stat().st_size
                        p.unlink()
                        freed_bytes += max(sz, int(r["size_bytes"] or 0))
                    else:
                        freed_bytes += int(r["size_bytes"] or 0)
                except OSError as exc:
                    logger.warning(f"删除房间 {lid} 录制文件失败: {exc}")
                conn.execute("DELETE FROM recordings WHERE id=? AND user_id=?", (int(r["id"]), uid))
                deleted_cnt += 1
            conn.commit()
        return {"recordings": deleted_cnt, "freed_bytes": freed_bytes}

    # ---------- 7-Day Monitoring History & Analytics ----------

    def start_monitor_session(self, user_id: int, live_id: str, anchor_name: str = "", room_title: str = "") -> int:
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO monitor_sessions(user_id, live_id, anchor_name, room_title, started_at) VALUES(?, ?, ?, ?, ?)",
                (int(user_id), str(live_id), str(anchor_name or ""), str(room_title or ""), now),
            )
            conn.commit()
            return int(cur.lastrowid)

    def record_monitor_tick(
        self,
        user_id: int,
        live_id: str,
        session_id: int | None,
        snap: dict[str, Any],
        anchor_name: str = "",
        room_title: str = "",
        write_snapshot: bool = True,
        ended: bool = False,
    ) -> None:
        now = time.time()
        uid = int(user_id)
        lid = str(live_id)
        cur_v = int(snap.get("current_viewers") or 0)
        peak_v = int(snap.get("peak_viewers") or cur_v)
        tot_v = int(snap.get("total_viewers") or 0)
        tot_l = int(snap.get("total_likes") or 0)
        sess_l = int(snap.get("session_likes") or 0)
        sw = int(snap.get("inferred_total_soundwave") or 0)
        sess_d = int(snap.get("total_diamonds") or 0)
        g_cnt = int(snap.get("gifter_count") or 0)
        sg_cnt = int(snap.get("session_gifter_count") or 0)
        g_units = int(snap.get("gift_units") or 0)
        chat_c = int(snap.get("chat_count") or 0)
        fc_c = int(snap.get("fansclub_count") or 0)
        up_s = int(snap.get("uptime_sec") or 0)
        d_rate = float(snap.get("danmu_per_min") or 0.0)

        with self._lock, self._connect() as conn:
            if session_id:
                conn.execute(
                    """
                    UPDATE monitor_sessions SET
                        anchor_name = CASE WHEN ? != '' THEN ? ELSE anchor_name END,
                        room_title = CASE WHEN ? != '' THEN ? ELSE room_title END,
                        peak_viewers = MAX(peak_viewers, ?),
                        total_viewers = MAX(total_viewers, ?),
                        total_likes = MAX(total_likes, ?),
                        session_likes = MAX(session_likes, ?),
                        total_soundwave = MAX(total_soundwave, ?),
                        session_diamonds = MAX(session_diamonds, ?),
                        gifter_count = MAX(gifter_count, ?),
                        session_gifter_count = MAX(session_gifter_count, ?),
                        gift_units = MAX(gift_units, ?),
                        chat_count = MAX(chat_count, ?),
                        fansclub_count = MAX(fansclub_count, ?),
                        uptime_sec = MAX(uptime_sec, ?),
                        ended_at = CASE WHEN ? THEN ? ELSE ended_at END
                    WHERE id = ? AND user_id = ?
                    """,
                    (
                        anchor_name, anchor_name, room_title, room_title,
                        peak_v, tot_v, tot_l, sess_l, sw, sess_d, g_cnt, sg_cnt,
                        g_units, chat_c, fc_c, up_s, 1 if ended else 0, now,
                        int(session_id), uid,
                    ),
                )
            if write_snapshot and (cur_v > 0 or sw > 0 or chat_c > 0 or g_units > 0):
                conn.execute(
                    """
                    INSERT INTO monitor_snapshots(
                        user_id, live_id, session_id, ts, viewers, total_viewers, total_likes,
                        soundwave, session_diamonds, gifter_count, danmu_rate, gift_units, chat_count
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (uid, lid, session_id, now, cur_v, tot_v, tot_l, sw, sess_d, g_cnt, d_rate, g_units, chat_c),
                )
            conn.commit()

    def cleanup_old_history(self, keep_days: int = 30) -> None:
        cutoff = time.time() - keep_days * 86400
        site_ecom_cutoff = time.time() - 7 * 86400
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM monitor_snapshots WHERE ts < ?", (cutoff,))
            conn.execute("DELETE FROM monitor_sessions WHERE started_at < ?", (cutoff,))
            conn.execute("DELETE FROM pk_battles WHERE started_at < ?", (cutoff,))
            conn.execute("DELETE FROM pk_contributors WHERE updated_at < ?", (cutoff,))
            conn.execute("DELETE FROM ecom_products WHERE updated_at < ?", (cutoff,))
            conn.execute("DELETE FROM room_lotteries WHERE updated_at < ?", (cutoff,))
            conn.execute("DELETE FROM room_timeline_events WHERE ts < ?", (cutoff,))
            conn.execute("DELETE FROM site_ecom_products WHERE last_seen_at < ?", (site_ecom_cutoff,))
            conn.commit()

    # ---------- Shared Site-Wide Douyin E-Commerce Product Catalog (Public, Non-Personal) ----------

    @staticmethod
    def _parse_json_str_list(raw: Any) -> list[str]:
        if isinstance(raw, list):
            return [str(x).strip() for x in raw if str(x).strip()]
        if not raw:
            return []
        try:
            val = json.loads(str(raw))
            if isinstance(val, list):
                return [str(x).strip() for x in val if str(x).strip()]
        except Exception:
            pass
        return []

    def upsert_site_ecom_products(
        self,
        items: list[dict[str, Any]],
        scan_ts: float | None = None,
        mark_others_not_explaining: bool = False,
    ) -> int:
        """Upsert public site-wide products captured from Douyin's official TOP 100 带货总榜."""
        if not items:
            return 0
        now = float(scan_ts or time.time())
        pids = [str(it.get("product_id") or "").strip() for it in items]
        pids = [p for p in pids if p]
        if not pids:
            return 0

        saved = 0
        with self._lock, self._connect() as conn:
            if mark_others_not_explaining:
                conn.execute("UPDATE site_ecom_products SET is_explaining=0 WHERE is_explaining=1")

            existing_map: dict[str, sqlite3.Row] = {}
            chunk_size = 200
            for i in range(0, len(pids), chunk_size):
                chunk = pids[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT * FROM site_ecom_products WHERE product_id IN ({placeholders})",
                    chunk,
                ).fetchall():
                    existing_map[str(row["product_id"])] = row

            for it in items:
                pid = str(it.get("product_id") or "").strip()
                title = str(it.get("title") or "").strip()
                if not pid or not title:
                    continue
                prev = existing_map.get(pid)
                promo_id = str(it.get("promotion_id") or pid).strip()
                cover = str(it.get("cover") or "").strip()
                price = max(0.0, round(float(it.get("price") or 0.0), 2))
                reg_price = max(0.0, round(float(it.get("regular_price") or 0.0), 2))
                price_header = str(it.get("price_header") or "").strip()[:32]
                sales_live = max(0, int(it.get("sales_live") or it.get("sales_24h") or 0))
                sales_total = max(sales_live, int(it.get("sales_total") or 0))
                category = str(it.get("category") or "other").strip() or "other"
                raw_category = str(it.get("raw_category") or "").strip()[:60]
                detail_url = str(it.get("detail_url") or "").strip()
                if not detail_url.startswith("http"):
                    detail_url = f"https://ecom.douyin.com/ecommerce/trade/detail/index.html?id={promo_id or pid}"
                anchor_name = str(it.get("anchor_name") or "").strip()[:80]
                anchor_id = str(it.get("anchor_id") or "").strip()[:40]
                anchor_rank = max(0, int(it.get("anchor_rank") or 0))
                anchor_score_str = str(it.get("anchor_score_str") or "").strip()[:32]
                room_id = str(it.get("room_id") or "").strip()[:40]
                web_rid = str(it.get("web_rid") or "").strip()[:40]
                is_explaining = 1 if it.get("is_explaining", True) else 0
                new_tags = self._parse_json_str_list(it.get("benefit_tags"))
                new_anchors = self._parse_json_str_list(it.get("anchors"))
                if anchor_name and anchor_name not in new_anchors:
                    new_anchors.insert(0, anchor_name)
                new_rids = self._parse_json_str_list(it.get("room_ids"))
                if room_id and room_id not in new_rids:
                    new_rids.insert(0, room_id)

                if prev is not None:
                    prev_last = float(prev["last_seen_at"] or 0.0)
                    within_24h = (now - prev_last) < 86400.0
                    prev_tags = self._parse_json_str_list(prev["benefit_tags_json"])
                    for tg in prev_tags:
                        if tg not in new_tags and len(new_tags) < 4:
                            new_tags.append(tg)
                    prev_anchors = self._parse_json_str_list(prev["anchors_json"])
                    if within_24h:
                        for an in prev_anchors:
                            if an not in new_anchors and len(new_anchors) < 10:
                                new_anchors.append(an)
                    prev_rids = self._parse_json_str_list(prev["room_ids_json"])
                    if within_24h:
                        for rr in prev_rids:
                            if rr not in new_rids and len(new_rids) < 20:
                                new_rids.append(rr)
                    if not cover:
                        cover = str(prev["cover"] or "")
                    if price <= 0:
                        price = float(prev["price"] or 0.0)
                    if reg_price <= 0:
                        reg_price = float(prev["regular_price"] or 0.0)
                    if not price_header:
                        price_header = str(prev["price_header"] or "")
                    if category == "other" and str(prev["category"] or "other") != "other":
                        category = str(prev["category"])
                    if not raw_category:
                        raw_category = str(prev["raw_category"] or "")
                    if not web_rid:
                        web_rid = str(prev["web_rid"] or "")
                    if anchor_rank <= 0 and within_24h:
                        anchor_rank = int(prev["anchor_rank"] or 0)
                        anchor_score_str = anchor_score_str or str(prev["anchor_score_str"] or "")
                    if within_24h:
                        sales_live = max(sales_live, int(prev["sales_live"] or 0))
                    sales_total = max(sales_total, sales_live, int(prev["sales_total"] or 0))
                    seen_count = (int(prev["seen_count"] or 0) + 1) if (now - prev_last) >= 60.0 else max(1, int(prev["seen_count"] or 1))
                    first_seen_at = float(prev["first_seen_at"] or now) if (now - float(prev["first_seen_at"] or now)) < 7 * 86400 else now
                else:
                    seen_count = 1
                    first_seen_at = now

                conn.execute(
                    """
                    INSERT INTO site_ecom_products (
                        product_id, promotion_id, title, cover, price, regular_price, price_header,
                        sales_live, sales_total, category, raw_category, benefit_tags_json,
                        detail_url, anchor_name, anchor_id, anchor_rank, anchor_score_str,
                        room_id, web_rid, anchors_json, room_ids_json,
                        seen_count, is_explaining, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(product_id) DO UPDATE SET
                        promotion_id = excluded.promotion_id,
                        title = excluded.title,
                        cover = excluded.cover,
                        price = excluded.price,
                        regular_price = excluded.regular_price,
                        price_header = excluded.price_header,
                        sales_live = excluded.sales_live,
                        sales_total = excluded.sales_total,
                        category = excluded.category,
                        raw_category = excluded.raw_category,
                        benefit_tags_json = excluded.benefit_tags_json,
                        detail_url = excluded.detail_url,
                        anchor_name = excluded.anchor_name,
                        anchor_id = excluded.anchor_id,
                        anchor_rank = excluded.anchor_rank,
                        anchor_score_str = excluded.anchor_score_str,
                        room_id = excluded.room_id,
                        web_rid = excluded.web_rid,
                        anchors_json = excluded.anchors_json,
                        room_ids_json = excluded.room_ids_json,
                        seen_count = excluded.seen_count,
                        is_explaining = excluded.is_explaining,
                        first_seen_at = excluded.first_seen_at,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (
                        pid, promo_id, title[:220], cover, price, reg_price, price_header,
                        sales_live, sales_total, category, raw_category,
                        json.dumps(new_tags[:4], ensure_ascii=False),
                        detail_url, anchor_name, anchor_id, anchor_rank, anchor_score_str,
                        room_id, web_rid,
                        json.dumps(new_anchors[:10], ensure_ascii=False),
                        json.dumps(new_rids[:20], ensure_ascii=False),
                        seen_count, is_explaining, first_seen_at, now,
                    ),
                )
                saved += 1
            conn.commit()
        return saved

    def get_site_ecom_meta(self) -> dict[str, Any]:
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS count_all,
                    SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS count_24h,
                    MAX(last_seen_at) AS last_scan_ts
                FROM site_ecom_products
                """,
                (now - 86400.0,),
            ).fetchone()
        return {
            "count_all": int((row["count_all"] if row else 0) or 0),
            "count_24h": int((row["count_24h"] if row else 0) or 0),
            "last_scan_ts": float((row["last_scan_ts"] if row else 0.0) or 0.0),
        }

    def query_site_ecom_products(self, hours: float | None = 24.0, limit: int = 800) -> list[dict[str, Any]]:
        lim = max(1, min(2000, int(limit or 800)))
        now = time.time()
        with self._lock, self._connect() as conn:
            if hours is not None and hours > 0:
                since = now - float(hours) * 3600.0
                rows = conn.execute(
                    """
                    SELECT * FROM site_ecom_products
                    WHERE last_seen_at >= ?
                    ORDER BY sales_live DESC, sales_total DESC, last_seen_at DESC
                    LIMIT ?
                    """,
                    (since, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM site_ecom_products
                    ORDER BY sales_total DESC, sales_live DESC, last_seen_at DESC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            last_ts = float(r["last_seen_at"] or 0.0)
            first_ts = float(r["first_seen_at"] or last_ts)
            anchors = self._parse_json_str_list(r["anchors_json"])
            room_ids = self._parse_json_str_list(r["room_ids_json"])
            tags = self._parse_json_str_list(r["benefit_tags_json"])
            out.append({
                "product_id": str(r["product_id"] or ""),
                "promotion_id": str(r["promotion_id"] or r["product_id"] or ""),
                "title": str(r["title"] or ""),
                "cover": str(r["cover"] or ""),
                "price": round(float(r["price"] or 0.0), 2),
                "regular_price": round(float(r["regular_price"] or 0.0), 2),
                "price_header": str(r["price_header"] or ""),
                "sales_live": int(r["sales_live"] or 0),
                "sales_total": int(r["sales_total"] or 0),
                "category": str(r["category"] or "other"),
                "raw_category": str(r["raw_category"] or ""),
                "benefit_tags": tags,
                "detail_url": str(r["detail_url"] or ""),
                "anchor_name": str(r["anchor_name"] or (anchors[0] if anchors else "")),
                "anchor_id": str(r["anchor_id"] or ""),
                "anchor_rank": int(r["anchor_rank"] or 0),
                "anchor_score_str": str(r["anchor_score_str"] or ""),
                "room_id": str(r["room_id"] or ""),
                "web_rid": str(r["web_rid"] or ""),
                "anchors": anchors,
                "room_ids": room_ids,
                "seen_count": int(r["seen_count"] or 1),
                "is_explaining": bool(r["is_explaining"]),
                "first_seen_at": first_ts,
                "last_seen_at": last_ts,
                "is_within_24h": (now - last_ts) < 86400.0,
                "updated_at": datetime.fromtimestamp(last_ts, BJ_TZ).strftime("%m-%d %H:%M") if last_ts else "",
            })
        return out

    def get_latest_site_ecom_by_room(self, hours: float = 2.0) -> dict[str, dict[str, Any]]:
        """Map room_id -> most recently captured product (preferring currently explaining)."""
        since = time.time() - max(0.25, float(hours or 2.0)) * 3600.0
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT room_id, anchor_id, product_id, title, cover, price, sales_live, sales_total, is_explaining, last_seen_at
                FROM site_ecom_products
                WHERE last_seen_at >= ? AND (room_id != '' OR anchor_id != '')
                ORDER BY is_explaining DESC, last_seen_at DESC
                LIMIT 1000
                """,
                (since,),
            ).fetchall()
        by_room: dict[str, dict[str, Any]] = {}
        for r in rows:
            rid = str(r["room_id"] or "").strip()
            aid = str(r["anchor_id"] or "").strip()
            rec = {
                "product_id": str(r["product_id"] or ""),
                "title": str(r["title"] or ""),
                "cover": str(r["cover"] or ""),
                "price": round(float(r["price"] or 0.0), 2),
                "sales_live": int(r["sales_live"] or 0),
                "sales_total": int(r["sales_total"] or 0),
                "is_explaining": bool(r["is_explaining"]),
            }
            if rid and rid not in by_room:
                by_room[rid] = rec
            if aid and f"aid:{aid}" not in by_room:
                by_room[f"aid:{aid}"] = rec
        return by_room

    # ---------- Room Lotteries, Operational Timeline & Recording Highlights ----------

    def upsert_room_lottery(self, user_id: int, live_id: str, rec: dict[str, Any]) -> None:
        uid = int(user_id)
        lid = str(live_id).strip()
        lot_id = str(rec.get("lottery_id") or "").strip()
        if not lid or not lot_id:
            return
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO room_lotteries (
                    user_id, live_id, lottery_id, award_name, prize_count, lucky_count,
                    candidates, start_ts, draw_ts, viewers_start, viewers_peak, viewers_draw,
                    viewer_lift, winners_count, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, live_id, lottery_id) DO UPDATE SET
                    award_name = CASE WHEN excluded.award_name != '' THEN excluded.award_name ELSE room_lotteries.award_name END,
                    prize_count = MAX(room_lotteries.prize_count, excluded.prize_count),
                    lucky_count = MAX(room_lotteries.lucky_count, excluded.lucky_count),
                    candidates = MAX(room_lotteries.candidates, excluded.candidates),
                    draw_ts = excluded.draw_ts,
                    viewers_peak = MAX(room_lotteries.viewers_peak, excluded.viewers_peak),
                    viewers_draw = excluded.viewers_draw,
                    viewer_lift = excluded.viewer_lift,
                    winners_count = MAX(room_lotteries.winners_count, excluded.winners_count),
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (
                    uid, lid, lot_id,
                    str(rec.get("award_name") or ""),
                    int(rec.get("prize_count") or 0),
                    int(rec.get("lucky_count") or 0),
                    int(rec.get("candidates") or 0),
                    float(rec.get("start_ts") or now),
                    float(rec.get("draw_ts") or now),
                    int(rec.get("viewers_start") or 0),
                    int(rec.get("viewers_peak") or 0),
                    int(rec.get("viewers_draw") or 0),
                    int(rec.get("viewer_lift") or 0),
                    int(rec.get("winners_count") or 0),
                    str(rec.get("status") or "drawn"),
                    now,
                ),
            )
            conn.commit()

    def get_room_lotteries(self, user_id: int, live_id: str, limit: int = 30) -> list[dict[str, Any]]:
        uid = int(user_id)
        lid = str(live_id).strip()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM room_lotteries WHERE user_id=? AND live_id=? ORDER BY start_ts DESC LIMIT ?",
                (uid, lid, max(1, min(100, int(limit or 30)))),
            ).fetchall()
        return [
            {
                "lottery_id": r["lottery_id"],
                "award_name": r["award_name"],
                "prize_count": int(r["prize_count"] or 0),
                "lucky_count": int(r["lucky_count"] or 0),
                "candidates": int(r["candidates"] or 0),
                "start_ts": float(r["start_ts"] or 0.0),
                "draw_ts": float(r["draw_ts"] or 0.0),
                "start_str": datetime.fromtimestamp(float(r["start_ts"] or 0.0), BJ_TZ).strftime("%m-%d %H:%M") if r["start_ts"] else "",
                "viewers_start": int(r["viewers_start"] or 0),
                "viewers_peak": int(r["viewers_peak"] or 0),
                "viewers_draw": int(r["viewers_draw"] or 0),
                "viewer_lift": int(r["viewer_lift"] or 0),
                "winners_count": int(r["winners_count"] or 0),
                "status": r["status"],
            }
            for r in rows
        ]

    def insert_room_timeline_event(self, user_id: int, live_id: str, ev: dict[str, Any]) -> None:
        uid = int(user_id)
        lid = str(live_id).strip()
        if not lid:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO room_timeline_events(user_id, live_id, ts, kind, label, detail, viewers, rec_id, rec_offset_sec)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid, lid,
                    float(ev.get("ts") or time.time()),
                    str(ev.get("kind") or "event"),
                    str(ev.get("label") or "")[:80],
                    str(ev.get("detail") or "")[:200],
                    int(ev.get("viewers") or 0),
                    int(ev["rec_id"]) if ev.get("rec_id") is not None else None,
                    int(ev.get("rec_offset_sec") if ev.get("rec_offset_sec") is not None else -1),
                ),
            )
            conn.commit()

    def get_room_timeline_events(self, user_id: int, live_id: str, limit: int = 80) -> list[dict[str, Any]]:
        uid = int(user_id)
        lid = str(live_id).strip()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM room_timeline_events WHERE user_id=? AND live_id=? ORDER BY ts DESC LIMIT ?",
                (uid, lid, max(1, min(200, int(limit or 80)))),
            ).fetchall()
        out = [
            {
                "id": int(r["id"]),
                "ts": float(r["ts"]),
                "time_str": datetime.fromtimestamp(float(r["ts"]), BJ_TZ).strftime("%H:%M:%S"),
                "kind": r["kind"],
                "label": r["label"],
                "detail": r["detail"],
                "viewers": int(r["viewers"] or 0),
                "rec_id": int(r["rec_id"]) if r["rec_id"] is not None else None,
                "rec_offset_sec": int(r["rec_offset_sec"] if r["rec_offset_sec"] is not None else -1),
            }
            for r in reversed(rows)
        ]
        return out

    def get_recording_highlights(self, user_id: int, rec_id: int) -> list[dict[str, Any]]:
        uid = int(user_id)
        rid = int(rec_id)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM room_timeline_events
                WHERE user_id=? AND rec_id=? AND rec_offset_sec >= 0
                ORDER BY rec_offset_sec ASC
                LIMIT 120
                """,
                (uid, rid),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "ts": float(r["ts"]),
                "time_str": datetime.fromtimestamp(float(r["ts"]), BJ_TZ).strftime("%H:%M:%S"),
                "kind": r["kind"],
                "label": r["label"],
                "detail": r["detail"],
                "viewers": int(r["viewers"] or 0),
                "offset_sec": int(r["rec_offset_sec"]),
            }
            for r in rows
        ]

    def get_recording_time_highlights(self, user_id: int, rec_id: int) -> list[dict[str, Any]]:
        """
        Build jump-to highlight chips for a recording by aligning timeline events & PK battles of the same
        room that happened within [recording.started_at, recording.ended_at] (works for historical recordings too).
        """
        uid = int(user_id)
        rid = int(rec_id)
        with self._lock, self._connect() as conn:
            rec = conn.execute(
                "SELECT live_id, started_at, ended_at, duration_sec, status FROM recordings WHERE id=? AND user_id=? LIMIT 1",
                (rid, uid),
            ).fetchone()
            if not rec:
                return []
            st = float(rec["started_at"] or 0.0)
            en = float(rec["ended_at"] or 0.0)
            if en <= st:
                en = st + max(int(rec["duration_sec"] or 0), 0) if rec["status"] != "recording" else time.time()
            lid = str(rec["live_id"] or "")
            ev_rows = conn.execute(
                """
                SELECT ts, kind, label, detail, viewers FROM room_timeline_events
                WHERE user_id=? AND live_id=? AND ts >= ? AND ts <= ?
                ORDER BY ts ASC LIMIT 200
                """,
                (uid, lid, st, en),
            ).fetchall()
            pk_rows = conn.execute(
                """
                SELECT started_at, ended_at, mode_label, opponent_name, self_score, opponent_score, result
                FROM pk_battles
                WHERE user_id=? AND live_id=? AND started_at >= ? AND started_at <= ?
                ORDER BY started_at ASC LIMIT 120
                """,
                (uid, lid, st - 5, en),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in ev_rows:
            ts = float(r["ts"])
            out.append({
                "offset_sec": max(0, int(ts - st)),
                "time_str": datetime.fromtimestamp(ts, BJ_TZ).strftime("%H:%M:%S"),
                "kind": r["kind"],
                "label": r["label"],
                "detail": r["detail"],
                "viewers": int(r["viewers"] or 0),
            })
        res_cn = {"win": "胜", "lose": "负", "draw": "平"}
        for r in pk_rows:
            ts = float(r["started_at"])
            pk_dur = max(0, int(float(r["ended_at"] or ts) - ts))
            out.append({
                "offset_sec": max(0, int(ts - st)),
                "time_str": datetime.fromtimestamp(ts, BJ_TZ).strftime("%H:%M:%S"),
                "kind": "pk",
                "label": f"⚔ {r['mode_label'] or 'PK'} {res_cn.get(r['result'] or '', '')}".strip(),
                "detail": f"vs {r['opponent_name'] or '对手'} · {int(r['self_score'] or 0):,} : {int(r['opponent_score'] or 0):,}",
                "viewers": 0,
                "duration_sec": min(600, pk_dur) if pk_dur > 0 else 300,
            })
        out.sort(key=lambda x: x["offset_sec"])
        return out

    # ---------- Short-Video Analytics Reports ----------

    def save_short_video_report(
        self,
        user_id: int,
        mode: str,
        query_key: str,
        title: str,
        report_data: dict[str, Any],
    ) -> int:
        uid = int(user_id)
        now = time.time()
        payload = json.dumps(report_data, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO short_video_reports(user_id, mode, query_key, title, summary_json, created_at)
                VALUES(?, ?, ?, ?, ?, ?)
                """,
                (uid, str(mode or "creator"), str(query_key or "")[:120], str(title or "")[:160], payload, now),
            )
            rid = int(cur.lastrowid)
            # Keep latest 50 reports per user
            conn.execute(
                """
                DELETE FROM short_video_reports
                WHERE user_id=? AND id NOT IN (
                    SELECT id FROM short_video_reports WHERE user_id=? ORDER BY created_at DESC LIMIT 50
                )
                """,
                (uid, uid),
            )
            conn.commit()
            return rid

    def list_short_video_reports(
        self,
        user_id: int,
        limit: int = 30,
        mode_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        uid = int(user_id)
        lim = max(1, min(50, int(limit or 30)))
        with self._lock, self._connect() as conn:
            if mode_filter == "product":
                rows = conn.execute(
                    "SELECT id, mode, query_key, title, created_at FROM short_video_reports WHERE user_id=? AND mode='product' ORDER BY created_at DESC LIMIT ?",
                    (uid, lim),
                ).fetchall()
            elif mode_filter == "video_only":
                rows = conn.execute(
                    "SELECT id, mode, query_key, title, created_at FROM short_video_reports WHERE user_id=? AND mode != 'product' ORDER BY created_at DESC LIMIT ?",
                    (uid, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, mode, query_key, title, created_at FROM short_video_reports WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
                    (uid, lim),
                ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "mode": r["mode"],
                "query_key": r["query_key"],
                "title": r["title"],
                "created_at": datetime.fromtimestamp(float(r["created_at"]), BJ_TZ).strftime("%m-%d %H:%M"),
            }
            for r in rows
        ]

    def search_ecom_product_history(
        self,
        user_id: int,
        product_id: str = "",
        keyword: str = "",
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        """Find previously monitored live-room records matching a product_id / promotion_id or title keyword."""
        uid = int(user_id)
        pid = str(product_id or "").strip()
        kw = str(keyword or "").strip()
        if not pid and not kw:
            return []
        with self._lock, self._connect() as conn:
            if pid:
                rows = conn.execute(
                    """
                    SELECT * FROM ecom_products
                    WHERE user_id=? AND (promotion_id=? OR product_id=?)
                    ORDER BY updated_at DESC LIMIT ?
                    """,
                    (uid, pid, pid, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM ecom_products
                    WHERE user_id=? AND title LIKE ?
                    ORDER BY session_gmv DESC, updated_at DESC LIMIT ?
                    """,
                    (uid, f"%{kw[:30]}%", limit),
                ).fetchall()
        out = []
        for r in rows:
            pr = float(r["price"] or 0.0)
            st = int(r["sales_total"] or 0)
            out.append({
                "live_id": r["live_id"],
                "promotion_id": r["promotion_id"],
                "product_id": r["product_id"] or r["promotion_id"],
                "title": r["title"] or "",
                "elastic_title": r["elastic_title"] or "",
                "cover": r["cover"] or "",
                "price": pr,
                "regular_price": float(r["regular_price"] or 0.0),
                "sales_total": st,
                "session_sales_delta": int(r["session_sales"] or 0),
                "session_gmv": float(r["session_gmv"] or 0.0),
                "total_est_gmv": round(st * pr, 2) if (st > 0 and pr > 0) else 0.0,
                "explain_count": int(r["explain_count"] or 0),
                "buy_intention": int(r["buy_intention"] or 0),
                "detail_url": r["detail_url"] or "",
                "updated_at": datetime.fromtimestamp(float(r["updated_at"] or time.time()), BJ_TZ).strftime("%m-%d %H:%M"),
            })
        return out

    def get_short_video_report(self, user_id: int, report_id: int) -> dict[str, Any] | None:
        uid = int(user_id)
        with self._lock, self._connect() as conn:
            r = conn.execute(
                "SELECT * FROM short_video_reports WHERE id=? AND user_id=? LIMIT 1",
                (int(report_id), uid),
            ).fetchone()
        if not r:
            return None
        try:
            data = json.loads(r["summary_json"] or "{}")
        except Exception:
            data = {}
        return {
            "id": int(r["id"]),
            "mode": r["mode"],
            "query_key": r["query_key"],
            "title": r["title"],
            "created_at": datetime.fromtimestamp(float(r["created_at"]), BJ_TZ).strftime("%Y-%m-%d %H:%M"),
            "report": data,
        }

    def delete_short_video_report(self, user_id: int, report_id: int) -> bool:
        uid = int(user_id)
        with self._lock, self._connect() as conn:
            n = conn.execute(
                "DELETE FROM short_video_reports WHERE id=? AND user_id=?",
                (int(report_id), uid),
            ).rowcount
            conn.commit()
        return bool(n)

    # ---------- Live E-Commerce (小黄车) Persistence ----------

    def upsert_ecom_products_batch(self, user_id: int, live_id: str, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        uid = int(user_id)
        lid = str(live_id).strip()
        if not lid:
            return
        now = time.time()
        with self._lock, self._connect() as conn:
            for it in items:
                pid = str(it.get("promotion_id") or "").strip()
                if not pid:
                    continue
                conn.execute(
                    """
                    INSERT INTO ecom_products(
                        user_id, live_id, promotion_id, product_id, cart_index, title, elastic_title, cover,
                        price, regular_price, price_header, in_stock, sales_total, session_sales, session_gmv,
                        buy_intention, explain_count, detail_url, first_seen_at, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, live_id, promotion_id) DO UPDATE SET
                        product_id = CASE WHEN excluded.product_id != '' THEN excluded.product_id ELSE ecom_products.product_id END,
                        cart_index = CASE WHEN excluded.cart_index > 0 THEN excluded.cart_index ELSE ecom_products.cart_index END,
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE ecom_products.title END,
                        elastic_title = CASE WHEN excluded.elastic_title != '' THEN excluded.elastic_title ELSE ecom_products.elastic_title END,
                        cover = CASE WHEN excluded.cover != '' THEN excluded.cover ELSE ecom_products.cover END,
                        price = CASE WHEN excluded.price > 0 THEN excluded.price ELSE ecom_products.price END,
                        regular_price = CASE WHEN excluded.regular_price > 0 THEN excluded.regular_price ELSE ecom_products.regular_price END,
                        price_header = CASE WHEN excluded.price_header != '' THEN excluded.price_header ELSE ecom_products.price_header END,
                        in_stock = excluded.in_stock,
                        sales_total = MAX(ecom_products.sales_total, excluded.sales_total),
                        session_sales = MAX(ecom_products.session_sales, excluded.session_sales),
                        session_gmv = MAX(ecom_products.session_gmv, excluded.session_gmv),
                        buy_intention = MAX(ecom_products.buy_intention, excluded.buy_intention),
                        explain_count = MAX(ecom_products.explain_count, excluded.explain_count),
                        detail_url = CASE WHEN excluded.detail_url != '' THEN excluded.detail_url ELSE ecom_products.detail_url END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        uid, lid, pid,
                        str(it.get("product_id") or ""),
                        int(it.get("index") or 0),
                        str(it.get("title") or ""),
                        str(it.get("elastic_title") or ""),
                        str(it.get("cover") or ""),
                        float(it.get("price") or 0.0),
                        float(it.get("regular_price") or 0.0),
                        str(it.get("price_header") or ""),
                        1 if it.get("in_stock", True) else 0,
                        max(0, int(it.get("sales_total") or 0)),
                        max(0, int(it.get("session_sales_delta") or 0)),
                        max(0.0, float(it.get("session_gmv") or 0.0)),
                        max(0, int(it.get("buy_intention") or 0)),
                        max(0, int(it.get("explain_count") or 0)),
                        str(it.get("detail_url") or ""),
                        float(it.get("first_seen_ts") or now),
                        now,
                    ),
                )
            conn.commit()

    def get_room_ecom_products(
        self,
        user_id: int,
        live_id: str,
        limit: int = 120,
        days: int | None = None,
    ) -> list[dict[str, Any]]:
        uid = int(user_id)
        lid = str(live_id).strip()
        lim = max(1, min(500, int(limit or 120)))
        with self._lock, self._connect() as conn:
            if days is not None:
                since = time.time() - max(1, min(30, int(days))) * 86400
                rows = conn.execute(
                    """
                    SELECT * FROM ecom_products
                    WHERE user_id=? AND live_id=? AND updated_at >= ?
                    ORDER BY session_gmv DESC, sales_total DESC, CASE WHEN cart_index > 0 THEN cart_index ELSE 99999 END ASC
                    LIMIT ?
                    """,
                    (uid, lid, since, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM ecom_products
                    WHERE user_id=? AND live_id=?
                    ORDER BY session_gmv DESC, sales_total DESC, CASE WHEN cart_index > 0 THEN cart_index ELSE 99999 END ASC
                    LIMIT ?
                    """,
                    (uid, lid, lim),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            price = round(float(r["price"] or 0.0), 2)
            sales_tot = int(r["sales_total"] or 0)
            sess_sales = int(r["session_sales"] or 0)
            sess_gmv = round(float(r["session_gmv"] or 0.0), 2)
            if sess_gmv <= 0 and sess_sales > 0 and price > 0:
                sess_gmv = round(sess_sales * price, 2)
            tot_gmv = round(sales_tot * price, 2) if sales_tot > 0 and price > 0 else 0.0
            upd_ts = float(r["updated_at"] or 0.0)
            out.append({
                "id": int(r["id"]),
                "promotion_id": r["promotion_id"],
                "product_id": r["product_id"] or "",
                "index": int(r["cart_index"] or 0),
                "title": r["title"] or f"商品#{r['promotion_id'][-4:]}",
                "elastic_title": r["elastic_title"] or "",
                "cover": r["cover"] or "",
                "price": price,
                "regular_price": round(float(r["regular_price"] or 0.0), 2),
                "price_header": r["price_header"] or "",
                "in_stock": bool(r["in_stock"]),
                "sold_out": not bool(r["in_stock"]),
                "is_explaining": False,
                "sales_total": sales_tot,
                "session_sales_delta": sess_sales,
                "session_gmv": sess_gmv,
                "total_est_gmv": tot_gmv,
                "buy_intention": int(r["buy_intention"] or 0),
                "explain_count": int(r["explain_count"] or 0),
                "detail_url": r["detail_url"] or "",
                "first_seen_ts": float(r["first_seen_at"] or upd_ts),
                "updated_at": datetime.fromtimestamp(upd_ts, BJ_TZ).strftime("%m-%d %H:%M:%S") if upd_ts > 0 else "",
            })
        return out

    def update_ecom_product_price(
        self,
        user_id: int,
        live_id: str,
        promotion_id: str,
        price: float,
        regular_price: float = 0.0,
    ) -> bool:
        """Manually calibrate a product's price & recompute its session GMV in SQLite."""
        uid = int(user_id)
        lid = str(live_id).strip()
        pid = str(promotion_id).strip()
        pr = max(0.0, round(float(price or 0.0), 2))
        rpr = max(0.0, round(float(regular_price or 0.0), 2))
        if not lid or not pid:
            return False
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE ecom_products
                SET price = ?,
                    regular_price = CASE WHEN ? > 0 THEN ? ELSE regular_price END,
                    session_gmv = ROUND(session_sales * ?, 2),
                    updated_at = ?
                WHERE user_id = ? AND live_id = ? AND (promotion_id = ? OR product_id = ?)
                """,
                (pr, rpr, rpr, pr, time.time(), uid, lid, pid, pid),
            )
            conn.commit()
            return int(cur.rowcount or 0) > 0

    def clear_room_ecom_products(self, user_id: int, live_id: str) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM ecom_products WHERE user_id=? AND live_id=?",
                (int(user_id), str(live_id).strip()),
            )
            conn.commit()
            return int(cur.rowcount or 0)

    def get_all_user_ecom_products(
        self,
        user_id: int,
        hours: int | None = None,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        """Fetch monitored e-commerce products across ALL rooms of a user (optionally within last N hours)."""
        uid = int(user_id)
        lim = max(1, min(600, int(limit or 300)))
        with self._lock, self._connect() as conn:
            # Build live_id -> anchor_name lookup from recent monitor_sessions
            anchor_map: dict[str, str] = {}
            try:
                srows = conn.execute(
                    """
                    SELECT live_id, anchor_name FROM monitor_sessions
                    WHERE user_id=? AND anchor_name != ''
                    ORDER BY started_at DESC
                    """,
                    (uid,),
                ).fetchall()
                for sr in srows:
                    lid = str(sr["live_id"] or "")
                    if lid and lid not in anchor_map:
                        anchor_map[lid] = str(sr["anchor_name"] or "")
            except Exception:
                pass

            if hours is not None and hours > 0:
                since = time.time() - float(hours) * 3600.0
                rows = conn.execute(
                    """
                    SELECT * FROM ecom_products
                    WHERE user_id=? AND updated_at >= ?
                    ORDER BY session_sales DESC, session_gmv DESC, sales_total DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (uid, since, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM ecom_products
                    WHERE user_id=?
                    ORDER BY sales_total DESC, session_sales DESC, session_gmv DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (uid, lim),
                ).fetchall()

        out: list[dict[str, Any]] = []
        now_ts = time.time()
        for r in rows:
            lid = str(r["live_id"] or "")
            price = round(float(r["price"] or 0.0), 2)
            reg_price = round(float(r["regular_price"] or 0.0), 2)
            sales_tot = int(r["sales_total"] or 0)
            sess_sales = int(r["session_sales"] or 0)
            sess_gmv = round(float(r["session_gmv"] or 0.0), 2)
            if sess_gmv <= 0 and sess_sales > 0 and price > 0:
                sess_gmv = round(sess_sales * price, 2)
            tot_gmv = round(sales_tot * price, 2) if (sales_tot > 0 and price > 0) else sess_gmv
            upd_ts = float(r["updated_at"] or 0.0)
            out.append({
                "live_id": lid,
                "anchor_name": anchor_map.get(lid) or f"直播间 {lid}",
                "promotion_id": str(r["promotion_id"] or ""),
                "product_id": str(r["product_id"] or r["promotion_id"] or ""),
                "title": str(r["title"] or f"商品#{str(r['promotion_id'] or '')[-4:]}").strip(),
                "elastic_title": str(r["elastic_title"] or "").strip(),
                "cover": str(r["cover"] or "").strip(),
                "price": price,
                "regular_price": reg_price,
                "price_header": str(r["price_header"] or "").strip(),
                "in_stock": bool(r["in_stock"]),
                "sales_total": sales_tot,
                "session_sales": sess_sales,
                "session_gmv": sess_gmv,
                "total_est_gmv": tot_gmv,
                "buy_intention": int(r["buy_intention"] or 0),
                "explain_count": int(r["explain_count"] or 0),
                "detail_url": str(r["detail_url"] or "").strip(),
                "updated_ts": upd_ts,
                "is_within_24h": (now_ts - upd_ts) <= 86400.0 if upd_ts > 0 else False,
                "updated_at": datetime.fromtimestamp(upd_ts, BJ_TZ).strftime("%m-%d %H:%M") if upd_ts > 0 else "-",
            })
        return out

    # ---------- PK Battle Persistence ----------

    def upsert_pk_battle(self, user_id: int, live_id: str, rec: dict[str, Any]) -> None:
        uid = int(user_id)
        lid = str(live_id).strip()
        bid = str(rec.get("battle_id") or "").strip()
        if not lid or not bid:
            return
        now = time.time()
        started_at = float(rec.get("started_at_ts") or now)
        ended_at = float(rec.get("ended_at_ts") or 0.0)
        parts_json = json.dumps(rec.get("participants") or [], ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO pk_battles(
                    user_id, live_id, battle_id, channel_id, mode_label, theme,
                    anchor_id, anchor_name, opponent_id, opponent_name,
                    self_score, opponent_score, status, result, duration_sec,
                    started_at, ended_at, participants_json, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, live_id, battle_id) DO UPDATE SET
                    channel_id = CASE WHEN excluded.channel_id != '' THEN excluded.channel_id ELSE pk_battles.channel_id END,
                    mode_label = CASE WHEN excluded.mode_label != '' THEN excluded.mode_label ELSE pk_battles.mode_label END,
                    theme = CASE WHEN excluded.theme != '' THEN excluded.theme ELSE pk_battles.theme END,
                    anchor_id = CASE WHEN excluded.anchor_id != '' THEN excluded.anchor_id ELSE pk_battles.anchor_id END,
                    anchor_name = CASE WHEN excluded.anchor_name != '' THEN excluded.anchor_name ELSE pk_battles.anchor_name END,
                    opponent_id = CASE WHEN excluded.opponent_id != '' THEN excluded.opponent_id ELSE pk_battles.opponent_id END,
                    opponent_name = CASE
                        WHEN excluded.opponent_name != '' AND excluded.opponent_name NOT IN ('等待识别对手', '未知对手') AND excluded.opponent_name NOT LIKE '主播#%'
                        THEN excluded.opponent_name
                        WHEN pk_battles.opponent_name IN ('', '等待识别对手', '未知对手')
                        THEN excluded.opponent_name
                        ELSE pk_battles.opponent_name
                    END,
                    self_score = CASE
                        WHEN excluded.status = 'finished' AND (excluded.self_score > 0 OR excluded.opponent_score > 0)
                        THEN excluded.self_score
                        ELSE MAX(pk_battles.self_score, excluded.self_score)
                    END,
                    opponent_score = CASE
                        WHEN excluded.status = 'finished' AND (excluded.self_score > 0 OR excluded.opponent_score > 0)
                        THEN excluded.opponent_score
                        ELSE MAX(pk_battles.opponent_score, excluded.opponent_score)
                    END,
                    status = excluded.status,
                    result = excluded.result,
                    duration_sec = CASE WHEN excluded.duration_sec > 0 THEN excluded.duration_sec ELSE pk_battles.duration_sec END,
                    started_at = CASE WHEN excluded.started_at > 0 AND excluded.started_at < pk_battles.started_at THEN excluded.started_at ELSE pk_battles.started_at END,
                    ended_at = CASE WHEN excluded.ended_at > 0 THEN excluded.ended_at ELSE pk_battles.ended_at END,
                    participants_json = CASE WHEN excluded.participants_json != '[]' THEN excluded.participants_json ELSE pk_battles.participants_json END,
                    updated_at = excluded.updated_at
                """,
                (
                    uid, lid, bid,
                    str(rec.get("channel_id") or ""),
                    str(rec.get("mode_label") or "1v1 PK"),
                    str(rec.get("theme") or ""),
                    str(rec.get("anchor_id") or ""),
                    str(rec.get("anchor_name") or ""),
                    str(rec.get("opponent_id") or ""),
                    str(rec.get("opponent_name") or "等待识别对手"),
                    max(0, int(rec.get("self_score") or 0)),
                    max(0, int(rec.get("opponent_score") or 0)),
                    str(rec.get("status") or "active"),
                    str(rec.get("result") or "live"),
                    max(0, int(rec.get("duration_sec") or 0)),
                    started_at,
                    ended_at,
                    parts_json,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT id FROM pk_battles WHERE user_id=? AND live_id=? AND battle_id=? LIMIT 1",
                (uid, lid, bid),
            ).fetchone()
            conn.commit()
            return int(row["id"]) if row else 0

    def _repair_historical_team_pk_battles(self, conn: sqlite3.Connection) -> int:
        """
        Idempotently repair historical multi-anchor team PK battles (1v3 / 3v1 / 2v2 / 3v3)
        that were previously classified as 'N人混战' when Douyin sent multi_pk_team_id = 0.
        """
        try:
            from app.pk_tracker import resolve_multi_pk_teams
        except Exception:
            return 0
        rows = conn.execute(
            "SELECT id, anchor_id, mode_label, opponent_id, opponent_name, self_score, opponent_score, status, result, participants_json FROM pk_battles WHERE participants_json != '[]'"
        ).fetchall()
        repaired = 0
        for r in rows:
            try:
                parts = json.loads(r["participants_json"] or "[]")
            except Exception:
                continue
            if not isinstance(parts, list) or len(parts) <= 2:
                continue
            self_p = next((p for p in parts if isinstance(p, dict) and p.get("is_self")), None)
            if self_p is None and r["anchor_id"]:
                self_p = next((p for p in parts if isinstance(p, dict) and str(p.get("uid") or "") == str(r["anchor_id"])), None)
                if self_p is not None:
                    self_p["is_self"] = True
            dict_parts = [p for p in parts if isinstance(p, dict)]
            team_res = resolve_multi_pk_teams(dict_parts, self_p)
            if team_res is None:
                continue
            my_team = team_res["my_team"]
            opp_team = team_res["opp_team"]
            my_ids = {id(x) for x in my_team}
            side_changed = False
            for p in dict_parts:
                want_side = "self" if id(p) in my_ids else "opp"
                if p.get("team_side") != want_side:
                    p["team_side"] = want_side
                    side_changed = True
            new_mode = str(team_res["mode_label"])
            new_ss = int(team_res["self_score"])
            new_os = int(team_res["opponent_score"])
            opp_names = [
                str(p.get("nickname") or "") or (f"主播#{str(p.get('uid') or '')[-4:]}" if p.get("uid") else "主播")
                for p in opp_team
            ]
            new_opp_name = " / ".join(opp_names) if opp_names else str(r["opponent_name"] or "未知对手")
            new_opp_id = ",".join(str(p.get("uid") or "") for p in opp_team if p.get("uid")) or str(r["opponent_id"] or "")
            if r["status"] in ("finished", "punish"):
                pkr = int((self_p or {}).get("pk_result") or 0)
                if pkr in (1, 2, 3):
                    new_res = {1: "win", 2: "lose", 3: "draw"}[pkr]
                elif new_ss > new_os:
                    new_res = "win"
                elif new_ss < new_os:
                    new_res = "lose"
                else:
                    new_res = "draw"
            else:
                new_res = str(r["result"] or "live")

            dict_parts.sort(key=lambda x: (0 if x.get("is_self") else (1 if x.get("team_side") == "self" else 2), -int(x.get("score") or 0)))
            if (
                side_changed
                or r["mode_label"] != new_mode
                or int(r["self_score"] or 0) != new_ss
                or int(r["opponent_score"] or 0) != new_os
                or r["opponent_name"] != new_opp_name
                or r["opponent_id"] != new_opp_id
                or r["result"] != new_res
            ):
                conn.execute(
                    """
                    UPDATE pk_battles
                    SET mode_label=?, opponent_id=?, opponent_name=?, self_score=?, opponent_score=?, result=?, participants_json=?
                    WHERE id=?
                    """,
                    (
                        new_mode,
                        new_opp_id,
                        new_opp_name,
                        new_ss,
                        new_os,
                        new_res,
                        json.dumps(dict_parts, ensure_ascii=False),
                        int(r["id"]),
                    ),
                )
                repaired += 1
        return repaired

    def get_room_pk_battles(
        self,
        user_id: int,
        live_id: str,
        limit: int = 100,
        days: int | None = None,
    ) -> list[dict[str, Any]]:
        uid = int(user_id)
        lid = str(live_id).strip()
        lim = max(1, min(500, int(limit or 100)))
        with self._lock, self._connect() as conn:
            if days is not None:
                since = time.time() - max(1, min(30, int(days))) * 86400
                rows = conn.execute(
                    """
                    SELECT * FROM pk_battles
                    WHERE user_id=? AND live_id=? AND started_at >= ?
                    ORDER BY started_at DESC
                    LIMIT ?
                    """,
                    (uid, lid, since, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM pk_battles
                    WHERE user_id=? AND live_id=?
                    ORDER BY started_at DESC
                    LIMIT ?
                    """,
                    (uid, lid, lim),
                ).fetchall()
        out: list[dict[str, Any]] = []
        total = len(rows)
        # Batch-load contributor counts & top-3 preview per battle_id
        contrib_meta: dict[str, dict[str, Any]] = {}
        bids = [str(r["battle_id"]) for r in rows if r["battle_id"]]
        if bids:
            with self._lock, self._connect() as conn:
                placeholders = ",".join("?" for _ in bids)
                crows = conn.execute(
                    f"""
                    SELECT battle_id, team_side, contributor_name, pay_level, score, gift_diamonds
                    FROM pk_contributors
                    WHERE user_id=? AND live_id=? AND battle_id IN ({placeholders})
                    ORDER BY score DESC, gift_diamonds DESC
                    """,
                    (uid, lid, *bids),
                ).fetchall()
            for cr in crows:
                b = str(cr["battle_id"])
                cm = contrib_meta.setdefault(b, {"count": 0, "self_count": 0, "opp_count": 0, "top_self": [], "top_opp": []})
                cm["count"] += 1
                item = {
                    "nickname": str(cr["contributor_name"] or "匿名观众"),
                    "score": int(cr["score"] or cr["gift_diamonds"] or 0),
                    "pay_level": int(cr["pay_level"] or 0),
                }
                if str(cr["team_side"] or "self") == "self":
                    cm["self_count"] += 1
                    if len(cm["top_self"]) < 3:
                        cm["top_self"].append(item)
                else:
                    cm["opp_count"] += 1
                    if len(cm["top_opp"]) < 3:
                        cm["top_opp"].append(item)
        for idx, r in enumerate(rows):
            st_ts = float(r["started_at"] or 0.0)
            en_ts = float(r["ended_at"] or 0.0)
            try:
                parts = json.loads(r["participants_json"] or "[]")
                if not isinstance(parts, list):
                    parts = []
            except Exception:
                parts = []
            ss = int(r["self_score"] or 0)
            os_ = int(r["opponent_score"] or 0)
            dur = int(r["duration_sec"] or 0)
            if dur <= 0 and en_ts > st_ts > 0:
                dur = int(en_ts - st_ts)
            anchor_lbl = r["anchor_name"] or f"直播间 {lid}"
            teammates = [
                str(p.get("nickname") or "")
                for p in parts
                if isinstance(p, dict) and p.get("team_side") == "self" and not p.get("is_self") and p.get("nickname")
            ]
            self_team_label = " + ".join([anchor_lbl] + teammates) if teammates else anchor_lbl
            cm = contrib_meta.get(str(r["battle_id"]), {})
            out.append({
                "id": int(r["id"]),
                "live_id": lid,
                "match_no": total - idx,
                "battle_id": r["battle_id"],
                "channel_id": r["channel_id"] or "",
                "mode_label": r["mode_label"] or "1v1 PK",
                "theme": r["theme"] or "",
                "anchor_id": r["anchor_id"] or "",
                "anchor_name": anchor_lbl,
                "self_team_label": self_team_label,
                "teammates": teammates,
                "opponent_id": r["opponent_id"] or "",
                "opponent_name": r["opponent_name"] or "未知对手",
                "self_score": ss,
                "opponent_score": os_,
                "diff": ss - os_,
                "status": r["status"] or "finished",
                "result": r["result"] or ("win" if ss > os_ else ("lose" if ss < os_ else "draw")),
                "duration_sec": dur,
                "started_at_ts": st_ts,
                "ended_at_ts": en_ts,
                "started_at": datetime.fromtimestamp(st_ts, BJ_TZ).strftime("%Y-%m-%d %H:%M:%S") if st_ts > 0 else "",
                "started_at_short": datetime.fromtimestamp(st_ts, BJ_TZ).strftime("%m-%d %H:%M:%S") if st_ts > 0 else "",
                "ended_at": datetime.fromtimestamp(en_ts, BJ_TZ).strftime("%Y-%m-%d %H:%M:%S") if en_ts > 0 else "",
                "participants": parts,
                "contributor_count": int(cm.get("count") or 0),
                "self_contributor_count": int(cm.get("self_count") or 0),
                "opp_contributor_count": int(cm.get("opp_count") or 0),
                "top_self_contributors": cm.get("top_self") or [],
                "top_opp_contributors": cm.get("top_opp") or [],
            })
        return out

    @staticmethod
    def _format_gifts_summary(gifts_raw: Any) -> str:
        if isinstance(gifts_raw, str):
            try:
                gifts = json.loads(gifts_raw or "{}")
            except Exception:
                gifts = {}
        elif isinstance(gifts_raw, dict):
            gifts = gifts_raw
        else:
            gifts = {}
        if not gifts:
            return ""
        items = sorted(
            ((str(k), int(v or 0)) for k, v in gifts.items() if k and int(v or 0) > 0),
            key=lambda x: -x[1],
        )
        return " · ".join(f"{name}×{cnt}" for name, cnt in items[:5])

    def upsert_pk_contributors(
        self,
        user_id: int,
        live_id: str,
        battle_id: str,
        contributors: list[dict[str, Any]],
    ) -> int:
        """Batch upsert per-contributor PK scores & gift breakdowns into pk_contributors."""
        uid = int(user_id)
        lid = str(live_id).strip()
        bid = str(battle_id).strip()
        if not lid or not bid or not contributors:
            return 0
        now = time.time()
        rows_data: list[tuple[Any, ...]] = []
        for c in contributors:
            ckey = str(c.get("contributor_key") or c.get("contributor_uid") or "").strip()
            cname = str(c.get("contributor_name") or c.get("nickname") or "").strip()
            if not ckey:
                if not cname:
                    continue
                ckey = f"name:{cname}"
            if not cname:
                cname = f"观众#{ckey[-4:]}"
            auid = str(c.get("anchor_uid") or "").strip()
            aname = str(c.get("anchor_name") or "").strip()
            tside = "opp" if str(c.get("team_side") or "self") == "opp" else "self"
            cuid = str(c.get("contributor_uid") or "").strip()
            did = str(c.get("display_id") or "").strip()
            plv = max(0, int(c.get("pay_level") or 0))
            sc = max(0, int(c.get("score") or 0))
            gd = max(0, int(c.get("gift_diamonds") or 0))
            gcnt = max(0, int(c.get("gift_count") or 0))
            if sc <= 0 and gd <= 0:
                continue
            gifts_obj = c.get("gifts") if isinstance(c.get("gifts"), dict) else {}
            gjson = json.dumps(gifts_obj, ensure_ascii=False) if gifts_obj else "{}"
            src = str(c.get("source") or "ws_gift")[:16]
            rows_data.append((
                uid, lid, bid, auid, aname, tside, ckey, cuid, cname, did,
                plv, max(sc, gd), gd, gcnt, gjson, src, now,
            ))
        if not rows_data:
            return 0
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO pk_contributors(
                    user_id, live_id, battle_id, anchor_uid, anchor_name, team_side,
                    contributor_key, contributor_uid, contributor_name, display_id,
                    pay_level, score, gift_diamonds, gift_count, gifts_json, source, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, live_id, battle_id, anchor_uid, contributor_key) DO UPDATE SET
                    anchor_name = CASE WHEN excluded.anchor_name != '' THEN excluded.anchor_name ELSE pk_contributors.anchor_name END,
                    team_side = excluded.team_side,
                    contributor_uid = CASE WHEN excluded.contributor_uid != '' THEN excluded.contributor_uid ELSE pk_contributors.contributor_uid END,
                    contributor_name = CASE
                        WHEN excluded.contributor_name != '' AND excluded.contributor_name NOT LIKE '观众#%'
                        THEN excluded.contributor_name
                        ELSE pk_contributors.contributor_name
                    END,
                    display_id = CASE WHEN excluded.display_id != '' THEN excluded.display_id ELSE pk_contributors.display_id END,
                    pay_level = MAX(pk_contributors.pay_level, excluded.pay_level),
                    score = MAX(pk_contributors.score, excluded.score),
                    gift_diamonds = MAX(pk_contributors.gift_diamonds, excluded.gift_diamonds),
                    gift_count = MAX(pk_contributors.gift_count, excluded.gift_count),
                    gifts_json = CASE WHEN excluded.gifts_json != '{}' THEN excluded.gifts_json ELSE pk_contributors.gifts_json END,
                    source = CASE
                        WHEN pk_contributors.source != excluded.source THEN 'merged'
                        ELSE excluded.source
                    END,
                    updated_at = excluded.updated_at
                """,
                rows_data,
            )
            conn.commit()
        return len(rows_data)

    def _build_pk_detail_payload(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        uid = int(row["user_id"])
        lid = str(row["live_id"])
        bid = str(row["battle_id"])
        st_ts = float(row["started_at"] or 0.0)
        en_ts = float(row["ended_at"] or 0.0)
        dur = int(row["duration_sec"] or 0)
        if dur <= 0 and en_ts > st_ts > 0:
            dur = int(en_ts - st_ts)
        try:
            parts = json.loads(row["participants_json"] or "[]")
            if not isinstance(parts, list):
                parts = []
        except Exception:
            parts = []
        ss = int(row["self_score"] or 0)
        os_ = int(row["opponent_score"] or 0)
        anchor_lbl = row["anchor_name"] or f"直播间 {lid}"
        teammates = [
            str(p.get("nickname") or "")
            for p in parts
            if isinstance(p, dict) and p.get("team_side") == "self" and not p.get("is_self") and p.get("nickname")
        ]
        self_team_label = " + ".join([anchor_lbl] + teammates) if teammates else anchor_lbl

        crows = conn.execute(
            """
            SELECT * FROM pk_contributors
            WHERE user_id=? AND live_id=? AND battle_id=?
            ORDER BY score DESC, gift_diamonds DESC
            LIMIT 500
            """,
            (uid, lid, bid),
        ).fetchall()

        self_list: list[dict[str, Any]] = []
        opp_list: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        for cr in crows:
            side = "opp" if str(cr["team_side"] or "self") == "opp" else "self"
            sc = max(int(cr["score"] or 0), int(cr["gift_diamonds"] or 0))
            denom = ss if side == "self" else os_
            pct = round((sc / denom) * 100.0, 1) if denom > 0 else 0.0
            try:
                gifts_dict = json.loads(cr["gifts_json"] or "{}")
                if not isinstance(gifts_dict, dict):
                    gifts_dict = {}
            except Exception:
                gifts_dict = {}
            item = {
                "anchor_uid": str(cr["anchor_uid"] or ""),
                "anchor_name": str(cr["anchor_name"] or (anchor_lbl if side == "self" else row["opponent_name"] or "")),
                "team_side": side,
                "contributor_uid": str(cr["contributor_uid"] or ""),
                "nickname": str(cr["contributor_name"] or "匿名观众"),
                "display_id": str(cr["display_id"] or ""),
                "pay_level": int(cr["pay_level"] or 0),
                "score": sc,
                "gift_diamonds": int(cr["gift_diamonds"] or 0),
                "gift_count": int(cr["gift_count"] or 0),
                "gifts": gifts_dict,
                "gifts_text": self._format_gifts_summary(gifts_dict),
                "share_pct": pct,
                "est_rmb": round(sc / 10.0, 1),
                "source": str(cr["source"] or "ws_gift"),
            }
            seen_keys.add((side, item["nickname"]))
            if side == "self":
                self_list.append(item)
            else:
                opp_list.append(item)

        # Fallback: also surface any top_contributors embedded in legacy participants_json
        for p in parts:
            if not isinstance(p, dict):
                continue
            side = "self" if (p.get("team_side") == "self" or (not p.get("team_side") and p.get("is_self"))) else "opp"
            aname = str(p.get("nickname") or "")
            auid = str(p.get("uid") or "")
            denom = ss if side == "self" else os_
            for tc in (p.get("top_contributors") or []):
                if not isinstance(tc, dict):
                    continue
                nick = str(tc.get("nickname") or "").strip()
                sc = int(tc.get("score") or 0)
                if not nick or (side, nick) in seen_keys:
                    continue
                seen_keys.add((side, nick))
                item = {
                    "anchor_uid": auid,
                    "anchor_name": aname,
                    "team_side": side,
                    "contributor_uid": str(tc.get("user_id") or tc.get("uid") or ""),
                    "nickname": nick,
                    "display_id": "",
                    "pay_level": int(tc.get("pay_level") or 0),
                    "score": sc,
                    "gift_diamonds": int(tc.get("gift_diamonds") or 0),
                    "gift_count": int(tc.get("gift_count") or 0),
                    "gifts": tc.get("gifts") if isinstance(tc.get("gifts"), dict) else {},
                    "gifts_text": self._format_gifts_summary(tc.get("gifts") or {}),
                    "share_pct": round((sc / denom) * 100.0, 1) if denom > 0 else 0.0,
                    "est_rmb": round(sc / 10.0, 1),
                    "source": "pk_army",
                }
                if side == "self":
                    self_list.append(item)
                else:
                    opp_list.append(item)

        self_list.sort(key=lambda x: (-x["score"], -x["gift_diamonds"]))
        opp_list.sort(key=lambda x: (-x["score"], -x["gift_diamonds"]))
        for i, it in enumerate(self_list, 1):
            it["rank"] = i
        for i, it in enumerate(opp_list, 1):
            it["rank"] = i

        tot = ss + os_
        self_pct = round((ss / tot) * 100.0, 1) if tot > 0 else 50.0
        battle_pub = {
            "id": int(row["id"]),
            "live_id": lid,
            "battle_id": bid,
            "channel_id": row["channel_id"] or "",
            "mode_label": row["mode_label"] or "1v1 PK",
            "theme": row["theme"] or "",
            "anchor_id": row["anchor_id"] or "",
            "anchor_name": anchor_lbl,
            "self_team_label": self_team_label,
            "teammates": teammates,
            "opponent_id": row["opponent_id"] or "",
            "opponent_name": row["opponent_name"] or "未知对手",
            "self_score": ss,
            "opponent_score": os_,
            "diff": ss - os_,
            "self_pct": self_pct,
            "opponent_pct": round(100.0 - self_pct, 1),
            "status": row["status"] or "finished",
            "result": row["result"] or ("win" if ss > os_ else ("lose" if ss < os_ else "draw")),
            "duration_sec": dur,
            "started_at_ts": st_ts,
            "ended_at_ts": en_ts,
            "started_at": datetime.fromtimestamp(st_ts, BJ_TZ).strftime("%Y-%m-%d %H:%M:%S") if st_ts > 0 else "",
            "started_at_short": datetime.fromtimestamp(st_ts, BJ_TZ).strftime("%m-%d %H:%M:%S") if st_ts > 0 else "",
            "ended_at": datetime.fromtimestamp(en_ts, BJ_TZ).strftime("%Y-%m-%d %H:%M:%S") if en_ts > 0 else "",
            "participants": parts,
        }
        return {
            "battle": battle_pub,
            "self_contributors": self_list,
            "opp_contributors": opp_list,
            "total_contributors": len(self_list) + len(opp_list),
            "self_recorded_sum": sum(x["score"] for x in self_list),
            "opp_recorded_sum": sum(x["score"] for x in opp_list),
        }

    def get_pk_battle_detail(self, user_id: int, pk_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pk_battles WHERE id=? AND user_id=? LIMIT 1",
                (int(pk_id), int(user_id)),
            ).fetchone()
            if not row:
                return None
            return self._build_pk_detail_payload(conn, row)

    def get_pk_battle_detail_by_battle_id(self, user_id: int, live_id: str, battle_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pk_battles WHERE user_id=? AND live_id=? AND battle_id=? LIMIT 1",
                (int(user_id), str(live_id).strip(), str(battle_id).strip()),
            ).fetchone()
            if not row:
                return None
            return self._build_pk_detail_payload(conn, row)

    def query_pk_battles(
        self,
        user_id: int,
        live_id: str = "",
        days: int = 30,
        result: str = "",
        opponent: str = "",
        contributor: str = "",
        min_score: int = 0,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Multi-dimensional PK data query: filter by room, time, win/lose, opponent, contributor, min score."""
        uid = int(user_id)
        lid = str(live_id or "").strip()
        if lid in ("all", "*"):
            lid = ""
        res_f = str(result or "").strip().lower()
        if res_f not in ("win", "lose", "draw"):
            res_f = ""
        opp_q = str(opponent or "").strip()
        contrib_q = str(contributor or "").strip()
        min_sc = max(0, int(min_score or 0))
        lim = max(1, min(500, int(limit or 200)))

        where = ["b.user_id = ?"]
        params: list[Any] = [uid]
        if lid:
            where.append("b.live_id = ?")
            params.append(lid)
        if int(days or 0) > 0:
            since = time.time() - min(365, int(days)) * 86400
            where.append("b.started_at >= ?")
            params.append(since)
        if res_f:
            where.append("b.result = ?")
            params.append(res_f)
        if opp_q:
            where.append("(b.opponent_name LIKE ? OR b.anchor_name LIKE ? OR b.participants_json LIKE ?)")
            like_opp = f"%{opp_q}%"
            params.extend([like_opp, like_opp, like_opp])
        if min_sc > 0:
            where.append("(b.self_score >= ? OR b.opponent_score >= ?)")
            params.extend([min_sc, min_sc])
        if contrib_q:
            where.append(
                "EXISTS (SELECT 1 FROM pk_contributors c WHERE c.user_id=b.user_id AND c.live_id=b.live_id AND c.battle_id=b.battle_id "
                "AND (c.contributor_name LIKE ? OR c.contributor_uid = ? OR c.display_id = ?))"
            )
            params.extend([f"%{contrib_q}%", contrib_q, contrib_q])

        sql = f"""
            SELECT b.* FROM pk_battles b
            WHERE {' AND '.join(where)}
            ORDER BY b.started_at DESC
            LIMIT ?
        """
        params.append(lim)

        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            battle_keys = [(str(r["live_id"]), str(r["battle_id"])) for r in rows]
            crows: list[sqlite3.Row] = []
            if battle_keys:
                # Fetch all contributors for the matched battles (chunked to stay within SQLite param limits)
                for i in range(0, len(battle_keys), 80):
                    chunk = battle_keys[i : i + 80]
                    cond = " OR ".join("(live_id=? AND battle_id=?)" for _ in chunk)
                    cparams: list[Any] = [uid]
                    for clid, cbid in chunk:
                        cparams.extend([clid, cbid])
                    crows.extend(
                        conn.execute(
                            f"SELECT * FROM pk_contributors WHERE user_id=? AND ({cond}) ORDER BY score DESC, gift_diamonds DESC",
                            cparams,
                        ).fetchall()
                    )

        # Index contributors per battle and aggregate leaderboard across all matched battles
        by_battle: dict[tuple[str, str], list[sqlite3.Row]] = {}
        for cr in crows:
            by_battle.setdefault((str(cr["live_id"]), str(cr["battle_id"])), []).append(cr)

        battles_out: list[dict[str, Any]] = []
        battle_result_map: dict[tuple[str, str], tuple[str, float]] = {}
        total_cnt = len(rows)
        wins = losses = draws = 0
        sum_self = sum_opp = max_self = 0

        for idx, r in enumerate(rows):
            bk = (str(r["live_id"]), str(r["battle_id"]))
            st_ts = float(r["started_at"] or 0.0)
            en_ts = float(r["ended_at"] or 0.0)
            dur = int(r["duration_sec"] or 0)
            if dur <= 0 and en_ts > st_ts > 0:
                dur = int(en_ts - st_ts)
            ss = int(r["self_score"] or 0)
            os_ = int(r["opponent_score"] or 0)
            res_val = str(r["result"] or ("win" if ss > os_ else ("lose" if ss < os_ else "draw")))
            status_val = str(r["status"] or "finished")
            battle_result_map[bk] = (res_val, st_ts)
            if status_val == "finished":
                if res_val == "win":
                    wins += 1
                elif res_val == "lose":
                    losses += 1
                else:
                    draws += 1
            sum_self += ss
            sum_opp += os_
            if ss > max_self:
                max_self = ss

            try:
                parts = json.loads(r["participants_json"] or "[]")
                if not isinstance(parts, list):
                    parts = []
            except Exception:
                parts = []
            anchor_lbl = r["anchor_name"] or f"直播间 {r['live_id']}"
            teammates = [
                str(p.get("nickname") or "")
                for p in parts
                if isinstance(p, dict) and p.get("team_side") == "self" and not p.get("is_self") and p.get("nickname")
            ]
            self_team_label = " + ".join([anchor_lbl] + teammates) if teammates else anchor_lbl

            bc_rows = by_battle.get(bk) or []
            top_self = []
            top_opp = []
            matched_c_score = 0
            matched_c_side = ""
            matched_c_gifts = ""
            matched_c_name = ""
            cq_low = contrib_q.lower()
            for cr in bc_rows:
                side = "opp" if str(cr["team_side"] or "self") == "opp" else "self"
                sc = max(int(cr["score"] or 0), int(cr["gift_diamonds"] or 0))
                cname = str(cr["contributor_name"] or "匿名观众")
                entry = {"nickname": cname, "score": sc, "pay_level": int(cr["pay_level"] or 0)}
                if side == "self" and len(top_self) < 3:
                    top_self.append(entry)
                elif side == "opp" and len(top_opp) < 3:
                    top_opp.append(entry)
                if contrib_q and (
                    cq_low in cname.lower()
                    or str(cr["contributor_uid"] or "") == contrib_q
                    or str(cr["display_id"] or "") == contrib_q
                ):
                    if sc >= matched_c_score:
                        matched_c_score = sc
                        matched_c_side = side
                        matched_c_name = cname
                        matched_c_gifts = self._format_gifts_summary(cr["gifts_json"])

            battles_out.append({
                "id": int(r["id"]),
                "live_id": str(r["live_id"]),
                "match_no": total_cnt - idx,
                "battle_id": str(r["battle_id"]),
                "mode_label": r["mode_label"] or "1v1 PK",
                "theme": r["theme"] or "",
                "anchor_name": anchor_lbl,
                "self_team_label": self_team_label,
                "opponent_name": r["opponent_name"] or "未知对手",
                "self_score": ss,
                "opponent_score": os_,
                "diff": ss - os_,
                "status": status_val,
                "result": res_val,
                "duration_sec": dur,
                "started_at_ts": st_ts,
                "started_at": datetime.fromtimestamp(st_ts, BJ_TZ).strftime("%Y-%m-%d %H:%M:%S") if st_ts > 0 else "",
                "started_at_short": datetime.fromtimestamp(st_ts, BJ_TZ).strftime("%m-%d %H:%M:%S") if st_ts > 0 else "",
                "ended_at": datetime.fromtimestamp(en_ts, BJ_TZ).strftime("%Y-%m-%d %H:%M:%S") if en_ts > 0 else "",
                "participants": parts,
                "contributor_count": len(bc_rows),
                "top_self_contributors": top_self,
                "top_opp_contributors": top_opp,
                "matched_contributor_name": matched_c_name,
                "matched_contributor_score": matched_c_score,
                "matched_contributor_side": matched_c_side,
                "matched_contributor_gifts": matched_c_gifts,
            })

        # Aggregate PK Contributor Leaderboard across the filtered battles
        agg_map: dict[tuple[str, str], dict[str, Any]] = {}
        cq_low = contrib_q.lower()
        for cr in crows:
            side = "opp" if str(cr["team_side"] or "self") == "opp" else "self"
            cname = str(cr["contributor_name"] or "匿名观众")
            cuid = str(cr["contributor_uid"] or "")
            if contrib_q and not (cq_low in cname.lower() or cuid == contrib_q or str(cr["display_id"] or "") == contrib_q):
                continue
            sc = max(int(cr["score"] or 0), int(cr["gift_diamonds"] or 0))
            if sc <= 0:
                continue
            akey = (side, cuid if cuid else f"name:{cname}")
            bk = (str(cr["live_id"]), str(cr["battle_id"]))
            bres, bts = battle_result_map.get(bk, ("draw", 0.0))
            rec = agg_map.get(akey)
            if rec is None:
                rec = {
                    "contributor_uid": cuid,
                    "nickname": cname,
                    "display_id": str(cr["display_id"] or ""),
                    "pay_level": int(cr["pay_level"] or 0),
                    "team_side": side,
                    "total_score": 0,
                    "max_single_score": 0,
                    "battle_keys": set(),
                    "win_battles": set(),
                    "gifts_acc": {},
                    "last_ts": 0.0,
                }
                agg_map[akey] = rec
            if cname and not cname.startswith("观众#"):
                rec["nickname"] = cname
            rec["pay_level"] = max(rec["pay_level"], int(cr["pay_level"] or 0))
            rec["total_score"] += sc
            if sc > rec["max_single_score"]:
                rec["max_single_score"] = sc
            rec["battle_keys"].add(bk)
            if (side == "self" and bres == "win") or (side == "opp" and bres == "lose"):
                rec["win_battles"].add(bk)
            if bts > rec["last_ts"]:
                rec["last_ts"] = bts
            try:
                gd = json.loads(cr["gifts_json"] or "{}")
                if isinstance(gd, dict):
                    for gname, gcnt in gd.items():
                        if gname and int(gcnt or 0) > 0:
                            rec["gifts_acc"][gname] = rec["gifts_acc"].get(gname, 0) + int(gcnt)
            except Exception:
                pass

        top_contributors: list[dict[str, Any]] = []
        for rec in agg_map.values():
            bcnt = len(rec["battle_keys"])
            wcnt = len(rec["win_battles"])
            top_contributors.append({
                "contributor_uid": rec["contributor_uid"],
                "nickname": rec["nickname"],
                "display_id": rec["display_id"],
                "pay_level": rec["pay_level"],
                "team_side": rec["team_side"],
                "total_score": rec["total_score"],
                "est_rmb": round(rec["total_score"] / 10.0, 1),
                "max_single_score": rec["max_single_score"],
                "avg_score": int(rec["total_score"] / max(1, bcnt)),
                "battle_count": bcnt,
                "win_count": wcnt,
                "win_rate": round((wcnt / bcnt) * 100.0, 1) if bcnt > 0 else 0.0,
                "gifts_text": self._format_gifts_summary(rec["gifts_acc"]),
                "last_battle_at": datetime.fromtimestamp(rec["last_ts"], BJ_TZ).strftime("%m-%d %H:%M") if rec["last_ts"] > 0 else "-",
            })
        top_contributors.sort(key=lambda x: (-x["total_score"], -x["battle_count"]))

        finished_cnt = wins + losses + draws
        mvp = next((x for x in top_contributors if x["team_side"] == "self"), top_contributors[0] if top_contributors else None)
        return {
            "summary": {
                "total_battles": total_cnt,
                "wins": wins,
                "losses": losses,
                "draws": draws,
                "win_rate": round((wins / finished_cnt) * 100.0, 1) if finished_cnt > 0 else 0.0,
                "total_self_score": sum_self,
                "total_opp_score": sum_opp,
                "max_self_score": max_self,
                "unique_contributors": len(top_contributors),
                "mvp_name": mvp["nickname"] if mvp else "-",
                "mvp_score": mvp["total_score"] if mvp else 0,
            },
            "battles": battles_out,
            "top_contributors": top_contributors[:120],
        }

    def clear_room_pk_battles(self, user_id: int, live_id: str) -> int:
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM pk_contributors WHERE user_id=? AND live_id=?",
                (int(user_id), str(live_id).strip()),
            )
            cur = conn.execute(
                "DELETE FROM pk_battles WHERE user_id=? AND live_id=?",
                (int(user_id), str(live_id).strip()),
            )
            conn.commit()
            return int(cur.rowcount or 0)

    def delete_pk_battle(self, user_id: int, pk_id: int) -> dict[str, Any] | None:
        uid = int(user_id)
        pid = int(pk_id)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, live_id, battle_id FROM pk_battles WHERE id=? AND user_id=? LIMIT 1",
                (pid, uid),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "DELETE FROM pk_contributors WHERE user_id=? AND live_id=? AND battle_id=?",
                (uid, str(row["live_id"]), str(row["battle_id"])),
            )
            conn.execute("DELETE FROM pk_battles WHERE id=? AND user_id=?", (pid, uid))
            conn.commit()
            return {"id": int(row["id"]), "live_id": str(row["live_id"]), "battle_id": str(row["battle_id"])}

    def update_pk_battle_resolved_names(
        self,
        user_id: int,
        live_id: str,
        battle_id: str,
        opponent_name: str,
        participants: list[dict[str, Any]] | None = None,
    ) -> None:
        uid = int(user_id)
        lid = str(live_id).strip()
        bid = str(battle_id).strip()
        if not lid or not bid or not opponent_name:
            return
        now = time.time()
        with self._lock, self._connect() as conn:
            if participants is not None:
                conn.execute(
                    "UPDATE pk_battles SET opponent_name=?, participants_json=?, updated_at=? WHERE user_id=? AND live_id=? AND battle_id=?",
                    (opponent_name, json.dumps(participants, ensure_ascii=False), now, uid, lid, bid),
                )
            else:
                conn.execute(
                    "UPDATE pk_battles SET opponent_name=?, updated_at=? WHERE user_id=? AND live_id=? AND battle_id=?",
                    (opponent_name, now, uid, lid, bid),
                )
            conn.commit()

    def get_user_all_history_rooms(self, user_id: int, days: int = 7) -> list[dict[str, Any]]:
        """Return every room this user has ever monitored across sessions, snapshots & PK battles."""
        uid = int(user_id)
        since = time.time() - max(1, min(30, int(days))) * 86400
        with self._lock, self._connect() as conn:
            sess_rows = conn.execute(
                """
                SELECT live_id,
                       MAX(anchor_name) AS anchor_name,
                       MAX(room_title) AS room_title,
                       COUNT(*) AS total_sessions,
                       SUM(CASE WHEN started_at >= ? THEN 1 ELSE 0 END) AS window_sessions,
                       MAX(peak_viewers) AS max_peak_viewers,
                       MAX(total_soundwave) AS max_soundwave,
                       SUM(CASE WHEN started_at >= ? THEN session_diamonds ELSE 0 END) AS window_diamonds,
                       SUM(session_diamonds) AS total_diamonds,
                       MAX(gifter_count) AS max_gifters,
                       SUM(chat_count) AS sum_chats,
                       SUM(uptime_sec) AS total_uptime_sec,
                       MAX(started_at) AS last_started_at
                FROM monitor_sessions
                WHERE user_id = ?
                GROUP BY live_id
                """,
                (since, since, uid),
            ).fetchall()

            snap_rows = conn.execute(
                """
                SELECT live_id, COUNT(*) AS snap_cnt, MAX(ts) AS last_ts
                FROM monitor_snapshots
                WHERE user_id = ?
                GROUP BY live_id
                """,
                (uid,),
            ).fetchall()

            pk_rows = conn.execute(
                """
                SELECT live_id,
                       MAX(anchor_name) AS anchor_name,
                       COUNT(*) AS pk_cnt,
                       SUM(CASE WHEN result='win' AND status='finished' THEN 1 ELSE 0 END) AS pk_wins,
                       SUM(CASE WHEN result='lose' AND status='finished' THEN 1 ELSE 0 END) AS pk_losses,
                       SUM(CASE WHEN result='draw' AND status='finished' THEN 1 ELSE 0 END) AS pk_draws,
                       MAX(self_score) AS pk_max_score,
                       SUM(self_score) AS pk_total_score,
                       MAX(started_at) AS last_ts
                FROM pk_battles
                WHERE user_id = ?
                GROUP BY live_id
                """,
                (uid,),
            ).fetchall()

            ecom_rows = conn.execute(
                """
                SELECT live_id,
                       COUNT(*) AS ecom_cnt,
                       SUM(session_sales) AS ecom_sales,
                       SUM(session_gmv) AS ecom_gmv,
                       MAX(updated_at) AS last_ts
                FROM ecom_products
                WHERE user_id = ?
                GROUP BY live_id
                """,
                (uid,),
            ).fetchall()

        merged: dict[str, dict[str, Any]] = {}
        for r in sess_rows:
            lid = str(r["live_id"])
            last_ts = float(r["last_started_at"] or 0.0)
            merged[lid] = {
                "live_id": lid,
                "anchor_name": r["anchor_name"] or f"直播间 {lid}",
                "room_title": r["room_title"] or "",
                "session_count": int(r["window_sessions"] or 0),
                "total_sessions": int(r["total_sessions"] or 0),
                "snapshot_count": 0,
                "pk_count": 0,
                "pk_wins": 0,
                "pk_losses": 0,
                "pk_draws": 0,
                "pk_max_score": 0,
                "pk_total_score": 0,
                "max_peak_viewers": int(r["max_peak_viewers"] or 0),
                "max_soundwave": int(r["max_soundwave"] or 0),
                "sum_session_diamonds": int(r["window_diamonds"] or 0),
                "total_session_diamonds": int(r["total_diamonds"] or 0),
                "max_gifters": int(r["max_gifters"] or 0),
                "sum_chats": int(r["sum_chats"] or 0),
                "total_uptime_sec": int(r["total_uptime_sec"] or 0),
                "last_ts": last_ts,
                "last_started_at": datetime.fromtimestamp(last_ts, BJ_TZ).strftime("%Y-%m-%d %H:%M") if last_ts > 0 else "暂无记录",
                "has_history_data": True,
            }

        for r in snap_rows:
            lid = str(r["live_id"])
            cnt = int(r["snap_cnt"] or 0)
            ts = float(r["last_ts"] or 0.0)
            if lid not in merged:
                merged[lid] = {
                    "live_id": lid,
                    "anchor_name": f"直播间 {lid}",
                    "room_title": "",
                    "session_count": 0,
                    "total_sessions": 0,
                    "snapshot_count": cnt,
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
                    "last_ts": ts,
                    "last_started_at": datetime.fromtimestamp(ts, BJ_TZ).strftime("%Y-%m-%d %H:%M") if ts > 0 else "暂无记录",
                    "has_history_data": True,
                }
            else:
                merged[lid]["snapshot_count"] = cnt
                if ts > merged[lid]["last_ts"]:
                    merged[lid]["last_ts"] = ts
                    merged[lid]["last_started_at"] = datetime.fromtimestamp(ts, BJ_TZ).strftime("%Y-%m-%d %H:%M")

        for r in pk_rows:
            lid = str(r["live_id"])
            cnt = int(r["pk_cnt"] or 0)
            wins = int(r["pk_wins"] or 0)
            losses = int(r["pk_losses"] or 0)
            draws = int(r["pk_draws"] or 0)
            pmax = int(r["pk_max_score"] or 0)
            ptot = int(r["pk_total_score"] or 0)
            ts = float(r["last_ts"] or 0.0)
            if lid not in merged:
                merged[lid] = {
                    "live_id": lid,
                    "anchor_name": r["anchor_name"] or f"直播间 {lid}",
                    "room_title": "",
                    "session_count": 0,
                    "total_sessions": 0,
                    "snapshot_count": 0,
                    "pk_count": cnt,
                    "pk_wins": wins,
                    "pk_losses": losses,
                    "pk_draws": draws,
                    "pk_max_score": pmax,
                    "pk_total_score": ptot,
                    "max_peak_viewers": 0,
                    "max_soundwave": 0,
                    "sum_session_diamonds": 0,
                    "total_session_diamonds": 0,
                    "max_gifters": 0,
                    "sum_chats": 0,
                    "total_uptime_sec": 0,
                    "last_ts": ts,
                    "last_started_at": datetime.fromtimestamp(ts, BJ_TZ).strftime("%Y-%m-%d %H:%M") if ts > 0 else "暂无记录",
                    "has_history_data": True,
                }
            else:
                merged[lid]["pk_count"] = cnt
                merged[lid]["pk_wins"] = wins
                merged[lid]["pk_losses"] = losses
                merged[lid]["pk_draws"] = draws
                merged[lid]["pk_max_score"] = pmax
                merged[lid]["pk_total_score"] = ptot
                if r["anchor_name"] and merged[lid]["anchor_name"].startswith("直播间 "):
                    merged[lid]["anchor_name"] = r["anchor_name"]
                if ts > merged[lid]["last_ts"]:
                    merged[lid]["last_ts"] = ts
                    merged[lid]["last_started_at"] = datetime.fromtimestamp(ts, BJ_TZ).strftime("%Y-%m-%d %H:%M")

        for r in ecom_rows:
            lid = str(r["live_id"])
            ecnt = int(r["ecom_cnt"] or 0)
            ts = float(r["last_ts"] or 0.0)
            if lid not in merged:
                merged[lid] = {
                    "live_id": lid,
                    "anchor_name": f"直播间 {lid}",
                    "room_title": "",
                    "session_count": 0,
                    "total_sessions": 0,
                    "snapshot_count": 0,
                    "pk_count": 0,
                    "pk_wins": 0,
                    "pk_losses": 0,
                    "pk_draws": 0,
                    "pk_max_score": 0,
                    "pk_total_score": 0,
                    "ecom_count": ecnt,
                    "max_peak_viewers": 0,
                    "max_soundwave": 0,
                    "sum_session_diamonds": 0,
                    "total_session_diamonds": 0,
                    "max_gifters": 0,
                    "sum_chats": 0,
                    "total_uptime_sec": 0,
                    "last_ts": ts,
                    "last_started_at": datetime.fromtimestamp(ts, BJ_TZ).strftime("%Y-%m-%d %H:%M") if ts > 0 else "暂无记录",
                    "has_history_data": True,
                }
            else:
                merged[lid]["ecom_count"] = ecnt
                if ts > merged[lid]["last_ts"]:
                    merged[lid]["last_ts"] = ts
                    merged[lid]["last_started_at"] = datetime.fromtimestamp(ts, BJ_TZ).strftime("%Y-%m-%d %H:%M")

        out = list(merged.values())
        out.sort(key=lambda x: -float(x.get("last_ts") or 0.0))
        return out

    def delete_room_history(self, user_id: int, live_id: str, days: int | None = None) -> dict[str, int]:
        """Delete monitoring sessions, snapshots, PK battles, and e-commerce products for a specific room of a user."""
        uid = int(user_id)
        lid = str(live_id).strip()
        if not lid:
            return {"sessions": 0, "snapshots": 0, "pk_battles": 0, "ecom_products": 0}
        with self._lock, self._connect() as conn:
            if days is not None and int(days) > 0:
                since = time.time() - max(1, min(30, int(days))) * 86400
                c1 = conn.execute(
                    "DELETE FROM monitor_snapshots WHERE user_id=? AND live_id=? AND ts >= ?",
                    (uid, lid, since),
                ).rowcount
                c2 = conn.execute(
                    "DELETE FROM monitor_sessions WHERE user_id=? AND live_id=? AND started_at >= ?",
                    (uid, lid, since),
                ).rowcount
                c3 = conn.execute(
                    "DELETE FROM pk_battles WHERE user_id=? AND live_id=? AND started_at >= ?",
                    (uid, lid, since),
                ).rowcount
                conn.execute(
                    "DELETE FROM pk_contributors WHERE user_id=? AND live_id=? AND updated_at >= ?",
                    (uid, lid, since),
                )
                c4 = conn.execute(
                    "DELETE FROM ecom_products WHERE user_id=? AND live_id=? AND updated_at >= ?",
                    (uid, lid, since),
                ).rowcount
                conn.execute(
                    "DELETE FROM room_lotteries WHERE user_id=? AND live_id=? AND start_ts >= ?",
                    (uid, lid, since),
                )
                conn.execute(
                    "DELETE FROM room_timeline_events WHERE user_id=? AND live_id=? AND ts >= ?",
                    (uid, lid, since),
                )
            else:
                c1 = conn.execute(
                    "DELETE FROM monitor_snapshots WHERE user_id=? AND live_id=?",
                    (uid, lid),
                ).rowcount
                c2 = conn.execute(
                    "DELETE FROM monitor_sessions WHERE user_id=? AND live_id=?",
                    (uid, lid),
                ).rowcount
                c3 = conn.execute(
                    "DELETE FROM pk_battles WHERE user_id=? AND live_id=?",
                    (uid, lid),
                ).rowcount
                conn.execute("DELETE FROM pk_contributors WHERE user_id=? AND live_id=?", (uid, lid))
                c4 = conn.execute(
                    "DELETE FROM ecom_products WHERE user_id=? AND live_id=?",
                    (uid, lid),
                ).rowcount
                conn.execute("DELETE FROM room_lotteries WHERE user_id=? AND live_id=?", (uid, lid))
                conn.execute("DELETE FROM room_timeline_events WHERE user_id=? AND live_id=?", (uid, lid))
            conn.commit()
        return {
            "snapshots": int(c1 or 0),
            "sessions": int(c2 or 0),
            "pk_battles": int(c3 or 0),
            "ecom_products": int(c4 or 0),
        }

    def delete_monitor_session(self, user_id: int, session_id: int) -> dict[str, int]:
        """Delete a single monitoring session and its linked snapshots."""
        uid = int(user_id)
        sid = int(session_id)
        with self._lock, self._connect() as conn:
            c1 = conn.execute(
                "DELETE FROM monitor_snapshots WHERE user_id=? AND session_id=?",
                (uid, sid),
            ).rowcount
            c2 = conn.execute(
                "DELETE FROM monitor_sessions WHERE user_id=? AND id=?",
                (uid, sid),
            ).rowcount
            conn.commit()
        return {"snapshots": int(c1 or 0), "sessions": int(c2 or 0)}

    def get_user_history_rooms(self, user_id: int, days: int = 7) -> list[dict[str, Any]]:
        uid = int(user_id)
        since = time.time() - max(1, min(30, int(days))) * 86400
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT live_id,
                       MAX(anchor_name) AS anchor_name,
                       COUNT(*) AS session_count,
                       MAX(peak_viewers) AS max_peak_viewers,
                       MAX(total_soundwave) AS max_soundwave,
                       SUM(session_diamonds) AS sum_session_diamonds,
                       MAX(gifter_count) AS max_gifters,
                       SUM(chat_count) AS sum_chats,
                       SUM(uptime_sec) AS total_uptime_sec,
                       MAX(started_at) AS last_started_at
                FROM monitor_sessions
                WHERE user_id = ? AND started_at >= ?
                GROUP BY live_id
                ORDER BY last_started_at DESC
                """,
                (uid, since),
            ).fetchall()
            out = []
            for r in rows:
                out.append({
                    "live_id": r["live_id"],
                    "anchor_name": r["anchor_name"] or f"直播间 {r['live_id']}",
                    "session_count": int(r["session_count"] or 0),
                    "max_peak_viewers": int(r["max_peak_viewers"] or 0),
                    "max_soundwave": int(r["max_soundwave"] or 0),
                    "sum_session_diamonds": int(r["sum_session_diamonds"] or 0),
                    "max_gifters": int(r["max_gifters"] or 0),
                    "sum_chats": int(r["sum_chats"] or 0),
                    "total_uptime_sec": int(r["total_uptime_sec"] or 0),
                    "last_started_at": datetime.fromtimestamp(r["last_started_at"], BJ_TZ).strftime("%m-%d %H:%M"),
                })
            return out

    def get_room_history(self, user_id: int, live_id: str, days: int = 7) -> dict[str, Any]:
        uid = int(user_id)
        lid = str(live_id).strip()
        d_clamped = max(1, min(30, int(days)))
        since = time.time() - d_clamped * 86400
        with self._lock, self._connect() as conn:
            sess_rows = conn.execute(
                """
                SELECT * FROM monitor_sessions
                WHERE user_id=? AND live_id=? AND started_at >= ?
                ORDER BY started_at DESC
                """,
                (uid, lid, since),
            ).fetchall()
            snap_rows = conn.execute(
                """
                SELECT ts, viewers, total_viewers, total_likes, soundwave, session_diamonds,
                       gifter_count, danmu_rate, gift_units, chat_count
                FROM monitor_snapshots
                WHERE user_id=? AND live_id=? AND ts >= ?
                ORDER BY ts ASC
                """,
                (uid, lid, since),
            ).fetchall()

        # Downsample timeline to at most 240 points for crisp, fast chart rendering
        snaps = [dict(r) for r in snap_rows]
        if len(snaps) > 240:
            step = max(1, len(snaps) // 240)
            snaps = snaps[::step]
        points = [
            {
                "ts": int(p["ts"] * 1000),
                "label": datetime.fromtimestamp(p["ts"], BJ_TZ).strftime("%m-%d %H:%M"),
                "viewers": int(p["viewers"] or 0),
                "soundwave": int(p["soundwave"] or 0),
                "session_diamonds": int(p["session_diamonds"] or 0),
                "gifter_count": int(p["gifter_count"] or 0),
                "danmu_rate": round(float(p["danmu_rate"] or 0.0), 1),
            }
            for p in snaps
        ]

        # Build daily aggregation (Beijing calendar dates over the requested window)
        daily_map: dict[str, dict[str, Any]] = {}
        today = now_bj().date()
        for offset in range(d_clamped - 1, -1, -1):
            day_str = (today - timedelta(days=offset)).strftime("%Y-%m-%d")
            daily_map[day_str] = {
                "date": day_str,
                "sessions": 0,
                "peak_viewers": 0,
                "max_soundwave": 0,
                "session_diamonds": 0,
                "max_gifters": 0,
                "chat_count": 0,
                "session_likes": 0,
                "uptime_sec": 0,
            }

        sessions_out = []
        anchor_name = f"直播间 {lid}"
        for r in sess_rows:
            if r["anchor_name"] and anchor_name.startswith("直播间 "):
                anchor_name = r["anchor_name"]
            st_dt = datetime.fromtimestamp(r["started_at"], BJ_TZ)
            day_str = st_dt.strftime("%Y-%m-%d")
            if day_str in daily_map:
                dm = daily_map[day_str]
                dm["sessions"] += 1
                dm["peak_viewers"] = max(dm["peak_viewers"], int(r["peak_viewers"] or 0))
                dm["max_soundwave"] = max(dm["max_soundwave"], int(r["total_soundwave"] or 0))
                dm["session_diamonds"] += int(r["session_diamonds"] or 0)
                dm["max_gifters"] = max(dm["max_gifters"], int(r["gifter_count"] or 0))
                dm["chat_count"] += int(r["chat_count"] or 0)
                dm["session_likes"] += int(r["session_likes"] or 0)
                dm["uptime_sec"] += int(r["uptime_sec"] or 0)
            sessions_out.append({
                "id": int(r["id"]),
                "anchor_name": r["anchor_name"] or anchor_name,
                "room_title": r["room_title"] or "",
                "started_at": st_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "ended_at": (
                    datetime.fromtimestamp(r["ended_at"], BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
                    if r["ended_at"]
                    else "进行中"
                ),
                "peak_viewers": int(r["peak_viewers"] or 0),
                "total_viewers": int(r["total_viewers"] or 0),
                "total_soundwave": int(r["total_soundwave"] or 0),
                "session_diamonds": int(r["session_diamonds"] or 0),
                "gifter_count": int(r["gifter_count"] or 0),
                "session_gifter_count": int(r["session_gifter_count"] or 0),
                "chat_count": int(r["chat_count"] or 0),
                "session_likes": int(r["session_likes"] or 0),
                "uptime_sec": int(r["uptime_sec"] or 0),
            })

        summary = {
            "live_id": lid,
            "anchor_name": anchor_name,
            "days": d_clamped,
            "session_count": len(sessions_out),
            "peak_viewers": max((s["peak_viewers"] for s in sessions_out), default=0),
            "total_session_diamonds": sum(s["session_diamonds"] for s in sessions_out),
            "max_soundwave": max((s["total_soundwave"] for s in sessions_out), default=0),
            "max_gifters": max((s["gifter_count"] for s in sessions_out), default=0),
            "total_chats": sum(s["chat_count"] for s in sessions_out),
            "total_uptime_sec": sum(s["uptime_sec"] for s in sessions_out),
        }
        pk_rows = self.get_room_pk_battles(uid, lid, limit=200, days=d_clamped)
        pk_finished = [p for p in pk_rows if p.get("status") == "finished"]
        pk_wins = sum(1 for p in pk_finished if p.get("result") == "win")
        pk_losses = sum(1 for p in pk_finished if p.get("result") == "lose")
        pk_draws = sum(1 for p in pk_finished if p.get("result") == "draw")
        summary["pk_count"] = len(pk_rows)
        summary["pk_wins"] = pk_wins
        summary["pk_losses"] = pk_losses
        summary["pk_draws"] = pk_draws
        summary["pk_win_rate"] = round((pk_wins / len(pk_finished)) * 100.0, 1) if pk_finished else 0.0
        summary["pk_max_self_score"] = max((int(p.get("self_score") or 0) for p in pk_rows), default=0)
        summary["pk_total_self_score"] = sum(int(p.get("self_score") or 0) for p in pk_rows)
        summary["pk_total_opp_score"] = sum(int(p.get("opponent_score") or 0) for p in pk_rows)
        ecom_rows = self.get_room_ecom_products(uid, lid, limit=150, days=d_clamped)
        summary["ecom_product_count"] = len(ecom_rows)
        summary["ecom_session_sales"] = sum(int(p.get("session_sales_delta") or 0) for p in ecom_rows)
        summary["ecom_session_gmv"] = round(sum(float(p.get("session_gmv") or 0.0) for p in ecom_rows), 2)
        summary["ecom_total_sales"] = sum(int(p.get("sales_total") or 0) for p in ecom_rows)
        summary["ecom_total_gmv"] = round(sum(float(p.get("total_est_gmv") or 0.0) for p in ecom_rows), 2)
        return {
            "summary": summary,
            "points": points,
            "daily": list(daily_map.values()),
            "sessions": sessions_out,
            "pk_battles": pk_rows,
            "ecom_products": ecom_rows,
        }

    # ---------- Admin Management ----------

    def list_users_admin(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            users = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
            out = []
            for u in users:
                uid = int(u["id"])
                pub = self._row_to_user_public(u)
                rec_stats = conn.execute(
                    "SELECT COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS sz FROM recordings WHERE user_id=?",
                    (uid,),
                ).fetchone()
                try:
                    cfg = json.loads(u["config_json"] or "{}")
                    saved_rooms_cnt = len(cfg.get("saved_rooms") or [])
                except Exception:
                    saved_rooms_cnt = 0
                pub["recording_count"] = int(rec_stats["cnt"] or 0)
                pub["storage_mb"] = round(int(rec_stats["sz"] or 0) / (1024 * 1024), 2)
                pub["saved_rooms_count"] = saved_rooms_cnt
                out.append(pub)
            return out

    def admin_update_user(
        self,
        target_user_id: int,
        tier: str | None = None,
        role: str | None = None,
        is_active: bool | None = None,
        actor_id: int = 0,
    ) -> dict[str, Any]:
        uid = int(target_user_id)
        if uid == int(actor_id) and (is_active is False or role == "user"):
            raise ValueError("不能禁用或降级当前正在使用的管理员账号")
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not row:
                raise ValueError("用户不存在")
            new_tier = tier if tier in TIER_CONFIG else row["tier"]
            new_role = role if role in ("admin", "user") else row["role"]
            new_active = int(bool(is_active)) if is_active is not None else int(row["is_active"])
            conn.execute(
                "UPDATE users SET tier=?, role=?, is_active=? WHERE id=?",
                (new_tier, new_role, new_active, uid),
            )
            if not new_active:
                conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            conn.commit()
            updated = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            return self._row_to_user_public(updated)

    def admin_reset_password(self, target_user_id: int, new_password: str) -> None:
        if len(str(new_password or "")) < 6:
            raise ValueError("新密码长度至少 6 位")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE users SET password_hash=? WHERE id=?",
                (hash_password(new_password), int(target_user_id)),
            )
            if cur.rowcount == 0:
                raise ValueError("用户不存在")
            conn.execute("DELETE FROM sessions WHERE user_id=?", (int(target_user_id),))
            conn.commit()

    def admin_delete_user(self, target_user_id: int, actor_id: int) -> None:
        uid = int(target_user_id)
        if uid == int(actor_id):
            raise ValueError("不能删除当前管理员自身账号")
        rec_dir = self.recordings_root / f"user_{uid}"
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM users WHERE id=?", (uid,))
            if cur.rowcount == 0:
                raise ValueError("用户不存在")
            conn.commit()
        if rec_dir.is_dir():
            shutil.rmtree(rec_dir, ignore_errors=True)

    def create_invite_codes(
        self,
        created_by: int,
        count: int = 1,
        max_uses: int = 1,
        grant_tier: str = "normal",
        note: str = "",
        expires_days: int = 0,
    ) -> list[dict[str, Any]]:
        n = max(1, min(20, int(count or 1)))
        mu = max(1, min(9999, int(max_uses or 1)))
        tier = grant_tier if grant_tier in TIER_CONFIG else "normal"
        now = time.time()
        exp = (now + int(expires_days) * 86400) if int(expires_days or 0) > 0 else 0
        created: list[dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            for _ in range(n):
                code = "PULSE-" + secrets.token_hex(4).upper()
                cur = conn.execute(
                    "INSERT INTO invite_codes(code, created_by, max_uses, used_count, grant_tier, note, expires_at, is_active, created_at) "
                    "VALUES(?, ?, ?, 0, ?, ?, ?, 1, ?)",
                    (code, int(created_by), mu, tier, str(note or "").strip()[:60], exp, now),
                )
                row = conn.execute("SELECT * FROM invite_codes WHERE id=?", (cur.lastrowid,)).fetchone()
                created.append(self._row_to_invite(row))
            conn.commit()
        return created

    def _row_to_invite(self, r: sqlite3.Row) -> dict[str, Any]:
        exp = float(r["expires_at"] or 0)
        return {
            "id": int(r["id"]),
            "code": r["code"],
            "max_uses": int(r["max_uses"]),
            "used_count": int(r["used_count"]),
            "grant_tier": r["grant_tier"],
            "grant_tier_label": TIER_CONFIG.get(r["grant_tier"], TIER_CONFIG["normal"])["label"],
            "note": r["note"],
            "is_active": bool(r["is_active"]),
            "expired": bool(exp > 0 and time.time() > exp),
            "expires_at": datetime.fromtimestamp(exp, BJ_TZ).strftime("%Y-%m-%d %H:%M") if exp > 0 else "永久有效",
            "created_at": datetime.fromtimestamp(r["created_at"], BJ_TZ).strftime("%Y-%m-%d %H:%M"),
        }

    def list_invite_codes(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM invite_codes ORDER BY id DESC").fetchall()
            return [self._row_to_invite(r) for r in rows]

    def toggle_invite_code(self, code_id: int, is_active: bool) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE invite_codes SET is_active=? WHERE id=?", (int(bool(is_active)), int(code_id)))
            conn.commit()
            row = conn.execute("SELECT * FROM invite_codes WHERE id=?", (int(code_id),)).fetchone()
            if not row:
                raise ValueError("邀请码不存在")
            return self._row_to_invite(row)

    def delete_invite_code(self, code_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM invite_codes WHERE id=?", (int(code_id),))
            conn.commit()

    def get_admin_stats(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            u_tot = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
            u_act = int(conn.execute("SELECT COUNT(*) FROM users WHERE is_active=1").fetchone()[0])
            inv_act = int(conn.execute("SELECT COUNT(*) FROM invite_codes WHERE is_active=1 AND (max_uses <= 0 OR used_count < max_uses)").fetchone()[0])
            rec_row = conn.execute("SELECT COUNT(*) AS c, COALESCE(SUM(size_bytes), 0) AS s FROM recordings").fetchone()
            snap_cnt = int(conn.execute("SELECT COUNT(*) FROM monitor_snapshots").fetchone()[0])
            return {
                "total_users": u_tot,
                "active_users": u_act,
                "available_invites": inv_act,
                "total_recordings": int(rec_row["c"] or 0),
                "total_storage_mb": round(int(rec_row["s"] or 0) / (1024 * 1024), 2),
                "total_snapshots": snap_cnt,
            }
