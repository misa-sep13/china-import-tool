"""「初回発注数の確認」を聞いている商品が、手で発注されていないかを見る。

発注画面やタオタロウの画面で先に頼んであるのに、質問が答え待ちのまま残り、
あとから答えると二重に発注される。それを防ぐため、
  ・答えたとき（と、登録待ちから発注する直前）に、同じSKUの注文が無いか確かめる
  ・全部の色が頼んであれば、質問を「手動で発注済み」として閉じる
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from app.models.amazon_listing import AmazonListing, AmazonListingChild
from app.models.qty_ask import QtyAsk

logger = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))

DEAD = (6, 10, 11)        # タオタロウの無効・返金の注文。頼んでいないのと同じ
LOOK_BACK_DAYS = 14       # 聞く前に頼んであることもある
MAX_PAGES = 5


def _body(r: QtyAsk) -> dict:
    try:
        d = json.loads(r.body or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def skus_of(db, r: QtyAsk) -> dict:
    """{質問の色の名前: SKU}。出品の準備がまだなら空。"""
    lst = (db.query(AmazonListing)
           .filter(AmazonListing.research_id == r.research_id).first())
    if lst is None:
        return {}
    kids = [c for c in db.query(AmazonListingChild)
            .filter(AmazonListingChild.listing_id == lst.id).all()
            if (c.sku or "").strip()]
    out = {}
    for k in _body(r).get("kids") or [{"key": ""}]:
        key = str(k.get("key") or "")
        hits = (kids if len(kids) == 1 else []) if key == "" else [
            c for c in kids if (c.axis1 or "").strip() == key.strip()]
        if len(hits) == 1:
            out[key] = hits[0].sku.strip()
    return out


def in_tool(db, skus) -> dict:
    """ツールの発注済み。{SKU: {"qty", "day", "where"}}"""
    from app.models.order_history import OrderHistory
    from app.services.reconcile_watch import _aware
    out = {}
    if not skus:
        return out
    for h in (db.query(OrderHistory)
              .filter(OrderHistory.is_deleted == False,  # noqa: E712
                      OrderHistory.sku.in_(list(skus))).all()):
        t = _aware(h.ordered_at)
        day = t.astimezone(JST).strftime("%m/%d") if t else ""
        x = out.setdefault(h.sku, {"qty": 0, "day": day, "where": "発注済みリスト"})
        x["qty"] += int(h.qty or 0)
    return out


def taotaro_orders(since: datetime) -> list:
    """since からあとの注文（無効・返金は除く）。読めなければ例外。"""
    from app.services import taotaro
    out = []
    for page in range(1, MAX_PAGES + 1):
        res = taotaro.list_orders(page=page, limit=100)
        items = res.get("items") or []
        old = False
        for o in items:
            try:
                t = datetime.fromisoformat(str(o.get("created_at")))
            except Exception:
                continue
            if t < since:
                old = True
            elif o.get("state") not in DEAD:
                out.append({**o, "_t": t})
        if not items or old or not res.get("has_more_pages"):
            break
    return out


def in_taotaro(orders: list, skus) -> dict:
    out = {}
    for o in orders:
        sku = str(o.get("out_id") or "").strip()
        if sku not in skus:
            continue
        x = out.setdefault(sku, {"qty": 0, "day": o["_t"].astimezone(JST).strftime("%m/%d"),
                                 "where": "タオタロウ"})
        x["qty"] += int(o.get("quantity") or 0)
    return out


def since_of(r: QtyAsk) -> datetime:
    from app.services.reconcile_watch import _aware
    return (_aware(r.asked_at) or datetime.now(timezone.utc)) - timedelta(days=LOOK_BACK_DAYS)


def done_of(db, r: QtyAsk, orders=None) -> dict:
    """もう頼んである色。{色の名前: {"sku", "qty", "day", "where"}}

    orders を渡さなければツールの記録だけを見る（一覧の表示用。すぐ返る）。
    見回りで見つけたタオタロウの分は、質問に控えてあるものを使う。
    """
    skus = skus_of(db, r)
    if not skus:
        return {}
    hit = in_tool(db, set(skus.values()))
    if orders is not None:
        for s, x in in_taotaro(orders, set(skus.values())).items():
            hit.setdefault(s, x)
    out = {k: {"sku": s, **hit[s]} for k, s in skus.items() if s in hit}
    if orders is None:
        for k, x in (_body(r).get("done") or {}).items():
            out.setdefault(k, x)
    return out


def words(done: dict) -> str:
    return "、".join(f"{x['sku']} {x['qty']}個（{x['day']}・{x['where']}）"
                    for x in done.values())


def step(db) -> int:
    """見回り。閉じた質問の数を返す。"""
    from app.services import line_links, secretary_line, taotaro
    rows = (db.query(QtyAsk).filter(QtyAsk.is_cancelled == 0).all())
    rows = [r for r in rows if r.answered_at is None
            or (r.order_state or "") in ("waiting_master", "stopped")]
    rows = [r for r in rows if skus_of(db, r)]
    if not rows:
        return 0
    orders = None
    if taotaro.is_configured():
        try:
            orders = taotaro_orders(min(since_of(r) for r in rows))
        except Exception as e:
            logger.warning(f"[qty-manual] タオタロウの注文を読めません: {e}")
    closed = 0
    for r in rows:
        mine = None if orders is None else [o for o in orders if o["_t"] >= since_of(r)]
        done = done_of(db, r, mine)
        b = _body(r)
        if r.answered_at is None:
            need = [str(k.get("key") or "") for k in b.get("kids") or [{"key": ""}]]
        else:
            # 答えたあとで止まったもの。頼むつもりだった色が全部あれば片付く
            try:
                ans = json.loads(r.answer or "{}")
            except Exception:
                ans = {}
            need = [k for k, v in ans.items() if (v or {}).get("qty")]
        if need and all(k in done for k in need):
            r.order_state = "manual"
            r.order_note = "手動で発注済み：" + words(done)
            r.answered_at = r.answered_at or datetime.now(timezone.utc)
            db.commit()
            closed += 1
            if secretary_line.is_configured():
                secretary_line.push(
                    "✅ 手動で発注済みなので、初回発注数の質問を閉じました\n"
                    + ((r.sku + "　") if r.sku else "") + (r.name or "") + "\n"
                    + words(done) + "\n\n▼発注済みリスト\n" + line_links.app("?tab=history"))
        elif mine is not None and (b.get("done") or {}) != done:
            b["done"] = done
            r.body = json.dumps(b, ensure_ascii=False)
            db.commit()
    return closed
