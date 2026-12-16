# -*- coding: utf-8 -*-
"""
Mega-room accurate KPI, contributor ranklist, total soundwave (总音浪) inference,
comprehensive Fansclub breakdown (总人数 / 入团 / 升级 / 点亮 / 活跃团员),
gift diamond deduplication, and viewer trend time-series engine.
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any


def format_cn_number(value: int | float) -> str:
    n = float(value or 0)
    if n >= 100_000_000:
        return f"{n / 100_000_000:.2f}亿"
    if n >= 10_000:
        return f"{n / 10_000:.2f}万"
    return f"{int(round(n)):,}"


def parse_cn_score(raw: Any) -> int:
    """Parse numeric or Chinese-unit contribution strings like '12800', '1.2万', '3.5w'."""
    if raw is None:
        return 0
    if isinstance(raw, (int, float)):
        return max(0, int(round(raw)))
    s = str(raw).strip().replace(",", "").replace(" ", "")
    if not s:
        return 0
    m = re.search(r"(\d+(?:\.\d+)?)\s*([万wW亿])?", s)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2) or ""
    if unit in ("万", "w", "W"):
        val *= 10_000
    elif unit == "亿":
        val *= 100_000_000
    return max(0, int(round(val)))


_ANON_NAMES = {"", "系统", "匿名用户", "热心观众", "礼物播报"}


def is_real_douyin_name(name: str) -> bool:
    return str(name or "").strip() not in _ANON_NAMES


class StatsAggregator:
    """Thread-safe real-time telemetry, contributor leaderboard & fansclub breakdown engine."""

    MAX_TREND_POINTS = 180
    TREND_INTERVAL_SEC = 2.0

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._started_at: float | None = None
            self.current_viewers: int = 0
            self.current_viewers_str: str = "0"
            self.total_viewers: int = 0
            self.total_viewers_str: str = "0"
            self._initial_total_viewers: int = 0
            self.peak_viewers: int = 0

            self.total_likes: int = 0
            self._initial_total_likes: int = 0
            self._sampled_session_likes: int = 0

            self.chat_count: int = 0
            self.gift_count: int = 0
            self.gift_units: int = 0
            self.total_diamonds: int = 0
            self.member_count: int = 0
            self.social_count: int = 0

            # Comprehensive Fansclub metrics (fixes "粉丝团只显示点亮人数")
            self.fansclub_name: str = ""
            self.fansclub_total_members: int = 0      # From FansclubStatisticsMessage.fans_count
            self.fansclub_count: int = 0              # Total fansclub events observed
            self.fansclub_join_count: int = 0         # New members joined
            self.fansclub_upgrade_count: int = 0      # Members upgraded level
            self.fansclub_light_count: int = 0        # Members lighted / renewed badge
            self.fansclub_other_count: int = 0        # Ecom / other fansclub interactions
            self._active_fans_uids: set[str] = set()  # Distinct active fansclub members seen in session
            self._fansclub_joined_uids: set[str] = set()
            self._fansclub_lit_uids: set[str] = set()
            self._seen_fansclub_msg_ids: set[str] = set()
            self._seen_fansclub_msg_order: deque[str] = deque()

            # Sliding windows for rate calculation (capped for mega-room memory safety)
            self._chat_times: deque[float] = deque(maxlen=20000)
            self._event_times: deque[float] = deque(maxlen=20000)

            # Combo gift deduplication: (user_key, gift_id, group_id) -> (max_units, last_ts)
            self._gift_combos: dict[tuple[str, str, str], tuple[int, float]] = {}
            # Message-ID deduplication (prevents double counting on WS reconnect / persist replay)
            self._seen_gift_msg_ids: set[str] = set()
            self._seen_gift_msg_order: deque[str] = deque()

            # Distinct gift senders observed during this monitoring session
            self._session_gifter_keys: set[str] = set()
            self._session_paid_gifter_keys: set[str] = set()

            # Named real-time session gifters (ONLY real Douyin nicknames for leaderboard display)
            self._named_gifters: dict[str, dict[str, Any]] = {}

            # Official live room audience contributor ranklist (up to 200 real Douyin users)
            self._ranklist_entries: list[dict[str, Any]] = []
            self._ranklist_by_uid: dict[str, dict[str, Any]] = {}
            self._ranklist_music_wave: int = 0
            self._ranklist_total_count: int = 0
            self._ranklist_paid_count: int = 0
            self._ranklist_score_hidden: bool = False
            self._ranklist_updated_at: str = ""
            self._ranklist_has_rest: bool = False
            self._diamonds_at_last_rest: int = 0

            # Official room_fan_ticket_count reported inside GiftMessage / UpdateFanTicketMessage / SSR
            self._room_fan_ticket_count: int = 0
            self._diamonds_at_last_room_ft: int = 0

            # Viewer / danmu rate trend points
            self._trend: deque[dict[str, Any]] = deque(maxlen=self.MAX_TREND_POINTS)
            self._last_trend_ts: float = 0.0
            self._period_diamonds: int = 0

            # Mega-room health / accuracy metadata
            self.last_ws_frame_ts: float = 0.0
            self.last_rest_sync_ts: float = 0.0
            self.ws_reconnect_count: int = 0

    def mark_started(self) -> None:
        with self._lock:
            if self._started_at is None:
                self._started_at = time.time()

    def mark_ws_frame(self) -> None:
        with self._lock:
            self.last_ws_frame_ts = time.time()

    def _prune_windows(self, now: float) -> None:
        cutoff_60 = now - 60.0
        while self._chat_times and self._chat_times[0] < cutoff_60:
            self._chat_times.popleft()
        cutoff_5 = now - 5.0
        while self._event_times and self._event_times[0] < cutoff_5:
            self._event_times.popleft()

    def _record_event_tick(self, now: float) -> None:
        self._event_times.append(now)

    def note_active_fan(self, user_id: str, fans_level: int, club_name: str = "") -> None:
        """Track distinct active fansclub members observed in chat/gift/member/fansclub events."""
        if fans_level <= 0:
            return
        with self._lock:
            if club_name and not self.fansclub_name:
                self.fansclub_name = club_name
            if user_id and len(self._active_fans_uids) < 50000:
                self._active_fans_uids.add(str(user_id))

    def record_chat(self) -> None:
        now = time.time()
        with self._lock:
            self.chat_count += 1
            self._chat_times.append(now)
            self._record_event_tick(now)

    def update_room_fan_ticket(self, fan_ticket_total: int, force_update: bool = False) -> None:
        val = max(0, int(fan_ticket_total or 0))
        if val <= 0:
            return
        with self._lock:
            if val > self._room_fan_ticket_count or (force_update and val >= self._room_fan_ticket_count):
                self._room_fan_ticket_count = val
                self._diamonds_at_last_room_ft = self.total_diamonds

    def _prune_gift_combos(self, now: float) -> None:
        if len(self._gift_combos) <= 1500:
            return
        cutoff = now - 180.0
        stale = [k for k, (_, ts) in self._gift_combos.items() if ts < cutoff]
        for k in stale:
            self._gift_combos.pop(k, None)
        if len(self._gift_combos) > 4000:
            for old_k in list(self._gift_combos.keys())[:1000]:
                self._gift_combos.pop(old_k, None)

    def record_gift(
        self,
        user_id: str,
        nickname: str,
        gift_id: str,
        group_id: str,
        combo_count: int,
        diamond_unit: int,
        repeat_end: bool = False,
        pay_level: int = 0,
        fans_level: int = 0,
        allow_leaderboard: bool = True,
        group_count: int = 1,
        total_units: int = 0,
        msg_id: str = "",
        count_as_gifter: bool = True,
    ) -> dict[str, int | bool]:
        now = time.time()
        grp_cnt = max(1, int(group_count or 1))
        combo = max(1, int(combo_count or 1))
        # In Douyin GiftMessage, combo_count/repeat_count/total_count are already cumulative totals
        # across the combo (group_count is the latest batch size, NOT an outer multiplier).
        cumulative_units = max(1, int(total_units or 0), combo, grp_cnt)
        unit = max(0, int(diamond_unit or 0))
        clean_uid = str(user_id or "").strip()
        clean_nick = str(nickname or "").strip()
        clean_msg_id = str(msg_id or "").strip()

        with self._lock:
            # 1. Exact msg_id deduplication (prevents double counting on WS reconnect / replay)
            if clean_msg_id:
                if clean_msg_id in self._seen_gift_msg_ids:
                    return {
                        "delta_units": 0,
                        "delta_diamonds": 0,
                        "combo_units": cumulative_units,
                        "combo_diamonds": cumulative_units * unit,
                        "duplicate": True,
                    }
                self._seen_gift_msg_ids.add(clean_msg_id)
                self._seen_gift_msg_order.append(clean_msg_id)
                while len(self._seen_gift_msg_order) > 10000:
                    old_mid = self._seen_gift_msg_order.popleft()
                    self._seen_gift_msg_ids.discard(old_mid)

            self.gift_count += 1
            self._record_event_tick(now)

            # 2. Combo high-water-mark deduplication with 180s TTL (never pop immediately on repeat_end!)
            u_ident = clean_uid or clean_nick
            if group_id and str(group_id) != "0":
                key = (u_ident, str(gift_id), str(group_id))
                prev_units, _ = self._gift_combos.get(key, (0, 0.0))
                delta_units = max(0, cumulative_units - prev_units)
                new_max = max(prev_units, cumulative_units)
                self._gift_combos[key] = (new_max, now)
                self._prune_gift_combos(now)
            else:
                delta_units = cumulative_units

            delta_diamonds = delta_units * unit
            self.gift_units += delta_units
            self.total_diamonds += delta_diamonds
            self._period_diamonds += delta_diamonds

            # 3. Track distinct gift senders accurately (prefer user_id, fallback to real nickname)
            gifter_key = ""
            if count_as_gifter and (delta_units > 0 or delta_diamonds > 0):
                if clean_uid and not clean_uid.startswith("light_"):
                    gifter_key = f"uid:{clean_uid}"
                elif is_real_douyin_name(clean_nick):
                    gifter_key = f"nick:{clean_nick}"
                if gifter_key:
                    if len(self._session_gifter_keys) < 200000:
                        self._session_gifter_keys.add(gifter_key)
                    if delta_diamonds > 0 and len(self._session_paid_gifter_keys) < 200000:
                        self._session_paid_gifter_keys.add(gifter_key)

            if allow_leaderboard and is_real_douyin_name(clean_nick) and (delta_diamonds > 0 or delta_units > 0):
                u_key = clean_uid if (clean_uid and not clean_uid.startswith("light_")) else f"nick:{clean_nick}"
                entry = self._named_gifters.get(u_key)
                if entry is None:
                    entry = {
                        "user_id": clean_uid if not clean_uid.startswith("light_") else "",
                        "nickname": clean_nick,
                        "display_id": "",
                        "pay_level": int(pay_level or 0),
                        "fans_level": int(fans_level or 0),
                        "diamonds": 0,
                        "diamonds_at_rest": 0,
                        "gifts": 0,
                    }
                    self._named_gifters[u_key] = entry
                entry["nickname"] = clean_nick
                if pay_level:
                    entry["pay_level"] = int(pay_level)
                if fans_level:
                    entry["fans_level"] = int(fans_level)
                entry["diamonds"] += delta_diamonds
                entry["gifts"] += delta_units
                # Cap _named_gifters for multi-hour mega-rooms (distinct counts stay in _session_gifter_keys)
                if len(self._named_gifters) > 20000:
                    top_keys = sorted(
                        self._named_gifters.keys(),
                        key=lambda k: self._named_gifters[k].get("diamonds", 0),
                        reverse=True,
                    )[:12000]
                    self._named_gifters = {k: self._named_gifters[k] for k in top_keys}

            return {
                "delta_units": delta_units,
                "delta_diamonds": delta_diamonds,
                "combo_units": cumulative_units,
                "combo_diamonds": cumulative_units * unit,
                "duplicate": False,
            }

    def update_rest_ranklist(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
        if not isinstance(data, dict):
            return {"count": 0, "paid_count": 0, "sum": 0}

        raw_ranks = data.get("ranks") or []
        extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
        music_wave_val = max(
            parse_cn_score(data.get("music_wave")),
            parse_cn_score(data.get("total_score")),
            parse_cn_score(data.get("room_fan_ticket_count")),
            parse_cn_score(extra.get("music_wave")),
            parse_cn_score(extra.get("room_fan_ticket_count")),
        )
        total_cnt = int(data.get("total") or 0)

        parsed: list[dict[str, Any]] = []
        by_uid: dict[str, dict[str, Any]] = {}
        nonzero_count = 0

        for idx, item in enumerate(raw_ranks, 1):
            if not isinstance(item, dict):
                continue
            u = item.get("user") or {}
            nick = str(u.get("nickname") or "").replace("\u200b", "").strip()
            if not is_real_douyin_name(nick):
                continue
            uid = str(u.get("id_str") or u.get("id") or "")
            display_id = str(u.get("display_id") or u.get("short_id") or "")
            pay_lv = int((u.get("pay_grade") or {}).get("level") or 0)
            fans_lv = int(((u.get("fans_club") or {}).get("data") or {}).get("level") or 0)

            # Prefer exact integer score: exactly_score (when numeric) -> raw integer score -> score_description
            exact_val = parse_cn_score(item.get("exactly_score"))
            raw_score = int(item.get("score") or 0)
            desc_val = parse_cn_score(item.get("score_description"))
            score_val = max(exact_val, raw_score)
            if score_val <= 0:
                score_val = desc_val
            if score_val > 0:
                nonzero_count += 1

            entry = {
                "rank": int(item.get("rank") or idx),
                "user_id": uid,
                "nickname": nick,
                "display_id": display_id,
                "pay_level": pay_lv,
                "fans_level": fans_lv,
                "score": score_val,
                "score_desc": str(item.get("score_description") or item.get("exactly_score") or ""),
                "gap_desc": str(item.get("gap_description") or ""),
                "source": "ranklist",
            }
            parsed.append(entry)
            if uid:
                by_uid[uid] = entry

        with self._lock:
            self._ranklist_entries = parsed
            self._ranklist_by_uid = by_uid
            self._ranklist_has_rest = True
            self._ranklist_updated_at = datetime.now().strftime("%H:%M:%S")
            self._diamonds_at_last_rest = self.total_diamonds
            # Snapshot each known gifter's session diamonds at this exact REST baseline for zero-lag delta fusion
            for g in self._named_gifters.values():
                g["diamonds_at_rest"] = g["diamonds"]
            if music_wave_val > self._ranklist_music_wave:
                self._ranklist_music_wave = music_wave_val
            self._ranklist_total_count = total_cnt if total_cnt > 0 else len(parsed)
            self._ranklist_paid_count = nonzero_count
            self._ranklist_score_hidden = len(parsed) > 0 and nonzero_count == 0
            return {
                "count": len(parsed),
                "paid_count": nonzero_count,
                "sum": sum(e["score"] for e in parsed),
                "hidden": self._ranklist_score_hidden,
            }

    def update_ws_ranks(self, ws_ranks: list[dict[str, Any]]) -> None:
        if not ws_ranks:
            return
        scores = [int(r.get("score") or 0) for r in ws_ranks]
        placeholder_ones = len(scores) >= 3 and all(s == 1 for s in scores)

        cleaned: list[dict[str, Any]] = []
        for idx, r in enumerate(ws_ranks, 1):
            nick = str(r.get("nickname") or "").replace("\u200b", "").strip()
            if not is_real_douyin_name(nick):
                continue
            sc = 0 if placeholder_ones else max(0, int(r.get("score") or 0))
            cleaned.append({
                "rank": int(r.get("rank") or idx),
                "user_id": str(r.get("user_id") or ""),
                "nickname": nick,
                "display_id": str(r.get("display_id") or ""),
                "pay_level": int(r.get("pay_level") or 0),
                "fans_level": int(r.get("fans_level") or 0),
                "score": sc,
                "score_desc": "",
                "gap_desc": "",
                "source": "ws_rank",
            })

        if not cleaned:
            return

        with self._lock:
            if not self._ranklist_has_rest:
                self._ranklist_entries = cleaned
                self._ranklist_by_uid = {e["user_id"]: e for e in cleaned if e["user_id"]}
                self._ranklist_total_count = max(self._ranklist_total_count, len(cleaned))
                self._ranklist_updated_at = datetime.now().strftime("%H:%M:%S")
                if all(e["score"] == 0 for e in cleaned):
                    self._ranklist_score_hidden = True
            else:
                for e in cleaned:
                    uid = e["user_id"]
                    if uid and uid in self._ranklist_by_uid:
                        target = self._ranklist_by_uid[uid]
                        if e["score"] > target["score"]:
                            target["score"] = e["score"]
                            self._ranklist_score_hidden = False

    def _build_merged_contributors(self) -> tuple[list[dict[str, Any]], int, int, str, dict[str, int]]:
        merged: list[dict[str, Any]] = []
        by_uid: dict[str, dict[str, Any]] = {}
        by_nick: dict[str, dict[str, Any]] = {}
        paid_gifter_keys: set[str] = set(self._session_paid_gifter_keys)

        ranklist_paid_cnt = 0
        for e in self._ranklist_entries:
            # 严格只展示当场直播有实际音浪贡献的用户，过滤掉仅在线但 0 贡献的观众
            if int(e.get("score") or 0) <= 0:
                continue
            item = dict(e)
            item["session_diamonds"] = 0
            merged.append(item)
            if item["user_id"]:
                by_uid[item["user_id"]] = item
            by_nick[item["nickname"]] = item
            ranklist_paid_cnt += 1
            k = f"uid:{item['user_id']}" if item["user_id"] else f"nick:{item['nickname']}"
            paid_gifter_keys.add(k)

        for g in self._named_gifters.values():
            if int(g.get("diamonds") or 0) <= 0:
                continue
            uid = g["user_id"]
            nick = g["nickname"]
            target = (by_uid.get(uid) if uid else None) or by_nick.get(nick)
            if target is not None:
                target["session_diamonds"] = g["diamonds"]
                # Real-time delta since last REST ranklist sync (eliminates 10-15s lag without double-counting!)
                live_delta = max(0, g["diamonds"] - int(g.get("diamonds_at_rest") or 0))
                fused_score = max(int(target["score"] or 0) + live_delta, g["diamonds"])
                if fused_score > int(target["score"] or 0):
                    target["score"] = fused_score
                    target["source"] = "merged"
                if not target["pay_level"] and g["pay_level"]:
                    target["pay_level"] = g["pay_level"]
                if not target["fans_level"] and g["fans_level"]:
                    target["fans_level"] = g["fans_level"]
                if fused_score > 0:
                    k = f"uid:{uid}" if uid else f"nick:{nick}"
                    paid_gifter_keys.add(k)
            else:
                item = {
                    "rank": len(merged) + 1,
                    "user_id": uid,
                    "nickname": nick,
                    "display_id": g.get("display_id", ""),
                    "pay_level": g["pay_level"],
                    "fans_level": g["fans_level"],
                    "score": g["diamonds"],
                    "session_diamonds": g["diamonds"],
                    "score_desc": "",
                    "gap_desc": "",
                    "source": "live_gift",
                }
                merged.append(item)
                if uid:
                    by_uid[uid] = item
                by_nick[nick] = item
                k = f"uid:{uid}" if uid else f"nick:{nick}"
                paid_gifter_keys.add(k)

        has_any_score = any(x["score"] > 0 for x in merged)
        if has_any_score:
            merged.sort(key=lambda x: (-x["score"], x["rank"]))
        else:
            merged.sort(key=lambda x: x["rank"])

        ranklist_sum = sum(max(0, int(x["score"] or 0)) for x in merged)
        # Zero-lag official soundwave = authoritative total + exact live gift delta since that official update
        realtime_room_ft = (
            self._room_fan_ticket_count + max(0, self.total_diamonds - self._diamonds_at_last_room_ft)
            if self._room_fan_ticket_count > 0
            else 0
        )
        realtime_rank_wave = (
            self._ranklist_music_wave + max(0, self.total_diamonds - self._diamonds_at_last_rest)
            if self._ranklist_music_wave > 0
            else 0
        )
        inferred = max(
            realtime_room_ft,
            realtime_rank_wave,
            ranklist_sum,
            self.total_diamonds,
        )

        # Distinct gift sender counts (strictly excludes 0-score viewers on the online list!)
        session_gifters = len(self._session_gifter_keys)
        session_paid_gifters = len(self._session_paid_gifter_keys)
        total_gifters = max(len(paid_gifter_keys), session_gifters)

        if realtime_room_ft > 0 and realtime_room_ft >= max(ranklist_sum, realtime_rank_wave):
            source_label = "当场官方音浪 + 实时增量精准校准"
        elif realtime_rank_wave > 0 and realtime_rank_wave >= ranklist_sum:
            source_label = "当场贡献榜音浪 + 实时增量校准"
        elif ranklist_sum > 0 and not self._ranklist_score_hidden:
            source_label = f"当场直播 {len(paid_gifter_keys)} 位贡献用户（仅统计本场）"
        elif self.total_diamonds > 0:
            source_label = f"当场直播监听 {session_paid_gifters or session_gifters} 人实时送礼贡献"
        elif self._ranklist_score_hidden:
            source_label = "当场暂无实时送礼（配置登录 Cookie 可同步本场开播前贡献分）"
        else:
            source_label = "当场直播暂未产生送礼贡献"

        denom = max(1, ranklist_sum or inferred)
        for idx, item in enumerate(merged, 1):
            item["display_rank"] = idx
            sc = int(item["score"] or 0)
            item["score_str"] = f"{sc:,}" if sc > 0 else ("隐藏" if self._ranklist_score_hidden else "0")
            item["share_pct"] = round((sc / denom) * 100.0, 1) if sc > 0 else 0.0

        gifter_metrics = {
            "gifter_count": total_gifters,
            "paid_gifter_count": len(paid_gifter_keys),
            "session_gifter_count": session_gifters,
            "session_paid_gifter_count": session_paid_gifters,
            "ranklist_paid_count": ranklist_paid_cnt,
            "realtime_room_ft": realtime_room_ft,
        }
        return merged, ranklist_sum, inferred, source_label, gifter_metrics

    def get_full_ranklist(self) -> dict[str, Any]:
        with self._lock:
            merged, ranklist_sum, inferred, source_label, gm = self._build_merged_contributors()
            return {
                "items": merged[:500],
                "count": len(merged),
                "gifter_count": gm["gifter_count"],
                "paid_gifter_count": gm["paid_gifter_count"],
                "session_gifter_count": gm["session_gifter_count"],
                "session_paid_gifter_count": gm["session_paid_gifter_count"],
                "ranklist_paid_count": gm["ranklist_paid_count"],
                "ranklist_soundwave_sum": ranklist_sum,
                "ranklist_soundwave_sum_str": format_cn_number(ranklist_sum),
                "inferred_total_soundwave": inferred,
                "inferred_total_soundwave_str": format_cn_number(inferred),
                "inferred_rmb": round(inferred / 10.0, 1),
                "inferred_rmb_str": f"¥{inferred / 10.0:,.1f}",
                "score_hidden": self._ranklist_score_hidden,
                "source_label": source_label,
                "updated_at": self._ranklist_updated_at,
                "session_diamonds": self.total_diamonds,
                "session_diamonds_str": format_cn_number(self.total_diamonds),
                "room_fan_ticket": gm["realtime_room_ft"] or self._room_fan_ticket_count,
            }

    def record_like(self, delta: int, total: int = 0) -> None:
        now = time.time()
        d = max(1, int(delta or 1))
        t = max(0, int(total or 0))
        with self._lock:
            self._sampled_session_likes += d
            if t > 0:
                if self._initial_total_likes == 0:
                    self._initial_total_likes = max(0, t - d)
                if t > self.total_likes:
                    self.total_likes = t
            else:
                self.total_likes += d
            self._record_event_tick(now)

    def seed_initial_likes(self, total_likes: int) -> None:
        t = max(0, int(total_likes or 0))
        if t <= 0:
            return
        with self._lock:
            if self._initial_total_likes == 0:
                self._initial_total_likes = t
            if t > self.total_likes:
                self.total_likes = t

    def record_member(self) -> None:
        now = time.time()
        with self._lock:
            self.member_count += 1
            self._record_event_tick(now)

    def record_fansclub(
        self,
        sub_type: str = "other",
        user_id: str = "",
        fans_level: int = 0,
        club_name: str = "",
        msg_id: str = "",
    ) -> bool:
        """Record detailed fansclub event categorized into join / upgrade / light / other.
        Returns True if recorded as a fresh event, False if deduplicated.
        """
        now = time.time()
        mid = str(msg_id or "").strip()
        uid = str(user_id or "").strip()
        with self._lock:
            if mid:
                if mid in self._seen_fansclub_msg_ids:
                    return False
                self._seen_fansclub_msg_ids.add(mid)
                self._seen_fansclub_msg_order.append(mid)
                while len(self._seen_fansclub_msg_order) > 10000:
                    self._seen_fansclub_msg_ids.discard(self._seen_fansclub_msg_order.popleft())
            if sub_type == "join":
                if uid and uid in self._fansclub_joined_uids:
                    return False
                if uid and len(self._fansclub_joined_uids) < 100000:
                    self._fansclub_joined_uids.add(uid)
                self.fansclub_join_count += 1
            elif sub_type == "upgrade":
                self.fansclub_upgrade_count += 1
            elif sub_type == "light":
                if uid and uid in self._fansclub_lit_uids:
                    return False
                if uid and len(self._fansclub_lit_uids) < 100000:
                    self._fansclub_lit_uids.add(uid)
                self.fansclub_light_count += 1
            else:
                self.fansclub_other_count += 1
            self.fansclub_count += 1
            if club_name and not self.fansclub_name:
                self.fansclub_name = club_name
            if uid and len(self._active_fans_uids) < 50000:
                self._active_fans_uids.add(uid)
            self._record_event_tick(now)
            return True

    def update_fansclub_statistics(self, fans_count: int, name: str = "") -> None:
        """Ingest authoritative FansclubStatisticsMessage (total fansclub member count & club name)."""
        cnt = max(0, int(fans_count or 0))
        with self._lock:
            if name:
                self.fansclub_name = name
            if cnt > 0:
                self.fansclub_total_members = cnt

    def record_social(self) -> None:
        now = time.time()
        with self._lock:
            self.social_count += 1
            self._record_event_tick(now)

    def record_viewer_stats(
        self,
        current: int | None = None,
        current_str: str = "",
        total: int | None = None,
        total_str: str = "",
        from_rest: bool = False,
    ) -> None:
        """
        Update authoritative online & cumulative viewer telemetry.
        For 2M+ mega-rooms: never accept unverified sampled MemberMessage.member_count here;
        always track accurate session delta = total_viewers - initial_total_viewers.
        """
        now = time.time()
        with self._lock:
            if from_rest:
                self.last_rest_sync_ts = now

            if current is not None and current >= 0:
                c_val = int(current)
                # Guard against sudden 10x single-frame glitch if we already have an established live baseline
                if self.current_viewers > 1000 and c_val == 0:
                    pass
                else:
                    self.current_viewers = c_val
                    self.current_viewers_str = f"{self.current_viewers:,}"
                    if self.current_viewers > self.peak_viewers:
                        self.peak_viewers = self.current_viewers
            elif current_str and self.current_viewers == 0:
                self.current_viewers_str = current_str

            if total is not None and total > 0:
                t_val = int(total)
                if self._initial_total_viewers == 0:
                    self._initial_total_viewers = t_val
                if t_val >= self.total_viewers:
                    self.total_viewers = t_val
                    self.total_viewers_str = format_cn_number(self.total_viewers)
            elif total_str and self.total_viewers == 0:
                self.total_viewers_str = total_str

            if self.current_viewers > 0:
                self._maybe_append_trend(now, force=False)

    def sample_trend_if_due(self, force: bool = False) -> None:
        now = time.time()
        with self._lock:
            self._prune_windows(now)
            if self.current_viewers > 0 or force:
                self._maybe_append_trend(now, force=force)

    def _maybe_append_trend(self, now: float, force: bool = False) -> None:
        if not force and (now - self._last_trend_ts) < self.TREND_INTERVAL_SEC:
            return
        self._last_trend_ts = now
        self._prune_windows(now)
        danmu_rate = self._calc_danmu_per_min(now)
        point = {
            "ts": int(now * 1000),
            "label": datetime.fromtimestamp(now).strftime("%H:%M:%S"),
            "viewers": self.current_viewers,
            "total_viewers": self.total_viewers,
            "danmu_rate": round(danmu_rate, 1),
            "diamonds": self._period_diamonds,
        }
        self._period_diamonds = 0
        self._trend.append(point)

    def _calc_danmu_per_min(self, now: float) -> float:
        count = len(self._chat_times)
        if count == 0:
            return 0.0
        if self._started_at is None:
            return float(count)
        elapsed = max(5.0, min(60.0, now - self._started_at))
        return (count / elapsed) * 60.0

    def _compute_accurate_session_likes(self) -> int:
        # In 2M+ mega-rooms WS LikeMessage is sampled; authoritative delta = total_likes - initial_total_likes
        authoritative_delta = (
            max(0, self.total_likes - self._initial_total_likes)
            if self._initial_total_likes > 0
            else 0
        )
        return max(authoritative_delta, self._sampled_session_likes)

    def _compute_accurate_session_views(self) -> int:
        # In 2M+ mega-rooms WS MemberMessage is heavily sampled (~1%); real entered count = total_user delta
        authoritative_delta = (
            max(0, self.total_viewers - self._initial_total_viewers)
            if self._initial_total_viewers > 0
            else 0
        )
        return max(authoritative_delta, self.member_count)

    def compact_summary(self) -> dict[str, Any]:
        """Lightweight summary for background rooms in multi-room tab bar / overview."""
        now = time.time()
        with self._lock:
            self._prune_windows(now)
            _, _, inferred, _, gm = self._build_merged_contributors()
            return {
                "current_viewers": self.current_viewers,
                "current_viewers_str": self.current_viewers_str or format_cn_number(self.current_viewers),
                "total_viewers": self.total_viewers,
                "total_viewers_str": self.total_viewers_str or format_cn_number(self.total_viewers),
                "peak_viewers": self.peak_viewers,
                "inferred_total_soundwave": inferred,
                "inferred_total_soundwave_str": format_cn_number(inferred),
                "gifter_count": gm["gifter_count"],
                "session_gifter_count": gm["session_gifter_count"],
                "danmu_per_min": round(self._calc_danmu_per_min(now), 1),
                "total_likes_str": format_cn_number(self.total_likes),
                "fansclub_total_members": self.fansclub_total_members,
                "fansclub_count": self.fansclub_count,
                "uptime_sec": int(now - self._started_at) if self._started_at else 0,
            }

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._prune_windows(now)
            danmu_per_min = round(self._calc_danmu_per_min(now), 1)
            events_per_sec = round(len(self._event_times) / 5.0, 1)
            uptime_sec = int(now - self._started_at) if self._started_at else 0
            session_likes = self._compute_accurate_session_likes()
            session_views = self._compute_accurate_session_views()

            merged, ranklist_sum, inferred, source_label, gm = self._build_merged_contributors()

            return {
                "current_viewers": self.current_viewers,
                "current_viewers_str": self.current_viewers_str or format_cn_number(self.current_viewers),
                "total_viewers": self.total_viewers,
                "total_viewers_str": self.total_viewers_str or format_cn_number(self.total_viewers),
                "session_views_delta": session_views,
                "peak_viewers": self.peak_viewers,
                "peak_viewers_str": format_cn_number(self.peak_viewers),
                "total_likes": self.total_likes,
                "total_likes_str": format_cn_number(self.total_likes),
                "session_likes": session_likes,
                "chat_count": self.chat_count,
                "gift_count": self.gift_count,
                "gift_units": self.gift_units,
                "total_diamonds": self.total_diamonds,
                "total_diamonds_str": format_cn_number(self.total_diamonds),
                "gifter_count": gm["gifter_count"],
                "paid_gifter_count": gm["paid_gifter_count"],
                "session_gifter_count": gm["session_gifter_count"],
                "session_paid_gifter_count": gm["session_paid_gifter_count"],
                "ranklist_paid_count": gm["ranklist_paid_count"],
                "member_count": self.member_count,
                "social_count": self.social_count,
                # Detailed Fansclub telemetry (fixes "粉丝团只显示点亮人数")
                "fansclub_name": self.fansclub_name,
                "fansclub_total_members": self.fansclub_total_members,
                "fansclub_total_members_str": format_cn_number(self.fansclub_total_members) if self.fansclub_total_members > 0 else "",
                "fansclub_count": self.fansclub_count,
                "fansclub_join_count": self.fansclub_join_count,
                "fansclub_upgrade_count": self.fansclub_upgrade_count,
                "fansclub_light_count": self.fansclub_light_count,
                "fansclub_other_count": self.fansclub_other_count,
                "fansclub_active_seen": len(self._active_fans_uids),
                "danmu_per_min": danmu_per_min,
                "events_per_sec": events_per_sec,
                "uptime_sec": uptime_sec,
                # Contributor leaderboard & inferred total soundwave
                "top_gifters": merged[:30],
                "ranklist_count": len(merged),
                "ranklist_soundwave_sum": ranklist_sum,
                "ranklist_soundwave_sum_str": format_cn_number(ranklist_sum),
                "inferred_total_soundwave": inferred,
                "inferred_total_soundwave_str": format_cn_number(inferred),
                "inferred_rmb": round(inferred / 10.0, 1),
                "inferred_rmb_str": f"¥{inferred / 10.0:,.1f}",
                "room_fan_ticket": gm["realtime_room_ft"] or self._room_fan_ticket_count,
                "ranklist_score_hidden": self._ranklist_score_hidden,
                "ranklist_source_label": source_label,
                "ranklist_updated_at": self._ranklist_updated_at,
                "ws_reconnect_count": self.ws_reconnect_count,
                "trend": list(self._trend),
            }
