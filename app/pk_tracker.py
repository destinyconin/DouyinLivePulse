# -*- coding: utf-8 -*-
"""
Real-time Douyin Live PK Battle Tracker & Per-Match History Engine.

Parses and fuses all Douyin Webcast PK signals:
- LinkMicBattle (PK start / settings / participant user_infos)
- LinkMicMethod (real-time user_scores / linked_users / contributors)
- LinkMicArmies (real-time top PK contributors / rank_list_v2 fallback)
- LinkMicBattleFinish (authoritative final battle_scores & results)
- LinkMicBattlePunish / BattleEndPunishMessage / BattleStatusMessage / BattleStateSyncMessage
- LinkmicTeamfightMessage / LinkmicTeamfightScoreMessage / LinkmicUIMessage (multi-room & teamfight v2)
- LinkMessage (linked anchor nickname discovery)
- SSR room.link_mic (mid-PK recovery on initial connect)

Every PK match is tracked separately by battle_id and persisted to SQLite (pk_battles).
"""

from __future__ import annotations

import itertools
import threading
import time
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

BJ_TZ = ZoneInfo("Asia/Shanghai")
ZWSP = "\u200b"


def _clean_name(name: Any) -> str:
    return str(name or "").replace(ZWSP, "").strip()


def _valid_name(name: str) -> bool:
    s = _clean_name(name)
    return bool(s) and s not in ("系统", "匿名用户", "未知对手", "等待识别对手") and not s.startswith("主播#")


def resolve_multi_pk_teams(
    parts: list[dict[str, Any]],
    self_p: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """
    Partition >2 PK participants into self team vs rival team(s).
    Handles Douyin 1v3 / 3v1 / 2v2 / 3v3 team battles even when BattleUserInfo.multi_pk_team_id == 0
    by leveraging multi_pk_team_rank and multi_pk_team_score (team_score).
    Returns None when the match is a true individual Free-For-All (N人混战).
    """
    if len(parts) <= 2 or self_p is None:
        return None

    my_team: list[dict[str, Any]] = []
    opp_all: list[dict[str, Any]] = []

    # 1. Explicit team_id > 0
    team_ids = {int(p.get("team_id") or 0) for p in parts if int(p.get("team_id") or 0) > 0}
    self_tid = int(self_p.get("team_id") or 0)
    if len(team_ids) >= 2 and self_tid > 0:
        my_team = [p for p in parts if int(p.get("team_id") or 0) == self_tid]
        opp_all = [p for p in parts if int(p.get("team_id") or 0) != self_tid]

    # 2. Explicit multi_pk_team_rank > 0 (when two teams have distinct ranks 1 vs 2)
    if not (my_team and opp_all):
        team_ranks = {int(p.get("team_rank") or 0) for p in parts if int(p.get("team_rank") or 0) > 0}
        self_tr = int(self_p.get("team_rank") or 0)
        if len(team_ranks) >= 2 and self_tr > 0:
            my_team = [p for p in parts if int(p.get("team_rank") or 0) == self_tr]
            opp_all = [p for p in parts if int(p.get("team_rank") or 0) != self_tr]

    # 3. multi_pk_team_score (team_score) grouping (Douyin often leaves multi_pk_team_id = 0 in 1v3/2v2/3v3)
    if not (my_team and opp_all):
        has_agg_team_score = any(int(p.get("team_score") or 0) > int(p.get("score") or 0) for p in parts)
        nonzero_tsc = {int(p.get("team_score") or 0) for p in parts if int(p.get("team_score") or 0) > 0}
        distinct_tsc = {int(p.get("team_score") or 0) for p in parts}
        is_team = has_agg_team_score or (bool(nonzero_tsc) and len(distinct_tsc) <= 2)
        if not is_team:
            return None

        self_sc = int(self_p.get("score") or 0)
        self_tsc = int(self_p.get("team_score") or 0)
        same_tsc = [p for p in parts if int(p.get("team_score") or 0) == self_tsc]
        if 0 < len(same_tsc) < len(parts):
            my_team = same_tsc
            my_ids = {id(x) for x in my_team}
            opp_all = [p for p in parts if id(p) not in my_ids]
        elif len(same_tsc) == len(parts) and self_tsc > 0:
            # Exact tie where both teams share the same non-zero team_score: solve via subset-sum of individual scores
            others = [p for p in parts if p is not self_p]
            best_sub: tuple[dict[str, Any], ...] | None = None
            best_balance = 999
            for r_len in range(0, len(others)):
                for comb in itertools.combinations(others, r_len):
                    if self_sc + sum(int(x.get("score") or 0) for x in comb) == self_tsc:
                        comb_ids = {id(x) for x in comb}
                        rem_sum = sum(int(x.get("score") or 0) for x in others if id(x) not in comb_ids)
                        if rem_sum == self_tsc:
                            bal = abs((1 + r_len) - (len(others) - r_len))
                            if bal < best_balance:
                                best_balance = bal
                                best_sub = comb
            if best_sub is not None:
                my_team = [self_p] + list(best_sub)
                my_ids = {id(x) for x in my_team}
                opp_all = [p for p in parts if id(p) not in my_ids]

    if not (my_team and opp_all):
        return None

    self_team_score = max(
        max((int(p.get("team_score") or 0) for p in my_team), default=0),
        sum(int(p.get("score") or 0) for p in my_team),
    )

    # Check if opp_all is a single rival team (standard 2-team battle) or multiple rival teams (3+ team battle)
    opp_tids = {int(p.get("team_id") or 0) for p in opp_all if int(p.get("team_id") or 0) > 0}
    opp_tscs = {int(p.get("team_score") or 0) for p in opp_all if int(p.get("team_score") or 0) > 0}
    rival_groups: list[list[dict[str, Any]]] = []
    if len(opp_tids) >= 2:
        by_tid: dict[int, list[dict[str, Any]]] = {}
        for p in opp_all:
            by_tid.setdefault(int(p.get("team_id") or 0), []).append(p)
        rival_groups = list(by_tid.values())
    elif len(opp_tscs) >= 2:
        by_tsc: dict[int, list[dict[str, Any]]] = {}
        for p in opp_all:
            by_tsc.setdefault(int(p.get("team_score") or 0), []).append(p)
        rival_groups = list(by_tsc.values())
    else:
        rival_groups = [opp_all]

    if len(rival_groups) == 1:
        opp_team_score = max(
            max((int(p.get("team_score") or 0) for p in opp_all), default=0),
            sum(int(p.get("score") or 0) for p in opp_all),
        )
        mode_label = f"{len(my_team)}v{len(opp_all)} 团战"
    else:
        group_scores = [
            max(
                max((int(p.get("team_score") or 0) for p in grp), default=0),
                sum(int(p.get("score") or 0) for p in grp),
            )
            for grp in rival_groups
        ]
        opp_team_score = max(group_scores, default=0)
        mode_label = f"{1 + len(rival_groups)}队团战"

    my_sorted = sorted(my_team, key=lambda x: (0 if x is self_p else 1, -int(x.get("score") or 0)))
    opp_sorted = sorted(opp_all, key=lambda x: -int(x.get("score") or 0))
    return {
        "mode_label": mode_label,
        "my_team": my_sorted,
        "opp_team": opp_sorted,
        "self_score": self_team_score,
        "opponent_score": opp_team_score,
    }


class PKTracker:
    """Thread-safe per-room PK state machine + persisted per-match history."""

    MAX_MEMORY_MATCHES = 100
    DB_SYNC_INTERVAL_SEC = 2.0

    def __init__(
        self,
        live_id: str,
        db: Any = None,
        user_id: int | None = None,
        on_pk_event: Callable[[str, dict[str, Any]], None] | None = None,
        on_resolve_anchor: Callable[[str], None] | None = None,
        on_pk_updated: Callable[[], None] | None = None,
    ) -> None:
        self.live_id = str(live_id).strip()
        self._db = db
        self._user_id = user_id
        self._on_pk_event = on_pk_event
        self._on_resolve_anchor = on_resolve_anchor
        self._on_pk_updated = on_pk_updated
        self._lock = threading.RLock()
        self._pending_notices: list[tuple[str, dict[str, Any]]] = []
        self._pending_resolves: list[str] = []
        self._pending_updated: bool = False
        self._resolve_requested: dict[str, float] = {}

        # Self room anchor identity
        self._self_anchor_id: str = ""
        self._self_sec_uid: str = ""
        self._self_room_id: str = ""
        self._self_anchor_name: str = f"直播间 {self.live_id}"

        # Known anchor directory: any id/open_id/room_id -> {"uid", "open_id", "nickname", "room_id"}
        self._known_anchors: dict[str, dict[str, str]] = {}

        # Active & historical matches (newest first in _match_order)
        self._matches: dict[str, dict[str, Any]] = {}
        self._match_order: list[str] = []
        self._active_battle_id: str = ""
        self._last_db_sync: dict[str, float] = {}

        self._load_persisted_matches()

    # ---------- Persistence & Identity ----------

    def _load_persisted_matches(self) -> None:
        if not self._db or self._user_id is None:
            return
        try:
            rows = self._db.get_room_pk_battles(self._user_id, self.live_id, limit=self.MAX_MEMORY_MATCHES)
            with self._lock:
                self._matches.clear()
                self._match_order.clear()
                self._active_battle_id = ""
                for r in rows:
                    bid = str(r.get("battle_id") or "").strip()
                    if not bid:
                        continue
                    parts_map: dict[str, dict[str, Any]] = {}
                    for p in (r.get("participants") or []):
                        if isinstance(p, dict):
                            puid = str(p.get("uid") or p.get("user_id") or "")
                            if puid:
                                parts_map[puid] = {
                                    "uid": puid,
                                    "open_id": str(p.get("open_id") or ""),
                                    "nickname": _clean_name(p.get("nickname") or ""),
                                    "display_id": str(p.get("display_id") or ""),
                                    "room_id": str(p.get("room_id") or ""),
                                    "team_id": int(p.get("team_id") or 0),
                                    "team_rank": int(p.get("team_rank") or 0),
                                    "battle_rank": int(p.get("battle_rank") or 0),
                                    "team_side": str(p.get("team_side") or ""),
                                    "score": int(p.get("score") or 0),
                                    "team_score": int(p.get("team_score") or 0),
                                    "pk_result": int(p.get("pk_result") or 0),
                                    "contribute_count": int(p.get("contribute_count") or 0),
                                    "is_self": bool(p.get("is_self", False)),
                                    "top_contributors": list(p.get("top_contributors") or []),
                                }
                    rec = {
                        "id": int(r.get("id") or 0),
                        "battle_id": bid,
                        "channel_id": str(r.get("channel_id") or ""),
                        "mode_label": str(r.get("mode_label") or "1v1 PK"),
                        "theme": str(r.get("theme") or ""),
                        "anchor_id": str(r.get("anchor_id") or ""),
                        "anchor_name": str(r.get("anchor_name") or self._self_anchor_name),
                        "opponent_id": str(r.get("opponent_id") or ""),
                        "opponent_name": str(r.get("opponent_name") or "未知对手"),
                        "self_score": int(r.get("self_score") or 0),
                        "opponent_score": int(r.get("opponent_score") or 0),
                        "status": str(r.get("status") or "finished"),
                        "result": str(r.get("result") or "draw"),
                        "duration_sec": int(r.get("duration_sec") or 0),
                        "punish_duration_sec": 0,
                        "started_at_ts": float(r.get("started_at_ts") or 0.0),
                        "ended_at_ts": float(r.get("ended_at_ts") or 0.0),
                        "last_update_ts": float(r.get("ended_at_ts") or r.get("started_at_ts") or time.time()),
                        "participants_map": parts_map,
                        "contributors_map": {},
                        "_db_contributor_count": int(r.get("contributor_count") or 0),
                        "_db_top_self": list(r.get("top_self_contributors") or []),
                        "_db_top_opp": list(r.get("top_opp_contributors") or []),
                        "_announced_start": True,
                        "_announced_finish": r.get("status") == "finished",
                    }
                    if not self._self_anchor_id and rec["anchor_id"]:
                        self._self_anchor_id = rec["anchor_id"]
                    if (not _valid_name(self._self_anchor_name) or self._self_anchor_name.startswith("直播间 ")) and _valid_name(rec["anchor_name"]) and not rec["anchor_name"].startswith("直播间 "):
                        self._self_anchor_name = rec["anchor_name"]
                    self._matches[bid] = rec
                    self._match_order.append(bid)
                    if not self._active_battle_id and rec["status"] in ("active", "punish"):
                        self._active_battle_id = bid
        except Exception:
            pass

    def set_room_identity(
        self,
        anchor_id: str = "",
        anchor_name: str = "",
        room_id: str = "",
        sec_uid: str = "",
    ) -> None:
        with self._lock:
            if anchor_id:
                self._self_anchor_id = str(anchor_id).strip()
            if anchor_name:
                self._self_anchor_name = _clean_name(anchor_name)
            if room_id:
                self._self_room_id = str(room_id).strip()
            if sec_uid:
                self._self_sec_uid = str(sec_uid).strip()
            if self._self_anchor_id or self._self_room_id:
                if self._register_anchor_locked(
                    uid=self._self_anchor_id,
                    nickname=self._self_anchor_name,
                    room_id=self._self_room_id,
                ):
                    self._pending_updated = True
        self._flush_callbacks()

    def register_anchor(
        self,
        uid: str = "",
        nickname: str = "",
        open_id: str = "",
        room_id: str = "",
        display_id: str = "",
    ) -> None:
        with self._lock:
            if self._register_anchor_locked(
                uid=uid,
                nickname=nickname,
                open_id=open_id,
                room_id=room_id,
                display_id=display_id,
            ):
                self._pending_updated = True
        self._flush_callbacks()

    def _register_anchor_locked(
        self,
        uid: str = "",
        nickname: str = "",
        open_id: str = "",
        room_id: str = "",
        display_id: str = "",
    ) -> bool:
        """Must be called with self._lock held. Never invokes external callbacks."""
        u_str = str(uid or "").strip()
        o_str = str(open_id or "").strip()
        r_str = str(room_id or "").strip()
        d_str = str(display_id or "").strip()
        nick = _clean_name(nickname)
        if not (u_str or o_str or r_str):
            return False
        updated_any = False
        if True:
            existing: dict[str, str] = {}
            for key in (u_str, o_str, r_str):
                if key and key in self._known_anchors:
                    existing = self._known_anchors[key]
                    break
            merged = {
                "uid": u_str or existing.get("uid", ""),
                "open_id": o_str or existing.get("open_id", ""),
                "room_id": r_str or existing.get("room_id", ""),
                "display_id": d_str or existing.get("display_id", ""),
                "nickname": nick if _valid_name(nick) else existing.get("nickname", ""),
            }
            for key in (merged["uid"], merged["open_id"], merged["room_id"]):
                if key:
                    self._known_anchors[key] = merged

            # Retroactively resolve unknown participant names across ALL active & historical matches!
            if _valid_name(merged["nickname"]):
                for rec in self._matches.values():
                    changed = False
                    for p in rec["participants_map"].values():
                        if (
                            (merged["uid"] and p["uid"] == merged["uid"])
                            or (merged["open_id"] and (p["open_id"] == merged["open_id"] or p["uid"] == merged["open_id"]))
                            or (merged["room_id"] and p["room_id"] == merged["room_id"])
                        ):
                            if not _valid_name(p.get("nickname", "")):
                                p["nickname"] = merged["nickname"]
                                changed = True
                            if merged["display_id"] and not p.get("display_id"):
                                p["display_id"] = merged["display_id"]
                                changed = True
                    # Also handle matches loaded without participants_map where opponent_id matches
                    if not changed and merged["uid"] and rec.get("opponent_id") == merged["uid"] and not _valid_name(rec.get("opponent_name", "")):
                        rec["opponent_name"] = merged["nickname"]
                        changed = True
                    if changed:
                        if rec.get("status") == "finished":
                            # For already-finished matches, ONLY refresh opponent_name & participants without altering scores/results!
                            opp_parts = [
                                p for p in rec["participants_map"].values()
                                if (p.get("team_side") == "opp") or (not p.get("team_side") and not p.get("is_self"))
                            ]
                            opp_parts.sort(key=lambda x: -int(x.get("score") or 0))
                            if opp_parts:
                                rec["opponent_name"] = " / ".join(
                                    p["nickname"] or f"主播#{p['uid'][-4:]}" for p in opp_parts
                                )
                            if self._db and self._user_id is not None:
                                ser = self._serialize_match(rec, match_no=1, now=time.time())
                                self._db.update_pk_battle_resolved_names(
                                    self._user_id, self.live_id, rec["battle_id"], rec["opponent_name"], ser["participants"]
                                )
                        else:
                            self._recompute_match(rec)
                            self._persist_match(rec, force=True)
                        updated_any = True
        return updated_any

    def _request_anchor_resolution(self, uid: str) -> None:
        """Queue anchor nickname resolution; caller flushes outside self._lock."""
        if not self._on_resolve_anchor:
            return
        u_str = str(uid or "").strip()
        if not u_str.isdigit() or len(u_str) < 5:
            return
        if u_str == self._self_anchor_id:
            return
        now = time.time()
        last = self._resolve_requested.get(u_str, 0.0)
        if now - last < 120.0:
            return
        self._resolve_requested[u_str] = now
        self._pending_resolves.append(u_str)

    def heal_unresolved_names(self) -> list[str]:
        """Trigger background Douyin nickname resolution for any historical matches still showing 主播#xxxx."""
        pending: list[str] = []
        with self._lock:
            for rec in self._matches.values():
                for p in (rec.get("participants_map") or {}).values():
                    if not p.get("is_self") and not _valid_name(p.get("nickname", "")) and str(p.get("uid", "")).isdigit():
                        pending.append(str(p["uid"]))
                oid = str(rec.get("opponent_id") or "").strip()
                if oid.isdigit() and not _valid_name(rec.get("opponent_name", "")):
                    pending.append(oid)
        uniq = list(dict.fromkeys(pending))
        with self._lock:
            for uid in uniq:
                self._request_anchor_resolution(uid)
        self._flush_callbacks()
        return uniq

    def remove_match_by_battle_id(self, battle_id: str) -> bool:
        bid = str(battle_id or "").strip()
        if not bid:
            return False
        with self._lock:
            removed = bid in self._matches
            self._matches.pop(bid, None)
            if bid in self._match_order:
                self._match_order.remove(bid)
            if self._active_battle_id == bid:
                self._active_battle_id = ""
            self._last_db_sync.pop(bid, None)
            return removed

    def _resolve_anchor_info(self, key: str) -> dict[str, str]:
        k = str(key or "").strip()
        if not k:
            return {"uid": "", "open_id": "", "room_id": "", "nickname": ""}
        return dict(self._known_anchors.get(k) or {"uid": k, "open_id": "", "room_id": "", "nickname": ""})

    def _is_self_participant(self, p: dict[str, Any], rec: dict[str, Any] | None = None) -> bool:
        uid = str(p.get("uid") or "").strip()
        rid = str(p.get("room_id") or "").strip()
        nick = _clean_name(p.get("nickname") or "")
        self_aid = self._self_anchor_id or (str(rec.get("anchor_id") or "").strip() if rec else "")
        rec_aname = str(rec.get("anchor_name") or "").strip() if rec else ""
        self_aname = (
            self._self_anchor_name
            if (_valid_name(self._self_anchor_name) and not self._self_anchor_name.startswith("直播间 "))
            else (rec_aname if (_valid_name(rec_aname) and not rec_aname.startswith("直播间 ")) else "")
        )
        if self_aid and uid and uid == self_aid:
            return True
        if self._self_room_id and rid and rid == self._self_room_id:
            return True
        if _valid_name(self_aname) and _valid_name(nick) and nick == self_aname:
            return True
        if not self_aid and p.get("is_self"):
            return True
        return False

    def _canonical_participant(self, rec: dict[str, Any], raw_uid: str, open_id: str = "", room_id: str = "") -> dict[str, Any]:
        parts = rec["participants_map"]
        info = (
            self._known_anchors.get(raw_uid)
            or (self._known_anchors.get(open_id) if open_id else None)
            or (self._known_anchors.get(room_id) if room_id else None)
            or {}
        )
        # Try matching existing participant entry by uid, open_id, or room_id
        for candidate_key in (raw_uid, info.get("uid", ""), open_id, info.get("open_id", "")):
            if candidate_key and candidate_key in parts:
                return parts[candidate_key]
        for existing in parts.values():
            if open_id and existing.get("open_id") == open_id:
                return existing
            if room_id and existing.get("room_id") == room_id:
                return existing

        canon_uid = info.get("uid") or raw_uid or open_id or room_id
        entry = {
            "uid": canon_uid,
            "open_id": open_id or info.get("open_id", ""),
            "nickname": info.get("nickname", ""),
            "display_id": info.get("display_id", ""),
            "room_id": room_id or info.get("room_id", ""),
            "team_id": 0,
            "team_rank": 0,
            "battle_rank": 0,
            "team_side": "",
            "score": 0,
            "team_score": 0,
            "pk_result": 0,
            "contribute_count": 0,
            "is_self": False,
            "top_contributors": [],
        }
        parts[canon_uid] = entry
        return entry

    def _get_or_create_match(
        self,
        battle_id: str = "",
        channel_id: str = "",
        start_time_ms: int = 0,
        duration_sec: int = 0,
        theme: str = "",
        mode_hint: str = "",
    ) -> tuple[dict[str, Any], bool]:
        now = time.time()
        bid = str(battle_id or "").strip()
        if bid in ("0", "None"):
            bid = ""
        cid = str(channel_id or "").strip()
        if cid in ("0", "None"):
            cid = ""

        # Attach to currently active battle when packet omits battle_id
        if not bid:
            if self._active_battle_id and self._active_battle_id in self._matches:
                active = self._matches[self._active_battle_id]
                if active["status"] in ("active", "punish"):
                    if not cid or not active["channel_id"] or active["channel_id"] == cid:
                        bid = self._active_battle_id
            if not bid:
                st_key = int(start_time_ms // 1000) if start_time_ms > 1_000_000_000_000 else (int(start_time_ms) if start_time_ms > 1_000_000_000 else int(now))
                bid = f"ch_{cid}_{st_key}" if cid else f"pk_{st_key}"

        existing = self._matches.get(bid)
        if existing is not None:
            if cid and not existing["channel_id"]:
                existing["channel_id"] = cid
            if duration_sec > 0 and existing["duration_sec"] <= 0:
                existing["duration_sec"] = int(duration_sec)
            if theme and not existing["theme"]:
                existing["theme"] = str(theme).strip()
            if mode_hint and existing["mode_label"] == "1v1 PK":
                existing["mode_label"] = mode_hint
            if start_time_ms > 1_000_000_000_000:
                ts_val = start_time_ms / 1000.0
                if abs(ts_val - now) < 86400 and (existing["started_at_ts"] <= 0 or ts_val < existing["started_at_ts"]):
                    existing["started_at_ts"] = ts_val
            elif start_time_ms > 1_000_000_000:
                ts_val = float(start_time_ms)
                if abs(ts_val - now) < 86400 and (existing["started_at_ts"] <= 0 or ts_val < existing["started_at_ts"]):
                    existing["started_at_ts"] = ts_val
            existing["last_update_ts"] = now
            return existing, False

        # Brand new battle_id: automatically finalize any earlier unfinished match so each match stays separate!
        if self._active_battle_id and self._active_battle_id != bid:
            prev = self._matches.get(self._active_battle_id)
            if prev and prev["status"] in ("active", "punish"):
                self._finalize_match_internal(prev, ended_ts=now, announce=False)

        started_ts = now
        if start_time_ms > 1_000_000_000_000:
            cand = start_time_ms / 1000.0
            if abs(cand - now) < 86400:
                started_ts = cand
        elif start_time_ms > 1_000_000_000:
            cand = float(start_time_ms)
            if abs(cand - now) < 86400:
                started_ts = cand

        rec = {
            "battle_id": bid,
            "channel_id": cid,
            "mode_label": mode_hint or "1v1 PK",
            "theme": str(theme or "").strip(),
            "anchor_id": self._self_anchor_id,
            "anchor_name": self._self_anchor_name,
            "opponent_id": "",
            "opponent_name": "等待识别对手",
            "self_score": 0,
            "opponent_score": 0,
            "status": "active",
            "result": "live",
            "duration_sec": max(0, int(duration_sec or 0)),
            "punish_duration_sec": 0,
            "started_at_ts": started_ts,
            "ended_at_ts": 0.0,
            "last_update_ts": now,
            "participants_map": {},
            "_announced_start": False,
            "_announced_finish": False,
            "_dirty_db": True,
        }
        self._matches[bid] = rec
        self._match_order.insert(0, bid)
        while len(self._match_order) > self.MAX_MEMORY_MATCHES:
            old_bid = self._match_order.pop()
            self._matches.pop(old_bid, None)
            self._last_db_sync.pop(old_bid, None)
        self._active_battle_id = bid
        return rec, True

    def _recompute_match(self, rec: dict[str, Any]) -> None:
        parts = list(rec["participants_map"].values())
        if not parts:
            return

        # Re-check known names and self identification
        self_p = None
        unresolved_uids: list[str] = []
        for p in parts:
            if not _valid_name(p.get("nickname", "")):
                info = self._resolve_anchor_info(p["uid"])
                if not _valid_name(info.get("nickname", "")) and p.get("open_id"):
                    info = self._resolve_anchor_info(p["open_id"])
                if _valid_name(info.get("nickname", "")):
                    p["nickname"] = info["nickname"]
                    if info.get("display_id") and not p.get("display_id"):
                        p["display_id"] = info["display_id"]
            p["is_self"] = self._is_self_participant(p, rec)
            if p["is_self"] and self_p is None:
                self_p = p
            elif not p["is_self"] and not _valid_name(p.get("nickname", "")) and str(p.get("uid", "")).isdigit():
                unresolved_uids.append(str(p["uid"]))
        for u_to_resolve in unresolved_uids:
            self._request_anchor_resolution(u_to_resolve)

        # Ensure self anchor nickname is filled (never downgrade a real anchor name to "直播间 xxx")
        if self_p is not None:
            if not _valid_name(self_p["nickname"]) and _valid_name(self._self_anchor_name) and not self._self_anchor_name.startswith("直播间 "):
                self_p["nickname"] = self._self_anchor_name
            rec["anchor_id"] = self_p["uid"] or self._self_anchor_id or rec.get("anchor_id", "")
            if _valid_name(self_p["nickname"]):
                rec["anchor_name"] = self_p["nickname"]
        else:
            rec["anchor_id"] = self._self_anchor_id or rec.get("anchor_id", "")
            if not _valid_name(rec.get("anchor_name", "")) or rec["anchor_name"].startswith("直播间 "):
                rec["anchor_name"] = self._self_anchor_name or rec.get("anchor_name", "")

        others = [p for p in parts if not p["is_self"]]
        if len(parts) > 2:
            team_res = resolve_multi_pk_teams(parts, self_p)
            if team_res is not None:
                my_team = team_res["my_team"]
                opp_team = team_res["opp_team"]
                my_ids = {id(x) for x in my_team}
                for p in parts:
                    p["team_side"] = "self" if id(p) in my_ids else "opp"
                rec["mode_label"] = team_res["mode_label"]
                rec["self_score"] = int(team_res["self_score"])
                rec["opponent_score"] = int(team_res["opponent_score"])
                opp_names = [p["nickname"] or f"主播#{p['uid'][-4:]}" for p in opp_team]
                rec["opponent_name"] = " / ".join(opp_names) if opp_names else "等待识别对手"
                rec["opponent_id"] = ",".join(p["uid"] for p in opp_team if p.get("uid"))
            else:
                for p in parts:
                    p["team_side"] = "self" if p["is_self"] else "opp"
                rec["mode_label"] = f"{len(parts)}人混战"
                rec["self_score"] = int(self_p["score"]) if self_p else 0
                opp_sorted = sorted(others, key=lambda x: -int(x.get("score") or 0))
                rec["opponent_score"] = int(opp_sorted[0]["score"]) if opp_sorted else 0
                opp_names = [p["nickname"] or f"主播#{p['uid'][-4:]}" for p in opp_sorted]
                rec["opponent_name"] = " / ".join(opp_names) if opp_names else "等待识别对手"
                rec["opponent_id"] = ",".join(p["uid"] for p in opp_sorted if p.get("uid"))
        else:
            # Standard 1v1 PK
            for p in parts:
                p["team_side"] = "self" if p["is_self"] else "opp"
            if rec["mode_label"] not in ("房内团战",):
                rec["mode_label"] = "1v1 PK"
            if self_p is not None:
                rec["self_score"] = max(int(self_p.get("score") or 0), int(self_p.get("team_score") or 0))
            if others:
                opp = others[0]
                rec["opponent_id"] = opp["uid"]
                rec["opponent_name"] = opp["nickname"] or (f"主播#{opp['uid'][-4:]}" if opp["uid"] else "等待识别对手")
                rec["opponent_score"] = max(int(opp.get("score") or 0), int(opp.get("team_score") or 0))
            elif len(parts) == 1 and self_p is None:
                # Only one unknown participant seen so far
                opp = parts[0]
                rec["opponent_id"] = opp["uid"]
                rec["opponent_name"] = opp["nickname"] or f"主播#{opp['uid'][-4:]}"
                rec["opponent_score"] = max(int(opp.get("score") or 0), int(opp.get("team_score") or 0))

        # Recompute result if finalized or in punish
        if rec["status"] in ("punish", "finished"):
            ss = int(rec["self_score"] or 0)
            os_ = int(rec["opponent_score"] or 0)
            is_team_mode = "团战" in str(rec.get("mode_label") or "")
            if self_p and int(self_p.get("pk_result") or 0) in (1, 2, 3):
                # Douyin pk_result enum: 1=win, 2=lose, 3=draw
                pr = int(self_p["pk_result"])
                rec["result"] = {1: "win", 2: "lose", 3: "draw"}.get(pr, "draw")
            elif ss > os_:
                rec["result"] = "win"
            elif ss < os_:
                rec["result"] = "lose"
            elif is_team_mode and self_p and int(self_p.get("team_rank") or 0) in (1, 2) and len({int(p.get("team_rank") or 0) for p in parts if int(p.get("team_rank") or 0) > 0}) >= 2:
                rec["result"] = "win" if int(self_p["team_rank"]) == 1 else "lose"
            else:
                rec["result"] = "draw"
        else:
            rec["result"] = "live"

    def _merge_contributors_into_entry(
        self,
        rec: dict[str, Any],
        entry: dict[str, Any],
        contribs: list[dict[str, Any]],
        source: str = "pk_army",
    ) -> None:
        """Merge official PK army/contributor rows into rec['contributors_map'] without truncating to Top 3."""
        if not contribs:
            return
        cmap = rec.setdefault("contributors_map", {})
        auid = str(entry.get("uid") or "")
        bucket = cmap.setdefault(auid, {})
        for c in contribs:
            if not isinstance(c, dict):
                continue
            cuid = str(c.get("user_id") or c.get("uid") or "").strip()
            oid = str(c.get("open_id") or "").strip()
            nick = _clean_name(c.get("nickname") or "")
            sc = max(0, int(c.get("score") or 0))
            if not (cuid or oid or nick) or sc <= 0:
                continue
            ckey = cuid or oid or f"name:{nick}"
            if (cuid or oid) and nick and f"name:{nick}" in bucket and ckey not in bucket:
                bucket[ckey] = bucket.pop(f"name:{nick}")
                bucket[ckey]["contributor_key"] = ckey
            cur = bucket.get(ckey)
            if cur is None:
                cur = {
                    "contributor_key": ckey,
                    "contributor_uid": cuid or oid,
                    "contributor_name": nick or f"观众#{ckey[-4:]}",
                    "display_id": str(c.get("display_id") or ""),
                    "pay_level": max(0, int(c.get("pay_level") or 0)),
                    "score": sc,
                    "gift_diamonds": max(0, int(c.get("gift_diamonds") or 0)),
                    "gift_count": max(0, int(c.get("gift_count") or 0)),
                    "gifts": dict(c.get("gifts") or {}) if isinstance(c.get("gifts"), dict) else {},
                    "source": source,
                }
                bucket[ckey] = cur
            else:
                if nick and (not cur["contributor_name"] or cur["contributor_name"].startswith("观众#")):
                    cur["contributor_name"] = nick
                if cuid and not cur["contributor_uid"]:
                    cur["contributor_uid"] = cuid
                if c.get("display_id") and not cur["display_id"]:
                    cur["display_id"] = str(c["display_id"])
                cur["pay_level"] = max(cur["pay_level"], int(c.get("pay_level") or 0))
                cur["score"] = max(cur["score"], sc)
                if cur["source"] != source:
                    cur["source"] = "merged"
        ranked = sorted(bucket.values(), key=lambda x: (-max(x["score"], x["gift_diamonds"]), -x["gift_diamonds"]))
        entry["top_contributors"] = [
            {
                "user_id": x["contributor_uid"],
                "nickname": x["contributor_name"],
                "pay_level": x["pay_level"],
                "score": max(x["score"], x["gift_diamonds"]),
                "gift_diamonds": x["gift_diamonds"],
                "gift_count": x["gift_count"],
            }
            for x in ranked[:15]
        ]

    def _collect_flat_contributors(self, rec: dict[str, Any]) -> list[dict[str, Any]]:
        cmap = rec.get("contributors_map") or {}
        if not cmap:
            return []
        pmap = rec.get("participants_map") or {}
        out: list[dict[str, Any]] = []
        for auid, bucket in cmap.items():
            p = pmap.get(auid) or {}
            aname = p.get("nickname") or (rec.get("anchor_name") if auid == rec.get("anchor_id") else "")
            tside = p.get("team_side") or ("self" if (p.get("is_self") or auid == rec.get("anchor_id") or auid == self._self_anchor_id) else "opp")
            for c in bucket.values():
                out.append({
                    "anchor_uid": auid,
                    "anchor_name": aname,
                    "team_side": tside,
                    "contributor_key": c["contributor_key"],
                    "contributor_uid": c["contributor_uid"],
                    "contributor_name": c["contributor_name"],
                    "display_id": c.get("display_id", ""),
                    "pay_level": c.get("pay_level", 0),
                    "score": max(int(c.get("score") or 0), int(c.get("gift_diamonds") or 0)),
                    "gift_diamonds": int(c.get("gift_diamonds") or 0),
                    "gift_count": int(c.get("gift_count") or 0),
                    "gifts": dict(c.get("gifts") or {}),
                    "source": c.get("source", "ws_gift"),
                })
        return out

    def ingest_room_gift(
        self,
        user_id: str,
        nickname: str,
        gift_name: str,
        delta_units: int,
        delta_diamonds: int,
        pay_level: int = 0,
        display_id: str = "",
        to_user_id: str = "",
    ) -> None:
        """
        Record exact per-viewer gift contributions for the active PK battle in this monitored room.
        Captures 100% of contributors (not just Top 3) along with exact gift breakdowns!
        """
        if delta_diamonds <= 0:
            return
        now = time.time()
        with self._lock:
            bid = self._active_battle_id
            if not bid:
                return
            rec = self._matches.get(bid)
            if not rec:
                return
            st = rec.get("status")
            if st == "finished":
                return
            if st == "punish" and (now - float(rec.get("ended_at_ts") or now)) > 2.5:
                return

            pmap = rec["participants_map"]
            target_entry = None
            to_uid_s = str(to_user_id or "").strip()
            if to_uid_s and to_uid_s in pmap:
                target_entry = pmap[to_uid_s]
            else:
                target_entry = next((p for p in pmap.values() if p.get("is_self")), None)
            if target_entry is None:
                auid = self._self_anchor_id or rec.get("anchor_id") or self._self_room_id or "self"
                target_entry = self._canonical_participant(rec, auid)
                target_entry["is_self"] = True
                target_entry["team_side"] = "self"
                if _valid_name(self._self_anchor_name) and not _valid_name(target_entry.get("nickname", "")):
                    target_entry["nickname"] = self._self_anchor_name

            auid = str(target_entry.get("uid") or self._self_anchor_id or "self")
            cmap = rec.setdefault("contributors_map", {})
            bucket = cmap.setdefault(auid, {})

            cuid = str(user_id or "").strip()
            nick = _clean_name(nickname) or (f"观众#{cuid[-4:]}" if cuid else "匿名观众")
            ckey = cuid or f"name:{nick}"
            if cuid and f"name:{nick}" in bucket and ckey not in bucket:
                bucket[ckey] = bucket.pop(f"name:{nick}")
                bucket[ckey]["contributor_key"] = ckey

            cur = bucket.get(ckey)
            if cur is None:
                cur = {
                    "contributor_key": ckey,
                    "contributor_uid": cuid,
                    "contributor_name": nick,
                    "display_id": str(display_id or ""),
                    "pay_level": max(0, int(pay_level or 0)),
                    "score": 0,
                    "gift_diamonds": 0,
                    "gift_count": 0,
                    "gifts": {},
                    "source": "ws_gift",
                }
                bucket[ckey] = cur
            else:
                if nick and (not cur["contributor_name"] or cur["contributor_name"].startswith("观众#")):
                    cur["contributor_name"] = nick
                if display_id and not cur["display_id"]:
                    cur["display_id"] = str(display_id)
                cur["pay_level"] = max(cur["pay_level"], int(pay_level or 0))
                if cur["source"] == "pk_army":
                    cur["source"] = "merged"

            cur["gift_diamonds"] += int(delta_diamonds)
            cur["gift_count"] += max(1, int(delta_units or 1))
            cur["score"] = max(cur["score"], cur["gift_diamonds"])
            gname = str(gift_name or "礼物").strip()[:32]
            if gname:
                cur["gifts"][gname] = int(cur["gifts"].get(gname, 0)) + max(1, int(delta_units or 1))

            ranked = sorted(bucket.values(), key=lambda x: (-max(x["score"], x["gift_diamonds"]), -x["gift_diamonds"]))
            target_entry["top_contributors"] = [
                {
                    "user_id": x["contributor_uid"],
                    "nickname": x["contributor_name"],
                    "pay_level": x["pay_level"],
                    "score": max(x["score"], x["gift_diamonds"]),
                    "gift_diamonds": x["gift_diamonds"],
                    "gift_count": x["gift_count"],
                }
                for x in ranked[:15]
            ]
            rec["_dirty_db"] = True
            self._persist_match(rec, force=False)

    def get_live_battle_detail(self, battle_id: str) -> dict[str, Any] | None:
        """Return live in-memory contributor detail for an active/recent battle."""
        with self._lock:
            rec = self._matches.get(str(battle_id or "").strip())
            if not rec or not rec.get("contributors_map"):
                return None
            pub = self._serialize_match(rec, match_no=1, now=time.time())
            flat = self._collect_flat_contributors(rec)
        ss = int(pub.get("self_score") or 0)
        os_ = int(pub.get("opponent_score") or 0)
        self_list: list[dict[str, Any]] = []
        opp_list: list[dict[str, Any]] = []
        for c in flat:
            side = "opp" if c["team_side"] == "opp" else "self"
            sc = max(int(c["score"]), int(c["gift_diamonds"]))
            denom = ss if side == "self" else os_
            gifts_d = c.get("gifts") or {}
            gifts_txt = " · ".join(
                f"{k}×{v}" for k, v in sorted(gifts_d.items(), key=lambda x: -int(x[1]))[:5]
            )
            item = {
                "anchor_uid": c["anchor_uid"],
                "anchor_name": c["anchor_name"],
                "team_side": side,
                "contributor_uid": c["contributor_uid"],
                "nickname": c["contributor_name"],
                "display_id": c["display_id"],
                "pay_level": c["pay_level"],
                "score": sc,
                "gift_diamonds": c["gift_diamonds"],
                "gift_count": c["gift_count"],
                "gifts": gifts_d,
                "gifts_text": gifts_txt,
                "share_pct": round((sc / denom) * 100.0, 1) if denom > 0 else 0.0,
                "est_rmb": round(sc / 10.0, 1),
                "source": c["source"],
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
        return {
            "battle": pub,
            "self_contributors": self_list,
            "opp_contributors": opp_list,
            "total_contributors": len(self_list) + len(opp_list),
            "self_recorded_sum": sum(x["score"] for x in self_list),
            "opp_recorded_sum": sum(x["score"] for x in opp_list),
        }

    def _persist_match(self, rec: dict[str, Any], force: bool = False) -> None:
        if not self._db or self._user_id is None:
            return
        bid = rec["battle_id"]
        now = time.time()
        last = self._last_db_sync.get(bid, 0.0)
        if not force and (now - last) < self.DB_SYNC_INTERVAL_SEC:
            rec["_dirty_db"] = True
            return
        self._last_db_sync[bid] = now
        rec["_dirty_db"] = False
        try:
            pub = self._serialize_match(rec, match_no=1, now=now)
            row_id = self._db.upsert_pk_battle(self._user_id, self.live_id, pub)
            if row_id and not rec.get("id"):
                rec["id"] = int(row_id)
            flat_contribs = self._collect_flat_contributors(rec)
            if flat_contribs and hasattr(self._db, "upsert_pk_contributors"):
                self._db.upsert_pk_contributors(self._user_id, self.live_id, bid, flat_contribs)
        except Exception:
            pass

    def _emit_pk_notice(self, content: str, meta: dict[str, Any] | None = None) -> None:
        """Queue notice while under self._lock; dispatched strictly after releasing self._lock."""
        if self._on_pk_event:
            self._pending_notices.append((content, dict(meta or {})))

    def _flush_callbacks(self) -> None:
        """Dispatch queued external callbacks strictly WITHOUT holding self._lock (prevents AB-BA deadlocks)."""
        with self._lock:
            notices = self._pending_notices
            self._pending_notices = []
            resolves = self._pending_resolves
            self._pending_resolves = []
            updated = self._pending_updated
            self._pending_updated = False
        if self._on_pk_event:
            for content, meta in notices:
                try:
                    self._on_pk_event(content, meta)
                except Exception:
                    pass
        if self._on_resolve_anchor:
            for uid in resolves:
                try:
                    self._on_resolve_anchor(uid)
                except Exception:
                    pass
        if updated and self._on_pk_updated:
            try:
                self._on_pk_updated()
            except Exception:
                pass

    def _finalize_match_internal(self, rec: dict[str, Any], ended_ts: float | None = None, announce: bool = True) -> None:
        now = ended_ts or time.time()
        rec["status"] = "finished"
        if rec["ended_at_ts"] <= 0:
            rec["ended_at_ts"] = now
        if rec["duration_sec"] <= 0 and rec["started_at_ts"] > 0:
            rec["duration_sec"] = max(1, int(rec["ended_at_ts"] - rec["started_at_ts"]))
        self._recompute_match(rec)
        if self._active_battle_id == rec["battle_id"]:
            self._active_battle_id = ""
        self._persist_match(rec, force=True)
        if announce and not rec.get("_announced_finish"):
            rec["_announced_finish"] = True
            res_cn = {"win": "🏆 胜出", "lose": "落败", "draw": "平局"}.get(rec["result"], "已结束")
            self._emit_pk_notice(
                f"🏁 PK 结束（{res_cn}）：{rec['anchor_name']} {rec['self_score']:,} vs {rec['opponent_name']} {rec['opponent_score']:,}",
                meta={
                    "battle_id": rec["battle_id"],
                    "phase": "finish",
                    "self_score": rec["self_score"],
                    "opponent_score": rec["opponent_score"],
                    "opponent_name": rec["opponent_name"],
                    "result": rec["result"],
                },
            )

    # ---------- Public Ingestion Hooks ----------

    def ingest_battle_start(
        self,
        battle_id: str,
        channel_id: str = "",
        start_time_ms: int = 0,
        duration_sec: int = 0,
        theme: str = "",
        participants: list[dict[str, Any]] | None = None,
        finished: bool = False,
        mode_hint: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            for p in (participants or []):
                if self._register_anchor_locked(
                    uid=str(p.get("uid") or ""),
                    nickname=str(p.get("nickname") or ""),
                    open_id=str(p.get("open_id") or ""),
                    room_id=str(p.get("room_id") or ""),
                ):
                    self._pending_updated = True
            rec, is_new = self._get_or_create_match(
                battle_id=battle_id,
                channel_id=channel_id,
                start_time_ms=start_time_ms,
                duration_sec=duration_sec,
                theme=theme,
                mode_hint=mode_hint,
            )
            for p in (participants or []):
                raw_uid = str(p.get("uid") or "").strip()
                oid = str(p.get("open_id") or "").strip()
                rid = str(p.get("room_id") or "").strip()
                if not (raw_uid or oid or rid):
                    continue
                entry = self._canonical_participant(rec, raw_uid, oid, rid)
                nick = _clean_name(p.get("nickname") or "")
                if _valid_name(nick):
                    entry["nickname"] = nick
                if p.get("team_id"):
                    entry["team_id"] = int(p["team_id"])
                if p.get("pk_result"):
                    entry["pk_result"] = int(p["pk_result"])
                if p.get("score") and int(p["score"]) > entry["score"]:
                    entry["score"] = int(p["score"])
                if p.get("team_score") and int(p["team_score"]) > entry["team_score"]:
                    entry["team_score"] = int(p["team_score"])
            self._recompute_match(rec)
            if finished:
                self._finalize_match_internal(rec, announce=True)
            else:
                self._persist_match(rec, force=True)
                if not rec.get("_announced_start"):
                    rec["_announced_start"] = True
                    dur_hint = f" · 时长 {rec['duration_sec'] // 60}分{rec['duration_sec'] % 60:02d}秒" if rec["duration_sec"] > 0 else ""
                    theme_hint = f" · {rec['theme']}" if rec["theme"] else ""
                    self._emit_pk_notice(
                        f"⚔ PK 开始（{rec['mode_label']}）：{rec['anchor_name']} vs {rec['opponent_name']}{dur_hint}{theme_hint}",
                        meta={"battle_id": rec["battle_id"], "phase": "start", "opponent_name": rec["opponent_name"]},
                    )
            snap = self.snapshot()
        self._flush_callbacks()
        return snap

    def ingest_scores(
        self,
        scores: list[dict[str, Any]],
        battle_id: str = "",
        channel_id: str = "",
        start_time_ms: int = 0,
        duration_sec: int = 0,
        theme: str = "",
        mode_hint: str = "",
        authoritative: bool = True,
        finished: bool = False,
    ) -> dict[str, Any] | None:
        if not scores:
            return None
        with self._lock:
            rec, is_new = self._get_or_create_match(
                battle_id=battle_id,
                channel_id=channel_id,
                start_time_ms=start_time_ms,
                duration_sec=duration_sec,
                theme=theme,
                mode_hint=mode_hint,
            )
            # If this battle was already finished and a non-authoritative late packet arrives, skip reopening
            if rec["status"] == "finished" and not finished and not is_new:
                return None

            prev_pair = (rec["self_score"], rec["opponent_score"], rec["opponent_name"])
            for s in scores:
                raw_uid = str(s.get("uid") or "").strip()
                oid = str(s.get("open_id") or "").strip()
                rid = str(s.get("room_id") or "").strip()
                nick = _clean_name(s.get("nickname") or "")
                if _valid_name(nick):
                    if self._register_anchor_locked(uid=raw_uid, nickname=nick, open_id=oid, room_id=rid):
                        self._pending_updated = True
                if not (raw_uid or oid or rid):
                    continue
                entry = self._canonical_participant(rec, raw_uid, oid, rid)
                if _valid_name(nick):
                    entry["nickname"] = nick
                if s.get("team_id"):
                    entry["team_id"] = int(s["team_id"])
                if s.get("team_rank"):
                    entry["team_rank"] = int(s["team_rank"])
                if s.get("battle_rank"):
                    entry["battle_rank"] = int(s["battle_rank"])
                if s.get("pk_result"):
                    entry["pk_result"] = int(s["pk_result"])
                if s.get("contribute_count"):
                    entry["contribute_count"] = max(entry["contribute_count"], int(s["contribute_count"]))
                sc_val = max(0, int(s.get("score") or 0))
                tsc_val = max(0, int(s.get("team_score") or 0))
                if authoritative:
                    if sc_val > 0 or entry["score"] == 0:
                        entry["score"] = max(entry["score"], sc_val) if not finished else sc_val
                    if tsc_val > 0:
                        entry["team_score"] = max(entry["team_score"], tsc_val) if not finished else tsc_val
                else:
                    # Fallback floor from armies/contributors sum
                    if sc_val > entry["score"]:
                        entry["score"] = sc_val
                if s.get("top_contributors"):
                    self._merge_contributors_into_entry(rec, entry, list(s["top_contributors"]), source="pk_army")

            self._recompute_match(rec)
            if finished:
                self._finalize_match_internal(rec, announce=True)
            else:
                if not rec.get("_announced_start") and (rec["self_score"] > 0 or rec["opponent_score"] > 0 or _valid_name(rec["opponent_name"])):
                    rec["_announced_start"] = True
                    self._emit_pk_notice(
                        f"⚔ PK 进行中（{rec['mode_label']}）：{rec['anchor_name']} vs {rec['opponent_name']}",
                        meta={"battle_id": rec["battle_id"], "phase": "start", "opponent_name": rec["opponent_name"]},
                    )
                changed = (rec["self_score"], rec["opponent_score"], rec["opponent_name"]) != prev_pair
                first_nonzero = (prev_pair[0] == 0 and rec["self_score"] > 0) or (prev_pair[1] == 0 and rec["opponent_score"] > 0)
                if changed:
                    self._persist_match(rec, force=is_new or first_nonzero or prev_pair[2] != rec["opponent_name"])
            snap = self.snapshot()
        self._flush_callbacks()
        return snap

    def ingest_armies(
        self,
        armies_by_anchor: dict[str, list[dict[str, Any]]],
        battle_id: str = "",
        channel_id: str = "",
        start_time_ms: int = 0,
        duration_sec: int = 0,
        theme: str = "",
        finished: bool = False,
    ) -> dict[str, Any] | None:
        if not armies_by_anchor:
            return None
        score_items: list[dict[str, Any]] = []
        for aid, contribs in armies_by_anchor.items():
            if not aid:
                continue
            top_list = [
                {
                    "user_id": str(c.get("user_id") or c.get("uid") or ""),
                    "open_id": str(c.get("open_id") or ""),
                    "nickname": _clean_name(c.get("nickname") or ""),
                    "pay_level": int(c.get("pay_level") or 0),
                    "score": max(0, int(c.get("score") or 0)),
                }
                for c in (contribs or [])
                if _clean_name(c.get("nickname") or "") or str(c.get("user_id") or "")
            ]
            top_list.sort(key=lambda x: -x["score"])
            armies_sum = sum(x["score"] for x in top_list)
            score_items.append({
                "uid": str(aid),
                "score": armies_sum,
                "top_contributors": top_list[:30],
            })
        return self.ingest_scores(
            scores=score_items,
            battle_id=battle_id,
            channel_id=channel_id,
            start_time_ms=start_time_ms,
            duration_sec=duration_sec,
            theme=theme,
            authoritative=False,
            finished=finished,
        )

    def ingest_punish(
        self,
        battle_id: str = "",
        channel_id: str = "",
        punish_duration: int = 0,
        mvp_name: str = "",
    ) -> None:
        with self._lock:
            bid = str(battle_id or "").strip()
            if bid in ("0", "None", ""):
                bid = self._active_battle_id
            rec = self._matches.get(bid)
            if not rec or rec["status"] == "finished":
                return
            if rec["status"] == "active":
                rec["status"] = "punish"
                rec["ended_at_ts"] = time.time()
                rec["punish_duration_sec"] = max(0, int(punish_duration or 0))
                rec["last_update_ts"] = time.time()
                self._recompute_match(rec)
                self._persist_match(rec, force=True)
                mvp_hint = f" · 本场 MVP：{mvp_name}" if _valid_name(mvp_name) else ""
                res_cn = {"win": "胜", "lose": "负", "draw": "平"}.get(rec["result"], "结算")
                self._emit_pk_notice(
                    f"⏱ PK 计时结束进入惩罚（{res_cn}）：{rec['anchor_name']} {rec['self_score']:,} vs {rec['opponent_name']} {rec['opponent_score']:,}{mvp_hint}",
                    meta={"battle_id": rec["battle_id"], "phase": "punish"},
                )
        self._flush_callbacks()

    def ingest_finish(
        self,
        battle_id: str = "",
        channel_id: str = "",
        start_time_ms: int = 0,
        duration_sec: int = 0,
        theme: str = "",
        participants: list[dict[str, Any]] | None = None,
        scores: list[dict[str, Any]] | None = None,
        armies_by_anchor: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            for p in (participants or []):
                if self._register_anchor_locked(
                    uid=str(p.get("uid") or ""),
                    nickname=str(p.get("nickname") or ""),
                    open_id=str(p.get("open_id") or ""),
                    room_id=str(p.get("room_id") or ""),
                ):
                    self._pending_updated = True
            bid = str(battle_id or "").strip()
            if bid in ("0", "None", ""):
                bid = self._active_battle_id
            if not bid and not scores and not participants:
                return None
            rec, _ = self._get_or_create_match(
                battle_id=bid,
                channel_id=channel_id,
                start_time_ms=start_time_ms,
                duration_sec=duration_sec,
                theme=theme,
            )
            for p in (participants or []):
                raw_uid = str(p.get("uid") or "").strip()
                oid = str(p.get("open_id") or "").strip()
                rid = str(p.get("room_id") or "").strip()
                if not (raw_uid or oid or rid):
                    continue
                entry = self._canonical_participant(rec, raw_uid, oid, rid)
                nick = _clean_name(p.get("nickname") or "")
                if _valid_name(nick):
                    entry["nickname"] = nick
                if p.get("team_id"):
                    entry["team_id"] = int(p["team_id"])
                if p.get("pk_result"):
                    entry["pk_result"] = int(p["pk_result"])
            has_authoritative_finish_scores = any(
                int(x.get("score") or 0) > 0 or int(x.get("team_score") or 0) > 0
                for x in (scores or [])
            )
            for s in (scores or []):
                raw_uid = str(s.get("uid") or "").strip()
                oid = str(s.get("open_id") or "").strip()
                rid = str(s.get("room_id") or "").strip()
                if not (raw_uid or oid or rid):
                    continue
                entry = self._canonical_participant(rec, raw_uid, oid, rid)
                s_nick = _clean_name(s.get("nickname") or "")
                if _valid_name(s_nick):
                    entry["nickname"] = s_nick
                    if self._register_anchor_locked(uid=raw_uid, nickname=s_nick, open_id=oid, room_id=rid):
                        self._pending_updated = True
                if s.get("team_id"):
                    entry["team_id"] = int(s["team_id"])
                if s.get("team_rank"):
                    entry["team_rank"] = int(s["team_rank"])
                if s.get("battle_rank"):
                    entry["battle_rank"] = int(s["battle_rank"])
                if s.get("pk_result"):
                    entry["pk_result"] = int(s["pk_result"])
                sc_val = max(0, int(s.get("score") or 0))
                tsc_val = max(0, int(s.get("team_score") or 0))
                if has_authoritative_finish_scores:
                    # Trust final authoritative LinkMicBattleFinish scores directly (respects PK steal/deduction props)
                    entry["score"] = sc_val
                    if tsc_val > 0 or entry["team_score"] == 0:
                        entry["team_score"] = tsc_val
                else:
                    if sc_val > 0 or entry["score"] == 0:
                        entry["score"] = max(entry["score"], sc_val)
                    if tsc_val > 0:
                        entry["team_score"] = max(entry["team_score"], tsc_val)
                if s.get("top_contributors"):
                    self._merge_contributors_into_entry(rec, entry, list(s["top_contributors"]), source="pk_army")
            for aid_k, clist in (armies_by_anchor or {}).items():
                if not aid_k or not clist:
                    continue
                a_entry = self._canonical_participant(rec, str(aid_k))
                self._merge_contributors_into_entry(rec, a_entry, list(clist), source="pk_army")
            self._finalize_match_internal(rec, announce=True)
            snap = self.snapshot()
        self._flush_callbacks()
        return snap

    def check_timeouts(self, force_close: bool = False) -> None:
        now = time.time()
        with self._lock:
            if not self._active_battle_id:
                return
            rec = self._matches.get(self._active_battle_id)
            if not rec or rec["status"] == "finished":
                self._active_battle_id = ""
                return
            if force_close:
                self._finalize_match_internal(rec, ended_ts=now, announce=False)
                return
            if rec.get("_dirty_db"):
                self._persist_match(rec, force=False)
            idle_sec = now - float(rec.get("last_update_ts") or now)
            dur = int(rec.get("duration_sec") or 0)
            st = float(rec.get("started_at_ts") or now)
            if rec["status"] == "active":
                if dur > 0 and now > (st + dur + 35) and idle_sec > 20:
                    self._finalize_match_internal(rec, ended_ts=st + dur, announce=True)
                elif dur == 0 and idle_sec > 150:
                    self._finalize_match_internal(rec, ended_ts=float(rec["last_update_ts"]), announce=True)
            elif rec["status"] == "punish":
                p_dur = max(int(rec.get("punish_duration_sec") or 0), 120)
                if idle_sec > p_dur + 30:
                    self._finalize_match_internal(rec, ended_ts=float(rec["ended_at_ts"] or now), announce=False)
        self._flush_callbacks()

    def clear_history(self) -> int:
        with self._lock:
            active_rec = self._matches.get(self._active_battle_id) if self._active_battle_id else None
            self._matches.clear()
            self._match_order.clear()
            self._last_db_sync.clear()
            if active_rec and active_rec["status"] in ("active", "punish"):
                self._matches[active_rec["battle_id"]] = active_rec
                self._match_order.append(active_rec["battle_id"])
            else:
                self._active_battle_id = ""
        if self._db and self._user_id is not None:
            return self._db.clear_room_pk_battles(self._user_id, self.live_id)
        return 0

    # ---------- Snapshots ----------

    def _serialize_match(self, rec: dict[str, Any], match_no: int, now: float) -> dict[str, Any]:
        st_ts = float(rec.get("started_at_ts") or 0.0)
        en_ts = float(rec.get("ended_at_ts") or 0.0)
        dur = int(rec.get("duration_sec") or 0)
        status = str(rec.get("status") or "finished")
        elapsed = max(0, int((en_ts if en_ts > st_ts else now) - st_ts)) if st_ts > 0 else 0
        remaining = max(0, dur - elapsed) if (status == "active" and dur > 0) else 0
        ss = int(rec.get("self_score") or 0)
        os_ = int(rec.get("opponent_score") or 0)
        tot = ss + os_
        self_pct = round((ss / tot) * 100.0, 1) if tot > 0 else 50.0

        parts_list = []
        self_mvp = None
        opp_mvp = None
        self_team_names: list[str] = []
        for p in (rec.get("participants_map") or {}).values():
            top_c = list(p.get("top_contributors") or [])
            is_self_side = (p.get("team_side") == "self") or (not p.get("team_side") and bool(p.get("is_self", False)))
            if is_self_side and top_c and (self_mvp is None or top_c[0].get("score", 0) > self_mvp.get("score", 0)):
                self_mvp = top_c[0]
            elif not is_self_side and top_c and (opp_mvp is None or top_c[0].get("score", 0) > opp_mvp.get("score", 0)):
                opp_mvp = top_c[0]
            p_nick = p.get("nickname") or (f"主播#{str(p.get('uid', ''))[-4:]}" if p.get("uid") else "主播")
            if is_self_side:
                self_team_names.append(p_nick)
            parts_list.append({
                "uid": p.get("uid", ""),
                "open_id": p.get("open_id", ""),
                "room_id": p.get("room_id", ""),
                "nickname": p_nick,
                "display_id": p.get("display_id", ""),
                "team_id": int(p.get("team_id") or 0),
                "team_rank": int(p.get("team_rank") or 0),
                "battle_rank": int(p.get("battle_rank") or 0),
                "team_side": p.get("team_side") or ("self" if p.get("is_self") else "opp"),
                "pk_result": int(p.get("pk_result") or 0),
                "score": int(p.get("score") or 0),
                "team_score": int(p.get("team_score") or 0),
                "is_self": bool(p.get("is_self", False)),
                "top_contributors": top_c,
            })
        parts_list.sort(key=lambda x: (0 if x["is_self"] else (1 if x["team_side"] == "self" else 2), -x["score"]))
        opp_display_id = next((p["display_id"] for p in parts_list if p["team_side"] != "self" and p.get("display_id")), "")
        anchor_lbl = rec.get("anchor_name") or self._self_anchor_name
        teammates = [p["nickname"] for p in parts_list if p["team_side"] == "self" and not p["is_self"]]
        self_team_label = " + ".join([anchor_lbl] + teammates) if teammates else anchor_lbl

        cmap = rec.get("contributors_map") or {}
        if cmap:
            flat_c = self._collect_flat_contributors(rec)
            self_cs = sorted([x for x in flat_c if x["team_side"] == "self"], key=lambda x: -x["score"])
            opp_cs = sorted([x for x in flat_c if x["team_side"] == "opp"], key=lambda x: -x["score"])
            c_count = len(flat_c)
            top_self_c = [{"nickname": x["contributor_name"], "score": x["score"], "pay_level": x["pay_level"]} for x in self_cs[:3]]
            top_opp_c = [{"nickname": x["contributor_name"], "score": x["score"], "pay_level": x["pay_level"]} for x in opp_cs[:3]]
        else:
            c_count = int(rec.get("_db_contributor_count") or 0)
            top_self_c = list(rec.get("_db_top_self") or [])
            top_opp_c = list(rec.get("_db_top_opp") or [])

        return {
            "id": int(rec.get("id") or 0),
            "live_id": self.live_id,
            "match_no": match_no,
            "battle_id": rec["battle_id"],
            "channel_id": rec.get("channel_id", ""),
            "mode_label": rec.get("mode_label") or "1v1 PK",
            "theme": rec.get("theme") or "",
            "anchor_id": rec.get("anchor_id") or self._self_anchor_id,
            "anchor_name": anchor_lbl,
            "self_team_label": self_team_label,
            "contributor_count": c_count,
            "top_self_contributors": top_self_c,
            "top_opp_contributors": top_opp_c,
            "teammates": teammates,
            "opponent_id": rec.get("opponent_id") or "",
            "opponent_name": rec.get("opponent_name") or "等待识别对手",
            "opponent_display_id": opp_display_id,
            "self_score": ss,
            "opponent_score": os_,
            "diff": ss - os_,
            "self_pct": self_pct,
            "opponent_pct": round(100.0 - self_pct, 1),
            "status": status,
            "result": rec.get("result") or "live",
            "duration_sec": dur if dur > 0 else elapsed,
            "elapsed_sec": elapsed,
            "remaining_sec": remaining,
            "started_at_ts": st_ts,
            "ended_at_ts": en_ts,
            "started_at": datetime.fromtimestamp(st_ts, BJ_TZ).strftime("%Y-%m-%d %H:%M:%S") if st_ts > 0 else "",
            "started_at_short": datetime.fromtimestamp(st_ts, BJ_TZ).strftime("%m-%d %H:%M:%S") if st_ts > 0 else "",
            "ended_at": datetime.fromtimestamp(en_ts, BJ_TZ).strftime("%Y-%m-%d %H:%M:%S") if en_ts > 0 else "",
            "self_mvp": self_mvp,
            "opponent_mvp": opp_mvp,
            "participants": parts_list,
        }

    def compact_summary(self) -> dict[str, Any]:
        with self._lock:
            active_rec = self._matches.get(self._active_battle_id) if self._active_battle_id else None
            is_active = bool(active_rec and active_rec["status"] in ("active", "punish"))
            wins = sum(1 for r in self._matches.values() if r.get("status") == "finished" and r.get("result") == "win")
            losses = sum(1 for r in self._matches.values() if r.get("status") == "finished" and r.get("result") == "lose")
            draws = sum(1 for r in self._matches.values() if r.get("status") == "finished" and r.get("result") == "draw")
            return {
                "active": is_active,
                "status": active_rec["status"] if is_active else "idle",
                "opponent_name": active_rec["opponent_name"] if is_active else "",
                "self_score": int(active_rec["self_score"]) if is_active else 0,
                "opponent_score": int(active_rec["opponent_score"]) if is_active else 0,
                "total_matches": len(self._match_order),
                "wins": wins,
                "losses": losses,
                "draws": draws,
            }

    def snapshot(self) -> dict[str, Any]:
        self.check_timeouts(force_close=False)
        now = time.time()
        with self._lock:
            total = len(self._match_order)
            matches_out: list[dict[str, Any]] = []
            wins = losses = draws = 0
            for idx, bid in enumerate(self._match_order):
                rec = self._matches.get(bid)
                if not rec:
                    continue
                item = self._serialize_match(rec, match_no=total - idx, now=now)
                matches_out.append(item)
                if item["status"] == "finished":
                    if item["result"] == "win":
                        wins += 1
                    elif item["result"] == "lose":
                        losses += 1
                    else:
                        draws += 1

            active_item = None
            if self._active_battle_id:
                active_item = next((m for m in matches_out if m["battle_id"] == self._active_battle_id), None)

            return {
                "active": active_item,
                "is_pk_active": bool(active_item and active_item["status"] in ("active", "punish")),
                "matches": matches_out,
                "total_matches": total,
                "wins": wins,
                "losses": losses,
                "draws": draws,
            }
