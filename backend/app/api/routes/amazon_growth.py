"""Amazonの「売上を伸ばす」── 材料・案・やったこと。

楽天の rakuten_growth と同じ作り。毎朝クロコ（定期タスク）が
/brief を読んで案を書き、社長が画面でOKを押す。done になった日から
7日後・14日後に効き目を数える。
"""
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func as F
from sqlalchemy.orm import Session

from app.core.database import get_db

router = APIRouter(prefix="/amazon-growth", tags=["amazon-growth"])

JST = timezone(timedelta(hours=9))


def _today() -> date:
    return datetime.now(JST).date()


# ------------------------------------------------------------------ 材料

def _sales_by_sku(db, a: date, b: date) -> dict:
    """SKUごとの売上（a〜b、両端を含む）。Vineは売上ではないので外す。"""
    from app.models.daily_sales import DailySales as D
    from app.services.ads_ops import _paid_rev
    out = {}
    # revenue にはVine（無料配布）の分も価格が入っているので、日ごとに
    # 有償の割合だけを取る。ads_ops の TACOS と同じ数え方にそろえる
    for r in db.query(D).filter(D.day >= a, D.day <= b).all():
        v = out.setdefault(r.sku, {"units": 0, "vine": 0, "sales": 0.0})
        v["units"] += max((r.units or 0) - (r.vine_units or 0), 0)
        v["vine"] += r.vine_units or 0
        v["sales"] += _paid_rev(r)
    for v in out.values():
        v["sales"] = round(v["sales"])
    return out


def _ads_by_product(ctx, days: int) -> dict:
    """商品ごとの広告（直近days日）。"""
    from app.services.ads_ops import _acos
    out = {}
    for r in ctx.rows("campaign", days):
        prod = ctx.cproduct.get(r.campaign_id)
        if not prod:
            continue
        v = out.setdefault(prod, {"clicks": 0, "cost": 0.0, "orders": 0, "sales": 0.0,
                                  "impressions": 0})
        v["clicks"] += r.clicks or 0
        v["cost"] += r.cost or 0
        v["orders"] += r.orders or 0
        v["sales"] += r.sales or 0
        v["impressions"] += getattr(r, "impressions", 0) or 0
    for v in out.values():
        ac = _acos(v["cost"], v["sales"])
        v["cost"] = round(v["cost"])
        v["sales"] = round(v["sales"])
        v["acos"] = round(ac * 100, 1) if ac is not None else None
        v["cpc"] = round(v["cost"] / v["clicks"], 1) if v["clicks"] else None
    return out


def _effect(db, a) -> dict:
    """始める前14日と、始めてから（最大14日・昨日まで）の1日あたり販売個数。"""
    if not a.start_date or a.status in ("proposed", "approved", "rejected"):
        return {}
    today = _today()
    a_to = min(a.end_date or today, today - timedelta(days=1),
               a.start_date + timedelta(days=13))
    if a_to < a.start_date:
        return {"waiting": True}
    days_after = (a_to - a.start_date).days + 1
    before = _sales_by_sku(db, a.start_date - timedelta(days=14),
                           a.start_date - timedelta(days=1))
    after = _sales_by_sku(db, a.start_date, a_to)

    def units(d):
        if a.sku:
            return (d.get(a.sku) or {}).get("units", 0)
        return sum(x["units"] for x in d.values())

    bpd, apd = units(before) / 14, units(after) / days_after
    in_sale = False
    try:
        from app.models.daily_sales import SaleWindow
        in_sale = bool(db.query(SaleWindow)
                       .filter(SaleWindow.start_date <= a_to,
                               SaleWindow.end_date >= a.start_date).first())
    except Exception:
        pass
    return {"before_per_day": round(bpd, 2), "after_per_day": round(apd, 2),
            "change_pct": round((apd - bpd) / bpd * 100) if bpd else None,
            "days_after": days_after, "in_sale": in_sale}


def _action_out(db, a) -> dict:
    return {"id": a.id, "sku": a.sku, "kind": a.kind, "detail": a.detail,
            "start_date": a.start_date.isoformat() if a.start_date else None,
            "end_date": a.end_date.isoformat() if a.end_date else None,
            "status": a.status, "source": a.source, "note": a.note,
            "effect": _effect(db, a)}


@router.get("/brief")
def daily_brief(db: Session = Depends(get_db)):
    """毎朝クロコが読む材料。昨日までの7日と、その前の7日をSKUごとに並べる。"""
    from app.models.amazon_action import AmazonAction
    from app.models.product import Product
    from app.models.daily_sales import DailySales as D

    today = _today()
    y = today - timedelta(days=1)
    last = _sales_by_sku(db, y - timedelta(days=6), y)
    prev = _sales_by_sku(db, y - timedelta(days=13), y - timedelta(days=7))

    prods = {p.sku: p for p in db.query(Product).all()}

    # 広告・利益率は ads_ops の材料をそのまま使う（同じ数字で話すため）
    ads7 = ads60 = prof = {}
    skus_of = {}
    ads_err = None
    try:
        from app.services.ads_ops import Ctx
        ctx = Ctx(db)   # cproduct は生のキャンペーン一覧から作られる
        ads7, ads60 = _ads_by_product(ctx, 7), _ads_by_product(ctx, 60)
        prof = ctx.profit()
        skus_of = {k: sorted(v) for k, v in ctx.skus.items()}
    except Exception as e:      # 広告がつながっていなくても材料は出す
        ads_err = str(e)[:200]

    # 出品が止まっていないか（検索対象外・差し止め）
    health = {}
    try:
        from app.services.listing_health_watch import close_fixed, find_problems
        problems = find_problems(db)
        for x in problems:
            health[x["sku"]] = {"kind": x["kind"], "why": x.get("why") or "",
                                "codes": x.get("codes") or []}
        # 直ったものの提案は自分で閉じる。画像の差し止めは売上施策では
        # なく必須事項なので、直れば用が済む。人が「やった」を押さない
        # かぎり残り続け、直った商品を毎日「検索に出ない」と言っていた。
        # Amazonから読めたときだけ閉じる（読めないと全部閉じてしまう）
        close_fixed(db, problems)
    except Exception:
        pass

    # 在庫（FBAの販売可能・入荷中）と、まだFBAに入っていない発注済
    stock = {}
    try:
        from app.services.amazon_api import fetch_inventory
        for _fn, v in (fetch_inventory() or {}).items():
            s = (v.get("sku") or "").strip()
            if s:
                stock[s] = {"available": v.get("available") or 0,
                            "inbound": v.get("inbound") or 0, "ordered": 0}
    except Exception:
        pass
    # 発注済はFBAのinboundに入らない（中国の工場・タオタロウ倉庫にいる間は
    # Amazonが何も知らない）。これが見えないと「在庫0・入荷予定なし」に
    # 見えて、すでに頼んだ商品にもう一度「すぐ発注」と出てしまう
    try:
        from app.models.order_history import OrderHistory
        for sku, q in (db.query(OrderHistory.sku, F.sum(OrderHistory.qty))
                       .filter(OrderHistory.is_deleted != True,
                               OrderHistory.status == "ordered")
                       .group_by(OrderHistory.sku).all()):
            if not sku:
                continue
            stock.setdefault(sku, {"available": 0, "inbound": 0, "ordered": 0})
            stock[sku]["ordered"] = int(q or 0)
    except Exception:
        pass

    items = []
    for sku in sorted(set(last) | set(prev) | set(prods)):
        L, P = last.get(sku) or {}, prev.get(sku) or {}
        p = prods.get(sku)
        if not L.get("units") and not P.get("units") and sku not in stock:
            continue
        # 広告は商品（親）単位なので、そのSKUが属する親を探す
        parent = next((k for k, v in skus_of.items() if sku in v), None)
        items.append({
            "sku": sku,
            "name": ((p.name if p else "") or "")[:40],
            "asin": (p.asin if p else None),
            "price": (p.selling_price if p else None),
            "stock": stock.get(sku),
            "last7": L or None, "prev7": P or None,
            "ads_product": parent,
            "ads7": ads7.get(parent) if parent else None,
            "ads60": ads60.get(parent) if parent else None,
            "profit": prof.get(parent) if parent else None,
            "listing": health.get(sku),
        })
    items.sort(key=lambda x: -((x["last7"] or {}).get("sales", 0)))

    from app.services.ads_ops import _paid_rev
    by_day = {}
    for r in db.query(D).filter(D.day >= y - timedelta(days=13)).all():
        v = by_day.setdefault(r.day, {"units": 0, "sales": 0.0})
        v["units"] += max((r.units or 0) - (r.vine_units or 0), 0)
        v["sales"] += _paid_rev(r)
    daily = [{"day": d.isoformat(), "units": v["units"], "sales": round(v["sales"])}
             for d, v in sorted(by_day.items())]

    # 昨日の数字が途中までしか入っていないことがある。売上APIは当日ぶんを
    # しばらく確定させないので、朝の取り込みが早いと0のまま書かれ、
    # 次の取り込みまで20時間そのままになる（12/20 が 25個→1個 に見えた）。
    # 本当に落ちた日と見分けがつかないので、疑わしければ印を付けて渡す
    daily_suspect = False
    if len(daily) >= 4:
        past = sorted(x["units"] for x in daily[-8:-1])
        med = past[len(past) // 2] if past else 0
        if med >= 5 and daily[-1]["units"] < med * 0.4:
            daily_suspect = True

    acts = (db.query(AmazonAction)
            .filter(AmazonAction.start_date >= today - timedelta(days=45))
            .order_by(AmazonAction.start_date.desc()).all())
    open_ = [_action_out(db, a) for a in acts]

    # 7日・14日たったもの（まだ判定を書いていないもの）
    reviews = []
    for a in acts:
        if a.status != "done" or not a.start_date:
            continue
        el = (y - a.start_date).days + 1
        for n in (7, 14):
            if el >= n and f"【{n}日後】" not in (a.note or ""):
                reviews.append({**_action_out(db, a), "milestone": n})
                break

    latest = db.query(F.max(D.day)).scalar()
    return {"today": today.isoformat(), "data_to": y.isoformat(),
            "daily_sales_latest": latest.isoformat() if latest else None,
            "shop_daily": daily, "daily_suspect": daily_suspect, "items": items,
            "actions": open_, "reviews": reviews,
            "ads_error": ads_err}


# ------------------------------------------------------------------ 案・やったこと

class ProposalIn(BaseModel):
    sku: str = ""
    kind: str = "other"
    detail: str            # 何をするか（1行）
    why: str = ""          # なぜ（数字の根拠）
    how: str = ""          # 実行のしかた


@router.post("/proposals")
def add_proposals(body: list[ProposalIn], db: Session = Depends(get_db)):
    """クロコの案を「提案中」で残す。同じSKU・同じ内容がまだ提案中なら足さない。"""
    from app.models.amazon_action import AmazonAction
    today = _today()
    made = []
    for x in body:
        dup = (db.query(AmazonAction)
               .filter(AmazonAction.status.in_(("proposed", "approved")),
                       AmazonAction.sku == x.sku,
                       AmazonAction.detail == x.detail).first())
        if dup:
            made.append(dup)
            continue
        note = x.why + (f"\n実行：{x.how}" if x.how else "")
        a = AmazonAction(sku=x.sku, kind=x.kind, detail=x.detail, start_date=today,
                         status="proposed", source="claude", note=note)
        db.add(a)
        made.append(a)
    db.commit()
    return [_action_out(db, a) for a in made]


class ActionIn(BaseModel):
    sku: str = ""
    kind: str = "other"
    detail: str = ""
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    status: str = "done"
    source: str = "manual"
    note: str = ""


@router.get("/actions")
def list_actions(db: Session = Depends(get_db)):
    from app.models.amazon_action import AmazonAction
    rows = (db.query(AmazonAction)
            .order_by(AmazonAction.start_date.desc(), AmazonAction.id.desc())
            .limit(300).all())
    return [_action_out(db, a) for a in rows]


@router.post("/actions")
def add_actions(body: list[ActionIn], db: Session = Depends(get_db)):
    from app.models.amazon_action import AmazonAction
    made = []
    for x in body:
        d = x.model_dump()
        d["start_date"] = d["start_date"] or _today()
        a = AmazonAction(**d)
        db.add(a)
        made.append(a)
    db.commit()
    return [_action_out(db, a) for a in made]


@router.delete("/actions/{aid}")
def delete_action(aid: int, db: Session = Depends(get_db)):
    from app.models.amazon_action import AmazonAction
    a = db.get(AmazonAction, aid)
    if a:
        db.delete(a)
        db.commit()
    return {"ok": True}


class DecideIn(BaseModel):
    decision: str        # ok / no / done
    note: str = ""


@router.post("/actions/{aid}/decide")
def decide_action(aid: int, body: DecideIn, db: Session = Depends(get_db)):
    """提案にOK／見送り、またはOK済みを実行した印（その日から効き目を数える）。"""
    from app.models.amazon_action import AmazonAction
    a = db.get(AmazonAction, aid)
    if not a:
        raise HTTPException(404, "見つかりません")
    if body.decision == "ok":
        a.status = "approved"
    elif body.decision == "no":
        a.status = "rejected"
    elif body.decision == "done":
        a.status = "done"
        a.start_date = _today()
    else:
        raise HTTPException(400, "decision は ok / no / done のどれかです")
    if body.note:
        a.note = ((a.note or "") + "\n" + body.note).strip()
    db.commit()
    return _action_out(db, a)


class NoteIn(BaseModel):
    text: str


@router.post("/actions/{aid}/note")
def add_action_note(aid: int, body: NoteIn, db: Session = Depends(get_db)):
    """効き目の判定（【7日後】… など）を書き足す。"""
    from app.models.amazon_action import AmazonAction
    a = db.get(AmazonAction, aid)
    if not a:
        raise HTTPException(404, "見つかりません")
    a.note = ((a.note or "") + "\n" + body.text).strip()
    db.commit()
    return _action_out(db, a)


@router.post("/line")
def growth_line(body: NoteIn):
    """見回りの結果を社長のLINEへ送る。"""
    from app.services import secretary_line
    if not secretary_line.is_configured():
        raise HTTPException(400, "LINEが未設定です")
    secretary_line.push(body.text[:4900])
    return {"ok": True}
