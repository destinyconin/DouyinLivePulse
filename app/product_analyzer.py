# -*- coding: utf-8 -*-
"""
Douyin Product Link Analysis Engine (商品链接分析).

Supports:
- Douyin product share copy / v.douyin.com / zjsms.com short links
- haohuo.jinritemai.com / jinritemai.com / sslocal://ec_goods_detail URLs
- Raw 15-22 digit product_id / promotion_id
- Plain product keyword search

Fuses ONLY verified live data sources (zero fabricated metrics):
1. Short-link redirect & query parameter extraction (product_id, promotion_id, room_id, sec_author_id)
2. Local SQLite ecom_products live-room monitoring records (if previously captured in any room)
3. Official /aweme/v2/shop/promotion/pack/detail/ (HD product detail images, specs, tags — works without login!)
4. Official /aweme/v1/web/seo/ecom/detail/product_meta & /live/promotions/page/ (when logged-in Cookie or room_id available)
5. Official /aweme/v1/web/seo/ecom/detail/related_video + /aweme/v1/web/general/search/single/
   (related carry-goods short videos, promoter creator leaderboard, selling-point keywords & hashtags)
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger

from app.analytics_engine import extract_cn_keywords
from app.paths import ensure_vendor_on_path
from app.short_video import _extract_aweme_card, _signed_web_get

ensure_vendor_on_path()

from builder.auth import DouyinAuth  # noqa: E402
from builder.header import HeaderBuilder, HeaderType  # noqa: E402
from builder.params import Params  # noqa: E402

BJ_TZ = ZoneInfo("Asia/Shanghai")


def _extract_ids_from_url(url_str: str) -> dict[str, str]:
    out = {"product_id": "", "promotion_id": "", "room_id": "", "sec_author_id": "", "kol_id": ""}
    if not url_str:
        return out
    parsed = urllib.parse.urlparse(url_str)
    qs = urllib.parse.parse_qs(parsed.query)
    for k in ("product_id", "id", "goods_id"):
        if qs.get(k) and re.fullmatch(r"\d{10,24}", qs[k][0].strip()):
            out["product_id"] = qs[k][0].strip()
            break
    if qs.get("promotion_id") and re.fullmatch(r"\d{10,24}", qs["promotion_id"][0].strip()):
        out["promotion_id"] = qs["promotion_id"][0].strip()
    if not out["product_id"] and out["promotion_id"]:
        out["product_id"] = out["promotion_id"]
    if not out["promotion_id"] and out["product_id"]:
        out["promotion_id"] = out["product_id"]

    # Check nested JSON query params (meta_params / request_additions in sslocal:// links)
    for jk in ("meta_params", "request_additions"):
        if qs.get(jk):
            try:
                jobj = json.loads(qs[jk][0])
                if isinstance(jobj, dict):
                    if jobj.get("live_room_id") and not out["room_id"]:
                        out["room_id"] = str(jobj["live_room_id"])
                    if jobj.get("sec_author_id") and not out["sec_author_id"]:
                        out["sec_author_id"] = str(jobj["sec_author_id"])
            except Exception:
                pass
    for rk in ("room_id", "live_room_id"):
        if qs.get(rk) and not out["room_id"]:
            out["room_id"] = qs[rk][0].strip()
    if qs.get("sec_author_id") and not out["sec_author_id"]:
        out["sec_author_id"] = qs["sec_author_id"][0].strip()
    if qs.get("kol_id"):
        out["kol_id"] = qs["kol_id"][0].strip()

    # Path fallback e.g. /product/3856716164726128651
    if not out["product_id"]:
        m_path = re.search(r"/(?:product|item|goods|detail)/(\d{12,24})", parsed.path)
        if m_path:
            out["product_id"] = m_path.group(1)
            out["promotion_id"] = m_path.group(1)
    return out


def parse_product_input(raw_input: str, auth: DouyinAuth | None = None) -> dict[str, str]:
    """Parse Douyin product URL, share copy text, sslocal URI, raw product_id, or keyword."""
    text = str(raw_input or "").strip()
    if not text:
        raise ValueError("请输入抖音商品链接、分享口令、商品 ID 或商品名称关键词")

    info = {
        "raw_input": text,
        "resolved_url": "",
        "product_id": "",
        "promotion_id": "",
        "room_id": "",
        "sec_author_id": "",
        "kol_id": "",
        "keyword": "",
    }

    # 1. Pure numeric ID
    if re.fullmatch(r"\d{12,24}", text):
        info["product_id"] = text
        info["promotion_id"] = text
        info["resolved_url"] = f"https://haohuo.jinritemai.com/ecommerce/trade/detail/index.html?id={text}"
        return info

    # 2. Extract URL (http/https or sslocal)
    m_url = re.search(r"(?:https?|sslocal)://[^\s\u4e00-\u9fff\"'<>]+", text)
    if m_url:
        cand = m_url.group(0).rstrip(".,;!?）)]")
        info["resolved_url"] = cand
        ids = _extract_ids_from_url(cand)
        info.update({k: v for k, v in ids.items() if v})

        # Follow short link redirect (v.douyin.com / zjsms.com / etc.) if product_id not yet extracted
        if not info["product_id"] and cand.startswith(("http://", "https://")):
            try:
                client = auth
                if client is None:
                    client = DouyinAuth()
                    client.perepare_auth("", "", "")
                hdrs = {"User-Agent": HeaderBuilder.ua}
                resp = client.request("GET", cand, headers=hdrs, verify=False, allow_redirects=True, timeout=12)
                final_u = str(getattr(resp, "url", "") or "")
                if final_u:
                    info["resolved_url"] = final_u
                    ids2 = _extract_ids_from_url(final_u)
                    info.update({k: v for k, v in ids2.items() if v})
                # Scan HTML body for product_id / promotion_id if still missing
                if not info["product_id"] and resp.text:
                    m_body = re.search(r'"(?:product_id|promotion_id)"\s*:\s*"?(\d{14,22})"?', resp.text)
                    if m_body:
                        info["product_id"] = m_body.group(1)
                        info["promotion_id"] = m_body.group(1)
                    m_title = re.search(r"<title>(.*?)</title>", resp.text, re.I | re.S)
                    if m_title:
                        t_clean = re.sub(r"\s+", " ", m_title.group(1)).strip()
                        if t_clean and "抖音" not in t_clean and "验证" not in t_clean:
                            info["keyword"] = t_clean[:60]
            except Exception as exc:
                logger.debug(f"商品短链重定向解析异常: {exc}")

        # Extract potential product title text from share copy outside the URL
        clean_copy = re.sub(r"(?:https?|sslocal)://\S+", " ", text)
        clean_copy = re.sub(r"[【\[].*?[】\]]", " ", clean_copy)
        clean_copy = re.sub(r"(复制此链接|打开抖音|长按复制|点击链接|直接查看|商品详情|好物推荐)", " ", clean_copy)
        clean_copy = re.sub(r"\s+", " ", clean_copy).strip(" -|:/，。！？")
        if clean_copy and len(clean_copy) >= 2 and not info["keyword"]:
            info["keyword"] = clean_copy[:60]
    else:
        # Check if an embedded 15-22 digit ID exists in text
        m_num = re.search(r"\b(\d{15,22})\b", text)
        if m_num:
            info["product_id"] = m_num.group(1)
            info["promotion_id"] = m_num.group(1)
        info["keyword"] = text[:60]

    if info["product_id"] and not info["resolved_url"].startswith("http"):
        info["resolved_url"] = f"https://haohuo.jinritemai.com/ecommerce/trade/detail/index.html?id={info['product_id']}"
    return info


def _fetch_pack_detail(auth: DouyinAuth, pid: str, promo_id: str) -> dict[str, Any]:
    """Fetch official HD product detail images & specs (/aweme/v2/shop/promotion/pack/detail/). Works without login!"""
    if not pid and not promo_id:
        return {}
    url = "https://live.douyin.com/aweme/v2/shop/promotion/pack/detail/"
    try:
        p = Params().with_platform(auth=auth, url=url).with_ms_token()
        p.add_param("product_id", pid or promo_id).add_param("promotion_id", promo_id or pid)
        p.with_a_bogus(host="live.douyin.com")
        hdrs = HeaderBuilder().build(HeaderType.GET)
        hdrs.set_referer("https://live.douyin.com/")
        r = auth.request("GET", url, params=p.get(), headers=hdrs.get(), verify=False, timeout=10)
        if r.status_code == 200 and r.text and r.text.strip().startswith("{"):
            j = r.json()
            if isinstance(j, dict) and j.get("status_code") == 0:
                return j.get("detail_info") or {}
    except Exception as exc:
        logger.debug(f"pack/detail fetch err: {exc}")
    return {}


def _fetch_seo_product_meta(auth: DouyinAuth, pid: str, promo_id: str) -> tuple[dict[str, Any], bool]:
    """Fetch official product meta (/aweme/v1/web/seo/ecom/detail/product_meta). Returns (data, need_login)."""
    if not pid and not promo_id:
        return {}, False
    try:
        j = _signed_web_get(
            auth,
            "/aweme/v1/web/seo/ecom/detail/product_meta",
            {"product_id": pid or promo_id, "promotion_id": promo_id or pid},
            referer="https://www.douyin.com/",
            timeout=10,
        )
        if isinstance(j, dict):
            if str(j.get("code") or "") == "10001010A":
                return {}, True
            if j.get("data") and isinstance(j["data"], dict):
                return j["data"], False
    except Exception as exc:
        logger.debug(f"seo/product_meta err: {exc}")
    return {}, False


def _fetch_seo_related_videos(auth: DouyinAuth, pid: str, promo_id: str) -> list[dict[str, Any]]:
    """Fetch official related carry-goods short videos (/aweme/v1/web/seo/ecom/detail/related_video). Works without login!"""
    if not pid and not promo_id:
        return []
    out: list[dict[str, Any]] = []
    try:
        j = _signed_web_get(
            auth,
            "/aweme/v1/web/seo/ecom/detail/related_video",
            {"product_id": pid or promo_id, "promotion_id": promo_id or pid},
            referer="https://www.douyin.com/",
            timeout=12,
        )
        if isinstance(j, dict):
            for ai in (j.get("video_info_list") or []):
                card = _extract_aweme_card(ai)
                if card:
                    au = ai.get("author") if isinstance(ai.get("author"), dict) else {}
                    card["author_followers"] = int(au.get("follower_count") or 0)
                    out.append(card)
    except Exception as exc:
        logger.debug(f"seo/related_video err: {exc}")
    return out


def _search_videos_by_keyword(auth: DouyinAuth, keyword: str, count: int = 16) -> list[dict[str, Any]]:
    """Search Douyin short videos promoting/reviewing this product keyword."""
    kw = str(keyword or "").strip()
    if not kw or len(kw) < 2:
        return []
    out: list[dict[str, Any]] = []
    try:
        j = _signed_web_get(
            auth,
            "/aweme/v1/web/general/search/single/",
            {"keyword": kw[:40], "search_channel": "aweme_general", "count": str(count), "offset": "0"},
            referer="https://www.douyin.com/",
            timeout=12,
        )
        if isinstance(j, dict):
            for item in (j.get("data") or []):
                ai = item.get("aweme_info")
                if isinstance(ai, dict):
                    card = _extract_aweme_card(ai)
                    if card:
                        au = ai.get("author") if isinstance(ai.get("author"), dict) else {}
                        card["author_followers"] = int(au.get("follower_count") or 0)
                        out.append(card)
    except Exception as exc:
        logger.debug(f"product keyword search err: {exc}")
    return out


def _fetch_live_room_product(auth: DouyinAuth, room_id: str, sec_author_id: str, pid: str) -> dict[str, Any]:
    """If link came from a live room, fetch exact live shelf card price/sales/coupons."""
    if not room_id:
        return {}
    try:
        hdrs = {"referer": "https://live.douyin.com/", "accept": "application/json, text/plain, */*"}
        r = auth.request(
            "GET",
            f"https://live.douyin.com/live/promotions/page/?aid=1128&room_id={room_id}&sec_author_id={sec_author_id}&offset=0&limit=50&need_promotion_list=1",
            headers=hdrs,
            verify=False,
            timeout=8,
        )
        if r.status_code == 200 and r.text and r.text.strip().startswith("{"):
            j = r.json()
            for pr in (j.get("promotions") or []):
                if str(pr.get("promotion_id") or "") == pid or str(pr.get("product_id") or "") == pid:
                    return pr
    except Exception:
        pass
    return {}


def analyze_product_link(
    auth: DouyinAuth,
    raw_input: str,
    product_meta: dict[str, Any] | None = None,
    db: Any = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """
    Perform comprehensive multi-source analysis on a Douyin product link / ID / keyword.
    """
    parsed = parse_product_input(raw_input, auth=auth)
    pid = parsed["product_id"]
    promo_id = parsed["promotion_id"] or pid
    kw = parsed["keyword"]
    meta_in = product_meta if isinstance(product_meta, dict) else {}

    if not pid and meta_in.get("product_id"):
        pid = str(meta_in["product_id"]).strip()
    if not promo_id and meta_in.get("promotion_id"):
        promo_id = str(meta_in["promotion_id"]).strip()
    if not pid and promo_id:
        pid = promo_id

    # 1. Local SQLite ecom_products live-monitoring match
    local_matches: list[dict[str, Any]] = []
    if db is not None and user_id is not None and hasattr(db, "search_ecom_product_history"):
        try:
            local_matches = db.search_ecom_product_history(user_id, pid or promo_id, kw)
        except Exception as exc:
            logger.debug(f"local ecom history match err: {exc}")

    # Seed product card from passed metadata & local live captures
    best_local = local_matches[0] if local_matches else {}
    title = str(meta_in.get("title") or best_local.get("title") or kw or (f"抖音商品 #{pid[-6:]}" if pid else "商品分析")).strip()
    cover = str(meta_in.get("cover") or best_local.get("cover") or "").strip()
    price = float(meta_in.get("price") or best_local.get("price") or 0.0)
    regular_price = float(meta_in.get("regular_price") or best_local.get("regular_price") or 0.0)
    sales_total = int(meta_in.get("sales_total") or best_local.get("sales_total") or 0)
    elastic_title = str(meta_in.get("elastic_title") or best_local.get("elastic_title") or "").strip()
    benefit_tags = list(meta_in.get("benefit_tags") or [])
    sell_points = list(meta_in.get("sell_points") or [])
    campaign_label = str(meta_in.get("campaign_label") or "").strip()
    add_cart_count = int(meta_in.get("add_cart_count") or 0)
    shop_name = ""
    shop_score = 0.0
    category_name = ""

    # 2. Fetch official Douyin APIs concurrently
    pack_detail: dict[str, Any] = {}
    seo_meta: dict[str, Any] = {}
    need_login_meta = False
    seo_videos: list[dict[str, Any]] = []
    live_card: dict[str, Any] = {}

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_pack = pool.submit(_fetch_pack_detail, auth, pid, promo_id)
        f_meta = pool.submit(_fetch_seo_product_meta, auth, pid, promo_id)
        f_rel = pool.submit(_fetch_seo_related_videos, auth, pid, promo_id)
        f_live = pool.submit(_fetch_live_room_product, auth, parsed["room_id"], parsed["sec_author_id"], pid or promo_id)
        pack_detail = f_pack.result()
        seo_meta, need_login_meta = f_meta.result()
        seo_videos = f_rel.result()
        live_card = f_live.result()

    # Merge official live_card if available
    if live_card:
        if live_card.get("title"):
            title = str(live_card["title"]).strip()
        if live_card.get("cover") and not cover:
            cover = str(live_card["cover"]).strip()
        if live_card.get("min_price"):
            price = round(float(live_card["min_price"]) / 100.0, 2)
        if live_card.get("regular_price"):
            regular_price = round(float(live_card["regular_price"]) / 100.0, 2)
        if live_card.get("elastic_title") and not elastic_title:
            elastic_title = str(live_card["elastic_title"]).strip()

    # Merge official seo_meta if logged-in returned full data
    if seo_meta:
        p_info = seo_meta.get("product_info") or seo_meta
        if isinstance(p_info, dict):
            if p_info.get("title") or p_info.get("name"):
                title = str(p_info.get("title") or p_info.get("name")).strip()
            if p_info.get("min_price"):
                v = float(p_info["min_price"])
                price = round(v / 100.0, 2) if v > 500 else round(v, 2)
            if p_info.get("market_price") or p_info.get("regular_price"):
                v = float(p_info.get("market_price") or p_info.get("regular_price"))
                regular_price = round(v / 100.0, 2) if v > 500 else round(v, 2)
            if p_info.get("sales"):
                sales_total = max(sales_total, int(p_info["sales"]))
            shop_info = seo_meta.get("shop_info") or p_info.get("shop_info") or {}
            if isinstance(shop_info, dict):
                shop_name = str(shop_info.get("shop_name") or shop_info.get("name") or "").strip()
                shop_score = float(shop_info.get("score") or shop_info.get("reputation_score") or 0.0)

    # Extract HD detail images & specs from pack/detail/
    detail_images: list[str] = []
    for img_obj in (pack_detail.get("detail_imgs") or []):
        if isinstance(img_obj, dict):
            ul = img_obj.get("url_list") or []
            if ul and ul[0] not in detail_images:
                detail_images.append(str(ul[0]))
    if not detail_images:
        for item in (pack_detail.get("detail_imgs_new") or []):
            im_d = item.get("image") if isinstance(item, dict) else None
            if isinstance(im_d, dict):
                ul = im_d.get("url_list") or []
                if ul and ul[0] not in detail_images:
                    detail_images.append(str(ul[0]))
    if not cover and detail_images:
        cover = detail_images[0]

    specs: list[dict[str, str]] = []
    pf = pack_detail.get("product_format")
    if isinstance(pf, list):
        for s_it in pf[:20]:
            if isinstance(s_it, dict) and (s_it.get("name") or s_it.get("key")):
                specs.append({"name": str(s_it.get("name") or s_it.get("key")), "value": str(s_it.get("value") or s_it.get("desc") or "")})

    # 3. Keyword promotion videos (if we have a readable product title or keyword)
    search_kw = ""
    if kw and not kw.isdigit():
        search_kw = kw
    elif title and not title.startswith("抖音商品 #"):
        # Clean bracket noise for cleaner search hits
        search_kw = re.sub(r"[【\[].*?[】\]]", " ", title).strip()[:32]
    kw_videos = _search_videos_by_keyword(auth, search_kw, count=16) if search_kw else []

    # Merge related videos (deduplicated by aweme_id)
    vids_map: dict[str, dict[str, Any]] = {}
    for src_lbl, arr in (("商品关联视频", seo_videos), ("关键词推广视频", kw_videos)):
        for v in arr:
            aid = v.get("aweme_id")
            if aid and aid not in vids_map:
                v2 = dict(v)
                v2["source_tag"] = src_lbl
                vids_map[aid] = v2
    related_videos = sorted(
        vids_map.values(),
        key=lambda x: (-(int(x.get("digg_count") or 0)), -(int(x.get("comment_count") or 0))),
    )[:25]

    # 4. Aggregate promotion & content insights across related videos
    tot_digg = sum(int(v.get("digg_count") or 0) for v in related_videos)
    tot_cmt = sum(int(v.get("comment_count") or 0) for v in related_videos)
    tot_collect = sum(int(v.get("collect_count") or 0) for v in related_videos)
    tot_share = sum(int(v.get("share_count") or 0) for v in related_videos)
    vid_cnt = len(related_videos)

    creators_map: dict[str, dict[str, Any]] = {}
    hashtag_cnt: Counter = Counter()
    kw_cnt: Counter = Counter()
    for v in related_videos:
        aname = str(v.get("author_name") or "抖音达人").strip()
        akey = str(v.get("author_sec_uid") or aname)
        c_ent = creators_map.get(akey)
        if c_ent is None:
            c_ent = {
                "author_name": aname,
                "sec_uid": str(v.get("author_sec_uid") or ""),
                "followers": int(v.get("author_followers") or 0),
                "video_count": 0,
                "total_digg": 0,
                "total_comment": 0,
            }
            creators_map[akey] = c_ent
        c_ent["video_count"] += 1
        c_ent["total_digg"] += int(v.get("digg_count") or 0)
        c_ent["total_comment"] += int(v.get("comment_count") or 0)
        for ht in (v.get("hashtags") or []):
            hashtag_cnt[ht] += 1
        for w in extract_cn_keywords(str(v.get("desc") or "")):
            kw_cnt[w] += 1

    top_creators = sorted(creators_map.values(), key=lambda x: (-x["total_digg"], -x["video_count"]))[:10]
    discount_pct = round((price / regular_price) * 10.0, 1) if (price > 0 and regular_price > price) else 0.0
    est_total_gmv = round(sales_total * price, 2) if (sales_total > 0 and price > 0) else 0.0

    # Data sources note for transparency
    sources_used = []
    if local_matches:
        sources_used.append(f"直播间历史监测({len(local_matches)}场)")
    if detail_images:
        sources_used.append(f"官方详情图接口({len(detail_images)}张)")
    if seo_meta or live_card:
        sources_used.append("官方商品详情元数据")
    if seo_videos:
        sources_used.append(f"官方关联视频({len(seo_videos)}条)")
    if kw_videos:
        sources_used.append(f"抖音带货推广搜索({len(kw_videos)}条)")

    return {
        "analyzed_at": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "parsed_input": parsed,
        "product": {
            "product_id": pid,
            "promotion_id": promo_id,
            "title": title,
            "elastic_title": elastic_title,
            "cover": cover,
            "price": price,
            "regular_price": regular_price,
            "discount_zhe": discount_pct,
            "sales_total": sales_total,
            "est_total_gmv": est_total_gmv,
            "shop_name": shop_name,
            "shop_score": shop_score,
            "category_name": category_name,
            "campaign_label": campaign_label,
            "add_cart_count": add_cart_count,
            "benefit_tags": benefit_tags[:6],
            "sell_points": sell_points[:6],
            "detail_url": parsed["resolved_url"] or (f"https://haohuo.jinritemai.com/ecommerce/trade/detail/index.html?id={pid}" if pid else ""),
            "detail_images": detail_images[:16],
            "specs": specs,
            "need_login_for_meta": bool(need_login_meta and price <= 0),
            "sources_used": sources_used,
        },
        "live_history": local_matches[:15],
        "promotion_stats": {
            "video_count": vid_cnt,
            "creator_count": len(creators_map),
            "total_digg": tot_digg,
            "total_comment": tot_cmt,
            "total_collect": tot_collect,
            "total_share": tot_share,
            "avg_digg": round(tot_digg / vid_cnt, 1) if vid_cnt else 0.0,
        },
        "top_creators": top_creators,
        "hashtags": [{"tag": k, "count": v} for k, v in hashtag_cnt.most_common(16)],
        "hot_keywords": [{"word": k, "count": v} for k, v in kw_cnt.most_common(20)],
        "related_videos": related_videos,
    }
