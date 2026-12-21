# -*- coding: utf-8 -*-
"""
Douyin Product Rankings & E-Commerce Boards Engine (商品榜单聚合引擎).

Strictly built on LIVE VERIFIED official Douyin site-wide endpoints
(ZERO fabricated metrics, ZERO mock products, NO mixing of personal monitored rooms
into site-wide 24h Hot / Sales rankings):

1. 全站 24 小时热卖榜 (hot_24h) & 全站商品销量榜 (sales):
   - Anchored to Douyin's official site-wide 带货总榜 TOP 100
     (live.douyin.com/webcast/ranklist/hour_detail/?ranklist_type=2)
   - Polls live explaining product cards via /live/promotions/pop/v3/
     (aid=6383 for real-time hot_atmosphere.sale_num + web detail_url, paired with
      aid=1128 for exact min_price / regular_price in fen when aid=6383 omits price)
   - Persists deduplicated public product snapshots in SQLite (site_ecom_products)
     across rolling 24h (hot_24h) and 7d (sales) windows; periodically refreshed in
     the background so the catalog accumulates continuously
   - Note: Douyin web does not expose a single public "抖音商城全站24h商品销量总榜"
     API (mall.douyin.com is an App download page; buyin.jinritemai.com requires a
     separate 巨量百应 login).

2. 抖音商品搜索榜 (search) — Works 100% live WITHOUT login:
   - Official /aweme/v1/web/search/sug/ real-time e-commerce ranking signals

3. 实时带货直播间榜 (live_ecom) — Works 100% live WITHOUT login:
   - Official live.douyin.com/webcast/ranklist/hour_detail/?ranklist_type=2 TOP 100
   - Official rank (#1..#100) and 带货热度 (score_str, e.g. 100万+)
   - Enriched with currently explaining product when a logged-in Douyin Cookie is available

4. 官方种草热词榜 (seeding) — Works 100% live WITHOUT login:
   - Official /aweme/v1/web/hot/search/list/ (board_type=2, board_sub_type=seeding)
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from loguru import logger

from app.ecom_tracker import _parse_fen_to_yuan, _parse_int_num
from app.paths import ensure_vendor_on_path
from app.short_video import _signed_web_get, fetch_hot_search_board

ensure_vendor_on_path()

from builder.auth import DouyinAuth  # noqa: E402
from dy_apis.douyin_api import DouyinAPI  # noqa: E402

BJ_TZ = ZoneInfo("Asia/Shanghai")

_PB_CACHE: dict[str, tuple[float, Any]] = {}
_PB_CACHE_LOCK = threading.Lock()
_PB_CACHE_TTL = 75.0

_SEED_LOCK = threading.Lock()
_LAST_SEED_ROOM: tuple[str, str] = ("", "")
_FALLBACK_SEED_WEB_RIDS = ("646454278948", "80017709309", "168465302284")

_SITE_SCAN_LOCK = threading.Lock()
_LAST_SCAN_META: dict[str, Any] = {
    "ts": 0.0,
    "scanned_rooms": 0,
    "hit_rooms": 0,
    "saved": 0,
    "need_login": False,
    "waf_blocked": False,
    "waf_cooldown_until": 0.0,
    "waf_streak": 0,
}
_THREAD_LOCAL = threading.local()

PRODUCT_CATEGORIES: list[tuple[str, str]] = [
    ("all", "全部品类"),
    ("apparel", "服饰鞋包"),
    ("beauty", "美妆护肤"),
    ("food", "食品生鲜"),
    ("home", "家居日用"),
    ("digital", "数码家电"),
    ("health", "保健滋补"),
    ("baby_sport", "母婴运动"),
    ("other", "综合好物"),
]

_CAT_LABEL_MAP = dict(PRODUCT_CATEGORIES)

_CAT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "apparel": (
        "羽绒服", "外套", "毛衣", "针织", "牛仔", "裤", "卫衣", "T恤", "打底", "女装", "男装",
        "鞋", "靴", "包", "帽", "围巾", "袜", "内衣", "睡衣", "家居服", "羊绒", "大衣", "冲锋衣",
        "连衣裙", "衬衫", "穿搭", "卫裤", "棉服", "服饰", "鞋包", "首饰", "黄金", "手链",
    ),
    "beauty": (
        "面霜", "护肤", "口红", "气垫", "粉底", "防晒", "面膜", "精华", "眼霜", "洗面奶", "洁面",
        "香水", "美妆", "彩妆", "眉笔", "睫毛", "洗发", "护发", "沐浴", "身体乳", "爽肤水", "乳液",
        "卸妆", "素颜霜", "眼影", "腮红", "唇釉", "护肤品",
    ),
    "food": (
        "零食", "咖啡", "星巴克", "茶", "牛奶", "面包", "蛋糕", "巧克力", "坚果", "牛肉", "猪肉",
        "海鲜", "水果", "苹果", "车厘子", "草莓", "大米", "食用油", "酱油", "火锅", "螺蛳粉", "方便面",
        "饼干", "糖果", "饮品", "饮料", "酒", "茶叶", "生鲜", "特产", "熟食", "美食", "鸡胸肉", "月饼",
    ),
    "home": (
        "家居", "收纳", "纸巾", "抽纸", "洗衣液", "洗洁精", "四件套", "被子", "枕头", "床垫",
        "保温杯", "水杯", "锅", "餐具", "垃圾袋", "拖把", "湿巾", "毛巾", "浴巾", "香薰", "牙膏",
        "牙刷", "日用", "百货", "鲜花", "园艺", "家具", "窗帘", "灯",
    ),
    "digital": (
        "手机", "耳机", "充电", "电脑", "平板", "相机", "手表", "手环", "家电", "吹风机", "电饭煲",
        "空气炸锅", "扫地机", "吸尘器", "电视", "冰箱", "洗衣机", "空调", "取暖器", "加湿器", "数码",
        "键盘", "鼠标", "音响", "投影仪", "电动牙刷", "剃须刀", "破壁机",
    ),
    "health": (
        "保健", "维生素", "钙片", "益生菌", "鱼油", "蛋白粉", "胶原蛋白", "燕窝", "阿胶", "西洋参",
        "枸杞", "蜂蜜", "叶黄素", "氨糖", "护肝", "褪黑素", "补肾", "滋补", "养生", "中药", "膏方",
    ),
    "baby_sport": (
        "母婴", "奶粉", "纸尿裤", "童装", "童鞋", "玩具", "婴儿", "宝宝", "儿童", "瑜伽", "哑铃",
        "跑步机", "运动", "健身", "露营", "钓鱼", "宠物", "猫粮", "狗粮", "猫砂",
    ),
}

# Curated category seeds for Douyin official /aweme/v1/web/search/sug/ e-commerce ranking
SEARCH_BOARD_SEEDS: dict[str, list[str]] = {
    "all": ["热卖", "爆款", "羽绒服", "面霜", "零食", "护肤品", "保健品", "保暖", "数码家电", "家居好物", "女装", "保温杯"],
    "apparel": ["羽绒服", "女装外套", "毛衣", "牛仔裤", "加绒卫衣", "冲锋衣", "雪地靴", "羊绒衫"],
    "beauty": ["面霜", "护肤品", "气垫", "口红", "面膜", "精华液", "洗面奶", "身体乳"],
    "food": ["零食", "车厘子", "咖啡", "坚果", "牛肉干", "茶叶", "火锅底料", "生鲜"],
    "home": ["保温杯", "四件套", "洗衣液", "抽纸", "收纳箱", "家居好物", "加绒睡衣", "取暖器"],
    "digital": ["手机", "蓝牙耳机", "吹风机", "空气炸锅", "充电宝", "投影仪", "扫地机器人", "数码"],
    "health": ["保健品", "益生菌", "鱼油", "燕窝", "胶原蛋白", "蛋白粉", "维生素", "养生茶"],
    "baby_sport": ["童装", "纸尿裤", "玩具", "冲锋衣", "跑步鞋", "瑜伽服", "猫粮", "露营装备"],
}

_NON_ECOM_NOISE_KWS = (
    "短剧", "骗局", "文案", "壁纸", "铃声", "歌曲", "歌词", "小说", "电影", "电视剧",
    "搞笑", "段子", "游戏", "动漫", "头像", "表情包", "是什么", "什么意思", "怎么画",
    "怎么办", "为什么", "教学", "教程", "视频", "图片", "拍照", "摄影", "ai", "AI",
)


def classify_product_category(title: str, raw_category: str = "") -> str:
    txt = f"{raw_category or ''} {title or ''}".lower()
    for cat_key, kws in _CAT_KEYWORDS.items():
        for kw in kws:
            if kw.lower() in txt:
                return cat_key
    return "other"


def _cache_get(key: str, force: bool = False, ttl: float | None = None) -> Any | None:
    if force:
        return None
    max_age = _PB_CACHE_TTL if ttl is None else float(ttl)
    with _PB_CACHE_LOCK:
        hit = _PB_CACHE.get(key)
    if hit and (time.time() - hit[0]) < max_age:
        return hit[1]
    return None


def _cache_set(key: str, val: Any) -> Any:
    with _PB_CACHE_LOCK:
        _PB_CACHE[key] = (time.time(), val)
    return val


def _cache_delete(key: str) -> None:
    with _PB_CACHE_LOCK:
        _PB_CACHE.pop(key, None)


def _has_login_cookie(cookie: str) -> bool:
    ck = str(cookie or "").strip()
    return bool(ck and any(k in ck for k in ("sessionid=", "sessionid_ss=", "sid_tt=")))


def _get_thread_auth(cookie: str = "") -> DouyinAuth:
    ck = str(cookie or "").strip()
    cached_ck = getattr(_THREAD_LOCAL, "cookie", None)
    auth = getattr(_THREAD_LOCAL, "auth", None)
    if auth is None or cached_ck != ck:
        auth = DouyinAuth()
        auth.perepare_auth(ck, "", "")
        _THREAD_LOCAL.auth = auth
        _THREAD_LOCAL.cookie = ck
    return auth


def _is_login_required_payload(payload: dict[str, Any]) -> bool:
    code = str(payload.get("code") or payload.get("status_code") or "").strip()
    msg = str(payload.get("msg") or payload.get("status_msg") or "").strip()
    if code == "10001010A":
        return True
    if any(k in msg for k in ("未登录", "请登录", "登录态失效", "登录已过期")):
        return True
    return False


def _price_matches_band(price: float, band: str) -> bool:
    if band in ("", "all"):
        return True
    if band == "0_50":
        return 0 < price < 50
    if band == "50_200":
        return 50 <= price < 200
    if band == "200_500":
        return 200 <= price < 500
    if band == "500_plus":
        return price >= 500
    return True


# ---------- 1. Douyin Official Product Search Ranking (商品搜索榜) ----------


def _query_sug_seed(auth: DouyinAuth, seed_kw: str, cat_hint: str) -> list[dict[str, Any]]:
    j = _signed_web_get(
        auth,
        "/aweme/v1/web/search/sug/",
        {"keyword": seed_kw, "source": "normal_search"},
        referer="https://www.douyin.com/",
        timeout=9,
    )
    out: list[dict[str, Any]] = []
    for pos_idx, it in enumerate((j or {}).get("sug_list") or []):
        if not isinstance(it, dict):
            continue
        word = str(it.get("content") or "").strip()
        if not word or len(word) < 2:
            continue
        ei = it.get("extra_info") or {}
        if not isinstance(ei, dict):
            ei = {}
        qrec: dict[str, Any] = {}
        raw_qrec = ei.get("qrec_for_search")
        if isinstance(raw_qrec, str) and raw_qrec.strip().startswith("{"):
            try:
                qrec = json.loads(raw_qrec)
            except Exception:
                qrec = {}
        elif isinstance(raw_qrec, dict):
            qrec = raw_qrec

        cvr_raw = float(ei.get("ecom_cvr") or 0.0)
        cvr_val = max(0.0, cvr_raw)
        ecpm_raw = float(ei.get("ecpm_score") or 0.0)
        ecpm_val = max(0.0, ecpm_raw)
        rough_raw = float(ei.get("roughsort_score") or 0.0)
        rough_val = max(0.0, rough_raw)
        try:
            ctr_val = max(0.0, float(ei.get("ctr_score") or 0.0))
        except Exception:
            ctr_val = 0.0

        shw = max(0.0, float(qrec.get("sug_ecom_shw") or 0.0))
        shw_good = max(0.0, float(qrec.get("sug_ecom_shw_good") or 0.0))
        shw_live = max(0.0, float(qrec.get("sug_ecom_shw_live") or 0.0))
        ecom_intent = int(qrec.get("sug_ecom_intent") or 0)

        # Filter obvious non-product entertainment queries unless they have strong e-commerce CVR
        is_noise = any(nk in word for nk in _NON_ECOM_NOISE_KWS)
        if is_noise and cvr_val < 5e-6:
            continue
        if cvr_val <= 0 and shw <= 0 and ecpm_val <= 0:
            continue

        cat_key = cat_hint if cat_hint != "all" else classify_product_category(word)
        if cat_key == "other":
            cat_key = classify_product_category(f"{seed_kw} {word}")

        # Transparent official-signal composite score (scaled cleanly for ranking)
        cvr_idx = round(cvr_val * 1_000_000.0, 2)
        shw_idx = round(shw * 10_000.0, 2)
        ctr_idx = round(ctr_val * 10_000.0, 2)
        composite = round(cvr_idx * 2.2 + shw_idx * 1.5 + ecpm_val * 1.4 + rough_val * 2.0 + ctr_idx * 0.8, 1)

        # Intent badges strictly derived from official signals
        intent_tags: list[str] = []
        if ecom_intent > 0 or cvr_idx >= 10.0:
            intent_tags.append("高转化词")
        if shw_good > 0 and shw_good >= shw_live * 1.15:
            intent_tags.append("商城/商品卡强")
        elif shw_live > 0 and shw_live > shw_good * 1.15:
            intent_tags.append("直播带货强")
        elif shw_idx >= 20.0:
            intent_tags.append("高电商曝光")
        if ecpm_val >= 80.0:
            intent_tags.append("高商业价值")

        out.append({
            "keyword": word,
            "seed": seed_kw,
            "category": cat_key,
            "category_label": _CAT_LABEL_MAP.get(cat_key, "综合好物"),
            "ecom_cvr_index": cvr_idx,
            "ecpm_score": round(ecpm_val, 1),
            "ecom_shw_index": shw_idx,
            "shw_good_index": round(shw_good * 10_000.0, 2),
            "shw_live_index": round(shw_live * 10_000.0, 2),
            "rough_score": round(rough_val, 1),
            "ctr_index": ctr_idx,
            "composite_score": composite,
            "intent_tags": intent_tags[:3],
            "sug_position": pos_idx + 1,
            "search_url": f"https://www.douyin.com/search/{quote(word, safe='')}",
        })
    return out


def fetch_product_search_board(
    auth: DouyinAuth,
    category: str = "all",
    custom_keyword: str = "",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch real-time Douyin Product Search Board via official /aweme/v1/web/search/sug/ e-commerce ranking signals."""
    cat = category if category in SEARCH_BOARD_SEEDS else "all"
    ckw = str(custom_keyword or "").strip()[:30]
    cache_key = f"prod_search:{cat}:{ckw}"
    cached = _cache_get(cache_key, force=force_refresh)
    if cached is not None:
        return cached

    if ckw:
        # Expand user's custom product/category keyword with commercial suffix variations
        seeds = [ckw, f"{ckw}推荐", f"{ckw}爆款", f"{ckw}正品", f"{ckw}排行", f"{ckw}直播"]
        cat_hint = classify_product_category(ckw)
    else:
        seeds = list(SEARCH_BOARD_SEEDS[cat])
        cat_hint = cat

    raw_rows: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_query_sug_seed, auth, sd, cat_hint) for sd in seeds]
        for fut in as_completed(futs):
            try:
                raw_rows.extend(fut.result() or [])
            except Exception as exc:
                logger.debug(f"product search sug err: {exc}")

    # Deduplicate by keyword keeping the highest composite_score record
    dedup: dict[str, dict[str, Any]] = {}
    for row in raw_rows:
        k = row["keyword"]
        prev = dedup.get(k)
        if prev is None or row["composite_score"] > prev["composite_score"]:
            dedup[k] = row

    items = sorted(
        dedup.values(),
        key=lambda x: (x["composite_score"], x["ecom_cvr_index"], x["ecpm_score"]),
        reverse=True,
    )[:60]
    for idx, it in enumerate(items, 1):
        it["rank"] = idx

    res = {
        "board": "search",
        "category": cat,
        "category_label": _CAT_LABEL_MAP.get(cat, "全部品类"),
        "custom_keyword": ckw,
        "updated_at": datetime.now(BJ_TZ).strftime("%H:%M:%S"),
        "source_note": "数据实时采自抖音官方搜索电商模型（ecom_cvr 转化率 / eCPM 商业价值 / sug_ecom_shw 商品卡与直播曝光权重），无需登录即可获取。",
        "total": len(items),
        "items": items,
    }
    if items:
        _cache_set(cache_key, res)
    return res


# ---------- 2. Official Site-Wide 带货总榜 TOP 100 & Live Explaining Product Scanner ----------


def _get_seed_live_room(auth: DouyinAuth, skip_cache: bool = False) -> tuple[str, str]:
    """Obtain any valid live (room_id, anchor_id) seed required by webcast/ranklist/hour_detail."""
    global _LAST_SEED_ROOM
    if not skip_cache:
        with _SEED_LOCK:
            if _LAST_SEED_ROOM[0] and _LAST_SEED_ROOM[1]:
                return _LAST_SEED_ROOM

    hdrs = {"referer": "https://live.douyin.com/", "accept": "application/json, text/plain, */*"}
    for ch_id in ("1", "2", "3"):
        try:
            r = auth.request(
                "GET",
                "https://live.douyin.com/webcast/feed/",
                params={
                    "aid": "6383",
                    "app_name": "douyin_web",
                    "live_id": "1",
                    "device_platform": "web",
                    "channel_id": ch_id,
                    "count": "10",
                },
                headers=hdrs,
                verify=False,
                timeout=8,
            )
            if r.status_code == 200 and r.text and r.text.strip().startswith("{"):
                j = r.json()
                for item in (j.get("data") or []):
                    rd = (item or {}).get("data") or {}
                    ow = rd.get("owner") or {}
                    rid = str(rd.get("id_str") or rd.get("id") or "").strip()
                    aid = str(ow.get("id_str") or ow.get("id") or "").strip()
                    if rid and aid:
                        with _SEED_LOCK:
                            _LAST_SEED_ROOM = (rid, aid)
                        return rid, aid
        except Exception as exc:
            logger.debug(f"ranklist seed feed ch={ch_id} err: {exc}")

    for wrid in _FALLBACK_SEED_WEB_RIDS:
        try:
            ri, _ = DouyinAPI.get_live_info(auth, wrid)
            if isinstance(ri, dict):
                rid = str(ri.get("room_id") or "").strip()
                aid = str(ri.get("anchor_id") or "").strip()
                if rid and aid:
                    with _SEED_LOCK:
                        _LAST_SEED_ROOM = (rid, aid)
                    return rid, aid
        except Exception as exc:
            logger.debug(f"ranklist seed fallback wrid={wrid} err: {exc}")

    return "", ""


def _fetch_official_ecom_ranklist(cookie: str = "", force_refresh: bool = False) -> list[dict[str, Any]]:
    """
    Fetch Douyin's official site-wide 带货总榜 TOP 100 (ranklist_type=2).
    Works live even without a login cookie.
    """
    global _LAST_SEED_ROOM
    cache_key = "official_ecom_rt2"
    cached = _cache_get(cache_key, force=force_refresh, ttl=60.0)
    if cached is not None:
        return [dict(x) for x in cached]

    auth = _get_thread_auth(cookie)
    hdrs = {"referer": "https://live.douyin.com/", "accept": "application/json, text/plain, */*"}
    ranks: list[dict[str, Any]] = []

    for attempt in range(2):
        seed_rid, seed_aid = _get_seed_live_room(auth, skip_cache=(attempt > 0))
        if not seed_rid or not seed_aid:
            continue
        try:
            r = auth.request(
                "GET",
                "https://live.douyin.com/webcast/ranklist/hour_detail/",
                params={
                    "aid": "6383",
                    "app_name": "douyin_web",
                    "live_id": "1",
                    "device_platform": "web",
                    "ranklist_type": "2",
                    "room_id": seed_rid,
                    "anchor_id": seed_aid,
                },
                headers=hdrs,
                verify=False,
                timeout=12,
            )
            if r.status_code != 200 or not r.text or not r.text.strip().startswith("{"):
                continue
            j = r.json()
            if j.get("status_code") == 0:
                ranks = (j.get("data") or {}).get("ranks") or []
                if ranks:
                    break
            else:
                logger.debug(f"rt=2 ranklist attempt={attempt} sc={j.get('status_code')}")
        except Exception as exc:
            logger.debug(f"rt=2 ranklist attempt={attempt} err: {exc}")

    rooms: list[dict[str, Any]] = []
    seen_rids: set[str] = set()
    first_valid_seed: tuple[str, str] | None = None
    for idx, rk in enumerate(ranks, 1):
        if not isinstance(rk, dict):
            continue
        u = rk.get("user") or {}
        if not isinstance(u, dict):
            continue
        own_rids = (u.get("own_room") or {}).get("room_ids_str") or []
        rid = str(own_rids[0] if own_rids else "").strip()
        aid = str(u.get("id_str") or u.get("id") or "").strip()
        if not aid and not rid:
            continue
        dedup_k = rid or f"aid:{aid}"
        if dedup_k in seen_rids:
            continue
        seen_rids.add(dedup_k)

        if rid and aid and first_valid_seed is None:
            first_valid_seed = (rid, aid)

        sec_uid = str(u.get("sec_uid") or "").strip()
        wrid = str(u.get("web_rid") or "").strip()
        disp_id = str(u.get("display_id") or "").strip()
        nickname = str(u.get("nickname") or "带货主播").strip()
        av_list = (u.get("avatar_thumb") or {}).get("url_list") or [""]
        avatar = str(av_list[0] if av_list else "").strip()
        score_str = str(rk.get("score_str") or "").strip()
        score_num = _parse_int_num(score_str)
        rank_num = int(rk.get("index") or rk.get("rank") or idx)
        cat_key = classify_product_category(nickname)
        room_url = (
            f"https://live.douyin.com/{wrid}"
            if wrid
            else (f"https://www.douyin.com/user/{sec_uid}" if sec_uid else "https://live.douyin.com/")
        )
        rooms.append({
            "rank": rank_num,
            "room_id": rid,
            "web_rid": wrid,
            "anchor_id": aid,
            "sec_uid": sec_uid,
            "anchor_name": nickname,
            "display_id": disp_id,
            "avatar": avatar,
            "score_str": score_str,
            "score_num": score_num,
            "category": cat_key,
            "category_label": _CAT_LABEL_MAP.get(cat_key, "综合好物"),
            "room_url": room_url,
            "monitor_target": wrid,
            "top_product_id": "",
            "top_product_title": "",
            "top_product_cover": "",
            "top_product_price": 0.0,
            "top_product_sales": 0,
            "top_product_explaining": False,
        })

    rooms.sort(key=lambda x: (x["rank"] if x["rank"] > 0 else 9999))
    if first_valid_seed:
        with _SEED_LOCK:
            _LAST_SEED_ROOM = first_valid_seed
    if rooms:
        _cache_set(cache_key, rooms)
    return [dict(x) for x in rooms]


def _extract_cover_url(raw: Any) -> str:
    if isinstance(raw, dict):
        urls = raw.get("url_list") or []
        return str(urls[0] if urls else "").strip()
    return str(raw or "").strip()


def _extract_promo_tags(pr: dict[str, Any]) -> list[str]:
    tags: list[str] = []
    ph = str(pr.get("price_header") or "").strip()
    if ph and len(ph) <= 10:
        tags.append(ph)
    et = str(pr.get("elastic_title") or "").strip()
    if et and len(et) <= 16 and et not in tags:
        tags.append(et)
    for src_key in ("discount_label", "tag_list", "benefit_tags"):
        for tg in (pr.get(src_key) or []):
            txt = ""
            if isinstance(tg, dict):
                txt = str(tg.get("text") or tg.get("title") or "").strip()
            elif isinstance(tg, str):
                txt = tg.strip()
            if txt and len(txt) <= 18 and txt not in tags:
                tags.append(txt)
            if len(tags) >= 3:
                return tags
    rit = pr.get("rit_tags")
    if isinstance(rit, dict):
        for arr in rit.values():
            if not isinstance(arr, list):
                continue
            for tg in arr:
                if isinstance(tg, dict):
                    txt = str(tg.get("text") or "").strip()
                    if txt and len(txt) <= 18 and txt not in tags:
                        tags.append(txt)
                    if len(tags) >= 3:
                        return tags
    return tags[:3]


def _scan_room_promotions(
    room: dict[str, Any],
    cookie: str,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """
    Fetch the currently explaining product card (/live/promotions/pop/v3/) for one live room.
    - aid=6383 returns `promotions` (list) with exact `hot_atmosphere.sale_num` and web `detail_url`,
      but sets `min_price=-1`.
    - When `min_price <= 0`, pairs with aid=1128 to retrieve exact `min_price` & `regular_price` in fen.
    Returns (products, need_login, waf_blocked).
    """
    rid = str(room.get("room_id") or "").strip()
    aid = str(room.get("anchor_id") or "").strip()
    suid = str(room.get("sec_uid") or "").strip()
    wrid = str(room.get("web_rid") or "").strip()
    if not _has_login_cookie(cookie):
        return [], True, False
    if not rid or not aid:
        return [], False, False

    auth = _get_thread_auth(cookie)
    referer = f"https://live.douyin.com/{wrid}" if wrid else "https://live.douyin.com/"
    hdrs = {"referer": referer, "accept": "application/json, text/plain, */*"}
    pop_url = "https://live.douyin.com/live/promotions/pop/v3/"

    try:
        r6 = auth.request(
            "GET",
            pop_url,
            params={
                "aid": "6383",
                "live_id": "1",
                "device_platform": "web",
                "room_id": rid,
                "author_id": aid,
                "sec_author_id": suid,
            },
            headers=hdrs,
            verify=False,
            timeout=7,
        )
        if r6.status_code in (403, 429, 444):
            return [], False, True
        if r6.status_code != 200 or not r6.text or not r6.text.strip().startswith("{"):
            return [], False, False
        j6 = r6.json()
        if not isinstance(j6, dict):
            return [], False, False
        if _is_login_required_payload(j6):
            return [], True, False
        raw_promos = j6.get("promotions") or (j6.get("data") or {}).get("promotions") or []
        if not raw_promos:
            single = j6.get("promotion") or (j6.get("data") or {}).get("promotion")
            if isinstance(single, dict) and (single.get("product_id") or single.get("promotion_id")):
                raw_promos = [single]
        promos = [p for p in raw_promos if isinstance(p, dict)]
        if not promos:
            return [], False, False
    except Exception as exc:
        logger.debug(f"pop/v3 aid=6383 err rid={rid}: {exc}")
        return [], False, False

    # Check if any card is missing exact fen price (aid=6383 commonly sends min_price=-1)
    need_price_lookup = any(
        _parse_fen_to_yuan(pr.get("min_price") if pr.get("min_price") not in (None, -1) else pr.get("price")) <= 0
        for pr in promos
    )
    price_map: dict[str, tuple[float, float]] = {}
    if need_price_lookup:
        try:
            r1 = auth.request(
                "GET",
                pop_url,
                params={
                    "aid": "1128",
                    "room_id": rid,
                    "author_id": aid,
                    "sec_author_id": suid,
                },
                headers=hdrs,
                verify=False,
                timeout=7,
            )
            if r1.status_code == 200 and r1.text and r1.text.strip().startswith("{"):
                j1 = r1.json()
                if isinstance(j1, dict) and not _is_login_required_payload(j1):
                    p1_list = j1.get("promotions") or (j1.get("data") or {}).get("promotions") or []
                    for p1 in p1_list:
                        if not isinstance(p1, dict):
                            continue
                        mp = _parse_fen_to_yuan(p1.get("min_price") if p1.get("min_price") not in (None, -1) else p1.get("price"))
                        rp = _parse_fen_to_yuan(p1.get("regular_price") or p1.get("market_price"))
                        if mp > 0 or rp > 0:
                            k_promo = str(p1.get("promotion_id") or "").strip()
                            k_prod = str(p1.get("product_id") or "").strip()
                            if k_promo:
                                price_map[k_promo] = (mp, rp)
                            if k_prod:
                                price_map[k_prod] = (mp, rp)
                            price_map.setdefault("__first__", (mp, rp))
        except Exception as exc:
            logger.debug(f"pop/v3 aid=1128 err rid={rid}: {exc}")

    out: list[dict[str, Any]] = []
    now_str = datetime.now(BJ_TZ).strftime("%H:%M:%S")
    for pr in promos:
        pid = str(pr.get("product_id") or pr.get("promotion_id") or "").strip()
        promo_id = str(pr.get("promotion_id") or pid).strip()
        title = str(pr.get("title") or "").strip()
        if not pid or not title:
            continue

        price = _parse_fen_to_yuan(pr.get("min_price") if pr.get("min_price") not in (None, -1) else pr.get("price"))
        reg_price = _parse_fen_to_yuan(pr.get("regular_price") or pr.get("market_price"))
        if price <= 0 or reg_price <= 0:
            pm = price_map.get(promo_id) or price_map.get(pid) or (price_map.get("__first__") if len(promos) == 1 else None)
            if pm:
                if price <= 0 and pm[0] > 0:
                    price = pm[0]
                if reg_price <= 0 and pm[1] > 0:
                    reg_price = pm[1]

        hot_atm = pr.get("hot_atmosphere") if isinstance(pr.get("hot_atmosphere"), dict) else {}
        hot_sale = _parse_int_num(hot_atm.get("sale_num") or hot_atm.get("num"))
        sales_tot = max(hot_sale, _parse_int_num(pr.get("sales") or pr.get("sales_number")))

        raw_detail = str(pr.get("detail_url") or "").strip()
        if raw_detail.startswith("http"):
            detail_url = raw_detail
        else:
            detail_url = f"https://ecom.douyin.com/ecommerce/trade/detail/index.html?id={promo_id or pid}"

        cover = _extract_cover_url(pr.get("cover") or pr.get("small_cover"))
        raw_cat = str(pr.get("first_cid_name") or pr.get("category_name") or "").strip()
        cat_key = classify_product_category(title, raw_cat)
        out.append({
            "product_id": pid,
            "promotion_id": promo_id,
            "title": title,
            "cover": cover,
            "price": round(price, 2),
            "regular_price": round(reg_price, 2),
            "price_header": str(pr.get("price_header") or "").strip()[:32],
            "sales_live": hot_sale,
            "sales_total": sales_tot,
            "category": cat_key,
            "raw_category": raw_cat,
            "benefit_tags": _extract_promo_tags(pr),
            "detail_url": detail_url,
            "anchor_name": str(room.get("anchor_name") or "").strip(),
            "anchor_id": aid,
            "anchor_rank": int(room.get("rank") or 0),
            "anchor_score_str": str(room.get("score_str") or "").strip(),
            "room_id": rid,
            "web_rid": str(room.get("web_rid") or "").strip(),
            "anchors": [str(room.get("anchor_name") or "").strip()] if room.get("anchor_name") else [],
            "room_ids": [rid],
            "is_explaining": True,
            "updated_at": now_str,
        })
    return out, False, False


def refresh_site_wide_product_boards(
    db: Any,
    cookie: str,
    max_rooms: int = 100,
    force: bool = False,
    min_interval_sec: float = 540.0,
) -> dict[str, Any]:
    """
    Scan Douyin's official site-wide 带货总榜 TOP 100 rooms concurrently and upsert
    captured live explaining products into SQLite `site_ecom_products`.
    Single-flight coalesced via `_SITE_SCAN_LOCK` to prevent duplicate bursts.
    """
    if not _has_login_cookie(cookie):
        return {
            "ok": False,
            "skipped": True,
            "need_login": True,
            "scanned_rooms": 0,
            "hit_rooms": 0,
            "saved": 0,
        }

    with _SITE_SCAN_LOCK:
        now = time.time()
        waf_until = float(_LAST_SCAN_META.get("waf_cooldown_until") or 0.0)
        if not force and now < waf_until:
            return {
                "ok": True,
                "skipped": True,
                "waf_cooldown": True,
                "need_login": False,
                "scanned_rooms": int(_LAST_SCAN_META.get("scanned_rooms") or 0),
                "hit_rooms": int(_LAST_SCAN_META.get("hit_rooms") or 0),
                "saved": int(_LAST_SCAN_META.get("saved") or 0),
            }
        meta = db.get_site_ecom_meta() if (db is not None and hasattr(db, "get_site_ecom_meta")) else {}
        last_ts = max(float(_LAST_SCAN_META.get("ts") or 0.0), float(meta.get("last_scan_ts") or 0.0))
        if not force and meta.get("count_24h", 0) > 0 and (now - last_ts) < float(min_interval_sec):
            return {
                "ok": True,
                "skipped": True,
                "need_login": False,
                "scanned_rooms": int(_LAST_SCAN_META.get("scanned_rooms") or 0),
                "hit_rooms": int(_LAST_SCAN_META.get("hit_rooms") or 0),
                "saved": int(_LAST_SCAN_META.get("saved") or 0),
            }

        rooms = _fetch_official_ecom_ranklist(cookie=cookie, force_refresh=force)
        targets = [rm for rm in rooms[: max(1, min(100, int(max_rooms or 100)))] if rm.get("room_id") and rm.get("anchor_id")]
        if not targets:
            return {
                "ok": False,
                "skipped": False,
                "need_login": False,
                "scanned_rooms": 0,
                "hit_rooms": 0,
                "saved": 0,
            }

        login_failed = threading.Event()
        waf_tripped = threading.Event()
        waf_hits = 0
        waf_lock = threading.Lock()
        scanned = 0
        hit_rooms = 0
        dedup: dict[str, dict[str, Any]] = {}

        def _worker(rm: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, bool]:
            nonlocal waf_hits
            if login_failed.is_set() or waf_tripped.is_set():
                return [], False, False
            time.sleep(0.15)
            prods, req_login, is_waf = _scan_room_promotions(rm, cookie)
            if req_login:
                login_failed.set()
            if is_waf:
                with waf_lock:
                    waf_hits += 1
                    if waf_hits >= 3:
                        waf_tripped.set()
            return prods, req_login, is_waf

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_worker, rm) for rm in targets]
            for fut in as_completed(futs):
                try:
                    prods, req_login, is_waf = fut.result()
                except Exception:
                    continue
                if req_login or is_waf:
                    continue
                scanned += 1
                if prods:
                    hit_rooms += 1
                for p in prods:
                    pid = p["product_id"]
                    prev = dedup.get(pid)
                    if prev is None:
                        dedup[pid] = p
                    else:
                        if p["price"] > 0 and prev["price"] <= 0:
                            prev["price"] = p["price"]
                        if p["regular_price"] > 0 and prev["regular_price"] <= 0:
                            prev["regular_price"] = p["regular_price"]
                        if not prev["cover"] and p["cover"]:
                            prev["cover"] = p["cover"]
                        prev["sales_live"] = max(prev["sales_live"], p["sales_live"])
                        prev["sales_total"] = max(prev["sales_total"], p["sales_total"])
                        for an in p.get("anchors") or []:
                            if an and an not in prev["anchors"]:
                                prev["anchors"].append(an)
                        for rr in p.get("room_ids") or []:
                            if rr and rr not in prev["room_ids"]:
                                prev["room_ids"].append(rr)
                        # Prefer the higher-ranked (smaller rank number) official room as primary display
                        if 0 < p["anchor_rank"] < (prev["anchor_rank"] or 9999):
                            prev["anchor_rank"] = p["anchor_rank"]
                            prev["anchor_score_str"] = p["anchor_score_str"]
                            prev["anchor_name"] = p["anchor_name"]
                            prev["anchor_id"] = p["anchor_id"]
                            prev["room_id"] = p["room_id"]

        items = list(dedup.values())
        need_login = login_failed.is_set() and not items
        waf_blocked = waf_tripped.is_set() and not items
        saved = 0
        if db is not None and items and hasattr(db, "upsert_site_ecom_products"):
            saved = db.upsert_site_ecom_products(items, scan_ts=time.time(), mark_others_not_explaining=True)
            _cache_delete("live_ecom_rooms")

        if waf_blocked:
            streak = min(4, int(_LAST_SCAN_META.get("waf_streak") or 0) + 1)
            cooldown_sec = min(3600, 1800 * streak)
            _LAST_SCAN_META.update({
                "ts": time.time(),
                "scanned_rooms": scanned,
                "hit_rooms": hit_rooms,
                "saved": saved,
                "need_login": False,
                "waf_blocked": True,
                "waf_streak": streak,
                "waf_cooldown_until": time.time() + cooldown_sec,
            })
            logger.warning(
                f"全站商品榜单采集触发风控限流 (HTTP 444/429，累计 {waf_hits} 次)，已立即熔断并冷却 {cooldown_sec // 60} 分钟（保留现有缓存商品库）"
            )
        else:
            _LAST_SCAN_META.update({
                "ts": time.time() if (items or not need_login) else float(_LAST_SCAN_META.get("ts") or 0.0),
                "scanned_rooms": scanned,
                "hit_rooms": hit_rooms,
                "saved": saved,
                "need_login": need_login,
                "waf_blocked": False,
                "waf_streak": 0 if items else int(_LAST_SCAN_META.get("waf_streak") or 0),
                "waf_cooldown_until": 0.0,
            })
            if need_login:
                logger.warning("全站商品榜单采集跳过：当前抖音 Cookie 登录态已失效")
            else:
                logger.info(
                    f"全站商品榜单采集完成: 扫描官方带货榜 {scanned}/{len(targets)} 间，"
                    f"命中在讲商品 {hit_rooms} 间，去重入库 {saved} 品"
                )
        return {
            "ok": not need_login and not waf_blocked,
            "skipped": False,
            "need_login": need_login,
            "waf_blocked": waf_blocked,
            "scanned_rooms": scanned,
            "hit_rooms": hit_rooms,
            "saved": saved,
            "items": items,
        }


def fetch_live_ecom_rooms_board(
    cookie: str = "",
    force_refresh: bool = False,
    db: Any = None,
) -> dict[str, Any]:
    """Fetch official site-wide Real-Time Live E-Commerce Rooms Board (抖音官方带货总榜 TOP 100)."""
    has_login = _has_login_cookie(cookie)
    need_login = not has_login

    if has_login and db is not None and hasattr(db, "get_site_ecom_meta"):
        meta = db.get_site_ecom_meta()
        stale = (meta.get("count_24h", 0) == 0) or ((time.time() - float(meta.get("last_scan_ts") or 0.0)) >= 600.0)
        if force_refresh or stale:
            scan_res = refresh_site_wide_product_boards(
                db, cookie, max_rooms=100, force=force_refresh, min_interval_sec=30.0 if force_refresh else 600.0
            )
            if scan_res.get("need_login"):
                need_login = True

    rooms = _fetch_official_ecom_ranklist(cookie=cookie, force_refresh=force_refresh)
    by_room: dict[str, dict[str, Any]] = {}
    if db is not None and hasattr(db, "get_latest_site_ecom_by_room"):
        try:
            by_room = db.get_latest_site_ecom_by_room(hours=3.0)
        except Exception as exc:
            logger.debug(f"get_latest_site_ecom_by_room err: {exc}")
    elif has_login and rooms:
        # Fallback enrichment when invoked without DB
        with ThreadPoolExecutor(max_workers=6) as pool:
            fmap = {pool.submit(_scan_room_promotions, rm, cookie): rm for rm in rooms[:15]}
            for fut in as_completed(fmap):
                rm = fmap[fut]
                try:
                    prods, req_login, _waf = fut.result()
                    if req_login:
                        need_login = True
                    if prods:
                        by_room[rm["room_id"]] = prods[0]
                except Exception:
                    pass

    with_prod = 0
    million_plus = 0
    for rm in rooms:
        if rm.get("score_num", 0) >= 1_000_000 or "100万+" in (rm.get("score_str") or ""):
            million_plus += 1
        prod = by_room.get(rm.get("room_id") or "") or by_room.get(f"aid:{rm.get('anchor_id') or ''}")
        if prod:
            with_prod += 1
            rm["top_product_id"] = str(prod.get("product_id") or "")
            rm["top_product_title"] = str(prod.get("title") or "")
            rm["top_product_cover"] = str(prod.get("cover") or "")
            rm["top_product_price"] = round(float(prod.get("price") or 0.0), 2)
            rm["top_product_sales"] = int(prod.get("sales_live") or prod.get("sales_total") or 0)
            rm["top_product_explaining"] = bool(prod.get("is_explaining", False))
            if rm["category"] == "other" and rm["top_product_title"]:
                rm["category"] = classify_product_category(rm["top_product_title"])
                rm["category_label"] = _CAT_LABEL_MAP.get(rm["category"], "综合好物")

    # If DB already has fresh explaining product data (e.g. from admin background scan), don't alarm non-admin viewers
    if not has_login and with_prod > 0:
        need_login = False

    return {
        "board": "live_ecom",
        "updated_at": datetime.now(BJ_TZ).strftime("%H:%M:%S"),
        "need_login": need_login,
        "total": len(rooms),
        "million_plus_count": million_plus,
        "with_product_count": with_prod,
        "items": rooms[:100],
        "source_note": "同步自抖音官方「带货总榜 TOP 100」（全站实时排名与带货热度，无需登录即可查看）；配置有效抖音登录态 Cookie 后同步显示各榜上直播间当前在讲主推商品。",
    }


# ---------- 3. 全站 24 小时热卖榜 (hot_24h) & 全站商品销量榜 (sales) ----------


def fetch_product_hot_and_sales_board(
    db: Any,
    cookie: str = "",
    board_mode: str = "hot_24h",  # "hot_24h" | "sales"
    sort_by: str = "hot",         # "hot" | "sales" | "gmv" | "high_price" | "explain"
    category: str = "all",
    price_band: str = "all",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """
    Build strictly Douyin SITE-WIDE 24h Hot-Selling Product Board & Product Sales Board.
    Queries ONLY `site_ecom_products` (rolling captures from Douyin's official 带货总榜 TOP 100)
    — NEVER mixes in any user's personal monitored rooms or `ecom_products` table!
    """
    mode = "sales" if board_mode == "sales" else "hot_24h"
    has_login = _has_login_cookie(cookie)
    now = time.time()
    meta = db.get_site_ecom_meta() if (db is not None and hasattr(db, "get_site_ecom_meta")) else {
        "count_24h": 0, "count_all": 0, "last_scan_ts": 0.0
    }

    scan_need_login = False
    last_scan_ts = float(meta.get("last_scan_ts") or 0.0)
    is_stale = (meta.get("count_24h", 0) == 0) or ((now - last_scan_ts) >= 600.0)
    if has_login and (force_refresh or is_stale):
        scan_res = refresh_site_wide_product_boards(
            db,
            cookie,
            max_rooms=100,
            force=force_refresh,
            min_interval_sec=30.0 if force_refresh else 600.0,
        )
        scan_need_login = bool(scan_res.get("need_login", False))
        if db is not None and hasattr(db, "get_site_ecom_meta"):
            meta = db.get_site_ecom_meta()
            last_scan_ts = float(meta.get("last_scan_ts") or 0.0)

    # Show login banner if caller's cookie was rejected, OR if no login cookie and shared catalog is empty/stale > 1h
    need_login = bool(
        scan_need_login
        or (not has_login and (meta.get("count_24h", 0) == 0 or (now - last_scan_ts) > 3600.0))
    )

    window_hours = 24.0 if mode == "hot_24h" else 168.0
    rows: list[dict[str, Any]] = []
    if db is not None and hasattr(db, "query_site_ecom_products"):
        try:
            rows = db.query_site_ecom_products(hours=window_hours, limit=800)
        except Exception as exc:
            logger.debug(f"query_site_ecom_products err: {exc}")

    all_items: list[dict[str, Any]] = []
    cat_counts: dict[str, int] = {}
    for r in rows:
        pid = str(r.get("product_id") or "").strip()
        promo_id = str(r.get("promotion_id") or pid).strip()
        title = str(r.get("title") or "").strip()
        if not pid or not title:
            continue
        pr = max(0.0, round(float(r.get("price") or 0.0), 2))
        rp = max(0.0, round(float(r.get("regular_price") or 0.0), 2))
        sales_live = max(0, int(r.get("sales_live") or 0))
        sales_tot = max(sales_live, int(r.get("sales_total") or 0))
        anchor_rank = max(0, int(r.get("anchor_rank") or 0))
        anchor_score_str = str(r.get("anchor_score_str") or "").strip()
        seen_count = max(1, int(r.get("seen_count") or 1))
        is_exp = bool(r.get("is_explaining", False))
        anchors = list(r.get("anchors") or [])
        if not anchors and r.get("anchor_name"):
            anchors = [str(r["anchor_name"]).strip()]
        room_ids = list(r.get("room_ids") or [])
        room_cnt = max(1, len([x for x in room_ids if x]))
        cat_key = str(r.get("category") or "other")
        if cat_key not in _CAT_LABEL_MAP:
            cat_key = classify_product_category(title, str(r.get("raw_category") or ""))

        discount_label = ""
        if rp > pr > 0 and (pr / rp) <= 0.96:
            discount_label = f"{(pr / rp) * 10:.1f}折"

        gmv_24h = round(sales_live * pr, 2) if (sales_live > 0 and pr > 0) else 0.0
        total_est_gmv = round(sales_tot * pr, 2) if (sales_tot > 0 and pr > 0) else 0.0

        # Transparent site-wide heat score strictly derived from official signals
        rank_bonus = (101 - anchor_rank) * 5.0 if 1 <= anchor_rank <= 100 else 0.0
        hot_score = (
            sales_live * 10.0
            + rank_bonus
            + (300.0 if is_exp else 0.0)
            + min(seen_count, 60) * 40.0
            + max(0, room_cnt - 1) * 500.0
        )

        detail_url = str(r.get("detail_url") or "").strip()
        if not detail_url.startswith("http"):
            detail_url = f"https://ecom.douyin.com/ecommerce/trade/detail/index.html?id={promo_id or pid}"

        cat_counts[cat_key] = cat_counts.get(cat_key, 0) + 1
        all_items.append({
            "product_id": pid,
            "promotion_id": promo_id,
            "title": title,
            "cover": str(r.get("cover") or "").strip(),
            "price": pr,
            "regular_price": rp,
            "discount_label": discount_label,
            "sales_total": sales_tot,
            "sales_24h": sales_live,
            "gmv_24h": gmv_24h,
            "total_est_gmv": total_est_gmv,
            "explain_count": seen_count,
            "is_explaining": is_exp,
            "room_count": room_cnt,
            "anchor_name": " / ".join(anchors[:2]) if anchors else "-",
            "anchor_rank": anchor_rank,
            "anchor_score_str": anchor_score_str,
            "category": cat_key,
            "category_label": _CAT_LABEL_MAP.get(cat_key, "综合好物"),
            "benefit_tags": list(r.get("benefit_tags") or [])[:3],
            "detail_url": detail_url,
            "source_label": f"带货榜 #{anchor_rank}" if 1 <= anchor_rank <= 100 else "全站带货榜",
            "is_within_24h": bool(r.get("is_within_24h", True)),
            "hot_score": round(hot_score, 1),
            "updated_at": str(r.get("updated_at") or ""),
        })

    working = list(all_items)
    if category and category != "all":
        working = [x for x in working if x["category"] == category]
    if price_band and price_band != "all":
        working = [x for x in working if _price_matches_band(x["price"], price_band)]

    if sort_by == "sales" or (mode == "sales" and sort_by == "hot"):
        working.sort(key=lambda x: (x["sales_total"], x["sales_24h"], x["total_est_gmv"], x["price"]), reverse=True)
    elif sort_by == "gmv":
        working.sort(key=lambda x: (x["total_est_gmv"], x["gmv_24h"], x["sales_total"], x["price"]), reverse=True)
    elif sort_by == "high_price":
        working = [x for x in working if x["price"] >= 199]
        working.sort(key=lambda x: (x["price"], x["sales_total"], x["hot_score"]), reverse=True)
    elif sort_by == "explain":
        working.sort(key=lambda x: (1 if x["is_explaining"] else 0, x["explain_count"], x["sales_24h"], x["hot_score"]), reverse=True)
    else:
        working.sort(key=lambda x: (x["hot_score"], x["sales_24h"], x["total_est_gmv"], x["price"]), reverse=True)

    working = working[:200]
    for idx, it in enumerate(working, 1):
        it["rank"] = idx

    prices_pos = [x["price"] for x in working if x["price"] > 0]
    last_scan_str = datetime.fromtimestamp(last_scan_ts, BJ_TZ).strftime("%m-%d %H:%M:%S") if last_scan_ts > 0 else ""
    summary = {
        "total_products": len(working),
        "catalog_24h_count": int(meta.get("count_24h") or 0),
        "catalog_7d_count": int(meta.get("count_all") or 0),
        "scanned_rooms": int(_LAST_SCAN_META.get("scanned_rooms") or 0),
        "hit_rooms": int(_LAST_SCAN_META.get("hit_rooms") or 0),
        "avg_price": round(sum(prices_pos) / len(prices_pos), 1) if prices_pos else 0.0,
        "sum_sales_24h": sum(x["sales_24h"] for x in working),
        "sum_sales_total": sum(x["sales_total"] for x in working),
        "sum_est_gmv": round(sum(x["total_est_gmv"] for x in working), 2),
        "category_counts": cat_counts,
        "last_scan_at": last_scan_str,
        "window_label": "近 24 小时滚动" if mode == "hot_24h" else "近 7 天滚动",
    }

    return {
        "board": mode,
        "scope": "site_wide",
        "sort_by": sort_by,
        "category": category,
        "price_band": price_band,
        "updated_at": datetime.now(BJ_TZ).strftime("%H:%M:%S"),
        "need_login_for_live_scan": need_login,
        "summary": summary,
        "categories": [{"key": k, "label": lbl, "count": cat_counts.get(k, 0)} for k, lbl in PRODUCT_CATEGORIES],
        "items": working,
    }


# ---------- 4. 官方种草热词榜 (seeding) ----------


def fetch_product_seeding_board(
    auth: DouyinAuth,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch official Douyin Seeding / Shopping Trend Words Board (官方种草榜)."""
    data = fetch_hot_search_board(auth, sub_board="seeding", force_refresh=force_refresh)
    items = []
    for it in (data.get("items") or []):
        row = dict(it)
        cat = classify_product_category(row.get("word") or "")
        row["category"] = cat
        row["category_label"] = _CAT_LABEL_MAP.get(cat, "种草趋势")
        items.append(row)
    return {
        "board": "seeding",
        "updated_at": data.get("updated_at") or datetime.now(BJ_TZ).strftime("%H:%M:%S"),
        "active_time": data.get("active_time") or "",
        "total": len(items),
        "items": items,
        "source_note": "同步自抖音官方种草热榜（board_type=2, board_sub_type=seeding），支持一键商品链接/关键词分析或短视频受众拆解。",
    }
