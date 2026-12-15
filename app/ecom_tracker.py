# -*- coding: utf-8 -*-
"""
Real-time Douyin Live E-Commerce (小黄车 / 购物车) Tracker & Sales/GMV Engine.

Fuses:
1) SSR room_cart (has_commerce_goods, cart total)
2) REST /live/promotions/page/ (aid=1128 -> exact prices in fen, stock, cart index, title, cover)
3) REST /live/promotions/pop/v3/ (aid=6383 -> live explaining product & exact hot_atmosphere.sale_num)
4) WebSocket LiveShoppingMessage / ProductChangeMessage / LiveEcomMessage / LiveEcomGeneralMessage /
   EcomBuyIntentionMessage / VideoLiveGoodsOrderMessage / ShelfTradeDataMessage / AwemeShopExplainMessage

Computes real-time session sales delta & estimated GMV per product and persists to SQLite (ecom_products).
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

BJ_TZ = ZoneInfo("Asia/Shanghai")


def _parse_int_num(raw: Any) -> int:
    if raw is None:
        return 0
    if isinstance(raw, (int, float)):
        return max(0, int(round(raw)))
    s = str(raw).strip().replace(",", "").replace("+", "").replace(" ", "")
    if not s:
        return 0
    m = re.search(r"(\d+(?:\.\d+)?)\s*([万wW亿])?", s)
    if not m:
        return 0
    val = float(m.group(1))
    u = m.group(2) or ""
    if u in ("万", "w", "W"):
        val *= 10_000
    elif u == "亿":
        val *= 100_000_000
    return max(0, int(round(val)))


def _parse_fen_to_yuan(raw: Any) -> float:
    if raw is None:
        return 0.0
    try:
        v = float(raw)
        if v <= 0:
            return 0.0
        # Douyin APIs return prices in fen (e.g. 7900 -> ¥79.00)
        return round(v / 100.0, 2)
    except Exception:
        return 0.0


def _parse_price_str(raw: Any) -> float:
    if not raw:
        return 0.0
    m = re.search(r"(\d+(?:\.\d+)?)", str(raw).replace(",", ""))
    return round(float(m.group(1)), 2) if m else 0.0


class EcomTracker:
    """Thread-safe per-room Douyin live shopping cart (小黄车) tracker."""

    MAX_PRODUCTS = 250
    DB_SYNC_INTERVAL_SEC = 5.0

    def __init__(
        self,
        live_id: str,
        db: Any = None,
        user_id: int | None = None,
        on_ecom_event: Callable[[str, dict[str, Any]], None] | None = None,
        on_explain_switch: Callable[[dict[str, Any]], None] | None = None,
        get_current_viewers: Callable[[], int] | None = None,
    ) -> None:
        self.live_id = str(live_id).strip()
        self._db = db
        self._user_id = user_id
        self._on_ecom_event = on_ecom_event
        self._on_explain_switch = on_explain_switch
        self._get_current_viewers = get_current_viewers
        self._lock = threading.RLock()

        self.has_cart: bool = False
        self.is_local_life: bool = False
        self.agg_card_id: str = ""
        self.cart_total: int = 0
        self.need_login_cookie: bool = False
        self.explaining_promotion_id: str = ""
        self.order_event_count: int = 0
        self.buy_intention_total: int = 0
        self.shelf_top_metrics: list[dict[str, str]] = []
        self.categories: list[dict[str, Any]] = []
        self.author_reputation: dict[str, Any] = {}
        self.explain_segments: list[dict[str, Any]] = []
        self._active_segment: dict[str, Any] | None = None
        self.last_sync_at: str = ""
        self._last_db_sync_ts: float = 0.0
        self._dirty_pids: set[str] = set()
        self._products: dict[str, dict[str, Any]] = {}

        self._load_persisted_products()

    def _load_persisted_products(self) -> None:
        if not self._db or self._user_id is None:
            return
        try:
            rows = self._db.get_room_ecom_products(self._user_id, self.live_id, limit=150)
            with self._lock:
                for r in rows:
                    pid = str(r.get("promotion_id") or "").strip()
                    if not pid:
                        continue
                    sales_tot = int(r.get("sales_total") or 0)
                    sess_delta = int(r.get("session_sales_delta") or 0)
                    self._products[pid] = {
                        "promotion_id": pid,
                        "product_id": str(r.get("product_id") or ""),
                        "index": int(r.get("index") or 0),
                        "title": str(r.get("title") or ""),
                        "elastic_title": str(r.get("elastic_title") or ""),
                        "cover": str(r.get("cover") or ""),
                        "price": float(r.get("price") or 0.0),
                        "regular_price": float(r.get("regular_price") or 0.0),
                        "price_header": str(r.get("price_header") or ""),
                        "in_stock": bool(r.get("in_stock", True)),
                        "sold_out": bool(r.get("sold_out", False)),
                        "is_explaining": False,
                        "sales_total": sales_tot,
                        "initial_sales": max(0, sales_tot - sess_delta),
                        "ws_order_units": sess_delta,
                        "session_sales_delta": sess_delta,
                        "session_gmv": float(r.get("session_gmv") or 0.0),
                        "buy_intention": int(r.get("buy_intention") or 0),
                        "explain_count": int(r.get("explain_count") or 0),
                        "detail_url": str(r.get("detail_url") or ""),
                        "first_seen_ts": float(r.get("first_seen_ts") or time.time()),
                        "updated_ts": time.time(),
                    }
                if self._products:
                    self.has_cart = True
                    self.cart_total = max(self.cart_total, len(self._products))
        except Exception:
            pass

    def reset_session_counters(self) -> None:
        with self._lock:
            self.order_event_count = 0
            self.buy_intention_total = 0
            self.explaining_promotion_id = ""
            for p in self._products.values():
                p["is_explaining"] = False
                p["initial_sales"] = p["sales_total"]
                p["ws_order_units"] = 0
                p["session_sales_delta"] = 0
                p["session_gmv"] = 0.0

    def _emit(self, content: str, meta: dict[str, Any] | None = None) -> None:
        if self._on_ecom_event:
            try:
                self._on_ecom_event(content, meta or {})
            except Exception:
                pass

    def _get_or_create_product(self, promotion_id: str) -> dict[str, Any]:
        pid = str(promotion_id or "").strip()
        p = self._products.get(pid)
        if p is not None:
            return p
        now = time.time()
        p = {
            "promotion_id": pid,
            "product_id": "",
            "index": 0,
            "title": "",
            "elastic_title": "",
            "cover": "",
            "price": 0.0,
            "regular_price": 0.0,
            "price_header": "",
            "in_stock": True,
            "sold_out": False,
            "is_explaining": False,
            "sales_total": 0,
            "initial_sales": -1,  # -1 means baseline not yet anchored
            "ws_order_units": 0,
            "session_sales_delta": 0,
            "session_gmv": 0.0,
            "buy_intention": 0,
            "explain_count": 0,
            "detail_url": "",
            "benefit_tags": [],
            "campaign_label": "",
            "sell_points": [],
            "add_cart_count": 0,
            "first_seen_ts": now,
            "updated_ts": now,
        }
        self._products[pid] = p
        if len(self._products) > self.MAX_PRODUCTS:
            # Trim oldest zero-sales non-explaining entries
            candidates = sorted(
                (k for k, v in self._products.items() if not v["is_explaining"] and v["sales_total"] == 0 and k != pid),
                key=lambda k: self._products[k]["updated_ts"],
            )
            for old_k in candidates[:25]:
                self._products.pop(old_k, None)
        return p

    def _recompute_product(self, p: dict[str, Any]) -> None:
        if p["sales_total"] > 0:
            if p["initial_sales"] < 0:
                p["initial_sales"] = p["sales_total"]
            diff_sales = max(0, p["sales_total"] - p["initial_sales"])
        else:
            diff_sales = 0
        p["session_sales_delta"] = max(diff_sales, int(p.get("ws_order_units") or 0))
        price = float(p.get("price") or 0.0)
        p["session_gmv"] = round(p["session_sales_delta"] * price, 2) if price > 0 else float(p.get("session_gmv") or 0.0)
        p["sold_out"] = not bool(p.get("in_stock", True))

    def _persist_dirty(self, force: bool = False) -> None:
        if not self._db or self._user_id is None:
            return
        now = time.time()
        if not force and (now - self._last_db_sync_ts) < self.DB_SYNC_INTERVAL_SEC:
            return
        with self._lock:
            if not self._dirty_pids:
                return
            pids = list(self._dirty_pids)
            self._dirty_pids.clear()
            self._last_db_sync_ts = now
            batch = [dict(self._products[k]) for k in pids if k in self._products]
        if batch:
            try:
                self._db.upsert_ecom_products_batch(self._user_id, self.live_id, batch)
            except Exception:
                pass

    # ---------- Ingestion Hooks ----------

    def ingest_ssr_cart(
        self,
        has_commerce_goods: bool,
        room_cart: dict[str, Any] | None,
        toolbar_data: dict[str, Any] | None = None,
    ) -> None:
        rc = room_cart if isinstance(room_cart, dict) else {}
        contain = bool(has_commerce_goods) or bool(rc.get("contain_cart")) or int(rc.get("show_cart") or 0) > 0
        total = int(rc.get("total") or 0)

        # Detect Local Life Groupon (本地生活团购，如星巴克/肯德基/瑞幸等 component_type==7 "团购")
        found_life = False
        found_agg_id = ""
        tb = toolbar_data if isinstance(toolbar_data, dict) else {}
        for ent in (tb.get("entrance_list") or []):
            if not isinstance(ent, dict):
                continue
            ctype = int(ent.get("component_type") or 0)
            etext = str(ent.get("text") or "").strip()
            extra_s = str(ent.get("extra") or "")
            if ctype == 7 or "团购" in etext or "agg_card_id" in extra_s or "life-live" in extra_s:
                found_life = True
                m_agg = re.search(r'"agg_card_id"\s*:\s*"?(\d+)"?', extra_s)
                if m_agg:
                    found_agg_id = m_agg.group(1)
                break

        with self._lock:
            if found_life:
                self.is_local_life = True
                self.has_cart = True
                if found_agg_id:
                    self.agg_card_id = found_agg_id
            if contain or total > 0:
                self.has_cart = True
            if total > 0:
                self.cart_total = total

    def ingest_local_life_message(self, payload: dict[str, Any]) -> bool:
        """
        Parse Douyin Local Life Groupon live WS JSON (WebcastDataLifeLiveMessage),
        used by Starbucks (星巴克), KFC, Luckin, hotels, restaurants, etc.
        """
        if not isinstance(payload, dict):
            return False
        now = time.time()
        changed = False
        emit_lines: list[tuple[str, dict[str, Any]]] = []

        def _extract_img(obj: Any) -> str:
            if isinstance(obj, str):
                return obj.strip()
            if isinstance(obj, dict):
                ul = obj.get("url_list") or obj.get("urls") or []
                if isinstance(ul, list) and ul:
                    cleaned = [str(u or "").strip() for u in ul if str(u or "").strip()]
                    for u in cleaned:
                        if ".heic" not in u.lower() and ".heif" not in u.lower():
                            return u
                    if cleaned:
                        return cleaned[0]
                if obj.get("url"):
                    return str(obj["url"]).strip()
            return ""

        def _extract_price(raw_val: Any) -> float:
            if raw_val is None or raw_val == "":
                return 0.0
            if isinstance(raw_val, dict):
                for pk in ("actual_amount", "current_price", "pay_amount", "sale_price", "discount_price", "min_price", "price", "origin_amount", "origin_price", "market_price", "show_price", "price_str"):
                    if raw_val.get(pk) not in (None, ""):
                        v = _extract_price(raw_val.get(pk))
                        if v > 0:
                            return v
                return 0.0
            if isinstance(raw_val, (int, float)):
                v = float(raw_val)
                if v <= 0:
                    return 0.0
                # Douyin local-life integer prices >= 100 are usually in fen (e.g. 2990 -> ¥29.90)
                return round(v / 100.0, 2) if isinstance(raw_val, int) and v >= 100 else round(v, 2)
            return _parse_price_str(raw_val)

        with self._lock:
            self.is_local_life = True
            self.has_cart = True
            self.last_sync_at = datetime.now(BJ_TZ).strftime("%H:%M:%S")

            # 1. selling_point: live purchase / hot-item pulse (e.g. {"product_id":"...","product_short_title":"星巴克红杯","user_list":[{"nickname":"S**"}]})
            sp = payload.get("selling_point")
            if isinstance(sp, dict):
                pid = str(sp.get("product_id") or sp.get("groupon_id") or sp.get("card_id") or sp.get("spu_id") or "").strip()
                title = str(sp.get("product_short_title") or sp.get("product_title") or sp.get("title") or "").strip()
                if not title and (not pid or pid not in self._products):
                    # Skip ghost local-life selling_point frames that lack a title for unknown products
                    pid = ""
                if pid or title:
                    key_id = pid or f"life_{abs(hash(title)) % 10**10}"
                    p = self._get_or_create_product(key_id)
                    if pid:
                        p["product_id"] = pid
                    if title:
                        p["title"] = title
                    cov = _extract_img(sp.get("product_image") or sp.get("image") or sp.get("cover"))
                    if cov:
                        p["cover"] = cov
                    pr = _extract_price(
                        sp.get("actual_amount") or sp.get("price") or sp.get("discount_price")
                        or sp.get("sale_price") or sp.get("pay_amount") or sp.get("price_info")
                    )
                    if pr > 0:
                        p["price"] = pr
                    opr = _extract_price(
                        sp.get("origin_amount") or sp.get("origin_price") or sp.get("market_price")
                    )
                    if opr > 0:
                        p["regular_price"] = opr
                    if not p.get("campaign_label"):
                        p["campaign_label"] = "本地生活团购"
                    users = sp.get("user_list") or []
                    buyer_cnt = max(1, len(users)) if isinstance(users, list) else 1
                    buyer_nick = str((users[0] or {}).get("nickname") or "").strip() if (isinstance(users, list) and users and isinstance(users[0], dict)) else ""
                    sp_type = int(sp.get("sp_type") or 0)
                    # sp_type 8 / user_list indicates live buying /抢购 pulse
                    if users or sp_type in (1, 2, 3, 8, 10):
                        p["ws_order_units"] = int(p.get("ws_order_units") or 0) + buyer_cnt
                        self.order_event_count += buyer_cnt
                    # If no item is currently marked explaining, surface latest active local-life item
                    if not self.explaining_promotion_id:
                        self._mark_explaining_locked(key_id, announce=False)
                    p["updated_ts"] = now
                    self._recompute_product(p)
                    self._dirty_pids.add(key_id)
                    changed = True
                    who = f"{buyer_nick} 等" if buyer_nick else "观众"
                    emit_lines.append((
                        f"🎟 团购动态：{p['title'] or key_id}（{who}正在抢购 ×{buyer_cnt}）",
                        {"sub_type": "order", "promotion_id": key_id, "local_life": True},
                    ))

            # 2. Scan agg_card_operate_info / card_list / product_list / explain_card / shelf payloads
            card_candidates: list[dict[str, Any]] = []
            for k in ("agg_card_operate_info", "card_info", "product_info", "explain_card", "live_card", "data"):
                val = payload.get(k)
                if isinstance(val, dict):
                    card_candidates.append(val)
                    for sub_k in ("card_list", "product_list", "products", "items", "goods_list", "groupon_list"):
                        arr = val.get(sub_k)
                        if isinstance(arr, list):
                            card_candidates.extend(x for x in arr if isinstance(x, dict))
                elif isinstance(val, list):
                    card_candidates.extend(x for x in val if isinstance(x, dict))
            for top_arr_k in ("card_list", "product_list", "products", "items", "goods_list"):
                arr = payload.get(top_arr_k)
                if isinstance(arr, list):
                    card_candidates.extend(x for x in arr if isinstance(x, dict))

            for raw in card_candidates:
                pid = str(raw.get("product_id") or raw.get("groupon_id") or raw.get("promotion_id") or raw.get("goods_id") or raw.get("card_id") or "").strip()
                title = str(raw.get("title") or raw.get("product_title") or raw.get("product_short_title") or raw.get("name") or raw.get("card_title") or "").strip()
                if not pid or pid == "0" or not title:
                    continue
                p = self._get_or_create_product(pid)
                p["product_id"] = pid
                p["title"] = title
                cov = _extract_img(raw.get("cover") or raw.get("image") or raw.get("product_image") or raw.get("pic_url"))
                if cov:
                    p["cover"] = cov
                pr = _extract_price(
                    raw.get("actual_amount") or raw.get("price") or raw.get("min_price")
                    or raw.get("sale_price") or raw.get("discount_price") or raw.get("pay_amount")
                    or raw.get("current_price") or raw.get("price_info")
                )
                if pr > 0:
                    p["price"] = pr
                opr = _extract_price(
                    raw.get("origin_amount") or raw.get("origin_price") or raw.get("regular_price")
                    or raw.get("market_price")
                )
                if opr > 0:
                    p["regular_price"] = opr
                s_num = _parse_int_num(raw.get("sold_count") or raw.get("sale_num") or raw.get("sales") or raw.get("sold_num"))
                if s_num > p["sales_total"]:
                    p["sales_total"] = s_num
                idx = int(raw.get("index") or raw.get("sort_index") or raw.get("card_index") or 0)
                if idx > 0:
                    p["index"] = idx
                if not p.get("campaign_label"):
                    p["campaign_label"] = "本地生活团购"
                if raw.get("is_explaining") or int(raw.get("explain_status") or 0) == 1 or int(payload.get("message_type") or 0) in (1, 2):
                    self._mark_explaining_locked(pid, announce=False)
                p["updated_ts"] = now
                self._recompute_product(p)
                self._dirty_pids.add(pid)
                changed = True

            if self._products and self.cart_total < len(self._products):
                self.cart_total = len(self._products)

        for msg_txt, meta in emit_lines:
            self._emit(msg_txt, meta=meta)
        if changed:
            self._persist_dirty(force=False)
        return changed

    def ingest_promotions_page(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {"count": 0, "need_login": False}
        if str(payload.get("code") or "") == "10001010A" or "未登录" in str(payload.get("msg") or ""):
            with self._lock:
                self.need_login_cookie = True
            return {"count": 0, "need_login": True}

        promos = payload.get("promotions") or []
        total = int(payload.get("total") or 0)
        now = time.time()
        count = 0
        with self._lock:
            self.need_login_cookie = False
            if total > 0 or promos:
                self.has_cart = True
            if total > 0:
                self.cart_total = total
            # Extract live cart categories (page_category.categories) & author reputation
            pcat = payload.get("page_category") if isinstance(payload.get("page_category"), dict) else {}
            raw_cats = pcat.get("categories") or []
            if raw_cats:
                self.categories = [
                    {"id": str(c.get("id") or ""), "name": str(c.get("name") or "").strip()}
                    for c in raw_cats
                    if isinstance(c, dict) and str(c.get("name") or "").strip() and str(c.get("name") or "").strip() != "全部"
                ][:20]
            phdr = payload.get("page_header") if isinstance(payload.get("page_header"), dict) else {}
            if isinstance(phdr.get("author_reputation"), dict) and phdr["author_reputation"]:
                self.author_reputation = {
                    "level": int(phdr["author_reputation"].get("level") or 0),
                    "score": float(phdr["author_reputation"].get("score") or 0.0),
                    "text": str(phdr["author_reputation"].get("text") or "带货口碑"),
                }
            self.last_sync_at = datetime.now(BJ_TZ).strftime("%H:%M:%S")
            for raw in promos:
                if not isinstance(raw, dict):
                    continue
                pid = str(raw.get("promotion_id") or "").strip()
                if not pid:
                    continue
                count += 1
                p = self._get_or_create_product(pid)
                if raw.get("product_id"):
                    p["product_id"] = str(raw["product_id"])
                idx = int(raw.get("index") or 0)
                if idx > 0:
                    p["index"] = idx
                title = str(raw.get("title") or "").strip()
                if title:
                    p["title"] = title
                et = str(raw.get("elastic_title") or "").strip()
                if et:
                    p["elastic_title"] = et
                cov = str(raw.get("cover") or "").strip()
                if cov:
                    p["cover"] = cov
                mp = _parse_fen_to_yuan(raw.get("min_price"))
                if mp <= 0:
                    mp = _parse_price_str(raw.get("min_price_str"))
                if mp > 0:
                    p["price"] = mp
                rp = _parse_fen_to_yuan(raw.get("regular_price"))
                if rp > 0:
                    p["regular_price"] = rp
                ph = str(raw.get("price_header") or "").strip()
                if ph:
                    p["price_header"] = ph
                if "in_stock" in raw:
                    p["in_stock"] = bool(raw.get("in_stock"))
                du = str(raw.get("detail_url") or raw.get("directly_jump_url") or "").strip()
                if du:
                    p["detail_url"] = du
                # Extract coupons / benefit labels / flash-sale campaign / sell points & real add-to-cart count
                btags: list[str] = []
                for bl in (raw.get("benefit_labels") or []):
                    if isinstance(bl, dict):
                        lt = str(bl.get("left_text") or "").strip()
                        rt = str(bl.get("right_text") or "").strip()
                        txt = f"{lt} {rt}".strip()
                        if txt and txt not in btags:
                            btags.append(txt[:24])
                for dl in (raw.get("discount_label") or []):
                    if isinstance(dl, dict):
                        th = str(dl.get("tag_header") or "").strip()
                        tg = str(dl.get("tag") or "").strip()
                        txt = f"{th} {tg}".strip()
                        if txt and txt not in btags:
                            btags.append(txt[:24])
                if btags:
                    p["benefit_tags"] = btags[:4]
                ci = raw.get("campaign_info") if isinstance(raw.get("campaign_info"), dict) else {}
                clbl = str(ci.get("label") or "").strip()
                if clbl:
                    p["campaign_label"] = clbl[:16]
                sp_obj = raw.get("sell_point_data") if isinstance(raw.get("sell_point_data"), dict) else {}
                sp_list: list[str] = []
                for spd in (sp_obj.get("data") or []):
                    if not isinstance(spd, dict):
                        continue
                    sc = str(spd.get("content") or "").strip()
                    if not sc:
                        continue
                    if sc not in sp_list:
                        sp_list.append(sc[:28])
                    m_cart = re.search(r"加购\s*(\d+(?:\.\d+)?\s*[万wW]?)\s*件", sc)
                    if m_cart:
                        ac = _parse_int_num(m_cart.group(1))
                        if ac > int(p.get("add_cart_count") or 0):
                            p["add_cart_count"] = ac
                if sp_list:
                    p["sell_points"] = sp_list[:4]
                # Hot atmosphere sales if present
                ha = raw.get("hot_atmosphere") if isinstance(raw.get("hot_atmosphere"), dict) else {}
                s_num = _parse_int_num(ha.get("sale_num") or ha.get("num"))
                if s_num > p["sales_total"]:
                    p["sales_total"] = s_num
                if int(raw.get("explain_type") or 0) > 0:
                    self._mark_explaining_locked(pid, announce=False)
                p["updated_ts"] = now
                self._recompute_product(p)
                self._dirty_pids.add(pid)
        self._persist_dirty(force=True)
        return {"count": count, "total": total, "need_login": False}

    def ingest_pop_card(self, payload: dict[str, Any]) -> bool:
        if not isinstance(payload, dict):
            return False
        promos = payload.get("promotions") or []
        if not promos:
            return False
        raw = promos[0] if isinstance(promos[0], dict) else None
        if not raw:
            return False
        pid = str(raw.get("promotion_id") or "").strip()
        if not pid:
            return False

        now = time.time()
        sales_delta_jump = 0
        emit_title = ""
        emit_sales = 0
        emit_price = 0.0
        with self._lock:
            self.has_cart = True
            self.last_sync_at = datetime.now(BJ_TZ).strftime("%H:%M:%S")
            p = self._get_or_create_product(pid)
            if raw.get("product_id"):
                p["product_id"] = str(raw["product_id"])
            if int(raw.get("index") or 0) > 0:
                p["index"] = int(raw["index"])
            if raw.get("title"):
                p["title"] = str(raw["title"]).strip()
            if raw.get("cover") or raw.get("small_cover"):
                p["cover"] = str(raw.get("cover") or raw.get("small_cover")).strip()
            mp = _parse_fen_to_yuan(raw.get("min_price"))
            if mp <= 0:
                camp = payload.get("campaign") if isinstance(payload.get("campaign"), dict) else {}
                mp = _parse_fen_to_yuan(camp.get("price")) or _parse_price_str(raw.get("min_price_str"))
            if mp > 0:
                p["price"] = mp
            rp = _parse_fen_to_yuan(raw.get("regular_price"))
            if rp > 0:
                p["regular_price"] = rp
            if raw.get("price_header"):
                p["price_header"] = str(raw["price_header"]).strip()
            if "in_stock" in raw:
                p["in_stock"] = bool(raw.get("in_stock"))
            if raw.get("directly_jump_url") or raw.get("detail_url"):
                p["detail_url"] = str(raw.get("directly_jump_url") or raw.get("detail_url")).strip()

            ha = raw.get("hot_atmosphere") if isinstance(raw.get("hot_atmosphere"), dict) else {}
            s_num = _parse_int_num(ha.get("sale_num") or ha.get("num"))
            prev_sales = p["sales_total"]
            if s_num > prev_sales:
                if prev_sales > 0:
                    sales_delta_jump = s_num - prev_sales
                p["sales_total"] = s_num
            self._mark_explaining_locked(pid, announce=True)
            p["updated_ts"] = now
            self._recompute_product(p)
            self._update_active_segment_locked(p)
            self._dirty_pids.add(pid)
            emit_title = p["title"] or f"商品#{pid[-4:]}"
            emit_sales = p["sales_total"]
            emit_price = p["price"]

        if sales_delta_jump > 0:
            gmv_hint = f"（+{sales_delta_jump} 件 · 约 ¥{sales_delta_jump * emit_price:,.1f}）" if emit_price > 0 else f"（+{sales_delta_jump} 件）"
            self._emit(
                f"🔥 正在讲解热卖：「{emit_title[:32]}」累计已售 {emit_sales:,} 件 {gmv_hint}",
                meta={"promotion_id": pid, "sub_type": "hot_sale", "delta": sales_delta_jump, "sales_total": emit_sales},
            )
        self._persist_dirty(force=False)
        return True

    def _update_active_segment_locked(self, p: dict[str, Any]) -> None:
        seg = self._active_segment
        if not seg or seg.get("promotion_id") != p.get("promotion_id"):
            return
        now = time.time()
        cv = int(self._get_current_viewers()) if self._get_current_viewers else 0
        seg["end_ts"] = now
        seg["duration_sec"] = max(1, int(now - seg["start_ts"]))
        if p.get("title"):
            seg["title"] = p["title"]
        if float(p.get("price") or 0.0) > 0:
            seg["price"] = float(p["price"])
        if int(p.get("index") or 0) > 0:
            seg["index"] = int(p["index"])
        cur_sales = int(p.get("sales_total") or 0)
        cur_ws = int(p.get("ws_order_units") or 0)
        if seg["sales_start"] < 0 and cur_sales > 0:
            seg["sales_start"] = cur_sales
        s_diff = max(0, cur_sales - seg["sales_start"]) if seg["sales_start"] >= 0 and cur_sales > 0 else 0
        ws_diff = max(0, cur_ws - seg["ws_start"])
        seg["sales_delta"] = max(s_diff, ws_diff)
        seg["gmv_delta"] = round(seg["sales_delta"] * float(seg["price"] or 0.0), 2)
        seg["gmv_per_min"] = round(seg["gmv_delta"] / max(1.0 / 6.0, seg["duration_sec"] / 60.0), 2) if seg["gmv_delta"] > 0 else 0.0
        if cv > 0:
            seg["viewer_samples"] = int(seg.get("viewer_samples") or 0) + 1
            seg["viewer_sum"] = int(seg.get("viewer_sum") or 0) + cv
            seg["viewers_avg"] = int(round(seg["viewer_sum"] / seg["viewer_samples"]))
            seg["viewers_peak"] = max(int(seg.get("viewers_peak") or 0), cv)

    def _mark_explaining_locked(self, pid: str, announce: bool = True) -> bool:
        changed = self.explaining_promotion_id != pid
        now = time.time()
        if changed:
            # Close previous explaining segment
            if self._active_segment:
                prev_p = self._products.get(self._active_segment["promotion_id"])
                if prev_p:
                    self._update_active_segment_locked(prev_p)
                self._active_segment["is_active"] = False
                self._active_segment["end_str"] = datetime.fromtimestamp(now, BJ_TZ).strftime("%H:%M:%S")
                self._active_segment = None
            if self.explaining_promotion_id and self.explaining_promotion_id in self._products:
                self._products[self.explaining_promotion_id]["is_explaining"] = False
            self.explaining_promotion_id = pid
            p = self._get_or_create_product(pid)
            p["is_explaining"] = True
            p["explain_count"] = int(p.get("explain_count") or 0) + 1
            cv = int(self._get_current_viewers()) if self._get_current_viewers else 0
            seg = {
                "promotion_id": pid,
                "index": int(p.get("index") or 0),
                "title": p.get("title") or f"商品#{pid[-4:]}",
                "price": float(p.get("price") or 0.0),
                "start_ts": now,
                "end_ts": now,
                "start_str": datetime.fromtimestamp(now, BJ_TZ).strftime("%H:%M:%S"),
                "end_str": "讲解中",
                "duration_sec": 1,
                "sales_start": int(p.get("sales_total") or 0) if int(p.get("sales_total") or 0) > 0 else -1,
                "ws_start": int(p.get("ws_order_units") or 0),
                "sales_delta": 0,
                "gmv_delta": 0.0,
                "gmv_per_min": 0.0,
                "viewers_avg": cv,
                "viewers_peak": cv,
                "viewer_samples": 1 if cv > 0 else 0,
                "viewer_sum": cv,
                "is_active": True,
            }
            self._active_segment = seg
            self.explain_segments.insert(0, seg)
            if len(self.explain_segments) > 40:
                self.explain_segments = self.explain_segments[:40]
            if announce and p.get("title"):
                idx_s = f"#{p['index']} " if p.get("index") else ""
                p_str = f" · ¥{p['price']:.2f}" if p.get("price", 0) > 0 else ""
                self._emit(
                    f"🛒 主播切换讲解：{idx_s}{p['title'][:36]}{p_str}",
                    meta={"promotion_id": pid, "sub_type": "explain"},
                )
            if self._on_explain_switch and p.get("title"):
                try:
                    self._on_explain_switch({
                        "promotion_id": pid,
                        "index": int(p.get("index") or 0),
                        "title": p.get("title"),
                        "price": float(p.get("price") or 0.0),
                    })
                except Exception:
                    pass
        else:
            if pid in self._products:
                self._products[pid]["is_explaining"] = True
                self._update_active_segment_locked(self._products[pid])
        return changed

    def ingest_ws_shopping(
        self,
        msg_type: int,
        promotion_id: str = "",
        promotions_num: int = 0,
        title: str = "",
        price_fen: int = 0,
        cover: str = "",
        sold_out: bool = False,
        hot_sale_num: str = "",
        toast: str = "",
    ) -> bool:
        """Ingest WebcastLiveShoppingMessage. Returns True if an unknown promotion_id needs REST fetch."""
        pid = str(promotion_id or "").strip()
        if pid in ("0", "None"):
            pid = ""
        need_refresh = False
        sale_val = _parse_int_num(hot_sale_num)
        now = time.time()
        with self._lock:
            self.has_cart = True
            if promotions_num > 0:
                self.cart_total = promotions_num
            if pid:
                is_new_unknown = pid not in self._products or not self._products[pid].get("title")
                p = self._get_or_create_product(pid)
                if title:
                    p["title"] = title
                if price_fen > 0:
                    p["price"] = _parse_fen_to_yuan(price_fen)
                if cover:
                    p["cover"] = cover
                if sold_out:
                    p["in_stock"] = False
                    p["sold_out"] = True
                if sale_val > p["sales_total"]:
                    p["sales_total"] = sale_val
                if msg_type == 2:  # Pop / start explaining
                    self._mark_explaining_locked(pid, announce=not is_new_unknown)
                    if is_new_unknown:
                        need_refresh = True
                elif msg_type == 3 and self.explaining_promotion_id == pid:
                    # Update or end explaining — keep product tracked
                    pass
                p["updated_ts"] = now
                self._recompute_product(p)
                self._dirty_pids.add(pid)
                if sold_out and p.get("title"):
                    self._emit(f"⚡ 商品已抢光：{p['title'][:34]}", meta={"promotion_id": pid, "sub_type": "sold_out"})
            if toast:
                self._emit(f"🛒 橱窗动态：{toast}", meta={"sub_type": "toast"})
        self._persist_dirty(force=False)
        return need_refresh

    def ingest_ws_product_change(self, total: int, items: list[dict[str, Any]], toast: str = "") -> bool:
        need_refresh = False
        now = time.time()
        with self._lock:
            self.has_cart = True
            if total > 0:
                self.cart_total = total
            for it in (items or []):
                pid = str(it.get("promotion_id") or "").strip()
                if not pid or pid == "0":
                    continue
                if pid not in self._products or not self._products[pid].get("title"):
                    need_refresh = True
                p = self._get_or_create_product(pid)
                if int(it.get("index") or 0) > 0:
                    p["index"] = int(it["index"])
                if int(it.get("explain_type") or 0) > 0:
                    self._mark_explaining_locked(pid, announce=False)
                p["updated_ts"] = now
                self._dirty_pids.add(pid)
            if toast:
                self._emit(f"🛒 货架更新：{toast}（共 {self.cart_total} 件）", meta={"sub_type": "cart_change"})
        return need_refresh

    def ingest_ws_order_event(
        self,
        buyer_name: str = "",
        units: int = 1,
        money_fen: int = 0,
        text: str = "",
        promotion_id: str = "",
    ) -> None:
        qty = max(1, int(units or 1))
        yuan = _parse_fen_to_yuan(money_fen)
        with self._lock:
            self.has_cart = True
            self.order_event_count += 1
            target_pid = str(promotion_id or "").strip()
            if target_pid in ("", "0"):
                target_pid = self.explaining_promotion_id
            if target_pid and target_pid in self._products:
                p = self._products[target_pid]
                p["ws_order_units"] = int(p.get("ws_order_units") or 0) + qty
                if yuan > 0 and p["price"] <= 0:
                    p["price"] = round(yuan / qty, 2)
                self._recompute_product(p)
                if yuan > 0 and p["session_gmv"] < yuan:
                    p["session_gmv"] = round(p["session_gmv"] + yuan, 2)
                p["updated_ts"] = time.time()
                self._dirty_pids.add(target_pid)
        who = f"{buyer_name} " if buyer_name else ""
        msg_txt = text or (f"{who}下单购买 ×{qty}" + (f"（¥{yuan:.2f}）" if yuan > 0 else ""))
        self._emit(f"🛍 {msg_txt}", meta={"sub_type": "order", "units": qty, "yuan": yuan})
        self._persist_dirty(force=False)

    def ingest_ws_buy_intention(self, counts: list[dict[str, Any]]) -> None:
        if not counts:
            return
        with self._lock:
            self.has_cart = True
            total_intent = 0
            for c in counts:
                cnt = max(0, int(c.get("count") or 0))
                total_intent += cnt
                pid = str(c.get("id") or "").strip()
                if pid and pid in self._products:
                    self._products[pid]["buy_intention"] = max(self._products[pid]["buy_intention"], cnt)
                    self._dirty_pids.add(pid)
            if total_intent > 0:
                self.buy_intention_total = total_intent

    def ingest_ws_shelf_trade(self, top_data: list[dict[str, str]]) -> None:
        if not top_data:
            return
        with self._lock:
            self.has_cart = True
            self.shelf_top_metrics = top_data[:6]

    def flush(self) -> None:
        self._persist_dirty(force=True)

    def set_manual_price(self, promotion_id: str, price: float, regular_price: float = 0.0) -> bool:
        """Manually set/calibrate a product's unit price (used for local-life groupons whose price is App-only)."""
        pid = str(promotion_id or "").strip()
        pr = max(0.0, round(float(price or 0.0), 2))
        rpr = max(0.0, round(float(regular_price or 0.0), 2))
        if not pid:
            return False
        updated = False
        with self._lock:
            p = self._products.get(pid)
            if p is None:
                # Match by product_id too
                for cand in self._products.values():
                    if str(cand.get("product_id") or "") == pid:
                        p = cand
                        pid = p["promotion_id"]
                        break
            if p is not None:
                p["price"] = pr
                if rpr > 0:
                    p["regular_price"] = rpr
                elif pr > 0 and float(p.get("regular_price") or 0) <= pr:
                    p["regular_price"] = 0.0
                p["updated_ts"] = time.time()
                self._recompute_product(p)
                if pr > 0:
                    p["session_gmv"] = round(p["session_sales_delta"] * pr, 2)
                else:
                    p["session_gmv"] = 0.0
                self._dirty_pids.add(pid)
                updated = True
        if self._db and self._user_id is not None and hasattr(self._db, "update_ecom_product_price"):
            try:
                db_ok = self._db.update_ecom_product_price(self._user_id, self.live_id, pid, pr, rpr)
                updated = updated or db_ok
            except Exception:
                pass
        if updated:
            self._persist_dirty(force=True)
        return updated

    def clear_history(self) -> int:
        with self._lock:
            self._products.clear()
            self._dirty_pids.clear()
            self.explaining_promotion_id = ""
            self.order_event_count = 0
            self.buy_intention_total = 0
            self.shelf_top_metrics = []
        if self._db and self._user_id is not None:
            return self._db.clear_room_ecom_products(self._user_id, self.live_id)
        return 0

    # ---------- Snapshots ----------

    def compact_summary(self) -> dict[str, Any]:
        with self._lock:
            sess_units = sum(int(p.get("session_sales_delta") or 0) for p in self._products.values())
            sess_gmv = round(sum(float(p.get("session_gmv") or 0.0) for p in self._products.values()), 2)
            return {
                "has_cart": self.has_cart,
                "is_local_life": self.is_local_life,
                "cart_total": max(self.cart_total, len(self._products)),
                "session_sales": sess_units,
                "session_gmv": sess_gmv,
            }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            items: list[dict[str, Any]] = []
            sess_units = 0
            sess_gmv = 0.0
            tot_sales = 0
            tot_gmv = 0.0
            sold_out_cnt = 0
            explaining_item = None

            for p in self._products.values():
                price = round(float(p.get("price") or 0.0), 2)
                s_tot = int(p.get("sales_total") or 0)
                s_delta = int(p.get("session_sales_delta") or 0)
                s_gmv = round(float(p.get("session_gmv") or 0.0), 2)
                t_gmv = round(s_tot * price, 2) if (s_tot > 0 and price > 0) else 0.0
                sess_units += s_delta
                sess_gmv += s_gmv
                tot_sales += s_tot
                tot_gmv += t_gmv
                if p.get("sold_out"):
                    sold_out_cnt += 1
                row = {
                    "promotion_id": p["promotion_id"],
                    "product_id": p.get("product_id", ""),
                    "index": int(p.get("index") or 0),
                    "title": p.get("title") or (f"团购商品 #{p['promotion_id'][-4:]}" if self.is_local_life else f"商品#{p['promotion_id'][-4:]}"),
                    "elastic_title": p.get("elastic_title", ""),
                    "cover": p.get("cover", ""),
                    "price": price,
                    "regular_price": round(float(p.get("regular_price") or 0.0), 2),
                    "price_header": p.get("price_header", ""),
                    "in_stock": bool(p.get("in_stock", True)),
                    "sold_out": bool(p.get("sold_out", False)),
                    "is_explaining": bool(p.get("is_explaining", False)),
                    "sales_total": s_tot,
                    "session_sales_delta": s_delta,
                    "session_gmv": s_gmv,
                    "total_est_gmv": t_gmv,
                    "buy_intention": int(p.get("buy_intention") or 0),
                    "explain_count": int(p.get("explain_count") or 0),
                    "detail_url": p.get("detail_url", ""),
                    "benefit_tags": list(p.get("benefit_tags") or []),
                    "campaign_label": str(p.get("campaign_label") or ""),
                    "sell_points": list(p.get("sell_points") or []),
                    "add_cart_count": int(p.get("add_cart_count") or 0),
                    "updated_at": datetime.fromtimestamp(float(p.get("updated_ts") or time.time()), BJ_TZ).strftime("%H:%M:%S"),
                }
                items.append(row)
                if row["is_explaining"] or row["promotion_id"] == self.explaining_promotion_id:
                    explaining_item = row

            # Sort: currently explaining first, then highest session GMV / session sales delta / total sales, then cart index!
            items.sort(key=lambda x: (
                0 if x["is_explaining"] else 1,
                -x["session_gmv"],
                -x["session_sales_delta"],
                -x["sales_total"],
                x["index"] if x["index"] > 0 else 99999,
            ))

            # Refresh duration of active explaining segment for live snapshot
            if self._active_segment and self._active_segment["promotion_id"] in self._products:
                self._update_active_segment_locked(self._products[self._active_segment["promotion_id"]])
            segments_out = [
                {k: v for k, v in seg.items() if k not in ("viewer_samples", "viewer_sum", "sales_start", "ws_start")}
                for seg in self.explain_segments[:25]
            ]

            return {
                "has_cart": self.has_cart,
                "is_local_life": self.is_local_life,
                "agg_card_id": self.agg_card_id,
                "cart_total": max(self.cart_total, len(items)),
                "tracked_count": len(items),
                "sold_out_count": sold_out_cnt,
                "need_login_cookie": self.need_login_cookie and not self.is_local_life,
                "explaining": explaining_item,
                "session_sales_units": sess_units,
                "session_est_gmv": round(sess_gmv, 2),
                "observed_total_sales": tot_sales,
                "observed_total_gmv": round(tot_gmv, 2),
                "order_event_count": self.order_event_count,
                "buy_intention_total": self.buy_intention_total,
                "shelf_top_metrics": list(self.shelf_top_metrics),
                "categories": list(self.categories),
                "author_reputation": dict(self.author_reputation),
                "explain_segments": segments_out,
                "last_sync_at": self.last_sync_at,
                "products": items[:100],
            }
