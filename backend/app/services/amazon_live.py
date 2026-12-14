"""今日の売れ行き（Amazon）。

注文API（SP-API getOrders / getOrderItems）から今日の注文を読み、
1件ずつ「普通 / Vine / セール」を見分けて返す。

  Vine … 明細の PromotionIds に「vine」で始まるものがある
         （注文レポートの promotion-ids と同じ印。売上・件数には入れない）
  セール … PromotionDiscount が 0 より大きい（クーポン・タイムセール等）

getOrders は1分に1回しか呼べないので、注文一覧は3分間使い回す。
明細は注文IDごとに覚えておき、まだ値段が付いていない（保留中の）注文だけ読み直す。
"""
import logging
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))
MP = "A1VC38T7YXB528"
LIST_TTL = 180
ITEM_BUDGET = 25         # 1回の呼び出しで明細を読む時間（秒）

_lock = threading.Lock()
_list_cache: dict = {}        # day -> (fetched_at, orders)
_items_cache: dict = {}       # order_id -> (status, items)


def _amt(x) -> float:
    try:
        return float((x or {}).get("Amount") or 0)
    except Exception:
        return 0.0


def _orders(day_start_utc: datetime, key: str) -> list:
    from app.services.amazon_api import _call_sp_api
    hit = _list_cache.get(key)
    if hit and time.time() - hit[0] < LIST_TTL:
        return hit[1]
    q = urllib.parse.urlencode({"MarketplaceIds": MP,
                                "CreatedAfter": day_start_utc.strftime("%Y-%m-%dT%H:%M:%SZ")})
    out, token = [], None
    for _ in range(10):
        path = f"/orders/v0/orders?{q}" + (f"&NextToken={urllib.parse.quote(token)}" if token else "")
        res = (_call_sp_api(path) or {}).get("payload") or {}
        out += res.get("Orders") or []
        token = res.get("NextToken")
        if not token:
            break
    _list_cache[key] = (time.time(), out)
    return out


def _items(order_id: str, status: str) -> list:
    from app.services.amazon_api import _call_sp_api
    hit = _items_cache.get(order_id)
    if hit and (hit[0] == status or all(_amt(i.get("ItemPrice")) > 0 for i in hit[1])):
        return hit[1]
    res = (_call_sp_api(f"/orders/v0/orders/{order_id}/orderItems") or {}).get("payload") or {}
    items = res.get("OrderItems") or []
    _items_cache[order_id] = (status, items)
    return items


def today(db, day: str = "") -> dict:
    from app.models.daily_sales import DailySales
    from app.models.product import Product

    now = datetime.now(JST)
    d = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=JST) if day else now
    start = d.replace(hour=0, minute=0, second=0, microsecond=0)
    is_today = start.date() == now.date()
    with _lock:
        orders = _orders(start.astimezone(timezone.utc), start.date().isoformat())
        orders = [o for o in orders
                  if datetime.fromisoformat(o["PurchaseDate"].replace("Z", "+00:00")).astimezone(JST).date()
                  == start.date()]
        names = {p.sku: (p.name or "") for p in db.query(Product.sku, Product.name).all() if p.sku}
        # 画像があると、名前を読まなくてもどの商品かが分かる。
        # 似た名前（歯ブラシスタンドが2つ等）の取り違えも減る
        photos = {p.sku: (p.photo_url or "")
                  for p in db.query(Product.sku, Product.photo_url).all() if p.sku}
        feed = []
        budget_end = time.time() + ITEM_BUDGET
        unread = 0
        for o in sorted(orders, key=lambda x: x.get("PurchaseDate") or "", reverse=True):
            st = o.get("OrderStatus") or ""
            oid = o["AmazonOrderId"]
            if oid not in _items_cache and time.time() > budget_end:
                # 明細はAmazonの回数制限（2秒に1回）があるので、1回の呼び出しでは
                # 読み切れないことがある。残りは次に読む（5分ごとに読み直す）
                unread += 1
                items = None
            else:
                try:
                    items = _items(oid, st)
                except Exception as e:
                    logger.warning(f"[amazon_live] 明細を読めません {oid}: {e}")
                    items = None
                    unread += 1
            if items is None:
                continue
            at = datetime.fromisoformat(o["PurchaseDate"].replace("Z", "+00:00")).astimezone(JST)
            for it in items:
                promos = [p for p in (it.get("PromotionIds") or []) if p]
                vine = any(p.lower().startswith("vine") for p in promos)
                disc = _amt(it.get("PromotionDiscount"))
                price = _amt(it.get("ItemPrice")) or 0.0
                kind = ("cancel" if st == "Canceled" else "vine" if vine
                        else "sale" if disc > 0 else "normal")
                sku = it.get("SellerSKU") or ""
                feed.append({
                    "at": at.strftime("%H:%M"), "order_id": o.get("AmazonOrderId"),
                    "status": st, "kind": kind, "sku": sku, "asin": it.get("ASIN"),
                    "name": names.get(sku) or it.get("Title") or "",
                    "photo_url": photos.get(sku, ""),
                    "qty": int(it.get("QuantityOrdered") or 0),
                    "price": round(price - disc) if price else None,
                    "pending": st == "Pending" and not price,
                    "promos": promos,
                    "order_type": o.get("OrderType"),
                })

    # いつもの1日（直近14日、Vineを除く）
    since = start.date() - timedelta(days=14)
    usual: dict = {}
    for r in db.query(DailySales.sku, DailySales.units, DailySales.vine_units).filter(
            DailySales.day >= since, DailySales.day < start.date()).all():
        usual[r.sku] = usual.get(r.sku, 0) + max((r.units or 0) - (r.vine_units or 0), 0)
    usual = {k: v / 14 for k, v in usual.items()}

    paid = [f for f in feed if f["kind"] in ("normal", "sale")]
    by_sku: dict = {}
    for f in paid:
        by_sku[f["sku"]] = by_sku.get(f["sku"], 0) + f["qty"]

    frac = ((now - start).total_seconds() / 86400) if is_today else 1.0
    frac = max(min(frac, 1.0), 0.05)

    stock = {}
    try:
        from app.services.amazon_api import fetch_inventory
        for v in (fetch_inventory() or {}).values():
            if isinstance(v, dict) and v.get("sku"):
                stock[v["sku"]] = (v.get("available") or 0) + (v.get("transshipment") or 0)
    except Exception as e:
        logger.warning(f"[amazon_live] 在庫を読めません: {e}")

    rows = []
    for sku in set(by_sku) | {k for k, v in usual.items() if v >= 1}:
        n, u = by_sku.get(sku, 0), usual.get(sku, 0)
        s = stock.get(sku)
        days_left = (s / u) if (s is not None and u > 0) else None
        if u >= 1 and n == 0 and frac >= 0.5:
            flag = "stopped"
        elif u > 0 and n >= max(u * frac * 2, 3):
            flag = "up"
        elif n and u == 0:
            flag = "new"
        else:
            flag = ""
        if days_left is not None and days_left < 14:
            flag = flag or "low"
        rows.append({"sku": sku, "name": names.get(sku, ""),
                     "photo_url": photos.get(sku, ""), "today": n,
                     "usual": round(u, 1), "stock": s,
                     "days_left": None if days_left is None else round(days_left),
                     "flag": flag})
    order = {"stopped": 0, "up": 1, "low": 2, "new": 3, "": 4}
    rows.sort(key=lambda r: (order.get(r["flag"], 9), -r["today"], -r["usual"]))

    # 今日の広告費（毎時の予算の使い具合から。いちばん新しい時のもの）
    ad = None
    try:
        from app.models.ads_ops import AdsBudgetUsage
        last = (db.query(AdsBudgetUsage).filter(AdsBudgetUsage.day == start.date())
                .order_by(AdsBudgetUsage.hour.desc()).first())
        if last:
            ad = round(sum(r.budget * r.usage_pct / 100 for r in db.query(AdsBudgetUsage).filter(
                AdsBudgetUsage.day == start.date(), AdsBudgetUsage.hour == last.hour).all()))
    except Exception as e:
        logger.warning(f"[amazon_live] 広告費を読めません: {e}")

    usual_total = sum(usual.values())
    revenue = sum(f["price"] or 0 for f in paid)
    return {
        "day": start.date().isoformat(), "updated": now.strftime("%H:%M"),
        "is_today": is_today,
        "counts": {
            "normal": sum(1 for f in feed if f["kind"] == "normal"),
            "sale": sum(1 for f in feed if f["kind"] == "sale"),
            "vine": sum(1 for f in feed if f["kind"] == "vine"),
            "cancel": sum(1 for f in feed if f["kind"] == "cancel"),
            "units": sum(f["qty"] for f in paid),
            "usual_units_by_now": round(usual_total * frac, 1),
        },
        "revenue": revenue,
        "pending": sum(1 for f in paid if f["pending"]),
        "unread": unread,
        "orders_total": len(orders),
        "ad_spend": ad,
        "feed": feed,
        "rows": rows,
    }
