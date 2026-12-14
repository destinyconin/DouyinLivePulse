# -*- coding: utf-8 -*-
"""
Douyin Short-Video & Audience Portrait Analytics Engine.

Capabilities (all built on live-verified public/web Douyin endpoints):
1. Creator & Works Analytics (/aweme/v1/web/general/search/single/, /discover/search/, /user/profile/other/):
   - Creator profile (followers, total likes, works count, verified org, live status, like/follower ratio)
   - Recent & top works list (digg, comment, share, collect, recommend, duration, BGM, hashtags, commerce/ad tag)
   - Publish-hour distribution, hashtag cloud, duration buckets
2. Single Video Deep-Dive & Real Audience Portrait (/aweme/v1/web/comment/list/, /user/profile/other/, /aweme/related/):
   - Supports raw aweme_id, douyin.com/video/..., v.douyin.com short links, or full share copy text
   - Real Comment IP Geographic Distribution (ip_label -> Province/Region Top 15)
   - Sampled Active Commenter Demographics (real gender, real user_age buckets & avg age, city/region,
     follower tiers, and public Apple ID binding signal with transparent OS-privacy disclaimer)
   - Comment NLP (hot words Top 20, pre-sale question clustering, purchase intent, sentiment & negative alerts, top comments)
   - Related short videos discovery
"""

from __future__ import annotations

import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from loguru import logger

from app.analytics_engine import (
    NEGATIVE_ALERT_KWS,
    PRESALE_RULES,
    PURCHASE_INTENT_KWS,
    age_bucket_label,
    extract_cn_keywords,
    lookup_profile_cached,
    normalize_region_name,
)

BJ_TZ = ZoneInfo("Asia/Shanghai")

# Ensure vendor douyin_spider is importable
_VENDOR_DIR = str(Path(__file__).resolve().parent.parent / "vendor" / "douyin_spider")
if _VENDOR_DIR not in sys.path:
    sys.path.insert(0, _VENDOR_DIR)

from builder.auth import DouyinAuth  # noqa: E402
from builder.header import HeaderBuilder, HeaderType  # noqa: E402
from builder.params import Params  # noqa: E402

DIRECT_PROXIES = {"http": None, "https": None}

POSITIVE_CMT_KWS = (
    "好用", "好吃", "喜欢", "好看", "不错", "推荐", "回购", "复购", "支持",
    "太香", "划算", "值", "真棒", "满意", "爱了", "优秀", "厉害", "正品", "舒服",
)


def _signed_web_get(
    auth: DouyinAuth,
    api_path: str,
    params_dict: dict[str, Any],
    referer: str = "https://www.douyin.com/",
    timeout: int = 12,
    use_platform: bool = True,
) -> dict[str, Any] | None:
    try:
        p = Params({k: str(v) for k, v in params_dict.items()})
        if use_platform:
            p.with_platform(auth=auth, url=referer)
        else:
            p.with_web_id(auth, referer)
        p.with_ms_token()
        p.with_a_bogus(host="www.douyin.com")
        hdrs = HeaderBuilder().build(HeaderType.GET).set_referer(referer)
        r = auth.request(
            "GET",
            f"https://www.douyin.com{api_path}",
            params=p.get(),
            headers=hdrs.get(),
            verify=False,
            timeout=timeout,
        )
        if r.status_code == 200 and r.text and r.text.strip().startswith("{"):
            return r.json()
    except Exception as exc:
        logger.debug(f"Douyin web GET {api_path} err: {exc}")
    return None


def fetch_user_profile_web(auth: DouyinAuth, sec_uid: str, timeout: int = 8) -> dict[str, Any] | None:
    """Fetch public Douyin user profile via /aweme/v1/web/user/profile/other/ (verified HTTP 200)."""
    su = str(sec_uid or "").strip()
    if not su:
        return None
    referer = f"https://www.douyin.com/user/{su}"
    data = _signed_web_get(
        auth,
        "/aweme/v1/web/user/profile/other/",
        {
            "device_platform": "webapp",
            "aid": "6383",
            "channel": "channel_pc_web",
            "publish_video_strategy_type": "2",
            "source": "channel_pc_web",
            "sec_user_id": su,
            "personal_center_strategy": "1",
        },
        referer=referer,
        timeout=timeout,
        use_platform=False,
    )
    if not isinstance(data, dict):
        return None
    u = data.get("user")
    if not isinstance(u, dict) or not u.get("nickname"):
        return None
    av = ((u.get("avatar_thumb") or {}).get("url_list") or [""])[0]
    return {
        "uid": str(u.get("uid") or ""),
        "sec_uid": str(u.get("sec_uid") or su),
        "nickname": str(u.get("nickname") or ""),
        "unique_id": str(u.get("unique_id") or u.get("short_id") or ""),
        "avatar": av,
        "signature": str(u.get("signature") or "").strip(),
        "enterprise_verify": str(u.get("enterprise_verify_reason") or u.get("custom_verify") or "").strip(),
        "gender": int(u.get("gender") or 0),
        "user_age": int(u.get("user_age") or -1),
        "city": str(u.get("city") or "").strip(),
        "province": str(u.get("province") or "").strip(),
        "district": str(u.get("district") or "").strip(),
        "store_region": str(u.get("store_region") or "").strip(),
        "ip_location": str(u.get("ip_location") or "").strip(),
        "school_name": str(u.get("school_name") or "").strip(),
        "apple_account": int(u.get("apple_account") or 0),
        "follower_count": int(u.get("follower_count") or u.get("mplatform_followers_count") or 0),
        "following_count": int(u.get("following_count") or 0),
        "total_favorited": int(u.get("total_favorited") or 0),
        "aweme_count": int(u.get("aweme_count") or 0),
        "live_status": int(u.get("live_status") or 0),
    }


def _extract_aweme_card(ai: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(ai, dict) or not ai.get("aweme_id"):
        return None
    aid = str(ai.get("aweme_id")).strip()
    st = ai.get("statistics") if isinstance(ai.get("statistics"), dict) else {}
    au = ai.get("author") if isinstance(ai.get("author"), dict) else {}
    vid = ai.get("video") if isinstance(ai.get("video"), dict) else {}
    cov_list = ((vid.get("cover") or {}).get("url_list") or (vid.get("origin_cover") or {}).get("url_list") or [""])
    cover = cov_list[0] if cov_list else ""
    dur_ms = int(ai.get("duration") or vid.get("duration") or 0)
    dur_sec = max(0, int(round(dur_ms / 1000.0))) if dur_ms > 1000 else max(0, dur_ms)
    ct = int(ai.get("create_time") or 0)
    ct_dt = datetime.fromtimestamp(ct, BJ_TZ) if ct > 0 else None
    digg = int(st.get("digg_count") or 0)
    cmt = int(st.get("comment_count") or 0)
    share = int(st.get("share_count") or 0)
    collect = int(st.get("collect_count") or 0)
    rec = int(st.get("recommend_count") or 0)
    tags = []
    for te in (ai.get("text_extra") or []):
        if isinstance(te, dict) and te.get("hashtag_name"):
            t = str(te["hashtag_name"]).strip()
            if t and t not in tags:
                tags.append(t)
    music = ai.get("music") if isinstance(ai.get("music"), dict) else {}
    anchor_info = ai.get("anchor_info") if isinstance(ai.get("anchor_info"), dict) else {}
    has_commerce = bool(
        ai.get("promotions")
        or ai.get("product_genre_info")
        or anchor_info.get("title_tag") in ("购物", "商品", "团购")
        or "购物" in str(anchor_info.get("type") or "")
    )
    return {
        "aweme_id": aid,
        "desc": str(ai.get("desc") or "").strip(),
        "cover": cover,
        "author_name": str(au.get("nickname") or "").strip(),
        "author_sec_uid": str(au.get("sec_uid") or "").strip(),
        "author_uid": str(au.get("uid") or "").strip(),
        "create_time": ct,
        "create_str": ct_dt.strftime("%Y-%m-%d %H:%M") if ct_dt else "-",
        "hour_bj": ct_dt.hour if ct_dt else -1,
        "duration_sec": dur_sec,
        "digg_count": digg,
        "comment_count": cmt,
        "share_count": share,
        "collect_count": collect,
        "recommend_count": rec,
        "total_interactions": digg + cmt + share + collect,
        "music_title": str(music.get("title") or "").strip(),
        "hashtags": tags[:8],
        "is_ads": bool(ai.get("is_ads")),
        "has_commerce": has_commerce,
        "anchor_title": str(anchor_info.get("title") or "").strip(),
        "video_url": f"https://www.douyin.com/video/{aid}",
    }


def resolve_video_input(auth: DouyinAuth, raw_input: str) -> tuple[str, str]:
    """Resolve raw text/shortlink/URL into (aweme_id, hint_title)."""
    text = str(raw_input or "").strip()
    if not text:
        return "", ""
    # Direct numeric video ID
    if re.fullmatch(r"\d{15,22}", text):
        return text, ""
    # Extract hint title from Douyin share text if present
    hint = ""
    m_hint = re.search(r"【([^】]{2,30})】", text)
    if m_hint:
        hint = m_hint.group(1).replace("的作品", "").strip()
    # Direct /video/{id} or modal_id={id}
    m_id = re.search(r"(?:/video/|/note/|modal_id=|item_ids=)(\d{15,22})", text)
    if m_id:
        return m_id.group(1), hint
    # Short link https://v.douyin.com/xxx/
    m_url = re.search(r"https?://v\.douyin\.com/[A-Za-z0-9_-]+/?", text)
    if m_url:
        try:
            r = auth.request(
                "GET",
                m_url.group(0),
                headers={"User-Agent": HeaderBuilder.ua},
                verify=False,
                allow_redirects=True,
                timeout=10,
            )
            final_url = str(getattr(r, "url", "") or "")
            m2 = re.search(r"(?:/video/|/note/|/share/video/|modal_id=)(\d{15,22})", final_url)
            if m2:
                return m2.group(1), hint
        except Exception as exc:
            logger.debug(f"Shortlink resolve failed: {exc}")
    # Fallback: any 17-20 digit ID inside text
    m_any = re.search(r"\b(\d{17,20})\b", text)
    if m_any:
        return m_any.group(1), hint
    return "", text


def analyze_creator_and_videos(
    auth: DouyinAuth,
    query: str,
    sec_uid: str = "",
) -> dict[str, Any]:
    """Analyze a Douyin creator/keyword: profile + works list + publish-hour/hashtag/duration analytics."""
    q = str(query or "").strip()
    su = str(sec_uid or "").strip()
    if not q and not su:
        raise ValueError("请输入达人昵称、抖音号或搜索关键词")

    creator_profile: dict[str, Any] | None = None
    if su:
        creator_profile = lookup_profile_cached(su, lambda s: fetch_user_profile_web(auth, s))
        if creator_profile and not q:
            q = creator_profile.get("nickname") or creator_profile.get("unique_id") or su

    # 1. General search (returns both matched creator card + recent/top videos!)
    sj = _signed_web_get(
        auth,
        "/aweme/v1/web/general/search/single/",
        {
            "keyword": q,
            "search_channel": "aweme_general",
            "offset": "0",
            "count": "20",
            "search_source": "normal_search",
        },
        referer="https://www.douyin.com/",
        timeout=14,
    )

    videos_by_id: dict[str, dict[str, Any]] = {}
    matched_users: list[dict[str, Any]] = []

    if isinstance(sj, dict):
        for row in (sj.get("data") or []):
            if not isinstance(row, dict):
                continue
            ai = row.get("aweme_info")
            if ai:
                card = _extract_aweme_card(ai)
                if card:
                    videos_by_id[card["aweme_id"]] = card
            for u_entry in (row.get("user_list") or []):
                if not isinstance(u_entry, dict):
                    continue
                ui = u_entry.get("user_info") or {}
                if ui.get("sec_uid"):
                    matched_users.append({
                        "sec_uid": str(ui.get("sec_uid")),
                        "nickname": str(ui.get("nickname") or ""),
                        "unique_id": str(ui.get("unique_id") or ui.get("short_id") or ""),
                        "follower_count": int(ui.get("follower_count") or 0),
                        "total_favorited": int(ui.get("total_favorited") or 0),
                        "signature": str(ui.get("signature") or ""),
                    })
                for it in (u_entry.get("items") or []):
                    card = _extract_aweme_card(it)
                    if card:
                        if not card["author_name"]:
                            card["author_name"] = str(ui.get("nickname") or "")
                        if not card["author_sec_uid"]:
                            card["author_sec_uid"] = str(ui.get("sec_uid") or "")
                        videos_by_id[card["aweme_id"]] = card

    # Also query /aweme/v1/web/search/item/ for broader video coverage
    vj = _signed_web_get(
        auth,
        "/aweme/v1/web/search/item/",
        {
            "keyword": q,
            "offset": "0",
            "count": "15",
            "search_source": "normal_search",
        },
        referer="https://www.douyin.com/",
        timeout=12,
    )
    if isinstance(vj, dict):
        for row in (vj.get("data") or []):
            ai = row.get("aweme_info") if isinstance(row, dict) else None
            if ai:
                card = _extract_aweme_card(ai)
                if card and card["aweme_id"] not in videos_by_id:
                    videos_by_id[card["aweme_id"]] = card

    # Resolve full creator profile if we didn't have sec_uid upfront
    if not creator_profile and matched_users:
        best_u = sorted(matched_users, key=lambda x: (0 if x["nickname"] == q else 1, -x["follower_count"]))[0]
        creator_profile = lookup_profile_cached(best_u["sec_uid"], lambda s: fetch_user_profile_web(auth, s)) or best_u

    videos = list(videos_by_id.values())
    # If we targeted a specific creator, prioritize their own videos first
    target_su = (creator_profile or {}).get("sec_uid") or su
    target_nick = (creator_profile or {}).get("nickname") or ""
    if target_su or target_nick:
        own_vids = [
            v for v in videos
            if (target_su and v["author_sec_uid"] == target_su)
            or (target_nick and v["author_name"] == target_nick)
        ]
        other_vids = [v for v in videos if v not in own_vids]
        own_vids.sort(key=lambda x: (-x["create_time"], -x["digg_count"]))
        other_vids.sort(key=lambda x: -x["digg_count"])
        videos = (own_vids + other_vids)[:30]
    else:
        videos.sort(key=lambda x: -x["digg_count"])
        videos = videos[:30]

    # Aggregate content analytics
    v_cnt = len(videos)
    sum_digg = sum(v["digg_count"] for v in videos)
    sum_cmt = sum(v["comment_count"] for v in videos)
    sum_share = sum(v["share_count"] for v in videos)
    sum_collect = sum(v["collect_count"] for v in videos)
    ads_cnt = sum(1 for v in videos if v["is_ads"] or v["has_commerce"])

    hour_buckets = [{"hour": h, "count": 0, "sum_digg": 0, "avg_digg": 0} for h in range(24)]
    tag_counts: Counter = Counter()
    tag_diggs: Counter = Counter()
    dur_buckets = Counter()
    for v in videos:
        h = v["hour_bj"]
        if 0 <= h < 24:
            hour_buckets[h]["count"] += 1
            hour_buckets[h]["sum_digg"] += v["digg_count"]
        for t in v["hashtags"]:
            tag_counts[t] += 1
            tag_diggs[t] += v["digg_count"]
        ds = v["duration_sec"]
        if ds <= 15:
            dur_buckets["≤15秒"] += 1
        elif ds <= 30:
            dur_buckets["16-30秒"] += 1
        elif ds <= 60:
            dur_buckets["31-60秒"] += 1
        elif ds <= 180:
            dur_buckets["1-3分钟"] += 1
        else:
            dur_buckets["3分钟+"] += 1
    for hb in hour_buckets:
        if hb["count"] > 0:
            hb["avg_digg"] = int(round(hb["sum_digg"] / hb["count"]))

    top_tags = [
        {"tag": t, "count": c, "avg_digg": int(round(tag_diggs[t] / c))}
        for t, c in tag_counts.most_common(16)
    ]
    dur_order = ["≤15秒", "16-30秒", "31-60秒", "1-3分钟", "3分钟+"]
    dur_dist = [
        {"label": k, "count": int(dur_buckets.get(k, 0)), "pct": round(dur_buckets.get(k, 0) / v_cnt * 100, 1) if v_cnt else 0.0}
        for k in dur_order
    ]

    followers = int((creator_profile or {}).get("follower_count") or 0)
    tot_fav = int((creator_profile or {}).get("total_favorited") or 0)
    like_follower_ratio = round(tot_fav / followers, 2) if followers > 0 else 0.0

    return {
        "mode": "creator",
        "query": q,
        "generated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "creator": creator_profile,
        "matched_creators": matched_users[:6],
        "summary": {
            "video_count": v_cnt,
            "sum_digg": sum_digg,
            "sum_comment": sum_cmt,
            "sum_share": sum_share,
            "sum_collect": sum_collect,
            "avg_digg": int(round(sum_digg / v_cnt)) if v_cnt else 0,
            "avg_comment": int(round(sum_cmt / v_cnt)) if v_cnt else 0,
            "avg_share": int(round(sum_share / v_cnt)) if v_cnt else 0,
            "avg_collect": int(round(sum_collect / v_cnt)) if v_cnt else 0,
            "like_follower_ratio": like_follower_ratio,
            "commerce_or_ad_count": ads_cnt,
        },
        "publish_hours": hour_buckets,
        "top_hashtags": top_tags,
        "duration_dist": dur_dist,
        "videos": videos,
    }


def analyze_short_video_deep(
    auth: DouyinAuth,
    raw_input: str,
    video_meta: dict[str, Any] | None = None,
    max_comments: int = 80,
    sample_profiles: int = 24,
) -> dict[str, Any]:
    """Deep-dive a single short video: comments IP region + sampled commenter portrait (gender/age/city/OS signal) + NLP."""
    aweme_id, hint_title = resolve_video_input(auth, raw_input)
    if not aweme_id:
        raise ValueError("未能识别有效的抖音视频 ID 或链接（请粘贴含 video/数字 或 v.douyin.com 的链接）")

    referer = f"https://www.douyin.com/video/{aweme_id}"
    video_info: dict[str, Any] = dict(video_meta) if isinstance(video_meta, dict) else {
        "aweme_id": aweme_id,
        "desc": hint_title or f"抖音短视频 {aweme_id}",
        "video_url": referer,
    }

    # Try fetching detail if not already supplied (works when full ticket is present; falls back gracefully)
    if not video_info.get("digg_count") and not video_info.get("author_name"):
        dj = _signed_web_get(auth, "/aweme/v1/web/aweme/detail/", {"aweme_id": aweme_id}, referer=referer, timeout=8)
        if isinstance(dj, dict) and isinstance(dj.get("aweme_detail"), dict):
            parsed = _extract_aweme_card(dj["aweme_detail"])
            if parsed:
                video_info = parsed

    # 1. Fetch real comments across up to 4 pages (100% real ip_label + text + diggs + commenter sec_uid!)
    all_comments: list[dict[str, Any]] = []
    comment_total_reported = 0
    cursor = 0
    pages = max(1, min(5, (max_comments + 19) // 20))
    for _ in range(pages):
        cj = _signed_web_get(
            auth,
            "/aweme/v1/web/comment/list/",
            {"aweme_id": aweme_id, "cursor": str(cursor), "count": "25", "item_type": "0"},
            referer=referer,
            timeout=10,
        )
        if not isinstance(cj, dict):
            break
        if int(cj.get("total") or 0) > comment_total_reported:
            comment_total_reported = int(cj.get("total") or 0)
        batch = cj.get("comments") or []
        if not batch:
            break
        for c in batch:
            if not isinstance(c, dict):
                continue
            cu = c.get("user") if isinstance(c.get("user"), dict) else {}
            ct = int(c.get("create_time") or 0)
            all_comments.append({
                "cid": str(c.get("cid") or ""),
                "text": str(c.get("text") or "").strip(),
                "digg_count": int(c.get("digg_count") or 0),
                "reply_count": int(c.get("reply_comment_total") or 0),
                "ip_label": str(c.get("ip_label") or "").strip(),
                "create_str": datetime.fromtimestamp(ct, BJ_TZ).strftime("%m-%d %H:%M") if ct > 0 else "",
                "nickname": str(cu.get("nickname") or "抖音用户"),
                "sec_uid": str(cu.get("sec_uid") or "").strip(),
                "avatar": ((cu.get("avatar_thumb") or {}).get("url_list") or [""])[0],
            })
        if not cj.get("has_more") or len(all_comments) >= max_comments:
            break
        cursor = int(cj.get("cursor") or (cursor + len(batch)))
        time.sleep(0.18)

    if comment_total_reported > 0 and not video_info.get("comment_count"):
        video_info["comment_count"] = comment_total_reported

    # 2. Comment IP Regions + NLP (Hot Words, Pre-sale Questions, Sentiment, Top Comments)
    ip_region_counts: Counter = Counter()
    word_counts: Counter = Counter()
    presale_counts: Counter = Counter()
    presale_samples: list[dict[str, Any]] = []
    purchase_intent_cnt = 0
    pos_cnt = 0
    neg_cnt = 0
    neu_cnt = 0

    for cm in all_comments:
        reg = normalize_region_name(raw_ip=cm["ip_label"])
        if reg:
            ip_region_counts[reg] += 1
        txt = cm["text"]
        if not txt:
            continue
        for kw in extract_cn_keywords(txt):
            word_counts[kw] += 1
        for _, cat_label, kws in PRESALE_RULES:
            if any(k in txt for k in kws):
                presale_counts[cat_label] += 1
                if len(presale_samples) < 15:
                    presale_samples.append({"category": cat_label, "nickname": cm["nickname"], "ip": cm["ip_label"], "text": txt[:80]})
                break
        if any(k in txt for k in PURCHASE_INTENT_KWS):
            purchase_intent_cnt += 1
        has_neg = any(k in txt for k in NEGATIVE_ALERT_KWS)
        has_pos = any(k in txt for k in POSITIVE_CMT_KWS)
        if has_neg and not has_pos:
            neg_cnt += 1
        elif has_pos and not has_neg:
            pos_cnt += 1
        else:
            neu_cnt += 1

    # 3. Sample Real Commenter Profiles concurrently (gender, real user_age, city/region, follower tier, apple_account)
    unique_sec_uids: list[str] = []
    seen_su: set[str] = set()
    for cm in all_comments:
        su = cm["sec_uid"]
        if su and su not in seen_su:
            seen_su.add(su)
            unique_sec_uids.append(su)
        if len(unique_sec_uids) >= max(1, min(30, int(sample_profiles))):
            break

    sampled_profiles: list[dict[str, Any]] = []
    if unique_sec_uids:
        def _fetch_one(su_id: str) -> dict[str, Any] | None:
            return lookup_profile_cached(su_id, lambda s: fetch_user_profile_web(auth, s, timeout=7))

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_fetch_one, su_id) for su_id in unique_sec_uids]
            for fut in as_completed(futs):
                try:
                    res = fut.result()
                    if res:
                        sampled_profiles.append(res)
                except Exception:
                    pass

    gender_c: Counter = Counter()
    age_c: Counter = Counter()
    valid_ages: list[int] = []
    city_c: Counter = Counter()
    follower_tier_c: Counter = Counter()
    apple_bound_cnt = 0

    for pr in sampled_profiles:
        g = int(pr.get("gender") or 0)
        if g == 1:
            gender_c["male"] += 1
        elif g == 2:
            gender_c["female"] += 1
        else:
            gender_c["unknown"] += 1

        age = int(pr.get("user_age") or -1)
        ab = age_bucket_label(age)
        if ab:
            age_c[ab] += 1
            valid_ages.append(age)

        reg = normalize_region_name(
            raw_province=pr.get("province", ""),
            raw_city=pr.get("city", ""),
            raw_store_region=pr.get("store_region", ""),
            raw_ip=pr.get("ip_location", ""),
        )
        if reg:
            city_c[reg] += 1

        fc = int(pr.get("follower_count") or 0)
        if fc < 100:
            follower_tier_c["普通用户 (<100粉)"] += 1
        elif fc < 1000:
            follower_tier_c["活跃用户 (100-1k)"] += 1
        elif fc < 10000:
            follower_tier_c["潜力创作者 (1k-1w)"] += 1
        else:
            follower_tier_c["达人/大V (1w+粉)"] += 1

        if int(pr.get("apple_account") or 0) > 0:
            apple_bound_cnt += 1

    # Merge IP regions (primary, huge sample) with profile regions if IP was scarce
    final_regions_counter = ip_region_counts if sum(ip_region_counts.values()) >= 3 else (ip_region_counts + city_c)
    reg_tot = sum(final_regions_counter.values())
    regions_list = [
        {"label": k, "count": v, "pct": round(v / reg_tot * 100, 1) if reg_tot else 0.0}
        for k, v in final_regions_counter.most_common(15)
    ]

    g_m = gender_c["male"]
    g_f = gender_c["female"]
    g_known = g_m + g_f
    age_order = ["18岁以下", "18-24岁", "25-30岁", "31-40岁", "41-50岁", "50岁+"]
    age_tot = sum(age_c.values())
    ages_list = [
        {"label": k, "count": int(age_c.get(k, 0)), "pct": round(age_c.get(k, 0) / age_tot * 100, 1) if age_tot else 0.0}
        for k in age_order
    ]

    tier_order = ["普通用户 (<100粉)", "活跃用户 (100-1k)", "潜力创作者 (1k-1w)", "达人/大V (1w+粉)"]
    sp_tot = len(sampled_profiles)
    tiers_list = [
        {"label": k, "count": int(follower_tier_c.get(k, 0)), "pct": round(follower_tier_c.get(k, 0) / sp_tot * 100, 1) if sp_tot else 0.0}
        for k in tier_order
    ]

    # 4. Fetch Related Short Videos (/aweme/v1/web/aweme/related/)
    related_videos: list[dict[str, Any]] = []
    rj = _signed_web_get(auth, "/aweme/v1/web/aweme/related/", {"aweme_id": aweme_id, "count": "8"}, referer=referer, timeout=8)
    if isinstance(rj, dict):
        for ai in (rj.get("aweme_list") or []):
            card = _extract_aweme_card(ai)
            if card and card["aweme_id"] != aweme_id:
                related_videos.append(card)

    top_comments = sorted(all_comments, key=lambda x: (-x["digg_count"], -x["reply_count"]))[:12]
    sent_tot = max(1, pos_cnt + neg_cnt + neu_cnt)

    return {
        "mode": "video",
        "aweme_id": aweme_id,
        "generated_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "video": video_info,
        "comments_summary": {
            "total_reported": comment_total_reported,
            "fetched_count": len(all_comments),
            "purchase_intent_count": purchase_intent_cnt,
            "sentiment": {
                "positive": pos_cnt,
                "neutral": neu_cnt,
                "negative": neg_cnt,
                "positive_pct": round(pos_cnt / sent_tot * 100, 1),
                "negative_pct": round(neg_cnt / sent_tot * 100, 1),
            },
            "top_words": [{"word": w, "count": c} for w, c in word_counts.most_common(24)],
            "presale_categories": [{"category": k, "count": v} for k, v in presale_counts.most_common()],
            "presale_samples": presale_samples,
            "top_comments": top_comments,
        },
        "portrait": {
            "sampled_profiles": sp_tot,
            "gender": {
                "male": g_m,
                "female": g_f,
                "unknown": gender_c["unknown"],
                "known_total": g_known,
                "male_pct": round(g_m / g_known * 100, 1) if g_known else 0.0,
                "female_pct": round(g_f / g_known * 100, 1) if g_known else 0.0,
            },
            "ages": ages_list,
            "age_valid_total": age_tot,
            "avg_age": round(sum(valid_ages) / len(valid_ages), 1) if valid_ages else 0.0,
            "regions": regions_list,
            "region_valid_total": reg_tot,
            "region_source": "评论真实 IP 属地 (ip_label)" if sum(ip_region_counts.values()) >= 3 else "主页地域抽样",
            "follower_tiers": tiers_list,
            "apple_signal": {
                "bound": apple_bound_cnt,
                "sampled": sp_tot,
                "pct": round(apple_bound_cnt / sp_tot * 100, 1) if sp_tot else 0.0,
                "note": "基于评论者公开主页 Apple ID 绑定标识；抖音不向第三方暴露具体手机品牌与 Android/iOS 系统版本",
            },
        },
        "related_videos": related_videos[:8],
    }


# ---------- Real-Time Douyin Hot Boards (实时热点榜 / 上升热度榜 / 实时视频热度榜) ----------

HOT_SEARCH_BOARDS: dict[str, tuple[str, str, str]] = {
    "total": ("抖音实时总热榜", "3", ""),
    "ent": ("娱乐榜", "2", "2"),
    "social": ("社会榜", "2", "4"),
    "challenge": ("挑战榜", "2", "hotspot_challenge"),
    "seeding": ("种草带货榜", "2", "seeding"),
}

VIDEO_BOARD_CHANNELS: dict[str, tuple[str, str]] = {
    "all": ("全站热门视频", ""),
    "300201": ("精选剧情", "300201"),
    "300202": ("影视搞笑", "300202"),
    "300203": ("知识科普", "300203"),
    "300204": ("美食探店", "300204"),
    "300205": ("游戏电竞", "300205"),
    "300206": ("动漫娱乐", "300206"),
    "300209": ("音乐文旅", "300209"),
    "300215": ("时尚热影", "300215"),
}

HOT_LABEL_MAP: dict[int, str] = {
    1: "新",
    2: "荐",
    3: "热",
    4: "爆",
    5: "首发",
    8: "独家",
    16: "辟谣",
    17: "沸",
}

_BOARD_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_BOARD_CACHE_TTL = 60.0


def _format_age_label(create_ts: int, now_ts: float) -> tuple[float, str]:
    if create_ts <= 0 or create_ts > now_ts + 3600:
        return 999.0, "-"
    age_h = max(0.1, (now_ts - create_ts) / 3600.0)
    if age_h < 1.0:
        return age_h, f"{max(1, int(round(age_h * 60)))}分钟前"
    if age_h < 24.0:
        return age_h, f"{int(age_h)}小时前"
    days = int(age_h // 24)
    if days < 30:
        return age_h, f"{days}天前"
    return age_h, datetime.fromtimestamp(create_ts, BJ_TZ).strftime("%m-%d")


def _parse_hot_word_item(raw: dict[str, Any], rank: int) -> dict[str, Any]:
    cov_list = ((raw.get("word_cover") or {}).get("url_list") or [""])
    cover = cov_list[0] if cov_list else ""
    et = int(raw.get("event_time") or 0)
    lbl_code = int(raw.get("label") or 0)
    gid = str(raw.get("group_id") or "").strip()
    if gid in ("0", "None"):
        gid = ""
    word_str = str(raw.get("word") or "").strip()
    return {
        "rank": rank,
        "word": word_str,
        "hot_value": int(raw.get("hot_value") or 0),
        "view_count": int(raw.get("view_count") or 0),
        "video_count": int(raw.get("video_count") or raw.get("discuss_video_count") or 0),
        "label_code": lbl_code,
        "label_text": HOT_LABEL_MAP.get(lbl_code, ""),
        "is_top_pinned": bool(raw.get("is_n1")),
        "sentence_id": str(raw.get("sentence_id") or ""),
        "group_id": gid,
        "cover": cover,
        "event_time": et,
        "event_time_str": datetime.fromtimestamp(et, BJ_TZ).strftime("%m-%d %H:%M") if et > 0 else "-",
        "search_url": f"https://www.douyin.com/search/{quote(word_str, safe='')}",
        "video_url": f"https://www.douyin.com/video/{gid}" if gid else "",
    }


def fetch_hot_search_board(
    auth: DouyinAuth,
    sub_board: str = "total",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch official Douyin real-time Hot Search Board + Official Rising Board."""
    key = sub_board if sub_board in HOT_SEARCH_BOARDS else "total"
    cache_key = f"hot_search:{key}"
    now = time.time()
    if not force_refresh and cache_key in _BOARD_CACHE:
        ts_c, cached = _BOARD_CACHE[cache_key]
        if (now - ts_c) < _BOARD_CACHE_TTL:
            return cached

    label, bt, bst = HOT_SEARCH_BOARDS[key]
    j = _signed_web_get(
        auth,
        "/aweme/v1/web/hot/search/list/",
        {"detail_list": "1", "source": "6", "board_type": bt, "board_sub_type": bst},
        referer="https://www.douyin.com/hot",
        timeout=12,
    )
    data = (j or {}).get("data") if isinstance(j, dict) else {}
    if not isinstance(data, dict):
        data = {}

    raw_words = data.get("word_list") or []
    raw_trending = data.get("trending_list") or []

    items = []
    pos = 0
    for rw in raw_words:
        if not isinstance(rw, dict) or not rw.get("word"):
            continue
        is_pin = bool(rw.get("is_n1"))
        rk = 0 if is_pin else (pos + 1)
        if not is_pin:
            pos += 1
        items.append(_parse_hot_word_item(rw, rk))

    trending_items = []
    for idx, rt in enumerate(raw_trending, 1):
        if isinstance(rt, dict) and rt.get("word"):
            trending_items.append(_parse_hot_word_item(rt, idx))

    res = {
        "board": key,
        "board_label": label,
        "active_time": str(data.get("active_time") or datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")),
        "updated_at": datetime.now(BJ_TZ).strftime("%H:%M:%S"),
        "total": len(items),
        "items": items[:55],
        "trending_total": len(trending_items),
        "trending_items": trending_items[:50],
    }
    if items or trending_items:
        _BOARD_CACHE[cache_key] = (now, res)
    return res


def _fetch_channel_videos(auth: DouyinAuth, tag_id: str, count: int = 20) -> list[dict[str, Any]]:
    j = _signed_web_get(
        auth,
        "/aweme/v1/web/channel/feed/",
        {"tag_id": tag_id, "count": str(count), "refresh_index": "1", "video_type_select": "1"},
        referer="https://www.douyin.com/discover",
        timeout=12,
    )
    out = []
    if isinstance(j, dict):
        for ai in (j.get("aweme_list") or []):
            card = _extract_aweme_card(ai)
            if card:
                au = ai.get("author") if isinstance(ai.get("author"), dict) else {}
                card["author_followers"] = int(au.get("follower_count") or 0)
                out.append(card)
    return out


def fetch_hot_video_board(
    auth: DouyinAuth,
    channel: str = "all",
    mode: str = "hot",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """
    Fetch Douyin real-time Hot Video Board (mode='hot') or Rising Velocity Video Board (mode='rising').
    Pulls live videos from Douyin official /aweme/v1/web/channel/feed/ channels & ranks by heat/velocity.
    """
    ch = channel if channel in VIDEO_BOARD_CHANNELS else "all"
    md = "rising" if mode == "rising" else "hot"
    cache_key = f"hot_videos:{ch}:{md}"
    now = time.time()
    if not force_refresh and cache_key in _BOARD_CACHE:
        ts_c, cached = _BOARD_CACHE[cache_key]
        if (now - ts_c) < _BOARD_CACHE_TTL:
            return cached

    ch_label, tag_id = VIDEO_BOARD_CHANNELS[ch]
    raw_cache_key = f"raw_videos:{ch}"
    videos_by_id: dict[str, dict[str, Any]] = {}
    if not force_refresh and raw_cache_key in _BOARD_CACHE:
        ts_r, cached_raw = _BOARD_CACHE[raw_cache_key]
        if (now - ts_r) < _BOARD_CACHE_TTL and isinstance(cached_raw, dict):
            videos_by_id = cached_raw

    if not videos_by_id:
        if ch == "all":
            # Aggregate live hot feeds concurrently across diverse channels for rich, fresh full-site ranking
            target_tags = [("", "全站"), ("300201", "精选"), ("300202", "影视搞笑"), ("300203", "知识"), ("300204", "美食")]
            with ThreadPoolExecutor(max_workers=5) as pool:
                futs = {pool.submit(_fetch_channel_videos, auth, tid, 18): lbl for tid, lbl in target_tags}
                for fut in as_completed(futs):
                    cat_lbl = futs[fut]
                    try:
                        for v in fut.result():
                            if v["aweme_id"] not in videos_by_id:
                                v["channel_label"] = cat_lbl
                                videos_by_id[v["aweme_id"]] = v
                    except Exception:
                        pass
        else:
            for v in _fetch_channel_videos(auth, tag_id, 24):
                v["channel_label"] = ch_label
                videos_by_id[v["aweme_id"]] = v
        if videos_by_id:
            _BOARD_CACHE[raw_cache_key] = (now, videos_by_id)

    # Enrich each video with live heat score & rising velocity score
    ranked: list[dict[str, Any]] = []
    for v in videos_by_id.values():
        digg = int(v.get("digg_count") or 0)
        cmt = int(v.get("comment_count") or 0)
        collect = int(v.get("collect_count") or 0)
        share = int(v.get("share_count") or 0)
        rec = int(v.get("recommend_count") or 0)
        heat_score = digg + cmt * 3 + collect * 2 + share * 4 + rec * 5
        age_h, age_lbl = _format_age_label(int(v.get("create_time") or 0), now)
        # Rising velocity favors rapid engagement breakout on recent videos (strong freshness decay)
        velocity_score = round(heat_score / ((age_h + 2.0) ** 1.35), 1)
        item = dict(v)
        item["heat_score"] = int(heat_score)
        item["velocity_score"] = velocity_score
        item["age_hours"] = round(age_h, 1)
        item["age_label"] = age_lbl
        ranked.append(item)

    if md == "rising":
        recent = [x for x in ranked if x["age_hours"] <= 336.0]
        older = [x for x in ranked if x["age_hours"] > 336.0]
        recent.sort(key=lambda x: (-x["velocity_score"], -x["heat_score"]))
        older.sort(key=lambda x: (-x["velocity_score"], -x["heat_score"]))
        ranked = (recent + older) if len(recent) >= 10 else sorted(ranked, key=lambda x: (-x["velocity_score"], -x["heat_score"]))
    else:
        ranked.sort(key=lambda x: (-x["heat_score"], -x["digg_count"]))

    top_items = ranked[:35]
    for idx, it in enumerate(top_items, 1):
        it["rank"] = idx

    res = {
        "mode": md,
        "channel": ch,
        "channel_label": ch_label,
        "updated_at": datetime.now(BJ_TZ).strftime("%H:%M:%S"),
        "total": len(top_items),
        "items": top_items,
    }
    if top_items:
        _BOARD_CACHE[cache_key] = (now, res)
    return res


def fetch_rising_combined_board(auth: DouyinAuth, force_refresh: bool = False) -> dict[str, Any]:
    """Combined Rising Heat Board: Official Douyin Rising Topics Top 50 + Live Rising Velocity Videos Top 30."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_hot = pool.submit(fetch_hot_search_board, auth, "total", force_refresh)
        f_vid = pool.submit(fetch_hot_video_board, auth, "all", "rising", force_refresh)
        hot_res = f_hot.result()
        vid_res = f_vid.result()
    return {
        "active_time": hot_res.get("active_time", ""),
        "updated_at": datetime.now(BJ_TZ).strftime("%H:%M:%S"),
        "trending_words": hot_res.get("trending_items") or [],
        "rising_videos": vid_res.get("items") or [],
    }
