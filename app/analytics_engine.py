# -*- coding: utf-8 -*-
"""
Douyin Live Pulse — Deep Live Room Intelligence Engine (P0 + P1 + P2).

Covers:
- P0.1 Official Live Leaderboards (RanklistHourEntranceMessage: 带货榜/热销榜/小时榜/人气榜/团播榜)
- P0.2 Exact Anchor Follower Gain (RoomIntroMessage + SocialMessage) & Derived Business KPIs
       (Little's Law avg stay duration, interaction rate, follow rate, GPM, UV value)
- P0.3 WRDS Lucky Bag Full-Lifecycle Telemetry (LotteryInfoSyncData + LotteryDrawResultEventMessage)
- P1.1 Audience Portrait & KOL Radar (Gender, Pay Grade, Old-Fan vs New-Viewer, Client App,
       VIP/KOL arrivals >= 10k followers, plus polite background sec_uid sampler for Age/Region/AppleID)
- P1.2 Real-Time Barrage NLP (HotChatMessage, ChatLikeMessage, HighlightContainerSyncData,
       local Chinese hot-word frequency, pre-sale question clustering, purchase-intent & negative alerts)
- P1.3 Operational Rhythm Timeline Events (explain_switch, lottery, pk, rank_change, viewer_spike,
       gmv_burst, big_gift) linked directly to recording video offset_sec for FFmpeg highlight clipping
- P2.1 Group Live Member Scoreboard (GroupLiveMemberChangeMessage)
"""

from __future__ import annotations

import re
import threading
import time
from collections import Counter, deque
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

BJ_TZ = ZoneInfo("Asia/Shanghai")

# Official Douyin App ID labels observed on WebSocket frames
APP_ID_LABELS: dict[str, str] = {
    "1128": "抖音主站",
    "2329": "抖音极速版",
    "1112": "抖音火山版",
    "561124": "抖音精选/商城",
    "6383": "PC 网页端",
    "1129": "抖音Pad端",
}

# ISO-like store_region / province code map (e.g. "cn-sh" -> "上海")
STORE_REGION_MAP: dict[str, str] = {
    "cn-bj": "北京", "cn-sh": "上海", "cn-tj": "天津", "cn-cq": "重庆",
    "cn-gd": "广东", "cn-zj": "浙江", "cn-js": "江苏", "cn-sd": "山东",
    "cn-he": "河北", "cn-ha": "河南", "cn-sc": "四川", "cn-hb": "湖北",
    "cn-hn": "湖南", "cn-fj": "福建", "cn-ah": "安徽", "cn-ln": "辽宁",
    "cn-sx": "山西", "cn-sn": "陕西", "cn-jx": "江西", "cn-gx": "广西",
    "cn-yn": "云南", "cn-gz": "贵州", "cn-hl": "黑龙江", "cn-jl": "吉林",
    "cn-nm": "内蒙古", "cn-xj": "新疆", "cn-gs": "甘肃", "cn-hi": "海南",
    "cn-nx": "宁夏", "cn-qh": "青海", "cn-xz": "西藏", "cn-hk": "香港",
    "cn-mo": "澳门", "cn-tw": "台湾",
}

PROVINCE_NAMES = (
    "北京", "上海", "天津", "重庆", "广东", "浙江", "江苏", "山东", "河北", "河南",
    "四川", "湖北", "湖南", "福建", "安徽", "辽宁", "山西", "陕西", "江西", "广西",
    "云南", "贵州", "黑龙江", "吉林", "内蒙古", "新疆", "甘肃", "海南", "宁夏", "青海",
    "西藏", "香港", "澳门", "台湾",
)

# Stopwords & noise tokens to exclude from live barrage word clouds
CN_STOPWORDS = {
    "的", "了", "吗", "呢", "啊", "吧", "呀", "哈", "哈哈", "哈哈哈", "哈哈哈哈",
    "什么", "怎么", "这个", "那个", "一个", "不是", "没有", "可以", "真的", "就是",
    "还是", "这么", "那么", "一下", "一点", "已经", "现在", "知道", "觉得", "时候",
    "大家", "我们", "你们", "他们", "自己", "老师", "主播", "宝宝", "姐妹", "家人",
    "直播", "直播间", "来了", "来看", "看看", "谢谢", "感谢", "喜欢", "支持", "加油",
    "好的", "好听", "好看", "不错", "厉害", "牛逼", "可以的", "太好了", "欢迎",
    "666", "6666", "111", "222", "888", "999",
}

PRESALE_RULES: list[tuple[str, str, tuple[str, ...]]] = [
    ("price", "价格/优惠", ("多少钱", "什么价", "怎么卖", "几块", "便宜", "优惠券", "领券", "满减", "活动价", "立减", "包邮", "几折")),
    ("size", "尺码/规格", ("尺码", "多大", "几斤", "身高", "体重", "穿什么码", "大码", "偏大", "偏小", "尺寸", "规格", "几克", "几包", "几个装", "颜色")),
    ("shipping", "发货/物流", ("什么时候发", "几天到", "包邮", "哪发货", "什么快递", "现发", "预售", "运费险", "退换", "怎么退")),
    ("quality", "材质/成分", ("什么材质", "纯棉", "羊毛", "含什么", "配料", "成分", "保质期", "生产日期", "正品", "质保", "洗了", "起球", "掉色")),
    ("link", "求链接/库存", ("几号链接", "上链接", "没货了", "补库存", "抢不到", "加库存", "哪一个", "哪号", "讲解", "过一下")),
]

PURCHASE_INTENT_KWS = (
    "已拍", "拍了", "下单了", "已下单", "抢到了", "买好了", "买了", "回购", "复购",
    "拍两", "拍三", "冲了", "已入手", "拍完", "付款了", "刚拍",
)

NEGATIVE_ALERT_KWS = (
    "卡了", "好卡", "没声音", "听不见", "黑屏", "太贵", "贵了", "假货", "智商税",
    "退货", "退款", "差评", "不好吃", "不好用", "骗人", "不发货", "客服不回", "踩雷",
)

# Global cross-room cache for polite user profile lookups: sec_uid -> {ts, data}
_PROFILE_CACHE_LOCK = threading.RLock()
_PROFILE_CACHE: dict[str, dict[str, Any]] = {}


def normalize_region_name(raw_province: str = "", raw_city: str = "", raw_store_region: str = "", raw_ip: str = "") -> str:
    for val in (raw_ip, raw_province, raw_city):
        s = str(val or "").strip()
        if not s:
            continue
        s = re.sub(r"^IP属地[:：]?\s*", "", s).strip()
        s = s.replace("省", "").replace("市", "").replace("自治区", "").replace("壮族", "").replace("回族", "").replace("维吾尔", "").strip()
        if s and s not in ("中国", "未知", "暂未设置"):
            return s[:12]
    sr = str(raw_store_region or "").strip().lower()
    if sr in STORE_REGION_MAP:
        return STORE_REGION_MAP[sr]
    return ""


def age_bucket_label(age: int) -> str:
    if age <= 0 or age > 85:
        return ""
    if age < 18:
        return "18岁以下"
    if age <= 24:
        return "18-24岁"
    if age <= 30:
        return "25-30岁"
    if age <= 40:
        return "31-40岁"
    if age <= 50:
        return "41-50岁"
    return "50岁+"


def pay_grade_bucket(level: int) -> str:
    if level <= 0:
        return "Lv.0 (未消费)"
    if level <= 10:
        return "Lv.1-10 (轻度)"
    if level <= 20:
        return "Lv.11-20 (活跃)"
    if level <= 35:
        return "Lv.21-35 (中高消费)"
    return "Lv.36+ (高净值)"


def extract_cn_keywords(text: str) -> list[str]:
    """Fast, zero-dependency Chinese/alphanumeric keyword & phrase extractor for barrage analysis."""
    clean = re.sub(r"\[[^\]]{1,12}\]", " ", str(text or ""))  # strip [表情]
    clean = re.sub(r"https?://\S+", " ", clean)
    tokens: list[str] = []
    # 1. Domain priority terms
    for _, _, kws in PRESALE_RULES:
        for kw in kws:
            if kw in clean:
                tokens.append(kw)
    for kw in PURCHASE_INTENT_KWS:
        if kw in clean:
            tokens.append(kw)
    # 2. Extract short Chinese segments (2..6 chars) and 2-char bigrams for longer phrases
    for seg in re.findall(r"[\u4e00-\u9fff]{2,12}", clean):
        if 2 <= len(seg) <= 5:
            if seg not in CN_STOPWORDS:
                tokens.append(seg)
        else:
            # Slide 2-char and 3-char windows conservatively
            for i in range(0, min(len(seg) - 1, 8), 2):
                bg = seg[i:i + 2]
                if len(bg) == 2 and bg not in CN_STOPWORDS:
                    tokens.append(bg)
    # Deduplicate per message while preserving order
    seen: set[str] = set()
    out: list[str] = []
    for t in tokens:
        if t and t not in seen and t not in CN_STOPWORDS:
            seen.add(t)
            out.append(t)
    return out[:6]


def lookup_profile_cached(sec_uid: str, fetcher: Callable[[str], dict[str, Any] | None]) -> dict[str, Any] | None:
    su = str(sec_uid or "").strip()
    if not su:
        return None
    now = time.time()
    with _PROFILE_CACHE_LOCK:
        hit = _PROFILE_CACHE.get(su)
        if hit and (now - hit["ts"]) < 3600:
            return hit["data"]
    data = fetcher(su)
    with _PROFILE_CACHE_LOCK:
        if len(_PROFILE_CACHE) > 2000:
            # Trim oldest 400 entries
            oldest = sorted(_PROFILE_CACHE.keys(), key=lambda k: _PROFILE_CACHE[k]["ts"])[:400]
            for k in oldest:
                _PROFILE_CACHE.pop(k, None)
        _PROFILE_CACHE[su] = {"ts": now, "data": data}
    return data


class LiveAnalyticsEngine:
    """Thread-safe per-room P0+P1+P2 real-time intelligence engine."""

    MAX_SEEN_USERS = 12000
    MAX_SEEN_CHATTERS = 100000
    MAX_SEEN_KOLS = 10000
    MAX_SEEN_SOCIAL_MSGS = 10000
    MAX_SEEN_FOLLOW_UIDS = 100000
    MAX_WORD_COUNTS = 5000
    MAX_LOTTERIES_BY_ID = 200
    MAX_SAMPLE_QUEUE = 120
    MAX_PROFILES_PER_SESSION = 80
    MAX_TIMELINE_EVENTS = 200
    MAX_LOTTERY_HISTORY = 40

    def __init__(
        self,
        live_id: str,
        db: Any = None,
        user_id: int | None = None,
        on_system_event: Callable[[str, str, dict[str, Any]], None] | None = None,
        get_recording_offset: Callable[[], tuple[int | None, int]] | None = None,
    ) -> None:
        self.live_id = str(live_id).strip()
        self._db = db
        self._user_id = user_id
        self._on_system_event = on_system_event
        self._get_recording_offset = get_recording_offset
        self._lock = threading.RLock()
        self.reset()
        self._load_persisted()

    def reset(self, keep_persisted: bool = False) -> None:
        with self._lock:
            prev_lot_hist = list(self.lottery_history) if (keep_persisted and hasattr(self, "lottery_history")) else []
            prev_tline = list(self.timeline_events) if (keep_persisted and hasattr(self, "timeline_events")) else []
            self._start_ts = time.time()
            # P0.1 Official Ranklists
            self.rankings: dict[str, dict[str, Any]] = {}  # key -> {title, label, rank_num, bucket, ranklist_type, updated_at}
            self.best_rank_label: str = ""
            self._last_announced_ranks: dict[str, str] = {}

            # P0.2 Exact Anchor Followers & Little's Law Stay Duration Integral
            self.anchor_display_id: str = ""
            self.initial_followers: int = 0
            self.current_followers: int = 0
            self._follower_source: str = ""  # "" | "intro" (stale cache) | "live_counter" (reflow / SocialMessage)
            self._last_live_fc_ts: float = 0.0
            self._pending_follower_outlier: tuple[int, int] | None = None
            self.social_follow_events: int = 0
            self.social_share_events: int = 0
            self._initial_share_total: int = -1
            self._current_share_total: int = 0
            self._seen_social_msg_ids: set[str] = set()
            self._seen_social_msg_order: deque[str] = deque()
            self._seen_follow_uids: set[str] = set()
            self._last_viewer_sample_ts: float = 0.0
            self._last_viewer_val: int = 0
            self._viewer_seconds_integral: float = 0.0
            self._initial_total_viewers: int = -1
            self._peak_viewer_for_spike: int = 0
            self._last_spike_ts: float = 0.0
            self._last_gmv_milestone: float = 0.0
            self.double_like_users: int = 0

            # P0.3 WRDS Lucky Bag (福袋) Tracker
            self.active_lottery: dict[str, Any] | None = None
            self.lottery_history: deque[dict[str, Any]] = deque(prev_lot_hist, maxlen=self.MAX_LOTTERY_HISTORY)
            self._lotteries_by_id: dict[str, dict[str, Any]] = {}

            # P1.1 Audience Portrait & KOL Radar
            self._seen_users: set[str] = set()
            self._seen_chatters: set[str] = set()
            self.gender_counts: Counter = Counter()       # "male", "female", "unknown"
            self.pay_grade_counts: Counter = Counter()
            self.fan_status_counts: Counter = Counter()   # "old_fan", "new_viewer"
            self.app_id_counts: Counter = Counter()
            self.age_counts: Counter = Counter()          # sampled from user/profile/other
            self.region_counts: Counter = Counter()       # sampled from user/profile/other
            self.apple_id_counts: Counter = Counter()     # "apple_bound", "other"
            self.sampled_profile_count: int = 0
            self._sampled_sec_uids: set[str] = set()
            self._sample_queue: deque[str] = deque(maxlen=self.MAX_SAMPLE_QUEUE)
            self.kol_arrivals: deque[dict[str, Any]] = deque(maxlen=40)
            self._seen_kols: set[str] = set()

            # P1.2 Real-Time Barrage NLP
            self.word_counts: Counter = Counter()
            self.hot_chats: deque[dict[str, Any]] = deque(maxlen=25)
            self.featured_comments: deque[dict[str, Any]] = deque(maxlen=25)
            self._recent_chats_by_id: dict[str, dict[str, Any]] = {}
            self.top_liked_chats: dict[str, dict[str, Any]] = {}
            self.presale_counts: Counter = Counter()
            self.presale_samples: deque[dict[str, Any]] = deque(maxlen=30)
            self.purchase_intent_count: int = 0
            self.purchase_intent_samples: deque[dict[str, Any]] = deque(maxlen=20)
            self.negative_alert_count: int = 0
            self.negative_alerts: deque[dict[str, Any]] = deque(maxlen=20)

            # P1.3 Operational Rhythm Timeline & P2.2 Recording Highlights
            self.timeline_events: deque[dict[str, Any]] = deque(prev_tline, maxlen=self.MAX_TIMELINE_EVENTS)

            # P2.1 Group Live Member Scoreboard
            self.group_live_active: bool = False
            self.group_members: list[dict[str, Any]] = []
            self.group_updated_at: str = ""

    def _load_persisted(self) -> None:
        if not self._db or self._user_id is None:
            return
        try:
            lots = self._db.get_room_lotteries(self._user_id, self.live_id, limit=25)
            evs = self._db.get_room_timeline_events(self._user_id, self.live_id, limit=80)
            with self._lock:
                for l in reversed(lots):
                    self.lottery_history.appendleft(l)
                for e in evs:
                    self.timeline_events.append(e)
        except Exception:
            pass

    # ---------- P1.3 Timeline & Recording Highlight Recording ----------

    def record_timeline_event(
        self,
        kind: str,
        label: str,
        detail: str = "",
        viewers: int = 0,
        persist: bool = True,
    ) -> dict[str, Any]:
        now = time.time()
        rec_id_v: int | None = None
        rec_off_v = -1
        if self._get_recording_offset is not None:
            try:
                rid_raw, off_raw = self._get_recording_offset()
                if rid_raw is not None and int(off_raw) >= 0:
                    rec_id_v, rec_off_v = int(rid_raw), int(off_raw)
            except Exception:
                pass
        ev = {
            "ts": round(now, 2),
            "time_str": datetime.fromtimestamp(now, BJ_TZ).strftime("%H:%M:%S"),
            "kind": kind,
            "label": label[:48],
            "detail": detail[:140],
            "viewers": int(viewers or self._last_viewer_val or 0),
            "rec_id": rec_id_v,
            "rec_offset_sec": rec_off_v,
        }
        with self._lock:
            self.timeline_events.append(ev)
        if persist and self._db and self._user_id is not None:
            try:
                self._db.insert_room_timeline_event(self._user_id, self.live_id, ev)
            except Exception:
                pass
        return ev

    # ---------- P0.1 Official Live Rankings ----------

    def ingest_ranklist_entrance(self, entries: list[dict[str, Any]], current_viewers: int = 0) -> None:
        if not entries:
            return
        now_str = datetime.now(BJ_TZ).strftime("%H:%M:%S")
        announced: list[str] = []
        with self._lock:
            for item in entries:
                title = str(item.get("title") or "").strip()
                pages = [str(p or "").strip() for p in (item.get("pages") or []) if str(p or "").strip()]
                rank_text = ""
                rank_num = 0
                for p in pages:
                    m = re.search(r"第\s*(\d+)\s*名", p)
                    if m:
                        rank_text = p
                        rank_num = int(m.group(1))
                        break
                if not rank_text:
                    # Keep non-ranked labels only if no ranked label exists for same key
                    continue
                bucket = str(item.get("bucket") or "global")
                rtype = str(item.get("ranklist_type") or "")
                # Normalize board name (strip "第X名")
                board_name = re.sub(r"第\s*\d+\s*名.*$", "", rank_text).strip() or title or f"榜单#{rtype}"
                key = f"{bucket}:{board_name}"
                prev_text = self._last_announced_ranks.get(key, "")
                self.rankings[key] = {
                    "key": key,
                    "board_name": board_name,
                    "label": rank_text,
                    "rank_num": rank_num,
                    "bucket": bucket,
                    "ranklist_type": rtype,
                    "updated_at": now_str,
                }
                if rank_text != prev_text:
                    self._last_announced_ranks[key] = rank_text
                    if not prev_text or rank_num <= 20:
                        announced.append(rank_text)
            if self.rankings:
                best = min(self.rankings.values(), key=lambda x: (x["rank_num"] if x["rank_num"] > 0 else 9999))
                self.best_rank_label = best["label"]
        for rt in announced[:2]:
            self.record_timeline_event("rank_change", f"🏆 {rt}", f"官方实时榜单更新：{rt}", viewers=current_viewers)

    # ---------- P0.2 Followers & Little's Law Stay Integral ----------

    def _apply_live_follower_locked(self, fc: int, *, initial_minus_one: bool = False) -> bool:
        """
        Update authoritative live follower counter (from live SocialMessage or reflow/info API).
        Enforces physical velocity limits and re-anchors `initial_followers` on regime switches
        so stale caches or cross-platform counter shifts NEVER fabricate million-scale fake gains!
        Returns True if `fc` was accepted as valid, False if rejected as a single-frame outlier.
        """
        if fc <= 0:
            return False
        now = time.time()
        # First authoritative live reading (upgrades cleanly from empty or stale RoomIntro cache!)
        if self._follower_source != "live_counter" or self.initial_followers <= 0:
            self.initial_followers = max(0, fc - 1) if initial_minus_one else fc
            self.current_followers = fc
            self._follower_source = "live_counter"
            self._last_live_fc_ts = now
            self._pending_follower_outlier = None
            return True

        dt = max(1.0, now - self._last_live_fc_ts) if self._last_live_fc_ts > 0 else 1.0
        # Physical upper bound for plausible real follower change over `dt` seconds
        # (comfortably allows >100 follows/sec bursts in 1M+ mega rooms while rejecting million-scale jumps)
        max_step = min(50_000, max(500, int(dt * 120)))
        diff = abs(fc - self.current_followers)
        if diff <= max_step:
            self.current_followers = fc
            self._last_live_fc_ts = now
            self._pending_follower_outlier = None
            return True

        # Huge non-physical jump (e.g. foreign PK/guest packet or Douyin shard/mplatform switch):
        # Require 3 consistent readings within +-500, and when confirmed RE-ANCHOR initial_followers
        # preserving genuine prior gain so the sudden step is NEVER counted as fake session gain!
        prev = self._pending_follower_outlier
        if prev and abs(fc - prev[0]) <= 500:
            cnt = prev[1] + 1
            if cnt >= 3:
                prev_gain = max(0, self.current_followers - self.initial_followers)
                self.current_followers = fc
                self.initial_followers = max(0, fc - prev_gain)
                self._last_live_fc_ts = now
                self._pending_follower_outlier = None
                return True
            self._pending_follower_outlier = (fc, cnt)
        else:
            self._pending_follower_outlier = (fc, 1)
        return False

    def ingest_anchor_intro(self, follower_count: int, display_id: str = "", *, authoritative: bool = False) -> None:
        """
        Ingest anchor total follower count.
        - `authoritative=False` (RoomIntroMessage): Douyin caches RoomIntro follower_count (often stale by
          tens of thousands to millions!). ONLY used for temporary total display when no live counter exists yet;
          NEVER sets `initial_followers` and NEVER overwrites a live counter!
        - `authoritative=True` (reflow/info owner follow_info or TikTok live API): live counter baseline.
        """
        fc = max(0, int(follower_count or 0))
        with self._lock:
            if display_id:
                self.anchor_display_id = str(display_id).strip()
            if fc <= 0:
                return
            if authoritative:
                self._apply_live_follower_locked(fc, initial_minus_one=False)
            elif self._follower_source == "":
                self.current_followers = fc
                self._follower_source = "intro"

    def ingest_social(
        self,
        action: int = 0,
        follow_count: int = 0,
        *,
        msg_id: str = "",
        user_id: str = "",
        share_total: int = 0,
    ) -> bool:
        """Ingest SocialMessage (action=1 follow, action=3 share) with msg_id/uid dedup and outlier guard.
        Returns True if `follow_count` was accepted as a valid live anchor follower count.
        """
        mid = str(msg_id or "").strip()
        uid = str(user_id or "").strip()
        fc = max(0, int(follow_count or 0))
        st = max(0, int(share_total or 0))
        fc_accepted = False
        with self._lock:
            if mid:
                if mid in self._seen_social_msg_ids:
                    return False
                self._seen_social_msg_ids.add(mid)
                self._seen_social_msg_order.append(mid)
                while len(self._seen_social_msg_order) > self.MAX_SEEN_SOCIAL_MSGS:
                    self._seen_social_msg_ids.discard(self._seen_social_msg_order.popleft())
            if action == 1:
                if not uid or uid not in self._seen_follow_uids:
                    self.social_follow_events += 1
                    if uid and len(self._seen_follow_uids) < self.MAX_SEEN_FOLLOW_UIDS:
                        self._seen_follow_uids.add(uid)
                if fc > 0:
                    fc_accepted = self._apply_live_follower_locked(fc, initial_minus_one=True)
            elif action == 3:
                self.social_share_events += 1
                if st > 0:
                    if self._initial_share_total < 0:
                        self._initial_share_total = max(0, st - 1)
                    if st > self._current_share_total:
                        self._current_share_total = st
        return fc_accepted

    def _compute_net_followers_locked(self) -> int:
        # Only compute total delta when anchored on a verified live counter (NEVER against stale RoomIntro cache!)
        if self._follower_source == "live_counter" and self.initial_followers > 0:
            return max(0, self.current_followers - self.initial_followers)
        return self.social_follow_events

    def ingest_double_like(self, users_cnt: int) -> None:
        if users_cnt > 0:
            with self._lock:
                self.double_like_users = max(self.double_like_users, int(users_cnt))

    def note_viewer_tick(self, current_viewers: int, total_viewers: int, session_gmv: float = 0.0) -> None:
        now = time.time()
        cv = max(0, int(current_viewers or 0))
        tv = max(0, int(total_viewers or 0))
        with self._lock:
            if tv > 0 and self._initial_total_viewers < 0:
                self._initial_total_viewers = tv
            if self._last_viewer_sample_ts > 0 and cv > 0:
                dt = min(30.0, max(0.0, now - self._last_viewer_sample_ts))
                self._viewer_seconds_integral += ((self._last_viewer_val + cv) * 0.5) * dt
            if cv > self._peak_viewer_for_spike:
                self._peak_viewer_for_spike = cv
            if self.active_lottery and cv > 0:
                self.active_lottery["viewers_peak"] = max(int(self.active_lottery.get("viewers_peak") or 0), cv)
            self._last_viewer_sample_ts = now
            self._last_viewer_val = cv

    # ---------- P0.3 WRDS Lucky Bag (福袋) ----------

    def ingest_lottery_sync(
        self,
        lottery_id: str,
        prize_count: int = 0,
        lucky_count: int = 0,
        candidates: int = 0,
        start_time: int = 0,
        draw_time: int = 0,
        award_name: str = "",
        current_viewers: int = 0,
    ) -> None:
        lid = str(lottery_id or "").strip()
        if not lid or lid == "0":
            return
        now = time.time()
        is_new = False
        with self._lock:
            rec = self._lotteries_by_id.get(lid)
            if rec is None:
                is_new = True
                rec = {
                    "lottery_id": lid,
                    "award_name": award_name or (f"{prize_count} 抖币福袋" if prize_count > 0 else "直播间福袋"),
                    "prize_count": int(prize_count or 0),
                    "lucky_count": int(lucky_count or 0),
                    "candidates": int(candidates or 0),
                    "start_ts": float(start_time or now),
                    "draw_ts": float(draw_time or (now + 300)),
                    "viewers_start": int(current_viewers or self._last_viewer_val or 0),
                    "viewers_peak": int(current_viewers or self._last_viewer_val or 0),
                    "viewers_draw": 0,
                    "viewer_lift": 0,
                    "winners_count": 0,
                    "status": "active",
                    "start_str": datetime.fromtimestamp(float(start_time or now), BJ_TZ).strftime("%H:%M:%S"),
                }
                self._lotteries_by_id[lid] = rec
                if len(self._lotteries_by_id) > self.MAX_LOTTERIES_BY_ID:
                    for old_lid in list(self._lotteries_by_id.keys())[:50]:
                        if not (self.active_lottery and self.active_lottery.get("lottery_id") == old_lid):
                            self._lotteries_by_id.pop(old_lid, None)
            else:
                if prize_count > 0:
                    rec["prize_count"] = int(prize_count)
                if lucky_count > 0:
                    rec["lucky_count"] = int(lucky_count)
                if award_name:
                    rec["award_name"] = award_name
                if candidates > rec["candidates"]:
                    rec["candidates"] = int(candidates)
                if draw_time > 0:
                    rec["draw_ts"] = float(draw_time)
                cv = int(current_viewers or self._last_viewer_val or 0)
                if cv > rec["viewers_peak"]:
                    rec["viewers_peak"] = cv
                rec["viewer_lift"] = max(0, rec["viewers_peak"] - rec["viewers_start"])
            if rec["status"] == "active":
                self.active_lottery = rec

        if is_new:
            lbl = f"🎁 发放福袋 ({rec['prize_count']}币/{rec['lucky_count']}人)" if rec["prize_count"] > 0 else "🎁 发放直播间福袋"
            self.record_timeline_event("lottery_start", lbl, f"参与人数 {rec['candidates']} · 起始在线 {rec['viewers_start']:,}", viewers=rec["viewers_start"])
            if self._on_system_event:
                self._on_system_event("system", f"{lbl} · 当前 {rec['candidates']} 人参与", {"sub_type": "lottery"})

    def ingest_lottery_draw(self, lottery_id: str, winner_ids: list[str], current_viewers: int = 0) -> None:
        lid = str(lottery_id or "").strip()
        if not lid:
            return
        now = time.time()
        cv = int(current_viewers or self._last_viewer_val or 0)
        finished_rec: dict[str, Any] | None = None
        with self._lock:
            rec = self._lotteries_by_id.get(lid)
            if rec is None:
                rec = {
                    "lottery_id": lid,
                    "award_name": "直播间福袋",
                    "prize_count": 0,
                    "lucky_count": len(winner_ids),
                    "candidates": 0,
                    "start_ts": now - 300,
                    "draw_ts": now,
                    "viewers_start": cv,
                    "viewers_peak": cv,
                    "viewers_draw": cv,
                    "viewer_lift": 0,
                    "winners_count": len(winner_ids),
                    "status": "drawn",
                    "start_str": datetime.fromtimestamp(now, BJ_TZ).strftime("%H:%M:%S"),
                }
                self._lotteries_by_id[lid] = rec
                if len(self._lotteries_by_id) > self.MAX_LOTTERIES_BY_ID:
                    for old_lid in list(self._lotteries_by_id.keys())[:50]:
                        if not (self.active_lottery and self.active_lottery.get("lottery_id") == old_lid):
                            self._lotteries_by_id.pop(old_lid, None)
            else:
                rec["status"] = "drawn"
                rec["viewers_draw"] = cv
                rec["viewers_peak"] = max(rec["viewers_peak"], cv)
                rec["viewer_lift"] = rec["viewers_peak"] - rec["viewers_start"]
                rec["winners_count"] = max(len(winner_ids), int(rec.get("lucky_count") or 0))
                rec["draw_ts"] = now
            if self.active_lottery and self.active_lottery.get("lottery_id") == lid:
                self.active_lottery = None
            # Put into history (dedup)
            self.lottery_history = deque(
                [x for x in self.lottery_history if x.get("lottery_id") != lid],
                maxlen=self.MAX_LOTTERY_HISTORY,
            )
            self.lottery_history.appendleft(dict(rec))
            finished_rec = dict(rec)

        if finished_rec:
            lift_s = f"+{finished_rec['viewer_lift']}" if finished_rec["viewer_lift"] >= 0 else str(finished_rec["viewer_lift"])
            self.record_timeline_event(
                "lottery_draw",
                f"🎉 福袋开奖 ({finished_rec['candidates']}人参与)",
                f"拉流峰值 {lift_s} 人 · 中奖 {finished_rec['winners_count']} 人",
                viewers=cv,
            )
            if self._db and self._user_id is not None:
                try:
                    self._db.upsert_room_lottery(self._user_id, self.live_id, finished_rec)
                except Exception:
                    pass

    # ---------- P1.1 Audience Portrait & KOL Radar ----------

    def ingest_audience_user(
        self,
        user_id: str,
        nickname: str,
        gender: int = 0,
        pay_level: int = 0,
        follow_status: int = -1,
        follower_count: int = 0,
        app_id: str = "",
        sec_uid: str = "",
        city: str = "",
        action_label: str = "进入",
    ) -> None:
        uid = str(user_id or "").strip()
        if not uid:
            return
        now_str = datetime.now(BJ_TZ).strftime("%H:%M:%S")
        with self._lock:
            is_new = uid not in self._seen_users
            if is_new:
                if len(self._seen_users) >= self.MAX_SEEN_USERS:
                    # Keep sampling fresh without unbounded RAM
                    self._seen_users.clear()
                self._seen_users.add(uid)

                if gender == 1:
                    self.gender_counts["male"] += 1
                elif gender == 2:
                    self.gender_counts["female"] += 1
                else:
                    self.gender_counts["unknown"] += 1

                self.pay_grade_counts[pay_grade_bucket(int(pay_level or 0))] += 1

                if follow_status == 1:
                    self.fan_status_counts["old_fan"] += 1
                elif follow_status == 0:
                    self.fan_status_counts["new_viewer"] += 1

                aid_s = str(app_id or "").strip()
                if aid_s:
                    self.app_id_counts[APP_ID_LABELS.get(aid_s, f"其他({aid_s})")] += 1

                if city:
                    reg = normalize_region_name(raw_city=city)
                    if reg:
                        self.region_counts[reg] += 1

                # Queue active users for polite background age/region sampling
                if sec_uid and sec_uid not in self._sampled_sec_uids and self.sampled_profile_count < self.MAX_PROFILES_PER_SESSION:
                    self._sample_queue.append(sec_uid)

            # KOL / Creator arrival radar (>= 10,000 followers)
            if follower_count >= 10_000 and uid not in self._seen_kols:
                if len(self._seen_kols) >= self.MAX_SEEN_KOLS:
                    self._seen_kols.clear()
                self._seen_kols.add(uid)
                self.kol_arrivals.appendleft({
                    "user_id": uid,
                    "sec_uid": sec_uid,
                    "nickname": nickname or f"达人#{uid[-4:]}",
                    "follower_count": int(follower_count),
                    "pay_level": int(pay_level or 0),
                    "action": action_label,
                    "time_str": now_str,
                })

    def pop_next_sample_sec_uid(self) -> str:
        with self._lock:
            if self.sampled_profile_count >= self.MAX_PROFILES_PER_SESSION:
                return ""
            while self._sample_queue:
                su = self._sample_queue.popleft()
                if su not in self._sampled_sec_uids:
                    self._sampled_sec_uids.add(su)
                    return su
            return ""

    def ingest_sampled_profile(self, prof: dict[str, Any] | None) -> None:
        if not isinstance(prof, dict):
            return
        with self._lock:
            self.sampled_profile_count += 1
            age = int(prof.get("user_age") or 0)
            ab = age_bucket_label(age)
            if ab:
                self.age_counts[ab] += 1
            reg = normalize_region_name(
                raw_province=str(prof.get("province") or ""),
                raw_city=str(prof.get("city") or ""),
                raw_store_region=str(prof.get("store_region") or ""),
                raw_ip=str(prof.get("ip_location") or ""),
            )
            if reg:
                self.region_counts[reg] += 1
            apple = int(prof.get("apple_account") or 0)
            self.apple_id_counts["apple_bound" if apple > 0 else "other"] += 1

    # ---------- P1.2 Real-Time Barrage NLP ----------

    def ingest_chat_text(self, msg_id: str, user_id: str, nickname: str, content: str) -> None:
        txt = str(content or "").strip()
        if not txt:
            return
        now_str = datetime.now(BJ_TZ).strftime("%H:%M:%S")
        kws = extract_cn_keywords(txt)
        with self._lock:
            if user_id and len(self._seen_chatters) < self.MAX_SEEN_CHATTERS:
                self._seen_chatters.add(user_id)
            for k in kws:
                self.word_counts[k] += 1
            if len(self.word_counts) > self.MAX_WORD_COUNTS:
                self.word_counts = Counter(dict(self.word_counts.most_common(2000)))
            if msg_id:
                self._recent_chats_by_id[msg_id] = {"msg_id": msg_id, "nickname": nickname, "content": txt, "time_str": now_str, "likes": 0}
                if len(self._recent_chats_by_id) > 600:
                    # Trim oldest 150
                    for old_k in list(self._recent_chats_by_id.keys())[:150]:
                        self._recent_chats_by_id.pop(old_k, None)

            # Pre-sale question detection
            for cat_key, cat_label, rule_kws in PRESALE_RULES:
                if any(rk in txt for rk in rule_kws):
                    self.presale_counts[cat_label] += 1
                    self.presale_samples.appendleft({
                        "category": cat_label,
                        "nickname": nickname,
                        "content": txt[:80],
                        "time_str": now_str,
                    })
                    break

            # Purchase intent signal
            if any(pk in txt for pk in PURCHASE_INTENT_KWS):
                self.purchase_intent_count += 1
                self.purchase_intent_samples.appendleft({
                    "nickname": nickname,
                    "content": txt[:80],
                    "time_str": now_str,
                })

            # Negative / Technical issue alert
            if any(nk in txt for nk in NEGATIVE_ALERT_KWS):
                self.negative_alert_count += 1
                self.negative_alerts.appendleft({
                    "nickname": nickname,
                    "content": txt[:80],
                    "time_str": now_str,
                })

    def ingest_hot_chat(self, title: str, content: str, count_num: int) -> None:
        c = str(content or "").strip()
        if not c:
            return
        now_str = datetime.now(BJ_TZ).strftime("%H:%M:%S")
        cnt = max(1, int(count_num or 1))
        with self._lock:
            self.word_counts[c] += cnt
            self.hot_chats.appendleft({
                "title": title or "大家说",
                "content": c,
                "count": cnt,
                "time_str": now_str,
            })

    def ingest_chat_likes(self, like_map: dict[str, int]) -> None:
        if not like_map:
            return
        with self._lock:
            for mid, cnt in like_map.items():
                if cnt <= 0:
                    continue
                base = self._recent_chats_by_id.get(str(mid))
                if base:
                    base["likes"] = max(int(base.get("likes") or 0), int(cnt))
                    self.top_liked_chats[str(mid)] = dict(base)
            if len(self.top_liked_chats) > 30:
                top_keys = sorted(self.top_liked_chats.keys(), key=lambda k: -self.top_liked_chats[k]["likes"])[:20]
                self.top_liked_chats = {k: self.top_liked_chats[k] for k in top_keys}

    def ingest_featured_comment(self, nickname: str, content: str, scene: str = "精选好评") -> None:
        c = str(content or "").strip()
        if not c:
            return
        now_str = datetime.now(BJ_TZ).strftime("%H:%M:%S")
        with self._lock:
            if any(x["content"] == c for x in self.featured_comments):
                return
            self.featured_comments.appendleft({
                "nickname": nickname or "热心观众",
                "content": c[:100],
                "scene": scene,
                "time_str": now_str,
            })

    # ---------- P2.1 Group Live Member Scoreboard ----------

    def ingest_group_live_members(self, members: list[dict[str, Any]]) -> None:
        if not members:
            return
        now_str = datetime.now(BJ_TZ).strftime("%H:%M:%S")
        cleaned = []
        for idx, m in enumerate(members, 1):
            cleaned.append({
                "rank": idx,
                "user_id": str(m.get("user_id") or ""),
                "nickname": str(m.get("nickname") or f"成员#{idx}"),
                "avatar": str(m.get("avatar") or ""),
                "score": int(m.get("score") or 0),
            })
        cleaned.sort(key=lambda x: -x["score"])
        for i, c in enumerate(cleaned, 1):
            c["rank"] = i
        with self._lock:
            self.group_live_active = True
            self.group_members = cleaned[:20]
            self.group_updated_at = now_str

    # ---------- Snapshots & Derived Business Metrics ----------

    def _compute_derived_metrics(self, stats_snap: dict[str, Any], ecom_snap: dict[str, Any]) -> dict[str, Any]:
        total_v = max(0, int(stats_snap.get("total_viewers") or 0))
        cur_v = max(0, int(stats_snap.get("current_viewers") or 0))
        uptime = max(1, int(stats_snap.get("uptime_sec") or 1))
        sess_gmv = float(ecom_snap.get("session_est_gmv") or 0.0)
        tot_gmv = float(ecom_snap.get("observed_total_gmv") or 0.0)
        gmv_for_calc = sess_gmv if sess_gmv > 0 else 0.0

        # Exact net follower gain (prefer authoritative follower delta; fall back to deduped SocialMessage count)
        net_followers = self._compute_net_followers_locked()
        signed_follower_delta = (
            self.current_followers - self.initial_followers
            if (self._follower_source == "live_counter" and self.initial_followers > 0)
            else self.social_follow_events
        )
        share_delta = (
            max(0, self._current_share_total - self._initial_share_total)
            if self._initial_share_total >= 0
            else self.social_share_events
        )

        # Session incremental viewers for Little's Law
        delta_tv = max(0, total_v - self._initial_total_viewers) if self._initial_total_viewers >= 0 else 0
        # Average stay duration estimate via Little's Law: integral(online * dt) / delta_total_viewers
        if delta_tv >= 20 and self._viewer_seconds_integral > 0:
            avg_stay_sec = int(min(1800, max(5, round(self._viewer_seconds_integral / delta_tv))))
            stay_reliable = True
        elif total_v > 0 and cur_v > 0 and uptime >= 30:
            avg_stay_sec = int(min(1800, max(5, round((cur_v * min(uptime, 3600)) / max(1, total_v)))))
            stay_reliable = False
        else:
            avg_stay_sec = 0
            stay_reliable = False

        # Interaction rate: session interactions / session incremental viewers (dimensionally consistent!)
        denom_uv = delta_tv if delta_tv >= 30 else max(total_v, cur_v, 1)
        interact_actions = len(self._seen_chatters) + self.social_follow_events + self.social_share_events + int(stats_snap.get("session_gifter_count") or 0)
        if self.double_like_users > 0:
            interact_actions += self.double_like_users
        else:
            interact_actions += min(denom_uv, max(1 if int(stats_snap.get("session_likes") or 0) > 0 else 0, int(stats_snap.get("session_likes") or 0) // 10))
        interaction_rate = round(min(100.0, (interact_actions / denom_uv) * 100.0), 2) if (total_v > 0 or cur_v > 0) else 0.0
        follow_rate = round(min(100.0, (net_followers / max(1, delta_tv if delta_tv >= 50 else total_v)) * 100.0), 2) if (total_v > 0 and net_followers > 0) else 0.0

        gpm_denom = delta_tv if delta_tv >= 100 else total_v
        gpm = round((gmv_for_calc / gpm_denom) * 1000.0, 2) if (gpm_denom > 0 and gmv_for_calc > 0) else 0.0
        uv_value = round(gmv_for_calc / gpm_denom, 2) if (gpm_denom > 0 and gmv_for_calc > 0) else 0.0

        return {
            "initial_followers": self.initial_followers,
            "current_followers": self.current_followers,
            "net_follower_gain": net_followers,
            "follower_delta_signed": signed_follower_delta,
            "gross_follow_events": self.social_follow_events,
            "follower_source": "authoritative" if self._follower_source == "live_counter" else ("intro_fallback" if self._follower_source == "intro" else "events"),
            "follow_rate": follow_rate,
            "share_count": share_delta,
            "avg_stay_sec": avg_stay_sec,
            "stay_reliable": stay_reliable,
            "interaction_rate": interaction_rate,
            "gpm": gpm,
            "uv_value": uv_value,
            "observed_total_gmv": tot_gmv,
            "double_like_users": self.double_like_users,
        }

    def compact_summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "best_rank": self.best_rank_label,
                "active_lottery": bool(self.active_lottery),
                "lottery_count": len(self.lottery_history) + (1 if self.active_lottery else 0),
                "group_live": self.group_live_active,
                "net_followers": self._compute_net_followers_locked(),
            }

    def snapshot(self, stats_snap: dict[str, Any] | None = None, ecom_snap: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            derived = self._compute_derived_metrics(stats_snap or {}, ecom_snap or {})
            rankings_list = sorted(
                self.rankings.values(),
                key=lambda x: (x["rank_num"] if x["rank_num"] > 0 else 9999),
            )

            # Active lottery with live countdown
            active_lot = None
            if self.active_lottery:
                active_lot = dict(self.active_lottery)
                active_lot["remain_sec"] = max(0, int(active_lot["draw_ts"] - now))

            # Gender percentages (only among users with known gender)
            g_m = int(self.gender_counts.get("male", 0))
            g_f = int(self.gender_counts.get("female", 0))
            g_known = g_m + g_f
            gender_dist = {
                "male": g_m,
                "female": g_f,
                "unknown": int(self.gender_counts.get("unknown", 0)),
                "known_total": g_known,
                "male_pct": round((g_m / g_known) * 100.0, 1) if g_known > 0 else 0.0,
                "female_pct": round((g_f / g_known) * 100.0, 1) if g_known > 0 else 0.0,
            }

            # Fan status percentages
            f_old = int(self.fan_status_counts.get("old_fan", 0))
            f_new = int(self.fan_status_counts.get("new_viewer", 0))
            f_tot = f_old + f_new
            fan_dist = {
                "old_fan": f_old,
                "new_viewer": f_new,
                "total": f_tot,
                "old_fan_pct": round((f_old / f_tot) * 100.0, 1) if f_tot > 0 else 0.0,
                "new_viewer_pct": round((f_new / f_tot) * 100.0, 1) if f_tot > 0 else 0.0,
            }

            # Pay grade ordered buckets
            pg_order = ["Lv.0 (未消费)", "Lv.1-10 (轻度)", "Lv.11-20 (活跃)", "Lv.21-35 (中高消费)", "Lv.36+ (高净值)"]
            pg_tot = sum(self.pay_grade_counts.values())
            pay_grades = [
                {"label": k, "count": int(self.pay_grade_counts.get(k, 0)), "pct": round(self.pay_grade_counts.get(k, 0) / pg_tot * 100, 1) if pg_tot else 0.0}
                for k in pg_order
            ]

            # Age ordered buckets
            age_order = ["18岁以下", "18-24岁", "25-30岁", "31-40岁", "41-50岁", "50岁+"]
            age_tot = sum(self.age_counts.values())
            ages = [
                {"label": k, "count": int(self.age_counts.get(k, 0)), "pct": round(self.age_counts.get(k, 0) / age_tot * 100, 1) if age_tot else 0.0}
                for k in age_order
            ]

            # Top regions
            reg_tot = sum(self.region_counts.values())
            regions = [
                {"label": k, "count": v, "pct": round(v / reg_tot * 100, 1) if reg_tot else 0.0}
                for k, v in self.region_counts.most_common(12)
            ]

            # Client App distribution
            app_tot = sum(self.app_id_counts.values())
            apps = [
                {"label": k, "count": v, "pct": round(v / app_tot * 100, 1) if app_tot else 0.0}
                for k, v in self.app_id_counts.most_common(6)
            ]

            apple_tot = sum(self.apple_id_counts.values())
            apple_bound = int(self.apple_id_counts.get("apple_bound", 0))

            # Barrage NLP summary
            top_words = [{"word": w, "count": c} for w, c in self.word_counts.most_common(24)]
            top_liked = sorted(self.top_liked_chats.values(), key=lambda x: -x["likes"])[:10]
            presale_total = sum(self.presale_counts.values())
            presale_cats = [
                {"category": k, "count": v, "pct": round(v / presale_total * 100, 1) if presale_total else 0.0}
                for k, v in self.presale_counts.most_common()
            ]

            return {
                "rankings": rankings_list[:8],
                "best_rank": self.best_rank_label,
                "anchor_display_id": self.anchor_display_id,
                "derived": derived,
                "lotteries": {
                    "active": active_lot,
                    "history": list(self.lottery_history)[:25],
                    "total_count": len(self.lottery_history) + (1 if active_lot else 0),
                },
                "portrait": {
                    "total_observed_users": len(self._seen_users),
                    "sampled_profiles": self.sampled_profile_count,
                    "gender": gender_dist,
                    "fan_status": fan_dist,
                    "pay_grades": pay_grades,
                    "ages": ages,
                    "age_valid_total": age_tot,
                    "regions": regions,
                    "region_valid_total": reg_tot,
                    "apps": apps,
                    "apple_signal": {
                        "bound": apple_bound,
                        "sampled": apple_tot,
                        "pct": round(apple_bound / apple_tot * 100, 1) if apple_tot else 0.0,
                        "note": "仅统计公开主页绑定 Apple ID 的用户占比；抖音不向第三方暴露具体手机机型与 Android/iOS 系统版本",
                    },
                    "kol_arrivals": list(self.kol_arrivals)[:20],
                },
                "barrage_nlp": {
                    "top_words": top_words,
                    "hot_chats": list(self.hot_chats)[:15],
                    "featured_comments": list(self.featured_comments)[:15],
                    "top_liked_chats": top_liked,
                    "presale_total": presale_total,
                    "presale_categories": presale_cats,
                    "presale_samples": list(self.presale_samples)[:15],
                    "purchase_intent_count": self.purchase_intent_count,
                    "purchase_intent_samples": list(self.purchase_intent_samples)[:10],
                    "negative_alert_count": self.negative_alert_count,
                    "negative_alerts": list(self.negative_alerts)[:10],
                },
                "timeline_events": list(self.timeline_events)[-80:],
                "group_live": {
                    "active": self.group_live_active,
                    "updated_at": self.group_updated_at,
                    "members": list(self.group_members),
                },
            }
