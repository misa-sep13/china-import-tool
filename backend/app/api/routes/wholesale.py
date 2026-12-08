"""卸発注（メーカー品）。

発注書のExcelを作り、内容を確認してからメールで送る。
送信は取り消せないので、作る（draft）と送る（send）を必ず分けている。
"""
import base64
import json
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.wholesale import (
    WholesaleSupplier, WholesaleItem, WholesaleOrder, WholesaleOrderItem,
)
from app.models.wholesale_receipt import WholesaleReceipt
from app.models.rakuten_product import RakutenProduct
from app.models.inventory_reflection_log import InventoryReflectionLog
from app.services import wholesale_excel as wx
from app.services import mailer

router = APIRouter(prefix="/wholesale", tags=["wholesale"])

XLSX_MIME = ("application/vnd.openxmlformats-officedocument"
             ".spreadsheetml.sheet")


# ---------- 取引先 ----------

class SupplierIn(BaseModel):
    name: str
    honorific: Optional[str] = "御中"
    order_method: Optional[str] = "excel_mail"
    email_to: Optional[str] = None
    email_cc: Optional[str] = None
    mail_subject: Optional[str] = None
    mail_greeting: Optional[str] = None
    mail_body: Optional[str] = None
    prepay: Optional[bool] = False         # 前入金の取引先
    payment_note: Optional[str] = None     # 振込先など
    lead_days: Optional[int] = None        # 入荷までの標準日数
    sort_order: Optional[int] = 0
    is_active: Optional[bool] = True


def _supplier_dict(s):
    return {
        "id": s.id, "name": s.name, "honorific": s.honorific,
        "order_method": s.order_method or "excel_mail",
        "email_to": s.email_to, "email_cc": s.email_cc,
        "mail_subject": s.mail_subject, "mail_greeting": s.mail_greeting,
        "mail_body": s.mail_body, "sort_order": s.sort_order,
        "prepay": bool(getattr(s, "prepay", False)),
        "payment_note": getattr(s, "payment_note", None),
        "lead_days": getattr(s, "lead_days", None),
        "is_active": s.is_active,
    }



def _log_receipt(db, order, item, qty, when=None, supplier_name=None,
                 source="receive"):
    """入荷を1行残す。メーカー品の仕入はここが発生日になる。

    発注1件に日付を1つしか持たないと、分納のときどの月の仕入か
    決められないため、届いたたびに日付と数を残す。
    """
    qty = int(qty or 0)
    if qty <= 0:
        return None
    if isinstance(when, str):
        d = when[:10] or None
    elif when is not None:
        d = when.isoformat()
    elif source == "backfill":
        # さかのぼって作る行は、分からない日付を今日で埋めない。
        # 空にしておけば画面に出るので、後から入れてもらえる
        d = None
    else:
        # サーバはUTCで動いているので、日本時間の今日にする。
        # 夜に入荷すると前日になり、月末だと先月の仕入になってしまう
        d = (datetime.now(timezone.utc) + timedelta(hours=9)).date().isoformat()
    price = float(item.unit_price or 0)
    row = WholesaleReceipt(
        order_id=order.id if order else None,
        order_item_id=item.id,
        supplier_id=order.supplier_id if order else None,
        supplier_name=supplier_name,
        received_date=d or None,
        ym=(d[:7] if d else None),
        item_code=item.item_code, name=item.name,
        qty=qty, unit_price=price, amount=round(price * qty, 2),
        source=source,
    )
    db.add(row)
    return row


@router.get("/suppliers")
def list_suppliers(db: Session = Depends(get_db)):
    rows = (db.query(WholesaleSupplier)
            .order_by(WholesaleSupplier.sort_order, WholesaleSupplier.id).all())
    return [_supplier_dict(s) for s in rows]


@router.post("/suppliers")
def create_supplier(data: SupplierIn, db: Session = Depends(get_db)):
    s = WholesaleSupplier(**data.model_dump())
    db.add(s)
    db.commit()
    db.refresh(s)
    return _supplier_dict(s)


@router.put("/suppliers/{sid:int}")
def update_supplier(sid: int, data: SupplierIn, db: Session = Depends(get_db)):
    s = db.query(WholesaleSupplier).filter(WholesaleSupplier.id == sid).first()
    if not s:
        raise HTTPException(404, "取引先が見つかりません")
    # 送ってきた項目だけ変える。全部入れ替えると、送らなかった項目
    # （前入金の印など）が既定値に戻ってしまう
    for k, v in data.model_dump(exclude_unset=True).items():
        setattr(s, k, v)
    db.commit()
    return _supplier_dict(s)


@router.delete("/suppliers/{sid:int}")
def delete_supplier(sid: int, db: Session = Depends(get_db)):
    s = db.query(WholesaleSupplier).filter(WholesaleSupplier.id == sid).first()
    if not s:
        raise HTTPException(404, "取引先が見つかりません")
    n = db.query(WholesaleItem).filter(WholesaleItem.supplier_id == sid).count()
    if n:
        raise HTTPException(
            400, f"この取引先には商品が{n}件あります。先に商品を消してください")
    db.delete(s)
    db.commit()
    return {"deleted": sid}


# ---------- 卸商品 ----------

class ItemIn(BaseModel):
    supplier_id: int
    rakuten_product_id: Optional[int] = None
    item_code: Optional[str] = None
    jan_code: Optional[str] = None
    name: str
    unit_price: Optional[float] = 0
    case_qty: Optional[int] = None    # 1箱の入数
    lead_days: Optional[int] = None   # 入荷までの日数（この商品だけ）
    note: Optional[str] = None
    deliver_zip: Optional[str] = None
    deliver_address: Optional[str] = None
    deliver_note: Optional[str] = None
    sort_order: Optional[int] = 0
    is_active: Optional[bool] = True


def _item_dict(i, stock=None):
    d = {
        "id": i.id, "supplier_id": i.supplier_id,
        "rakuten_product_id": i.rakuten_product_id,
        "item_code": i.item_code, "jan_code": i.jan_code, "name": i.name,
        "unit_price": i.unit_price, "case_qty": i.case_qty, "note": i.note,
        "lead_days": getattr(i, "lead_days", None),
        "deliver_zip": i.deliver_zip, "deliver_address": i.deliver_address,
        "deliver_note": i.deliver_note,
        "sort_order": i.sort_order, "is_active": i.is_active,
    }
    if stock is not None:
        d.update(stock)
    return d


# ---------- 提案発注数（メーカー品） ----------
#
# 中国輸入は発注推奨の画面で数が出るが、メーカー品はタオタロウの
# 仕入URLを持たないので、あちらの一覧には乗らない。計算のしかたは
# 同じでよいので、ここで卸商品の行に添えて返す。
#
# 中国の長期休暇で納期が延びる話は、国内のメーカー品には効かせない。
# そのぶんの日数を足すと、春節のあいだだけ国内品まで多めに出てしまう。

DEFAULT_WHOLESALE_LEAD_DAYS = 14   # 何も分からないときの入荷日数


def _lead_time_history(db) -> dict:
    """発注から入荷までに実際かかった日数を、商品ごとにまとめる。

    歯磨き粉のように入荷がばらつく商品があるので、何日で入ったのかを
    実績から出して、入荷日数を決める手がかりにする。

    分納は「全部そろった日」で数える（最後の入荷日を使う）。先に
    届いた一部で数えると、頼んだ数がそろう日より早く見積もってしまう。
    日付の入っていない入荷行と、ありえない日数（0未満・180日超）は捨てる。
    """
    rows = (db.query(WholesaleOrderItem.item_id,
                     WholesaleReceipt.order_item_id,
                     WholesaleOrder.order_date,
                     WholesaleReceipt.received_date)
            .join(WholesaleReceipt,
                  WholesaleReceipt.order_item_id == WholesaleOrderItem.id)
            .join(WholesaleOrder,
                  WholesaleOrder.id == WholesaleOrderItem.order_id)
            .all())
    # 明細1件につき1つ（最後の入荷日）にまとめる
    per_line: dict = {}
    for item_id, line_id, od, rd in rows:
        if not item_id or not od or not rd:
            continue
        cur = per_line.get(line_id)
        if cur is None or rd[:10] > cur[1]:
            per_line[line_id] = (item_id, rd[:10], od[:10])

    by: dict = {}
    for item_id, rd, od in per_line.values():
        try:
            days = (date.fromisoformat(rd) - date.fromisoformat(od)).days
        except Exception:
            continue
        if days < 0 or days > 180:
            continue
        by.setdefault(item_id, []).append(days)

    out = {}
    for item_id, ds in by.items():
        ds.sort()
        n = len(ds)
        med = ds[n // 2] if n % 2 else (ds[n // 2 - 1] + ds[n // 2]) / 2
        out[item_id] = {"n": n, "median": med, "min": ds[0], "max": ds[-1]}
    return out


def _lead_days_for(item, supplier, hist) -> tuple:
    """この商品の入荷日数と、その根拠。

    商品ごとの指定 → 実績の中央値（3回以上入荷していれば）
    → 取引先の標準 → 14日。
    """
    if getattr(item, "lead_days", None):
        return int(item.lead_days), "item"
    h = hist.get(item.id)
    if h and h["n"] >= 3:
        return max(1, int(round(h["median"]))), "history"
    if supplier is not None and getattr(supplier, "lead_days", None):
        return int(supplier.lead_days), "supplier"
    return DEFAULT_WHOLESALE_LEAD_DAYS, "default"


def _daily_avg_with_sets(db) -> dict:
    """SKUごとの日販。セットで売れたぶんを中身の単品にも足す。

    メーカー品は単品で売るものが多いが、セットの中身になっている
    ものもある。中身のSKUは直接売れていないので日販が0になり、
    そのままでは提案発注数が出ない。中国輸入の発注推奨と同じように按分する。
    """
    from app.api.routes.rakuten import _daily_avg_from_table
    base = _daily_avg_from_table(db)
    out = {k: dict(v) for k, v in base.items()}
    prods = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    for p in prods:
        if not p.set_components:
            continue
        parent = base.get(p.sku)
        if not parent:
            continue
        try:
            comps = json.loads(p.set_components or "[]")
        except Exception:
            continue
        for c in comps:
            sku = c.get("sku")
            if not sku:
                continue
            q = c.get("qty") or 1
            d = out.setdefault(sku, {"avg_7": 0, "avg_30": 0, "avg_prev_30": 0})
            for k in ("avg_7", "avg_30", "avg_prev_30"):
                d[k] = round((d.get(k) or 0) + (parent.get(k) or 0) * q, 2)
    return out


def _suggest_order_qty(db, rows, suppliers_by_id) -> dict:
    """卸商品の行ごとに提案発注数を出す。{item_id: {...}} を返す。

    楽天マスタに結び付いていない商品は数を出せない（在庫も売れ方も
    分からない）。その場合も入荷日数だけは返して、画面で理由を出す。
    """
    from app.api.routes.rakuten import _get_or_create_settings
    from app.services.rakuten_calc import calc_rakuten_order, RakutenCalcSettings

    st = _get_or_create_settings(db)
    hist = _lead_time_history(db)
    avgs = _daily_avg_with_sets(db)

    pids = [r.rakuten_product_id for r in rows if r.rakuten_product_id]
    prods = {}
    if pids:
        for p in db.query(RakutenProduct).filter(RakutenProduct.id.in_(pids)).all():
            prods[p.id] = p

    out = {}
    for r in rows:
        lead, src = _lead_days_for(r, suppliers_by_id.get(r.supplier_id), hist)
        info = {
            # lead_days は商品ごとの設定そのまま（_item_dict が入れる）。
            # ここでは計算に使った日数を別の名前で返す。同じ名前にすると
            # 編集画面が実際の設定と取り違えて、空だった商品に数が入ってしまう
            "lead_days_used": lead,
            "lead_days_source": src,
            "lead_days_history": hist.get(r.id),
            "order_qty": None,
            "order_qty_raw": None,
            "needs_order": False,
            "days_left": None,
            "daily_avg": None,
        }
        p = prods.get(r.rakuten_product_id)
        if p is None:
            out[r.id] = info
            continue
        da = avgs.get(p.sku, {})
        calc = calc_rakuten_order(
            stock=p.stock or 0,
            inbound=0,
            # メーカー品は発注済を楽天マスタの列で持っている
            # （タオタロウの発注履歴には乗らない）
            ordered=(p.inbound or 0) + (p.standard_stock or 0),
            sales_30_recent=p.sales_30_recent or 0,
            sales_30_prev=p.sales_30_prev or 0,
            sales_90=p.sales_90 or 0,
            stockout_days_90=p.stockout_days_90 or 0,
            daily_avg_7=da.get("avg_7", 0),
            daily_avg_30=da.get("avg_30", 0),
            daily_avg_prev_30=da.get("avg_prev_30", 0),
            s=RakutenCalcSettings(
                lead_days=lead,
                target_days=st.target_days,
                safety_stock_rate=st.safety_stock_rate,
                threshold_days=st.threshold_days or 30,
            ),
        )
        qty = calc.order_qty
        # 箱単位でしか頼めない商品は、箱の数に切り上げる
        case = int(r.case_qty or 0)
        if case > 0 and qty > 0:
            qty = -(-qty // case) * case
        info.update({
            "order_qty": qty,
            "order_qty_raw": calc.order_qty,
            "needs_order": bool(calc.needs_order),
            "days_left": calc.days_left,
            "daily_avg": calc.daily_avg,
            "predicted_30": calc.predicted_30,
            "lead_sales": calc.lead_sales,
            "safety_stock": calc.safety_stock,
            "total_stock": calc.total_stock,
            "growth_rate": calc.growth_rate,
        })
        out[r.id] = info
    return out


@router.get("/items")
def list_items(supplier_id: Optional[int] = None,
               active_only: bool = False,
               db: Session = Depends(get_db)):
    """卸商品。楽天マスタと結び付いていれば在庫も一緒に返す。

    発注数を決めるとき、在庫と発注済が見えないと判断できないため。
    """
    q = db.query(WholesaleItem)
    if supplier_id:
        q = q.filter(WholesaleItem.supplier_id == supplier_id)
    if active_only:
        q = q.filter(WholesaleItem.is_active == True)
    rows = q.order_by(WholesaleItem.sort_order, WholesaleItem.id).all()

    ids = [r.rakuten_product_id for r in rows if r.rakuten_product_id]
    stocks = {}
    if ids:
        for p in db.query(RakutenProduct).filter(RakutenProduct.id.in_(ids)).all():
            stocks[p.id] = {
                "sku": p.sku, "rakuten_name": p.name,
                "stock": p.stock or 0, "inbound": p.inbound or 0,
                # 発注済2。DBの互換のため standard_stock 列を使っている
                "standard_stock": p.standard_stock or 0,
                "sales_90": p.sales_90 or 0,
            }

    # 提案発注数。出せなくても一覧は返す（ここで落ちると発注できなくなる）
    try:
        sup_by_id = {x.id: x for x in db.query(WholesaleSupplier).all()}
        sug = _suggest_order_qty(db, rows, sup_by_id)
    except Exception:
        import logging
        logging.getLogger("wholesale").exception("提案発注数の計算に失敗")
        sug = {}

    out = []
    for r in rows:
        d = _item_dict(r, stocks.get(r.rakuten_product_id))
        d.update(sug.get(r.id, {}))
        out.append(d)
    return out


@router.post("/items")
def create_item(data: ItemIn, db: Session = Depends(get_db)):
    i = WholesaleItem(**data.model_dump())
    db.add(i)
    db.commit()
    db.refresh(i)
    return _item_dict(i)


@router.put("/items/{iid:int}")
def update_item(iid: int, data: ItemIn, db: Session = Depends(get_db)):
    i = db.query(WholesaleItem).filter(WholesaleItem.id == iid).first()
    if not i:
        raise HTTPException(404, "商品が見つかりません")
    for k, v in data.model_dump().items():
        setattr(i, k, v)
    db.commit()
    return _item_dict(i)


@router.delete("/items/{iid:int}")
def delete_item(iid: int, db: Session = Depends(get_db)):
    i = db.query(WholesaleItem).filter(WholesaleItem.id == iid).first()
    if not i:
        raise HTTPException(404, "商品が見つかりません")
    db.delete(i)
    db.commit()
    return {"deleted": iid}


# ---------- 発注 ----------

class OrderItemIn(BaseModel):
    item_id: Optional[int] = None
    item_code: Optional[str] = None
    jan_code: Optional[str] = None
    name: str
    unit_price: float = 0
    qty: int = 0
    note: Optional[str] = None


class OrderIn(BaseModel):
    supplier_id: int
    order_date: Optional[str] = None
    order_no: Optional[str] = None
    subject: Optional[str] = None
    delivery_date: Optional[str] = None
    deliver_zip: Optional[str] = None
    deliver_address: Optional[str] = None
    deliver_note: Optional[str] = None
    payment_terms: Optional[str] = None
    memo: Optional[str] = None
    items: List[OrderItemIn] = []


def _case_text(qty, case_qty):
    """発注数が何箱になるかを文字にする。

    割り切れないときは箱数を書かず、1箱の入数だけ返す。間違った箱数を
    相手に送るより、入数を見せて気づいてもらうほうが安全なため。
    """
    if not case_qty or case_qty <= 0 or not qty:
        return ""
    if qty % case_qty == 0:
        return f"{qty // case_qty}箱"
    return f"1箱{case_qty}本"


def _order_dict(o, items=None, supplier=None):
    d = {
        "id": o.id, "supplier_id": o.supplier_id,
        "supplier_name": supplier.name if supplier else None,
        "order_date": o.order_date, "order_no": o.order_no,
        "subject": o.subject, "delivery_date": o.delivery_date,
        "deliver_zip": o.deliver_zip, "deliver_address": o.deliver_address,
        "deliver_note": o.deliver_note, "payment_terms": o.payment_terms,
        "subtotal": o.subtotal, "tax": o.tax, "total": o.total,
        "status": o.status, "sent_at": o.sent_at.isoformat() if o.sent_at else None,
        "sent_to": o.sent_to, "sent_cc": o.sent_cc,
        "file_name": o.file_name, "error": o.error, "memo": o.memo,
        "message_text": o.message_text,
        "received_at": o.received_at.isoformat() if o.received_at else None,
        "received_mode": o.received_mode,
        "canceled_at": o.canceled_at.isoformat() if o.canceled_at else None,
        "cancel_note": o.cancel_note,
        "inbound_applied": bool(o.inbound_applied),
    }
    if items is not None:
        d["items"] = [{
            "id": x.id, "item_id": x.item_id, "item_code": x.item_code,
            "jan_code": x.jan_code, "name": x.name, "unit_price": x.unit_price,
            "qty": x.qty, "amount": x.amount, "note": x.note,
            "received_qty": x.received_qty or 0,
            # 入数は卸商品側にある。_load が引いて付けてくる
            "case_qty": getattr(x, "_case_qty", None),
            "box_text": _case_text(x.qty, getattr(x, "_case_qty", None)),
            "remaining_qty": max(0, (x.qty or 0) - (x.received_qty or 0)),
        } for x in items]
        # 分納があるので「まだ来ていない数」を持たせる。
        # 全部届いて初めて received_at が入る（＝入荷済み）。
        d["remaining_qty"] = sum(i["remaining_qty"] for i in d["items"])
        d["received_total"] = sum(i["received_qty"] for i in d["items"])
        if o.received_at:
            d["receive_status"] = "received"
        elif d["received_total"] > 0:
            d["receive_status"] = "partial"
        else:
            d["receive_status"] = "none"
    return d


def _load(db, oid):
    o = db.query(WholesaleOrder).filter(WholesaleOrder.id == oid).first()
    if not o:
        raise HTTPException(404, "発注が見つかりません")
    items = (db.query(WholesaleOrderItem)
             .filter(WholesaleOrderItem.order_id == oid)
             .order_by(WholesaleOrderItem.sort_order, WholesaleOrderItem.id).all())
    s = (db.query(WholesaleSupplier)
         .filter(WholesaleSupplier.id == o.supplier_id).first())

    # 入数は卸商品が持っている。明細にコピーして持たせると、あとで
    # 入数を直したときに過去の発注と食い違うので、表示のときだけ引く
    link_ids = [x.item_id for x in items if x.item_id]
    if link_ids:
        cases = {w.id: w.case_qty for w in db.query(WholesaleItem)
                 .filter(WholesaleItem.id.in_(link_ids)).all()}
        for x in items:
            x._case_qty = cases.get(x.item_id)
    return o, items, s


@router.get("/orders")
def list_orders(supplier_id: Optional[int] = None, limit: int = 100,
                db: Session = Depends(get_db)):
    q = db.query(WholesaleOrder)
    if supplier_id:
        q = q.filter(WholesaleOrder.supplier_id == supplier_id)
    rows = q.order_by(WholesaleOrder.id.desc()).limit(limit).all()
    sup = {s.id: s for s in db.query(WholesaleSupplier).all()}

    # 分納の途中かどうかを一覧でも出す。明細を全部返すと重いので、
    # 発注ごとの合計だけを1クエリでまとめて取る。
    from sqlalchemy import func as sqlfunc
    ids = [o.id for o in rows]
    totals = {}
    if ids:
        for oid_, ordered, received in (
            db.query(WholesaleOrderItem.order_id,
                     sqlfunc.sum(WholesaleOrderItem.qty),
                     sqlfunc.sum(WholesaleOrderItem.received_qty))
            .filter(WholesaleOrderItem.order_id.in_(ids))
            .group_by(WholesaleOrderItem.order_id).all()
        ):
            totals[oid_] = (int(ordered or 0), int(received or 0))

    out = []
    for o in rows:
        d = _order_dict(o, supplier=sup.get(o.supplier_id))
        ordered, received = totals.get(o.id, (0, 0))
        d["ordered_total"] = ordered
        d["received_total"] = received
        d["remaining_qty"] = max(0, ordered - received)
        d["receive_status"] = (
            "received" if o.received_at else ("partial" if received > 0 else "none")
        )
        out.append(d)
    return out


@router.get("/orders/{oid:int}")
def get_order(oid: int, db: Session = Depends(get_db)):
    o, items, s = _load(db, oid)
    return _order_dict(o, items, s)


@router.post("/orders")
def create_order(data: OrderIn, db: Session = Depends(get_db)):
    """発注を作る。まだ送らない（status=draft）。"""
    s = (db.query(WholesaleSupplier)
         .filter(WholesaleSupplier.id == data.supplier_id).first())
    if not s:
        raise HTTPException(404, "取引先が見つかりません")

    rows = [i for i in data.items if (i.qty or 0) > 0]
    if not rows:
        raise HTTPException(400, "数量が入っている商品がありません")

    subtotal, tax, total = wx.calc_totals([i.model_dump() for i in rows])

    o = WholesaleOrder(
        supplier_id=data.supplier_id,
        order_date=data.order_date or wx.today_jst().isoformat(),
        order_no=data.order_no, subject=data.subject,
        delivery_date=data.delivery_date,
        deliver_zip=data.deliver_zip, deliver_address=data.deliver_address,
        deliver_note=data.deliver_note, payment_terms=data.payment_terms,
        subtotal=subtotal, tax=tax, total=total,
        status="draft", memo=data.memo,
        file_name=wx.file_name(s.name, data.order_date),
    )
    db.add(o)
    db.flush()

    for n, i in enumerate(rows):
        db.add(WholesaleOrderItem(
            order_id=o.id, item_id=i.item_id, item_code=i.item_code,
            jan_code=i.jan_code, name=i.name, unit_price=i.unit_price,
            qty=i.qty, amount=(i.unit_price or 0) * (i.qty or 0),
            note=i.note, sort_order=n))
    db.commit()

    o, items, s = _load(db, o.id)
    return _order_dict(o, items, s)


@router.put("/orders/{oid:int}")
def update_order(oid: int, data: OrderIn, db: Session = Depends(get_db)):
    o, _, _ = _load(db, oid)
    if o.status == "sent":
        raise HTTPException(400, "送信済みの発注は変更できません")

    rows = [i for i in data.items if (i.qty or 0) > 0]
    if not rows:
        raise HTTPException(400, "数量が入っている商品がありません")
    subtotal, tax, total = wx.calc_totals([i.model_dump() for i in rows])

    for k in ("order_date", "order_no", "subject", "delivery_date",
              "deliver_zip", "deliver_address", "deliver_note",
              "payment_terms", "memo"):
        setattr(o, k, getattr(data, k))
    o.subtotal, o.tax, o.total = subtotal, tax, total

    db.query(WholesaleOrderItem).filter(WholesaleOrderItem.order_id == oid).delete()
    for n, i in enumerate(rows):
        db.add(WholesaleOrderItem(
            order_id=oid, item_id=i.item_id, item_code=i.item_code,
            jan_code=i.jan_code, name=i.name, unit_price=i.unit_price,
            qty=i.qty, amount=(i.unit_price or 0) * (i.qty or 0),
            note=i.note, sort_order=n))
    db.commit()

    o, items, s = _load(db, oid)
    return _order_dict(o, items, s)


class QtyFixItem(BaseModel):
    id: int          # WholesaleOrderItem の id
    qty: int


class QtyFixIn(BaseModel):
    """送ったあとに数量を直す。"""
    items: List[QtyFixItem] = []
    note: Optional[str] = None


@router.put("/orders/{oid:int}/quantities")
def fix_quantities(oid: int, data: QtyFixIn, db: Session = Depends(get_db)):
    """送信済みの発注の数量を直す。

    発注書を送ったあとに「数を間違えた」と電話で直すことがある。
    送信済みは消せない作りなので、数だけ入れ替えられるようにする。

    発注済（inbound / 発注済2）は差分だけ動かす。すでに反映して
    あるぶんを一度外して入れ直すと、発注済1と2の積み方が変わって
    しまい、どの便がいつ届くのか分からなくなるため。

    すでに入荷したものは触らない。数が合わなくなる。
    """
    o, items, _ = _load(db, oid)
    if any((x.received_qty or 0) for x in items):
        raise HTTPException(400, "入荷済みの発注は直せません")

    want = {x.id: int(x.qty) for x in (data.items or [])}
    if not want:
        raise HTTPException(400, "直す明細がありません")
    by_id = {x.id: x for x in items}
    bad = [i for i in want if i not in by_id]
    if bad:
        raise HTTPException(400, f"この発注に無い明細です: {bad}")
    if any(v < 0 for v in want.values()):
        raise HTTPException(400, "数量にマイナスは入れられません")

    prods = _linked_products(db, items) if o.inbound_applied else {}
    changed = []
    for iid, qty in want.items():
        x = by_id[iid]
        before_qty = int(x.qty or 0)
        if qty == before_qty:
            continue
        diff = qty - before_qty
        x.qty = qty
        x.amount = (x.unit_price or 0) * qty

        p = prods.get(x.item_id)
        if p is not None:
            # 足すときは発注済2が空なら1へ、埋まっていれば2へ（_apply_inbound と同じ）。
            # 引くときは後から積んだ2から先に減らす（apply-inbound の取り消しと同じ）
            b1, b2 = p.inbound or 0, p.standard_stock or 0
            if diff > 0:
                if b2 > 0:
                    p.standard_stock = b2 + diff
                else:
                    p.inbound = b1 + diff
            else:
                take2 = min(-diff, b2)
                p.standard_stock = b2 - take2
                p.inbound = max(0, b1 - (-diff - take2))
            changed.append({"sku": p.sku, "name": x.name, "diff": diff,
                            "before": b1 + b2,
                            "after": (p.inbound or 0) + (p.standard_stock or 0)})
        else:
            changed.append({"sku": None, "name": x.name, "diff": diff})

    rows = [{"unit_price": x.unit_price, "qty": x.qty} for x in items]
    o.subtotal, o.tax, o.total = wx.calc_totals(rows)
    stamp = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")
    line = (data.note or "送信後に数量を直しました") + f"（{stamp}）"
    o.memo = (o.memo + chr(10) + line) if o.memo else line
    db.commit()
    return {"ok": True, "order_id": oid,
            "items": [{"id": x.id, "name": x.name, "qty": x.qty,
                       "amount": x.amount} for x in items],
            "ordered_total": sum(int(x.qty or 0) for x in items),
            "subtotal": o.subtotal, "tax": o.tax, "total": o.total,
            "inbound_changed": changed, "memo": o.memo}


class CancelIn(BaseModel):
    note: str = ""


@router.post("/orders/{oid:int}/cancel")
def cancel_order(oid: int, data: CancelIn = None, db: Session = Depends(get_db)):
    """送ったあとで取りやめた発注に、取消の印を付ける。

    消さないのは、先方には発注が届いているから。消すと「向こうには
    発注があるのに、こちらに履歴が無い」状態になり、あとで請求が
    来たときに照合できない。印を付けた発注は、入荷待ちと発注済の
    突き合わせから外れる。
    """
    o, _, _ = _load(db, oid)
    if o.received_at:
        raise HTTPException(400, "入荷済みの発注は取り消せません")
    if o.canceled_at is None:
        o.canceled_at = datetime.now(timezone.utc)
    o.cancel_note = ((data.note if data else "") or "").strip()[:200] or None
    db.commit()
    return _order_dict(o, supplier=db.query(WholesaleSupplier)
                       .filter(WholesaleSupplier.id == o.supplier_id).first())


@router.post("/orders/{oid:int}/uncancel")
def uncancel_order(oid: int, db: Session = Depends(get_db)):
    """取消の印を外す。押し間違えたとき用。"""
    o, _, _ = _load(db, oid)
    o.canceled_at = None
    o.cancel_note = None
    db.commit()
    return _order_dict(o, supplier=db.query(WholesaleSupplier)
                       .filter(WholesaleSupplier.id == o.supplier_id).first())


@router.delete("/orders/{oid:int}")
def delete_order(oid: int, db: Session = Depends(get_db)):
    o, _, _ = _load(db, oid)
    if o.status == "sent":
        raise HTTPException(400, "送信済みの発注は消せません")
    # 入荷履歴を先に消す。明細を参照しているので、残したまま明細を
    # 消すとデータベースに止められる（入荷履歴の表を足したときに
    # ここを直し忘れていて、下書きが消せなくなっていた）。
    # 消すのは下書きだけなので、仕入に数えていない行しか消えない
    gone = (db.query(WholesaleReceipt)
            .filter(WholesaleReceipt.order_id == oid)
            .delete(synchronize_session=False))
    db.query(WholesaleOrderItem).filter(WholesaleOrderItem.order_id == oid).delete()
    db.delete(o)
    db.commit()
    return {"deleted": oid, "receipts_removed": gone}


def _build_excel(o, items, s):
    return wx.build(
        {"name": s.name, "honorific": s.honorific},
        {"order_date": o.order_date, "order_no": o.order_no,
         "subject": o.subject, "delivery_date": o.delivery_date,
         "deliver_zip": o.deliver_zip, "deliver_address": o.deliver_address,
         "deliver_note": o.deliver_note, "payment_terms": o.payment_terms},
        [{"item_code": x.item_code, "jan_code": x.jan_code, "name": x.name,
          "unit_price": x.unit_price, "qty": x.qty, "note": x.note}
         for x in items])


DEFAULT_BODY = ("お世話になっております。\n\n発注書になります。\n\n"
                "お手配のほどよろしくお願いいたします。")

SIGNATURE = (
    "\n\n------------------------------\n"
    "株式会社美園工芸社\n"
    "〒339-0032\n"
    "埼玉県さいたま市見沼区片柳1092\n"
    "白井美沙 misa@misono-web.com\n"
    "090-8689-6636\n"
    "------------------------------"
)


def _mail_text(s):
    """メール本文。取引先ごとの定型文に署名を足す。"""
    greeting = (s.mail_greeting or "ご担当者様").strip()
    body = (s.mail_body or DEFAULT_BODY).strip()
    return f"{greeting}\n\n{body}{SIGNATURE}"


@router.get("/orders/{oid:int}/preview")
def preview(oid: int, db: Session = Depends(get_db)):
    """送る前の確認用。Excelとメールの中身をまとめて返す。

    ここで見た内容がそのまま送られる。送信前に必ず通す。
    """
    o, items, s = _load(db, oid)
    data = _build_excel(o, items, s)
    return {
        "order": _order_dict(o, items, s),
        "mail": {
            "to": s.email_to, "cc": s.email_cc,
            "subject": s.mail_subject or "発注書になります",
            "body": _mail_text(s),
        },
        "file": {
            "name": o.file_name,
            "size": len(data),
            "content_base64": base64.b64encode(data).decode(),
        },
        "mail_configured": mailer.is_configured(),
    }


class SendIn(BaseModel):
    """送信時に画面で直した内容を受ける。宛先の打ち間違いを直せるように。"""
    to: Optional[str] = None
    cc: Optional[str] = None
    subject: Optional[str] = None
    body: Optional[str] = None


@router.post("/orders/{oid:int}/send")
def send_order(oid: int, data: SendIn, db: Session = Depends(get_db)):
    o, items, s = _load(db, oid)
    if o.status == "sent":
        raise HTTPException(400, "この発注はすでに送信済みです")

    to = (data.to or s.email_to or "").strip()
    if not to:
        raise HTTPException(400, "宛先がありません。取引先の設定を確認してください")
    cc = (data.cc if data.cc is not None else s.email_cc) or ""
    subject = (data.subject or s.mail_subject or "発注書になります").strip()
    body = data.body if data.body is not None else _mail_text(s)

    xlsx = _build_excel(o, items, s)
    try:
        result = mailer.send(to, subject, body, cc=cc,
                             attachments=[(o.file_name, xlsx, XLSX_MIME)])
    except mailer.MailNotConfigured as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        # 失敗も記録に残す。送れたのか送れなかったのかを後から追えるように
        o.status = "failed"
        o.error = f"{type(e).__name__}: {e}"
        db.commit()
        raise HTTPException(500, f"送信に失敗しました: {e}")

    o.status = "sent"
    o.sent_at = datetime.now(timezone.utc)
    o.sent_to, o.sent_cc = to, cc
    o.sent_subject, o.sent_body = subject, body
    o.error = None

    # 送信済みトレイに控えが残せたかどうかも記録に残す。
    # 残せなくても送信は成功しているので、失敗扱いにはしない
    copy = result.get("sent_copy") or {}
    if not copy.get("saved"):
        note = f"送信済みトレイへの保存はできませんでした（{copy.get('reason')}）"
        o.memo = ((o.memo or "") + "\n" + note).strip()

    # 発注済に足す。手で入れてあった場合は画面から取り消せる
    changed = _apply_inbound(db, o, items)
    db.commit()

    o, items, s = _load(db, oid)
    return {"ok": True, "order": _order_dict(o, items, s),
            "inbound_changed": changed, "sent_copy": copy}


@router.get("/mail/status")
def mail_status():
    """送信設定が入っているか。画面で案内を出すため。"""
    c = mailer.config()
    return {
        "configured": mailer.is_configured(),
        "host": c["host"], "port": c["port"], "user": c["user"],
        "from_email": c["from_email"], "from_name": c["from_name"],
    }


@router.post("/mail/test")
def mail_test():
    """設定が正しいか、送らずにログインだけ試す。

    送信済みトレイに控えを残せるかも一緒に見る。SMTPは送るだけで
    控えを残さないので、ここが繋がらないと手元に記録が残らない。
    """
    try:
        r = {"ok": True, **mailer.test_connection()}
    except mailer.MailNotConfigured as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"接続できませんでした: {type(e).__name__}: {e}")
    r["sent_folder"] = mailer.check_sent_folder()
    return r


# ---------- 発注済への反映と入荷 ----------

def _linked_products(db, items):
    """明細から楽天マスタの商品を引く。紐付いていないものは飛ばす。"""
    ids = [x.item_id for x in items if x.item_id]
    if not ids:
        return {}
    link = {w.id: w.rakuten_product_id
            for w in db.query(WholesaleItem).filter(WholesaleItem.id.in_(ids)).all()
            if w.rakuten_product_id}
    if not link:
        return {}
    prods = {p.id: p for p in db.query(RakutenProduct)
             .filter(RakutenProduct.id.in_(link.values())).all()}
    return {x.item_id: prods[link[x.item_id]]
            for x in items if x.item_id in link and link[x.item_id] in prods}


def _apply_inbound(db, o, items):
    """発注済1に足す。送信したときに呼ぶ。

    二重に足さないよう inbound_applied で見張る。すでに手で入れて
    いた場合に困るので、画面から外せるようにしてある。
    """
    if o.inbound_applied:
        return []
    prods = _linked_products(db, items)
    changed = []
    for x in items:
        p = prods.get(x.item_id)
        if not p or not x.qty:
            continue
        before, before2 = p.inbound or 0, p.standard_stock or 0
        # 発注済1がまだ残っているのに足すと、別の便の分が合算されて
        # どちらがいつ届くのか分からなくなる。埋まっていれば発注済2へ積む
        # （発注済1を入荷しきったら _promote_stage が繰り上げる）
        if before > 0:
            p.standard_stock = before2 + x.qty
            stage = 2
        else:
            p.inbound = before + x.qty
            stage = 1
        changed.append({"sku": p.sku, "name": p.name, "stage": stage,
                        "before": before if stage == 1 else before2,
                        "after": p.inbound if stage == 1 else p.standard_stock,
                        "qty": x.qty})
    o.inbound_applied = True
    return changed


class ApplyInboundIn(BaseModel):
    apply: bool = True     # False で取り消し（手で入れていた場合）


@router.post("/orders/{oid:int}/apply-inbound")
def apply_inbound(oid: int, data: ApplyInboundIn, db: Session = Depends(get_db)):
    """発注済への反映を、あとから付けたり外したりする。

    送信時に自動で足しているが、すでに手で入れてあった場合は
    二重になる。そのときここで取り消す。
    """
    o, items, _ = _load(db, oid)
    if data.apply:
        changed = _apply_inbound(db, o, items)
    else:
        if not o.inbound_applied:
            raise HTTPException(400, "まだ発注済に反映していません")
        prods = _linked_products(db, items)
        changed = []
        for x in items:
            p = prods.get(x.item_id)
            if not p or not x.qty:
                continue
            # 足したときと逆順に戻す。後から積んだ発注済2から先に引く
            before, before2 = p.inbound or 0, p.standard_stock or 0
            take2 = min(x.qty, before2)
            p.standard_stock = before2 - take2
            p.inbound = max(0, before - (x.qty - take2))
            changed.append({"sku": p.sku, "name": p.name,
                            "before": before + before2,
                            "after": (p.inbound or 0) + (p.standard_stock or 0),
                            "qty": -x.qty})
        o.inbound_applied = False
    db.commit()
    return {"ok": True, "applied": o.inbound_applied, "changed": changed}


class ReceiveItemIn(BaseModel):
    item_id: int              # WholesaleOrderItem の id
    received_qty: int = 0


class ReceiveIn(BaseModel):
    """入荷。

    mode:
      add_stock  … 実在庫に足す（ふつうの入荷）
      clear_only … 発注済を消すだけ（先に在庫へ入れてあったとき）
    """
    mode: str = "add_stock"
    items: List[ReceiveItemIn] = []
    note: Optional[str] = None
    # 届いた日。指定が無ければ今日。仕入をどの月に入れるかがこれで決まる
    received_date: Optional[str] = None


@router.post("/orders/{oid:int}/receive")
async def receive_order(oid: int, data: ReceiveIn, db: Session = Depends(get_db)):
    """入荷処理。実在庫と発注済を動かす。

    在庫を先に入れてしまっていることがあるので、足すかどうかを
    選べるようにしている（clear_only）。どちらでも発注済からは
    減らす。数えた結果を残せるよう、届いた数は明細ごとに持つ。
    """
    o, items, _ = _load(db, oid)
    if o.received_at:
        raise HTTPException(400, "この発注はすでに入荷済みです")
    if o.canceled_at:
        raise HTTPException(400, "この発注は取り消してあります。"
                                 "入荷するなら先に取消を戻してください")
    if data.mode not in ("add_stock", "clear_only"):
        raise HTTPException(400, "mode は add_stock か clear_only です")

    # 分納。1回の入荷で届いた数だけを受け取り、明細には積み上げていく。
    # 指定が無い明細は「残り全部が届いた」とみなす（今までの動きと同じ）。
    # 明細を1つでも指定してきたら、指定が無いものは0とする。
    # 「書いていない＝届いていない」が自然だし、一部だけ指定したつもりが
    # 残り全部を入荷してしまう事故を防ぐ（実際にテストで踏んだ）。
    # 明細をまったく渡さない場合だけ、残り全部が届いたとみなす。
    recv = {r.item_id: r.received_qty for r in data.items}
    specified = bool(data.items)
    arrived = {}
    for x in items:
        already = x.received_qty or 0
        remaining = max(0, (x.qty or 0) - already)
        q = recv.get(x.id, 0 if specified else remaining)
        q = max(0, int(q or 0))
        arrived[x.id] = q
        x.received_qty = already + q
        # 仕入の発生日になるので、届いたぶんを1行ずつ残す。
        # 下書きの発注は送っていない＝頼んでいないので仕入にしない
        if (o.status or "") == "sent":
            _log_receipt(db, o, x, q, when=data.received_date or None)
    if not any(arrived.values()):
        raise HTTPException(400, "入荷する数量が入力されていません")

    prods = _linked_products(db, items)
    unlinked = [x.name for x in items if x.item_id not in prods]

    # セット商品の再計算に使うので、楽天の全商品を持ってくる
    from app.api.routes.rakuten import _recalc_dependent_set_stock
    all_products = db.query(RakutenProduct).filter(
        RakutenProduct.is_active == True).all()
    sku_stock = {p.sku: (p.stock or 0) for p in all_products}
    updated = set()
    changed = []
    touched = []          # 発注済2の繰り上げ判定に使う

    for x in items:
        p = prods.get(x.item_id)
        q = arrived.get(x.id, 0)   # 累計ではなく今回届いた分だけ動かす
        if not p or not q:
            continue
        before_stock, before_inbound = p.stock or 0, p.inbound or 0
        if data.mode == "add_stock":
            p.stock = before_stock + q
            sku_stock[p.sku] = p.stock
            updated.add(p.sku)
        # 発注済からは、どちらの場合も減らす。
        # 発注済1で足りなければ発注済2から引く（入荷待ち一覧と同じ扱い）
        _consume_inbound(p, q)
        changed.append({
            "sku": p.sku, "name": p.name, "qty": q,
            "stock_before": before_stock, "stock_after": p.stock or 0,
            "inbound_before": before_inbound, "inbound_after": p.inbound or 0,
        })
        _log_reflection(db, o, p, q, before_stock, before_inbound, data.mode)
        if p not in touched:
            touched.append(p)

    # 発注済1を消化しきった商品は発注済2を繰り上げる（入荷待ち一覧と同じ挙動）
    promoted = []
    for p_ in touched:
        if _promote_stage(p_):
            promoted.append({"sku": p_.sku, "name": p_.name, "inbound": p_.inbound})

    if updated:
        _recalc_dependent_set_stock(all_products, sku_stock, updated)

    # まだ残りがあるうちは入荷済みにしない（また入荷できるようにするため）
    fully_received = all((x.received_qty or 0) >= (x.qty or 0) for x in items)
    o.received_at = datetime.now(timezone.utc) if fully_received else None
    o.received_mode = data.mode
    if data.note:
        o.memo = ((o.memo or "") + "\n" + data.note).strip()
    db.commit()

    # 在庫が増えた分を楽天へ送る。commit後に送るので、送信に失敗しても
    # 入荷そのものは残る（失敗は記録され、補正pushで送り直せる）
    push = await _push_rms(db, updated) if data.mode == "add_stock" else {"items": 0}

    o, items, s = _load(db, oid)
    return {"ok": True, "order": _order_dict(o, items, s),
            "changed": changed, "unlinked": unlinked, "promoted": promoted,
            "rms_push": push}


async def _push_rms(db, updated_skus):
    """入荷で増えた在庫を楽天RMSへ送る。

    配送依頼の入荷や在庫の手動編集では以前から送っているが、卸発注の入荷
    だけ送っていなかった。メーカー品も楽天で売っているので、送らないと
    店頭の在庫が増えないまま＝売り逃しになる。

    失敗しても入荷そのものは取り消さない（在庫は正しく入っている）。
    失敗はrms_push_failuresに残り、画面の補正pushで送り直せる。
    """
    if not updated_skus:
        return {"items": 0, "ok": 0, "fail": 0}
    from app.api.routes.rakuten import (
        _get_or_create_settings, _build_rms_stock_items,
        _recalc_dependent_set_stock,
    )
    from app.services.rakuten_rms import push_inventory_and_record

    settings = _get_or_create_settings(db)
    if not settings or not settings.rms_service_secret or not settings.rms_license_key:
        return {"items": 0, "ok": 0, "fail": 0, "skipped": "RMS未設定"}

    all_products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    sku_stock = {p.sku: (p.stock or 0) for p in all_products}
    # セット商品の在庫を構成品から計算し直す（同じ値になるだけだが、
    # セッションに未確定の変更を残さないよう確定させておく）
    _recalc_dependent_set_stock(all_products, sku_stock, set(updated_skus))
    db.commit()
    items = _build_rms_stock_items(all_products, sku_stock, set(updated_skus))
    if not items:
        return {"items": 0, "ok": 0, "fail": 0}
    res = await push_inventory_and_record(
        settings.rms_service_secret, settings.rms_license_key, items,
        source="wholesale_receive", source_label="卸入荷",
    )
    return {"items": len(items), "ok": res.get("ok", 0), "fail": res.get("fail", 0)}


def _consume_inbound(p, qty: int) -> tuple:
    """届いた分を発注済から引く。発注済1を先に、足りなければ発注済2から。

    発注済1しか見ないと、発注済2に積んである分を入荷できない。
    戻り値: (実際に引けた数, 発注済1から引いた数, 発注済2から引いた数)
    """
    take1 = min(qty, p.inbound or 0)
    take2 = min(qty - take1, p.standard_stock or 0)
    p.inbound = (p.inbound or 0) - take1
    p.standard_stock = (p.standard_stock or 0) - take2
    return take1 + take2, take1, take2


def _promote_stage(p) -> bool:
    """発注済1が空になったら、発注済2を発注済1へ繰り上げる。

    配送依頼の入荷やメーカー入荷では以前からこうしている。卸発注だけ
    繰り上げていなかったため、発注済1を入荷しきると発注済2が取り残され、
    次のロットが入荷待ちに出てこなくなっていた。
    """
    if (p.inbound or 0) <= 0 and (p.standard_stock or 0) > 0:
        p.inbound = p.standard_stock
        p.standard_stock = 0
        return True
    return False


def _log_reflection(db, o, p, qty, before_stock, before_inbound, mode):
    """在庫反映履歴に残す。どこから動いた在庫かを後で辿れるように。

    o が None のときは、卸発注を通さず発注済へ手で入れていた分の入荷。
    どこから来た在庫か後で分かるよう、表示を分けておく。
    """
    label = "卸入荷" if mode == "add_stock" else "卸入荷(発注済のみ)"
    if o is None:
        label = "手動発注の入荷" if mode == "add_stock" else "手動発注の入荷(発注済のみ)"
    db.add(InventoryReflectionLog(
        source="wholesale_receive",
        source_label=label,
        source_id=o.id if o else None,
        source_ref="卸発注" if o else "手動発注",
        sku=p.sku,
        name=p.name,
        supplier=p.supplier,
        received_qty=qty,
        stock_before=before_stock,
        stock_after=p.stock or 0,
        inbound_before=before_inbound,
        inbound_after=p.inbound or 0,
        rms_push_items=0,
        note=(f"卸発注 {o.order_date} から反映" if o
              else "発注済へ手で入れていた分を入荷"),
    ))


# ---------- 入荷待ち一覧（分納をまとめて処理する） ----------
#
# 発注どおりに一度で届くことは少なく、何回かに分かれて届く。
# 発注を1件ずつ開いて入荷するのは分納が続くと手間なので、
# まだ届いていない明細を発注をまたいで1画面に並べ、届いた分だけ
# 入力してまとめて処理できるようにする。

@router.get("/pending-items")
def list_pending_items(supplier_id: Optional[int] = None, db: Session = Depends(get_db)):
    """まだ届いていない明細を、発注をまたいで返す。

    送った発注だけを数える。作りかけ（下書き）の発注まで数えると、
    頼んでいない分が発注残に出てしまう。実際、同じ日の下書きが混ざって
    発注残が倍に見えていた。
    """
    q = (db.query(WholesaleOrderItem, WholesaleOrder)
         .join(WholesaleOrder, WholesaleOrderItem.order_id == WholesaleOrder.id)
         .filter(WholesaleOrder.received_at.is_(None))
         .filter(WholesaleOrder.canceled_at.is_(None))
         .filter(WholesaleOrder.status == "sent"))
    if supplier_id:
        q = q.filter(WholesaleOrder.supplier_id == supplier_id)
    rows = q.order_by(WholesaleOrder.order_date.asc(), WholesaleOrder.id.asc(),
                      WholesaleOrderItem.sort_order, WholesaleOrderItem.id).all()

    sup = {x.id: x.name for x in db.query(WholesaleSupplier).all()}

    # 1箱の入数。箱単位でしか頼めない商品は、残りが何箱かを画面で
    # 出せるようにしておく（50本ずつ届くのに本数だけ見ても分からない）
    cq = db.query(WholesaleItem.id, WholesaleItem.case_qty)
    if supplier_id:
        cq = cq.filter(WholesaleItem.supplier_id == supplier_id)
    cases = dict(cq.all())

    out = []
    pending_by_product = {}   # 卸発注として残っている数（商品ごと）
    for x, o in rows:
        remaining = max(0, (x.qty or 0) - (x.received_qty or 0))
        if remaining <= 0:
            continue
        out.append({
            "source": "order",
            "row_id": x.id, "order_id": o.id, "order_date": o.order_date,
            "supplier_id": o.supplier_id, "supplier_name": sup.get(o.supplier_id),
            "item_id": x.item_id, "name": x.name, "item_code": x.item_code,
            "unit_price": x.unit_price,
            "qty": x.qty or 0, "received_qty": x.received_qty or 0,
            "remaining_qty": remaining,
            "case_qty": cases.get(x.item_id),
        })
        if x.item_id:
            pending_by_product[x.item_id] = pending_by_product.get(x.item_id, 0) + remaining

    # 卸発注を通さず、発注済へ手で入れた分も入荷できるようにする。
    # 商品の発注済(inbound)から、卸発注として残っている数を引いた残りが
    # 「手動で入れた分」。ここを出さないと、手動発注の入荷だけ画面から
    # できず在庫・損益ページで手作業になってしまう。
    wq = db.query(WholesaleItem).filter(WholesaleItem.rakuten_product_id.isnot(None))
    if supplier_id:
        wq = wq.filter(WholesaleItem.supplier_id == supplier_id)
    witems = wq.all()
    pids = {w.rakuten_product_id for w in witems}
    prods = {p_.id: p_ for p_ in db.query(RakutenProduct)
             .filter(RakutenProduct.id.in_(pids)).all()} if pids else {}
    for w in witems:
        p_ = prods.get(w.rakuten_product_id)
        if not p_:
            continue
        # 発注済1だけで数えると、発注済2に積んである分を入荷できない。
        # 1回の便で全部届いたのに一部しか入れられず、実際に困った
        ordered = (p_.inbound or 0) + (p_.standard_stock or 0)
        manual = ordered - pending_by_product.get(w.id, 0)
        if manual <= 0:
            continue
        out.append({
            "source": "manual",
            "row_id": None, "order_id": None, "order_date": None,
            "product_id": p_.id, "sku": p_.sku,
            "supplier_id": w.supplier_id, "supplier_name": sup.get(w.supplier_id),
            "item_id": w.id, "name": p_.name or w.name, "item_code": None,
            "unit_price": None,
            "qty": manual, "received_qty": 0, "remaining_qty": manual,
            "case_qty": w.case_qty,
        })
    return out


class ReceiveRowIn(BaseModel):
    # 卸発注の明細を入荷するときは row_id、
    # 発注済へ手で入れていた分を入荷するときは product_id を渡す
    row_id: Optional[int] = None
    product_id: Optional[int] = None
    received_qty: int = 0


class ReceiveItemsIn(BaseModel):
    mode: str = "add_stock"
    items: List[ReceiveRowIn] = []
    note: Optional[str] = None
    # 届いた日。指定が無ければ今日。仕入をどの月に入れるかがこれで決まる
    received_date: Optional[str] = None


@router.post("/receive-items")
async def receive_items(data: ReceiveItemsIn, db: Session = Depends(get_db)):
    """入荷待ち一覧から、発注をまたいでまとめて入荷する。"""
    if data.mode not in ("add_stock", "clear_only"):
        raise HTTPException(400, "mode は add_stock か clear_only です")
    want = {r.row_id: max(0, int(r.received_qty or 0))
            for r in data.items if r.row_id and (r.received_qty or 0) > 0}
    manual = {}
    for r in data.items:
        if r.row_id or not r.product_id or (r.received_qty or 0) <= 0:
            continue
        manual[r.product_id] = manual.get(r.product_id, 0) + max(0, int(r.received_qty))
    if not want and not manual:
        raise HTTPException(400, "入荷する数量が入力されていません")

    rows = (db.query(WholesaleOrderItem)
            .filter(WholesaleOrderItem.id.in_(list(want.keys()))).all()) if want else []
    if not rows and not manual:
        raise HTTPException(404, "対象の明細が見つかりません")

    orders = {o.id: o for o in db.query(WholesaleOrder)
              .filter(WholesaleOrder.id.in_({r.order_id for r in rows})).all()}

    from app.api.routes.rakuten import _recalc_dependent_set_stock
    all_products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    by_item = {}
    links = {w.id: w.rakuten_product_id for w in db.query(WholesaleItem)
             .filter(WholesaleItem.id.in_({r.item_id for r in rows if r.item_id})).all()
             if w.rakuten_product_id}
    prod_by_id = {p.id: p for p in all_products}
    for r in rows:
        pid = links.get(r.item_id)
        if pid and pid in prod_by_id:
            by_item[r.id] = prod_by_id[pid]

    sku_stock = {p.sku: (p.stock or 0) for p in all_products}
    updated, changed, unlinked = set(), [], []
    touched = []          # 発注済2の繰り上げ判定に使う（重複しないよう後で一意化）

    for r in rows:
        already = r.received_qty or 0
        remaining = max(0, (r.qty or 0) - already)
        q = min(want[r.id], remaining) if remaining > 0 else 0
        if q <= 0:
            continue
        r.received_qty = already + q
        _o = orders.get(r.order_id)
        if _o is not None and (_o.status or "") == "sent":
            _log_receipt(db, _o, r, q, when=data.received_date or None)
        p = by_item.get(r.id)
        if not p:
            unlinked.append(r.name)
            continue
        before_stock, before_inbound = p.stock or 0, p.inbound or 0
        if data.mode == "add_stock":
            p.stock = before_stock + q
            sku_stock[p.sku] = p.stock
            updated.add(p.sku)
        _consume_inbound(p, q)
        changed.append({
            "sku": p.sku, "name": p.name, "qty": q,
            "order_id": r.order_id,
            "stock_before": before_stock, "stock_after": p.stock or 0,
            "inbound_before": before_inbound, "inbound_after": p.inbound or 0,
        })
        _log_reflection(db, orders[r.order_id], p, q, before_stock, before_inbound, data.mode)
        if p not in touched:
            touched.append(p)

    # 卸発注を通さず発注済へ手で入れていた分。発注明細が無いので
    # 商品の発注済を直接減らし、届いた分を在庫へ入れる。
    for pid, q in manual.items():
        p = prod_by_id.get(pid)
        if not p or q <= 0:
            continue
        # 発注済を超えて入荷はできない（発注済1＋発注済2まで）
        q = min(q, (p.inbound or 0) + (p.standard_stock or 0))
        if q <= 0:
            continue
        before_stock, before_inbound = p.stock or 0, p.inbound or 0
        if data.mode == "add_stock":
            p.stock = before_stock + q
            sku_stock[p.sku] = p.stock
            updated.add(p.sku)
        _consume_inbound(p, q)
        changed.append({
            "sku": p.sku, "name": p.name, "qty": q, "order_id": None,
            "stock_before": before_stock, "stock_after": p.stock or 0,
            "inbound_before": before_inbound, "inbound_after": p.inbound or 0,
        })
        _log_reflection(db, None, p, q, before_stock, before_inbound, data.mode)
        if p not in touched:
            touched.append(p)

    # 発注済1を消化しきった商品は、発注済2を繰り上げる。
    # 行ごとに繰り上げると、同じ商品の次の行が繰り上げ後の数から
    # 引かれてしまうので、全部処理し終えてからまとめて行う。
    promoted = []
    for p_ in touched:
        if _promote_stage(p_):
            promoted.append({"sku": p_.sku, "name": p_.name, "inbound": p_.inbound})

    if updated:
        _recalc_dependent_set_stock(all_products, sku_stock, updated)

    # 発注ごとに、全部届いたかを見て入荷済みにする
    completed = []
    for oid_, o in orders.items():
        its = db.query(WholesaleOrderItem).filter(WholesaleOrderItem.order_id == oid_).all()
        if its and all((x.received_qty or 0) >= (x.qty or 0) for x in its):
            o.received_at = datetime.now(timezone.utc)
            o.received_mode = data.mode
            completed.append(oid_)
        if data.note:
            o.memo = (chr(10).join(x for x in [(o.memo or ''), data.note] if x)).strip()

    db.commit()

    push = await _push_rms(db, updated) if data.mode == "add_stock" else {"items": 0}

    return {"ok": True, "changed": changed, "unlinked": unlinked,
            "completed_orders": completed, "promoted": promoted,
            "rms_push": push}


@router.post("/orders/{oid:int}/undo-receive")
async def undo_receive(oid: int, db: Session = Depends(get_db)):
    """入荷を取り消す。押し間違えたときのため。

    分納で複数回入荷していても、これまでに受け取った分をまとめて戻す。
    received_qty も0に戻さないと、次に入荷したとき二重に積み上がる。

    単品の在庫を戻すだけでは足りない。入荷したときにセット商品（2本組など）の
    在庫を構成品から計算し直しているので、取り消し側でも計算し直さないと
    セット商品だけ入荷後の多い在庫が残る。実際にこれで在庫が過大なまま
    9商品が残り、あとから手で直す事故になった。楽天へも送り直す。
    """
    from app.api.routes.rakuten import _recalc_dependent_set_stock

    o, items, _ = _load(db, oid)
    received_total = sum(x.received_qty or 0 for x in items)
    if not o.received_at and received_total <= 0:
        raise HTTPException(400, "まだ入荷していません")

    was_add_stock = o.received_mode == "add_stock"
    prods = _linked_products(db, items)
    reverted = set()
    for x in items:
        p = prods.get(x.item_id)
        q = x.received_qty or 0
        if not p or not q:
            x.received_qty = 0
            continue
        if was_add_stock:
            p.stock = max(0, (p.stock or 0) - q)
            reverted.add(p.sku)
        p.inbound = (p.inbound or 0) + q
        x.received_qty = 0

    if reverted:
        all_products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
        sku_stock = {pp.sku: (pp.stock or 0) for pp in all_products}
        _recalc_dependent_set_stock(all_products, sku_stock, reverted)

    o.received_at = None
    o.received_mode = None
    db.commit()

    push = await _push_rms(db, reverted) if reverted else {"items": 0}

    o, items, s = _load(db, oid)
    return {"ok": True, "order": _order_dict(o, items, s), "rms_push": push}


# ---------- LINEで送る発注 ----------

def build_message(db, o, items):
    """LINEに貼る発注の文面を作る。

    すでに発注済がある商品は「追加300（計900）」と書く。相手が
    前回からの積み上げを把握できるようにするため、今までそう
    書いて送っていた形に合わせている。

    発注済が0の商品は数量だけ書く。

    「計」は発注済1と発注済2の両方を足す。1便目が届く前に3便目を出すと
    発注済2にも数が入っているので、片方だけだと相手に伝える数が足りない。
    """
    prods = _linked_products(db, items)
    lines = ["発注お願いします！", ""]
    for x in items:
        if not x.qty:
            continue
        p = prods.get(x.item_id)
        already = ((p.inbound or 0) + (p.standard_stock or 0)) if p else 0
        # 箱単位でしか頼めない商品は、本数だけだと相手が数え直すことに
        # なるので箱数も書く
        box = _case_text(x.qty, getattr(x, "_case_qty", None))
        tail = f"（{box}）" if box else ""
        if already > 0:
            lines.append(f"・{x.name}追加{x.qty}（計{already + x.qty}）{tail}")
        else:
            lines.append(f"・{x.name}{x.qty}{tail}")
    return "\n".join(lines)


@router.get("/orders/{oid:int}/message")
def get_message(oid: int, db: Session = Depends(get_db)):
    """LINEに貼る文面。送信前はその場で組み立て、送信後は送った文面を返す。

    送ったあとに発注済が変わっても、送った内容は変わってはいけない。
    """
    o, items, s = _load(db, oid)
    text = o.message_text or build_message(db, o, items)
    return {"order": _order_dict(o, items, s), "text": text}


class MarkSentIn(BaseModel):
    """メールを使わずに発注したことを記録する。"""
    how: Optional[str] = None     # 電話・FAX・先方のサイトなど


@router.post("/orders/{oid:int}/mark-sent")
def mark_sent(oid: int, data: MarkSentIn = None, db: Session = Depends(get_db)):
    """メールを送らずに「発注済」にする。

    メールサーバーが止まっているときや、電話で頼んだときに使う。
    送信が失敗したまま（status=failed）だと発注済に足されないので、
    在庫の提案が「まだ頼んでいない」ことになってしまう。
    押した時点で発注済に足すのは、メールで送ったときと同じ。
    """
    o, items, s = _load(db, oid)
    if o.status == "sent":
        raise HTTPException(400, "この発注はすでに送信済みです")
    if o.canceled_at:
        raise HTTPException(400, "この発注は取り消してあります")

    how = ((data.how if data else "") or "").strip()[:60] or "メール以外で直接"
    changed = _apply_inbound(db, o, items)
    o.status = "sent"
    o.sent_at = datetime.now(timezone.utc)
    o.sent_to = how
    o.error = None
    note = f"メールを送らずに発注済にしました（{how}）"
    o.memo = ((o.memo or "") + "\n" + note).strip()
    db.commit()

    o, items, s = _load(db, oid)
    return {"ok": True, "order": _order_dict(o, items, s),
            "inbound_changed": changed}


class ConfirmIn(BaseModel):
    """LINEで送ったことを記録する。文面は画面で直せるので受け取る。"""
    text: Optional[str] = None


@router.post("/orders/{oid:int}/confirm")
def confirm_order(oid: int, data: ConfirmIn, db: Session = Depends(get_db)):
    """LINEで送ったあとに押す。発注済へ反映し、送信済みにする。

    メールと違い実際に送るのは人なので、送ったかどうかはここで
    教えてもらう。押した時点で発注済に足す。
    """
    o, items, s = _load(db, oid)
    if o.status == "sent":
        raise HTTPException(400, "この発注はすでに送信済みです")

    # 文面は発注済を足す前に確定させる。先に足すと「計」がずれる
    o.message_text = data.text or build_message(db, o, items)
    changed = _apply_inbound(db, o, items)

    o.status = "sent"
    o.sent_at = datetime.now(timezone.utc)
    o.sent_to = "LINE"
    db.commit()

    o, items, s = _load(db, oid)
    return {"ok": True, "order": _order_dict(o, items, s),
            "inbound_changed": changed}



class ImportFromRakutenIn(BaseModel):
    supplier_id: int
    rakuten_supplier: str            # 楽天マスタの仕入先名
    skip_sets: bool = True           # セット商品を除くか


@router.post("/items/import-from-rakuten")
def import_from_rakuten(data: ImportFromRakutenIn, db: Session = Depends(get_db)):
    """楽天マスタから、その仕入先の商品を卸商品として取り込む。

    セット商品は既定で除く。発注するのは単品で、セットはそこから
    組むものなので、発注画面に出ると邪魔になる。
    """
    sup = (db.query(WholesaleSupplier)
           .filter(WholesaleSupplier.id == data.supplier_id).first())
    if not sup:
        raise HTTPException(404, "取引先が見つかりません")

    q = db.query(RakutenProduct).filter(
        RakutenProduct.supplier == data.rakuten_supplier,
        RakutenProduct.is_active == True)
    prods = q.all()

    have = {i.rakuten_product_id for i in
            db.query(WholesaleItem)
            .filter(WholesaleItem.supplier_id == data.supplier_id).all()
            if i.rakuten_product_id}

    added = skipped_set = 0
    for n, p in enumerate(sorted(prods, key=lambda x: str(x.sku))):
        if data.skip_sets and p.set_components and p.set_components not in ("[]", "null"):
            skipped_set += 1
            continue
        if p.id in have:
            continue
        db.add(WholesaleItem(
            supplier_id=data.supplier_id, rakuten_product_id=p.id,
            name=p.name, unit_price=0, sort_order=n, is_active=True))
        added += 1
    db.commit()
    return {"added": added, "skipped_sets": skipped_set,
            "total": db.query(WholesaleItem)
                     .filter(WholesaleItem.supplier_id == data.supplier_id).count()}


# ---------- 発注データと商品マスタのズレを直す ----------
#
# 入荷を「在庫・損益」の入荷ボタンで処理すると、商品マスタの発注済は減るが
# 卸の発注データの受領数が更新されない。そのぶん発注データだけが残り、
# 入荷待ち一覧の「残り」が実際より多く出る。
#
# 正しいのは商品マスタの発注済（発注数の計算も在庫日数もこれを見る）。
# 発注データ側を、古い発注から順に受領済みにして合わせる。
# 商品マスタには触らない（触ると本当に残っている分まで消えてしまう）。

class ReconcileIn(BaseModel):
    supplier_id: Optional[int] = None
    dry_run: bool = True


@router.post("/reconcile")
def reconcile(data: ReconcileIn, db: Session = Depends(get_db)):
    """卸の発注データを、商品マスタの発注済に合わせる。

    dry_run=True なら何も変えずに、何がどう変わるかだけ返す。
    """
    q = (db.query(WholesaleOrderItem, WholesaleOrder)
         .join(WholesaleOrder, WholesaleOrderItem.order_id == WholesaleOrder.id)
         .filter(WholesaleOrder.received_at.is_(None))
         .filter(WholesaleOrder.canceled_at.is_(None))
         .filter(WholesaleOrder.status == "sent"))
    if data.supplier_id:
        q = q.filter(WholesaleOrder.supplier_id == data.supplier_id)
    rows = q.order_by(WholesaleOrder.order_date.asc(),
                      WholesaleOrder.id.asc(),
                      WholesaleOrderItem.id.asc()).all()

    # 商品ごとにまとめる。紐づいていない明細は比べようがないので触らない
    by_item: dict = {}
    for x, o in rows:
        remaining = max(0, (x.qty or 0) - (x.received_qty or 0))
        if remaining <= 0 or not x.item_id:
            continue
        by_item.setdefault(x.item_id, []).append((x, o, remaining))

    witems = {w.id: w for w in db.query(WholesaleItem)
              .filter(WholesaleItem.id.in_(by_item.keys())).all()} if by_item else {}
    pids = {w.rakuten_product_id for w in witems.values() if w.rakuten_product_id}
    prods = {p_.id: p_ for p_ in db.query(RakutenProduct)
             .filter(RakutenProduct.id.in_(pids)).all()} if pids else {}

    plan = []
    for item_id, group in by_item.items():
        w = witems.get(item_id)
        p = prods.get(w.rakuten_product_id) if w and w.rakuten_product_id else None
        if not p:
            continue                      # 楽天マスタに紐づいていない商品は対象外
        order_remaining = sum(g[2] for g in group)
        master = (p.inbound or 0) + (p.standard_stock or 0)
        excess = order_remaining - master
        if excess <= 0:
            continue
        marks = []
        left = excess
        for x, o, remaining in group:     # 古い発注から順に消し込む
            if left <= 0:
                break
            take = min(left, remaining)
            left -= take
            marks.append({"row_id": x.id, "order_id": o.id,
                          "order_date": o.order_date, "qty": take})
            if not data.dry_run:
                x.received_qty = (x.received_qty or 0) + take
        plan.append({
            "item_id": item_id, "sku": p.sku, "name": p.name or w.name,
            "order_remaining": order_remaining, "master": master,
            "fixed": excess - max(0, left), "marks": marks,
        })

    if not data.dry_run:
        from sqlalchemy import func as sqlfunc
        # 全部届いた発注は「入荷済」にする。残っている発注と混ざらないように
        oids = {m["order_id"] for pl in plan for m in pl["marks"]}
        for oid_ in oids:
            o = db.query(WholesaleOrder).filter(WholesaleOrder.id == oid_).first()
            if not o or o.received_at:
                continue
            left_ = (db.query(sqlfunc.sum(WholesaleOrderItem.qty
                                          - WholesaleOrderItem.received_qty))
                     .filter(WholesaleOrderItem.order_id == oid_).scalar() or 0)
            if left_ <= 0:
                o.received_at = datetime.now(timezone.utc)
                o.received_mode = "reconcile"
        db.commit()

    return {"dry_run": data.dry_run, "items": plan,
            "total_fixed": sum(p_["fixed"] for p_ in plan)}


# ---------- 入荷履歴（メーカー品の仕入） ----------
#
# 月次管理表はここを仕入として読む。発注日でも支払日でもなく、
# 届いた日で計上するため。


@router.post("/receipts/backfill")
def receipts_backfill(db: Session = Depends(get_db)):
    """すでにある発注から入荷履歴を作る。何度やっても増えない。

    分納の各回の日付は、在庫を動かしたときの記録（在庫反映履歴）に
    残っている。発注ID・SKU・数量・日時が揃っているので、そこから
    1回ぶんずつ復元する。
    履歴に残っていない分（在庫と結び付いていない商品など）は、
    全部届いていればその入荷日、途中なら空で作る。
    """
    sup = {s_.id: s_.name for s_ in db.query(WholesaleSupplier).all()}
    done = {r.order_item_id for r in db.query(WholesaleReceipt.order_item_id).all()}
    orders = {o.id: o for o in db.query(WholesaleOrder).all()}
    witems = {w.id: w for w in db.query(WholesaleItem).all()}
    skus = {p_.id: p_.sku for p_ in db.query(RakutenProduct).all()}

    # (発注ID, SKU) → [[日付, 残り数], ...] 古い順。
    # 記録はUTCなので、日本時間に直してから日付にする。夜の入荷が
    # 前日に寄って、月をまたぐとずれるため
    logs: dict = {}
    for lg in (db.query(InventoryReflectionLog)
               .filter(InventoryReflectionLog.source == "wholesale_receive",
                       InventoryReflectionLog.source_id.isnot(None))
               .order_by(InventoryReflectionLog.created_at.asc()).all()):
        if (lg.received_qty or 0) <= 0 or not lg.created_at:
            continue
        jst = lg.created_at + timedelta(hours=9)
        logs.setdefault((lg.source_id, lg.sku), []).append(
            [jst.date().isoformat(), int(lg.received_qty or 0)])

    # 下書きと取消した発注は数えない。送っていない＝頼んでいない、
    # 取りやめた＝届かないので、どちらも仕入にならない。
    # 入荷待ち一覧でも同じように除いている。先に作ってしまった行も消す
    draft_ids = [o.id for o in orders.values()
                 if (o.status or "") != "sent" or o.canceled_at]
    removed = 0
    if draft_ids:
        removed = (db.query(WholesaleReceipt)
                   .filter(WholesaleReceipt.order_id.in_(draft_ids)).delete(
                       synchronize_session=False))
        done = {r.order_item_id for r in db.query(WholesaleReceipt.order_item_id).all()}

    added = dated = undated = 0
    for x in db.query(WholesaleOrderItem).all():
        if x.id in done or (x.received_qty or 0) <= 0:
            continue
        o = orders.get(x.order_id)
        if not o or (o.status or "") != "sent" or o.canceled_at:
            continue
        name = sup.get(o.supplier_id)
        w = witems.get(x.item_id)
        sku = skus.get(w.rakuten_product_id) if w else None
        left = int(x.received_qty or 0)
        for ent in logs.get((o.id, sku), []):
            if left <= 0:
                break
            q = min(left, ent[1])
            if q <= 0:
                continue
            _log_receipt(db, o, x, q, when=ent[0], supplier_name=name,
                         source="backfill")
            ent[1] -= q
            left -= q
            added += 1
            dated += 1
        if left > 0:
            when = o.received_at.date().isoformat() if o.received_at else None
            _log_receipt(db, o, x, left, when=when, supplier_name=name,
                         source="backfill")
            added += 1
            if when:
                dated += 1
            else:
                undated += 1
    db.commit()
    return {"ok": True, "added": added, "dated": dated, "undated": undated,
            # 下書きの発注から作ってしまっていた行（頼んでいないので仕入ではない）
            "removed_draft": removed}


@router.get("/receipts/monthly")
def receipts_monthly(db: Session = Depends(get_db)):
    """月ごとのメーカー品の仕入（税抜）。日付の無い行は別に数える。"""
    by: dict = {}
    undated = {"count": 0, "amount": 0.0}
    for r in db.query(WholesaleReceipt).all():
        if not r.ym:
            undated["count"] += 1
            undated["amount"] += r.amount or 0
            continue
        m = by.setdefault(r.ym, {"ym": r.ym, "amount": 0.0, "qty": 0,
                                 "count": 0, "suppliers": {}})
        m["amount"] += r.amount or 0
        m["qty"] += r.qty or 0
        m["count"] += 1
        name = r.supplier_name or "（取引先不明）"
        m["suppliers"][name] = round(m["suppliers"].get(name, 0) + (r.amount or 0), 2)
    for m in by.values():
        m["amount"] = round(m["amount"], 2)
    return {
        "months": [by[k] for k in sorted(by, reverse=True)],
        # ここが0でないと、その分だけ月次の仕入が足りていない
        "undated": {"count": undated["count"], "amount": round(undated["amount"], 2)},
    }


@router.get("/receipts")
def list_receipts(ym: Optional[str] = None, undated: bool = False,
                  limit: int = 500, db: Session = Depends(get_db)):
    """入荷履歴。undated=true で、届いた日が入っていない行だけ。"""
    q = db.query(WholesaleReceipt)
    if undated:
        q = q.filter(WholesaleReceipt.received_date.is_(None))
    elif ym:
        q = q.filter(WholesaleReceipt.ym == ym)
    rows = (q.order_by(WholesaleReceipt.received_date.desc(),
                       WholesaleReceipt.id.desc())
            .limit(max(1, min(limit, 2000))).all())
    orders = {o.id: o for o in db.query(WholesaleOrder)
              .filter(WholesaleOrder.id.in_({r.order_id for r in rows if r.order_id})).all()}
    hidden = 0
    if undated:
        # 銀行の出金で仕入を合わせ済みの取引先・月は、入荷日が無くても
        # 月次の仕入は足りている（支払った額で計上している）。直す必要が
        # 無いものを出し続けると、本当に直すべき行が埋もれるので外す
        from app.services import bank_reconcile as br
        try:
            months = br.covered_months(db)
        except Exception:
            months = set()
        keep = []
        for r in rows:
            o = orders.get(r.order_id)
            if _bank_settled(months, r.supplier_name or "", (o.order_date if o else "") or ""):
                hidden += 1
                continue
            keep.append(r)
        rows = keep
    return {"items": [{
        "id": r.id, "order_id": r.order_id,
        "order_date": (orders.get(r.order_id).order_date if orders.get(r.order_id) else ""),
        "supplier_name": r.supplier_name or "",
        "received_date": r.received_date or "",
        "item_code": r.item_code or "", "name": r.name or "",
        "qty": r.qty or 0, "unit_price": r.unit_price or 0,
        "amount": round(r.amount or 0, 2), "source": r.source or "",
    } for r in rows], "hidden_bank_settled": hidden}


def _bank_settled(months: set, supplier: str, order_date: str) -> bool:
    """その取引先のその月の仕入が、銀行の出金で確定しているか。"""
    from app.services import bank_reconcile as br
    if supplier not in br.PAY_TERMS or len(order_date) < 7:
        return False
    ym = order_date[:7]
    # 発注した月か、その翌月（月末の発注は翌月に届く）が明細でそろっていれば確定
    y, m = int(ym[:4]), int(ym[5:7])
    nxt = f"{y + 1}-01" if m == 12 else f"{y}-{m + 1:02d}"
    return ym in months and nxt in months


class ReceiptDateIn(BaseModel):
    received_date: str


@router.put("/receipts/{rid:int}")
def set_receipt_date(rid: int, data: ReceiptDateIn, db: Session = Depends(get_db)):
    """届いた日を入れる・直す。仕入の計上月が変わる。"""
    r = db.query(WholesaleReceipt).filter(WholesaleReceipt.id == rid).first()
    if not r:
        raise HTTPException(404, "入荷の行が見つかりません")
    d = (data.received_date or "").strip()[:10]
    try:
        date.fromisoformat(d)
    except ValueError:
        raise HTTPException(400, "日付は YYYY-MM-DD で入れてください")
    r.received_date = d
    r.ym = d[:7]
    db.commit()
    return {"ok": True, "id": r.id, "received_date": r.received_date, "ym": r.ym}
