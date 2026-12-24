"""タオタロウの注文数と、ツールの発注済を突き合わせる。1日1回。

タオタロウ側で数を増やされることがある（最低ロットに届かず、5で頼んだ靴
カバーが10になっていた）。こちらからは見えないので発注済がずれたままになり、
本体だけ増えて付属品の袋が足りない、ということが起きていた。

落ち着いたところで数を比べ、違うものだけLINEで知らせる。直すのは人の判断
（こちらの打ち間違いのこともあるため、勝手には書き換えない）。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

log = logging.getLogger("taotaro_qty_watch")

JST = timezone(timedelta(hours=9))
# 何日前までの注文を見るか。古いものは配送依頼まで進んでいて直せない
WATCH_DAYS = 10
# 今日の注文はまだ数が動くので見ない（買付のときに増やされる）
SKIP_TODAY = True
# 1日1回でよい
MIN_HOURS = 20
RUN_KEY = "taotaro_qty_last_run"
STATE_KEY = "taotaro_qty_seen"
# 一覧は1ページ100件。これ以上は遡らない
MAX_PAGES = 5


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


def _day_of(iso: str) -> str:
    """タオタロウの時刻（UTC）を日本の日付にする。"""
    try:
        return datetime.fromisoformat(str(iso)).astimezone(JST).date().isoformat()
    except Exception:
        return ""


def _taotaro_qty(days: int = WATCH_DAYS) -> dict:
    """{(SKU, 日付): 個数} をタオタロウから集める。"""
    from app.services import taotaro
    today = datetime.now(JST).date()
    since = (today - timedelta(days=days)).isoformat()
    out: dict = {}
    for page in range(1, MAX_PAGES + 1):
        res = taotaro.list_orders(page=page, limit=100)
        items = res.get("items") or []
        if not items:
            break
        oldest = ""
        for o in items:
            day = _day_of(o.get("created_at"))
            if not day:
                continue
            oldest = min(oldest or day, day)
            if day < since:
                continue
            if SKIP_TODAY and day >= today.isoformat():
                continue
            sku = str(o.get("out_id") or "").strip()
            if not sku:
                continue
            key = f"{sku}|{day}"
            out[key] = out.get(key, 0) + int(o.get("quantity") or 0)
        if oldest and oldest < since:
            break
        if not res.get("has_more_pages"):
            break
    return out


def _tool_qty(db: Session, keys) -> dict:
    """ツールの発注済を、同じ {SKU|日付: 個数} の形にする。

    発注済は販売単位（セット数）で持っているので、入数を掛けて個数にする。
    Amazonと楽天の両方の発注を見る（同じSKUを両方で使う商品がある）。
    """
    from app.models.order_history import OrderHistory
    from app.models.product import Product
    from app.models.rakuten_product import RakutenProduct
    from app.models.rakuten_order import RakutenOrderHistory

    skus = {k.split("|")[0] for k in keys}
    if not skus:
        return {}
    # 同じ商品を楽天とAmazonで別の番号で持っていることがある
    # （楽天y143＝Amazon a028_1）。1688へは片方の番号でまとめて頼むので、
    # タオタロウの1行に両方の発注が入る。相方の発注も同じ鍵に足す
    linked: dict = {}      # 相方のSKU → タオタロウに出ている番号
    for p in (db.query(RakutenProduct)
              .filter(RakutenProduct.amazon_sku.isnot(None)).all()):
        a = (p.amazon_sku or "").strip()
        if not a or a == p.sku:
            continue
        if p.sku in skus:
            linked[a] = p.sku          # out_id が楽天側
        elif a in skus:
            linked[p.sku] = a          # out_id がAmazon側
    skus = skus | set(linked)
    # 入数は、Amazonの発注はAmazonの商品マスタ、楽天の発注は楽天の
    # 商品マスタで見る。同じSKUが両方にあり入数が違うことがある
    # （母乳パッドはAmazonが10枚入り、楽天が単品）
    units_az = {p.sku: max(1, int(p.set_size or 1))
                for p in db.query(Product).filter(Product.sku.in_(skus)).all()}
    units_ra = {p.sku: max(1, int(p.set_size or 1))
                for p in db.query(RakutenProduct)
                .filter(RakutenProduct.sku.in_(skus)).all()}

    out: dict = {}
    for r in (db.query(OrderHistory)
              .filter(OrderHistory.is_deleted == False,  # noqa: E712
                      OrderHistory.sku.in_(skus)).all()):
        if not r.ordered_at:
            continue
        day = r.ordered_at.astimezone(JST).date().isoformat()
        key = f"{linked.get(r.sku, r.sku)}|{day}"
        out[key] = out.get(key, 0) + int(r.qty or 0) * units_az.get(r.sku, 1)
    for r in (db.query(RakutenOrderHistory)
              .filter(RakutenOrderHistory.is_deleted == False,  # noqa: E712
                      RakutenOrderHistory.sku.in_(skus)).all()):
        if not r.ordered_at:
            continue
        key = f"{linked.get(r.sku, r.sku)}|{r.ordered_at.isoformat()}"
        out[key] = out.get(key, 0) + int(r.qty or 0) * units_ra.get(r.sku, 1)
    return out


def _names(db: Session, skus) -> dict:
    """SKU → 短い商品名。SKUだけでは何の商品か分からない。"""
    import re
    from app.models.product import Product
    from app.models.rakuten_product import RakutenProduct
    out = {}
    for model in (Product, RakutenProduct):
        for p in db.query(model).filter(model.sku.in_(skus)).all():
            if p.sku in out:
                continue
            name = re.sub(r"^[【\[][^】\]]*[】\]]\s*", "", (p.name or "").strip())
            name = " ".join(name.split()[:4])[:24]
            if name:
                out[p.sku] = name
    return out


def find_gaps(db: Session, days: int = WATCH_DAYS) -> list:
    """タオタロウとツールで数が違うものを拾う。"""
    tao = _taotaro_qty(days)
    tool = _tool_qty(db, tao.keys())
    names = _names(db, {k.split("|")[0] for k in tao})
    out = []
    for key, qty in tao.items():
        sku, day = key.split("|", 1)
        mine = tool.get(key)
        if mine is None:
            # ツールを通さずタオタロウの画面で頼んだ分。知らせても直せない
            continue
        if mine >= qty:
            # ツールのほうが多いのは、タオタロウを通さず工場へ直に頼んだ
            # 分（a028_1のアルミ仕様200個）がほとんど。見張りたいのは
            # 向こうで数を増やされたときなので、少ないときだけ知らせる
            continue
        out.append({"sku": sku, "name": names.get(sku, ""), "day": day,
                    "taotaro": qty, "tool": mine, "gap": qty - mine})
    out.sort(key=lambda x: (x["day"], x["sku"]), reverse=True)
    return out


def _text(rows: list) -> str:
    from app.services import line_links
    lines = ["⚠️ タオタロウの数と発注済が違います", ""]
    for r in rows:
        head = f"{r['name']}（{r['sku']}）" if r["name"] else r["sku"]
        lines.append(f"{head}　{r['day']}")
        lines.append(f"　タオタロウ {r['taotaro']}個 / ツール {r['tool']}個"
                     f"（{r['gap']:+d}）")
    lines += ["", "タオタロウ側で数を増やされると、付属品だけ足りなくなります。",
              "発注済みリストで数を直せます。",
              "", "▼発注済みリスト", line_links.app("?tab=history")]
    return "\n".join(lines)


def watch_tick(db: Session, force: bool = False) -> dict:
    """数が違うものだけLINEで知らせる。同じものは1回だけ。"""
    from app.services import secretary_line

    now = datetime.now(timezone.utc)
    if not force:
        last = _get(db, RUN_KEY)
        if last:
            try:
                if (now - datetime.fromisoformat(last)).total_seconds() < MIN_HOURS * 3600:
                    return {"skipped": "まだ時間が経っていません"}
            except Exception:
                pass
    _set(db, RUN_KEY, now.isoformat())

    rows = find_gaps(db)
    seen = _get(db, STATE_KEY, {}) or {}
    fresh = [r for r in rows
             if force or int(seen.get(f"{r['sku']}|{r['day']}", 10 ** 9)) != r["gap"]]
    if not fresh:
        return {"gaps": len(rows), "new": 0, "sent": False}

    sent = False
    err = None
    if secretary_line.is_configured():
        try:
            secretary_line.push(_text(fresh))
            sent = True
        except secretary_line.LineError as e:
            err = e.message

    if sent:
        for r in fresh:
            seen[f"{r['sku']}|{r['day']}"] = r["gap"]
        # 古い控えは捨てる。残し続けると際限なく増える
        if len(seen) > 300:
            seen = dict(sorted(seen.items())[-300:])
        _set(db, STATE_KEY, seen)

    return {"gaps": len(rows), "new": len(fresh), "sent": sent, "error": err,
            "items": fresh}
