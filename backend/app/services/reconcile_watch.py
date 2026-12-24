"""ツールに残した記録と、外の実物（画像依頼・タオタロウ・商品マスタ・Amazon）の突き合わせ。1日1回。

外注さんをリサーチ専任にすると、今まで人が目で見て気づいていたずれを
誰も拾わなくなる。実際に起きたものを1本ずつ決まりにして、ここに足していく。

  1. 採用・発注済の枠なのに、画像の依頼が出ていない
     （a023・a025：指示書がデザイナーに届いておらず、画像依頼の一覧にも無かった）
  2. ツールでは発注済なのに、タオタロウに注文が無い
     （a07・a015：タオタロウのAPIに断られていたのに、発注済のまま残った）
  3. 商品マスタの抜け
     ・本体・付属品の1688のURLが空（URLが無いと発注から外れる）
     ・入数が2以上なのに、納品時の指示が空（「2個1セット」が伝わらない）
  4. 出品してから3日たってもASINが付いていない

新しく見つかったものだけをLINEで知らせる（前に知らせたものは黙る）。
直すのは人の判断。ここでは書き換えない。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

log = logging.getLogger("reconcile_watch")

JST = timezone(timedelta(hours=9))
RUN_KEY = "reconcile_watch_last_run"
SEEN_KEY = "reconcile_watch_seen"
MIN_HOURS = 20

ADOPTED = ("adopted", "ordered", "imaged", "listed")
IMAGE_WAIT_DAYS = 7       # 採用からこれだけたっても画像の依頼が無ければ知らせる
ORDER_MIN_DAYS = 1        # 今日の発注はまだ動くので見ない
ORDER_MAX_DAYS = 10       # これより古い発注は配送依頼まで進んでいて直せない
NEW_PRODUCT_DAYS = 90     # 商品マスタは、これより新しい商品だけ見る（古い商品の抜けは前から）
ASIN_WAIT_DAYS = 3
ASIN_MAX_DAYS = 30        # これより前の出品は、もう知っているはずなので見ない

LABELS = {
    "image_request": "画像の依頼が出ていない",
    "taotaro_missing": "発注済なのにタオタロウに注文が無い",
    "master_url": "1688のURLが空（発注から外れます）",
    "master_delivery": "セット商品の納品時の指示が空",
    "asin_missing": "出品したのにASINが付いていない",
}


def _get(db: Session, key: str, default=None):
    from app.models.ads_ops import AdsOpsState
    row = db.query(AdsOpsState).filter(AdsOpsState.key == key).first()
    if not row or row.value is None:
        return default
    try:
        return json.loads(row.value)
    except Exception:
        return default


def _set(db: Session, key: str, value) -> None:
    from app.models.ads_ops import AdsOpsState
    row = db.query(AdsOpsState).filter(AdsOpsState.key == key).first()
    if row is None:
        row = AdsOpsState(key=key)
        db.add(row)
    row.value = json.dumps(value, ensure_ascii=False)
    db.commit()


def _aware(t):
    if t is None:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# ---- 1. 画像の依頼 ----
def check_image_requests(db: Session, now=None) -> list:
    from app.models.amazon_research import AmazonResearchSheet
    from app.models.image_request import ImageRequest
    from app.services import amazon_listing_sync as sync

    now = now or datetime.now(timezone.utc)
    row = (db.query(AmazonResearchSheet)
           .filter(AmazonResearchSheet.workspace == "default").first())
    sheet = sync.load_sheet(row.data if row else None)
    asked = {str(r.research_id) for r in db.query(ImageRequest.research_id)
             .filter(ImageRequest.is_deleted == False,  # noqa: E712
                     ImageRequest.research_id.isnot(None)).all()}
    out = []
    for r in sheet.get("researches") or []:
        # 画像済・出品済は画像ができている（画像依頼の一覧ができる前の商品もここ）
        if not isinstance(r, dict) or r.get("status") not in ("adopted", "ordered"):
            continue
        rid = str(r.get("id") or "")
        if not rid or rid in asked:
            continue
        status = r.get("status")
        if status == "adopted":
            # 採用したばかりは、原稿を書いている途中。日がたったものだけ
            at = r.get("adoptedAt")
            if not isinstance(at, (int, float)) or at < 1e12:
                continue          # 昔の採用（日時が残っていない）は見ない
            days = (now - datetime.fromtimestamp(at / 1000, timezone.utc)).days
            if days < IMAGE_WAIT_DAYS:
                continue
            why = f"採用から{days}日"
        else:
            why = "発注済"
        name = (r.get("parentSku") or "").strip()
        title = (r.get("title") or r.get("titleParent") or "")[:30]
        out.append({"key": f"img|{rid}", "kind": "image_request",
                    "text": f"{name + ' ' if name else ''}{title}（{why}）"})
    return out


# ---- 2. タオタロウの注文 ----
def check_taotaro_orders(db: Session, now=None) -> list:
    from app.models.order_history import OrderHistory
    from app.models.product import Product
    from app.services import taotaro

    now = now or datetime.now(timezone.utc)
    today = now.astimezone(JST).date()
    since = today - timedelta(days=ORDER_MAX_DAYS)
    until = today - timedelta(days=ORDER_MIN_DAYS)
    rows = (db.query(OrderHistory)
            .filter(OrderHistory.is_deleted == False,  # noqa: E712
                    OrderHistory.status == "ordered").all())
    mine = []
    for r in rows:
        t = _aware(r.ordered_at)
        if not t or (r.taotaro_order_id or "").strip():
            continue      # 注文番号があるものは、タオタロウに注文ができている
        day = t.astimezone(JST).date()
        if since <= day <= until:
            mine.append((r, day))
    if not mine:
        return []
    # タオタロウ以外（卸・工場へ直接）で頼んだ商品は見ない
    skus = {r.sku for r, _ in mine}
    supplier = {p.sku: (p.supplier or "") for p in
                db.query(Product).filter(Product.sku.in_(skus)).all()}
    mine = [(r, d) for r, d in mine if supplier.get(r.sku, "タオタロウ") == "タオタロウ"]
    if not mine:
        return []

    # 同じ商品を楽天とAmazonで別の番号で持っていて、タオタロウへは片方の番号で
    # まとめて頼むことがある（a028_1 の発注が、タオタロウでは楽天の y143 で入っている）
    from app.models.rakuten_product import RakutenProduct
    pair: dict = {}
    for rp in (db.query(RakutenProduct)
               .filter(RakutenProduct.amazon_sku.isnot(None)).all()):
        a = (rp.amazon_sku or "").strip()
        if a and a != rp.sku:
            pair.setdefault(a, set()).add(rp.sku)
            pair.setdefault(rp.sku, set()).add(a)

    seen = set()          # タオタロウにある {SKU|日付}
    oids = set()          # タオタロウの注文番号（メモに書いてあれば、その注文がある）
    for page in range(1, 6):
        res = taotaro.list_orders(page=page, limit=100)
        items = res.get("items") or []
        if not items:
            break
        oldest = None
        for o in items:
            try:
                d = datetime.fromisoformat(str(o.get("created_at"))).astimezone(JST).date()
            except Exception:
                continue
            oldest = d if oldest is None else min(oldest, d)
            if o.get("oid"):
                oids.add(str(o.get("oid")))
            sku = str(o.get("out_id") or "").strip()
            if sku:
                seen.add(f"{sku}|{d.isoformat()}")
        if oldest and oldest < since:
            break
        if not res.get("has_more_pages"):
            break

    out = []
    for r, day in mine:
        # ツールとタオタロウで日付が1日ずれることがある（夜遅くの発注）
        near = [(day + timedelta(days=k)).isoformat() for k in (-1, 0, 1)]
        names = {r.sku} | pair.get(r.sku, set())
        if any(f"{n}|{d}" in seen for n in names for d in near):
            continue
        # 「12/11発注のy143のうち100個（oid 6002366）」のように、既にある注文を
        # 割り当て直した記録。メモの注文番号がタオタロウにあれば、ずれではない
        import re
        if any(x in oids for x in re.findall(r"\d{6,}", r.note or "")):
            continue
        out.append({"key": f"tao|{r.id}", "kind": "taotaro_missing",
                    "text": f"{(r.name or '')[:24]}（{r.sku}）{day.isoformat()}・{r.qty}個"})
    return out


# ---- 3. 商品マスタ ----
def check_master(db: Session, now=None) -> list:
    from app.models.product import Product

    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=NEW_PRODUCT_DAYS)
    every = db.query(Product).all()
    by_sku = {p.sku: p for p in every}
    out = []
    for p in every:
        if not p.is_active or p.discontinued or p.is_component or p.is_material:
            continue
        made = _aware(p.created_at)
        if not made or made < since:
            continue
        name = f"{(p.name or '')[:24]}（{p.sku}）"
        if (p.supplier or "タオタロウ") == "タオタロウ" and not (p.buy_url or "").strip():
            out.append({"key": f"url|{p.sku}", "kind": "master_url",
                        "text": f"{name} の本体"})
        try:
            comps = json.loads(p.purchase_components or "[]") or []
        except ValueError:
            comps = []
        for c in comps:
            if not isinstance(c, dict):
                continue
            cp = by_sku.get(str(c.get("sku") or ""))
            if cp is not None and not (cp.buy_url or "").strip():
                out.append({"key": f"url|{p.sku}|{cp.sku}", "kind": "master_url",
                            "text": f"{name} の付属品 {cp.name or cp.sku}"})
        if (p.set_size or 1) > 1 and not (p.delivery_note or "").strip():
            out.append({"key": f"dlv|{p.sku}", "kind": "master_delivery",
                        "text": f"{name}・{p.set_size}個1セット"})
    return out


# ---- 4. ASIN ----
def check_asin(db: Session, now=None) -> list:
    from app.models.amazon_listing import AmazonListingChild

    now = now or datetime.now(timezone.utc)
    out = []
    for k in (db.query(AmazonListingChild)
              .filter(AmazonListingChild.status.in_(("submitted", "live"))).all()):
        if (k.asin or "").strip():
            continue
        t = _aware(k.submitted_at)
        if not t or not (ASIN_WAIT_DAYS <= (now - t).days <= ASIN_MAX_DAYS):
            continue
        out.append({"key": f"asin|{k.sku}", "kind": "asin_missing",
                    "text": f"{k.sku}（出品から{(now - t).days}日）"})
    return out


CHECKS = [check_image_requests, check_taotaro_orders, check_master, check_asin]


def find(db: Session) -> list:
    """全部の突き合わせ。1本が失敗しても、ほかは続ける。"""
    out = []
    for fn in CHECKS:
        try:
            out += fn(db)
        except Exception as e:
            log.warning("突き合わせ %s でエラー: %s", fn.__name__, e)
    return out


def _links(kind: str, rows: list) -> list:
    """直す画面へのリンク。商品ごとに開けるものは商品ごと（多いと読めないので3件まで）。"""
    from app.services import line_links as ll
    if kind == "image_request":
        return [(x["text"].split("（")[0][:20] + "を開く",
                 ll.research(x["key"].split("|")[1], ll.DRAFT)) for x in rows[:3]]
    if kind == "taotaro_missing":
        return [("発注済みリスト", ll.app("?tab=history"))]
    if kind in ("master_url", "master_delivery"):
        return [("商品マスタ", ll.app("products"))]
    if kind == "asin_missing":
        return [(x["key"].split("|")[1], ll.seller(x["key"].split("|")[1])) for x in rows[:3]]
    return []


def _text(items: list) -> str:
    lines = ["🔎 突き合わせで、ずれが見つかりました", ""]
    for kind, label in LABELS.items():
        rows = [x for x in items if x["kind"] == kind]
        if not rows:
            continue
        lines.append(f"■ {label}（{len(rows)}件）")
        lines += [f"・{x['text']}" for x in rows[:10]]
        if len(rows) > 10:
            lines.append(f"　ほか{len(rows) - 10}件")
        lines += [f"▼{t}\n{u}" for t, u in _links(kind, rows)]
        lines.append("")
    return "\n".join(lines).rstrip()


def notify(db: Session, force: bool = False) -> dict:
    """新しく見つかったものだけLINEで知らせる。"""
    from app.services import secretary_line

    items = find(db)
    seen = set(_get(db, SEEN_KEY, []) or [])
    new = items if force else [x for x in items if x["key"] not in seen]
    if new:
        secretary_line.push(_text(new))
    # 直ったものは覚えから外す（また起きたらもう一度知らせる）
    _set(db, SEEN_KEY, sorted({x["key"] for x in items}))
    return {"found": len(items), "new": len(new), "items": items}


def tick(db: Session, min_hours: int = MIN_HOURS) -> dict:
    """1日1回だけ走らせる。"""
    last = _get(db, RUN_KEY)
    now = datetime.now(timezone.utc)
    if last:
        try:
            if (now - datetime.fromisoformat(last)).total_seconds() < min_hours * 3600:
                return {"skipped": True}
        except ValueError:
            pass
    _set(db, RUN_KEY, now.isoformat())
    return notify(db)
