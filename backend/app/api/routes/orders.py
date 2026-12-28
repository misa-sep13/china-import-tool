from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from typing import List, Optional
from pydantic import BaseModel
from datetime import date, datetime
import io
import json
import uuid
import time
import threading
from app.core.database import get_db, SessionLocal
from app.models.product import Product
from app.models.settings import OrderSettings
from app.models.order_history import OrderHistory
from app.services.calc import CalcSettings, calc_order_qty, growth_rate_pct
from app.services import order_switch
from app.services.excel_export import build_taotaro_excel
from app.services import accessories
from app.services.activity_log import get_actor

router = APIRouter(prefix="/orders", tags=["orders"])


def _not_shipped():
    """発注済みとして数えるべき行の条件。

    FBAへ納品済み(status='shipped')の発注は、その分がSP-APIの在庫側に
    現れるため、発注済みとしても数えると二重計上になり在庫過多と判定されて
    発注が漏れる。status未設定(NULL)の古いデータは未納品として扱う。"""
    return (OrderHistory.status == None) | (OrderHistory.status != "shipped")  # noqa: E711


# バックグラウンドジョブ管理（メモリ内）
_jobs: dict = {}
_jobs_lock = threading.Lock()


def _plan_leads(db):
    """船便・航空便の振り分けに使う設定と日数。FBA納品プランと同じものを見る。"""
    from app.api.routes.fba_plan import _build_settings as _plan_settings
    plan = _plan_settings(db.query(OrderSettings).first())
    sea_lead = (plan["lt_order_to_warehouse"] + plan["lt_shipping_request"]
                + plan["lt_sea_to_fba"])
    air_lead = (plan["lt_order_to_warehouse"] + plan["lt_shipping_request"]
                + plan["lt_air_to_fba"])
    return plan, sea_lead, air_lead


def _shipping_split(plan, sea_lead, daily, stock, order_sets, set_size):
    """船便と航空便に振り分ける。

      ・日販が「保留判断」を下回る            → 送らない
      ・パイプライン残日数が「航空便判断」以下 → 航空便を使う
      ・それ以外                              → すべて船便

    航空便に回すのは「船便が届くまでに足りない分」だけで、残りは船便。
    1商品を2便に分けられる。返すのは画面と同じ販売単位（セット数）。
    """
    unit = max(1, set_size or 1)
    pipeline_days = int(stock / daily) if daily > 0 else 9999
    if daily < plan["hold_daily_threshold"]:
        return "hold", 0, pipeline_days
    if pipeline_days > plan["air_threshold_days"]:
        return "sea", 0, pipeline_days
    shortage = round(daily * sea_lead - stock)
    air_pieces = min(max(0, order_sets * unit), max(0, shortage))
    air_sets = -(-air_pieces // unit) if air_pieces > 0 else 0
    air_sets = min(air_sets, max(0, order_sets))
    return ("air" if air_sets > 0 else "sea"), air_sets, pipeline_days


def _prune_jobs():
    """古い・完了済みのジョブをメモリから掃除する。
    ジョブは結果（全商品リスト）を保持したまま_jobsに残り続けるため、
    定期取得(cron)やユーザー操作のたびに溜まってメモリリークになる。
    フェッチは長くても数分で終わるので、20分より古いものと、上限30件を超えた古い分を削除する。"""
    now = time.time()
    with _jobs_lock:
        for jid in [j for j, v in _jobs.items() if now - v.get("started_at", now) > 1200]:
            _jobs.pop(jid, None)
        if len(_jobs) > 30:
            for jid, _ in sorted(_jobs.items(), key=lambda kv: kv[1].get("started_at", 0))[:-30]:
                _jobs.pop(jid, None)

class OrderItem(BaseModel):
    product_id: int
    sku: str
    name: str
    asin: str
    fnsku: str
    buy_url: str
    photo_url: str
    color: str
    size: str
    spec: str = ""
    customer_memo: str = ""
    price: float
    repack: str
    note: str
    amazon_url: str
    set_size: int
    available: int
    inbound: int
    sales_7: float
    sales_15: float
    sales_30: float
    sales_60: float
    days_left: int
    daily: float
    stock: int
    recommended_qty: int
    qty: int  # 最終発注数（ユーザーが調整可能）
    # 'air' なら備考に「航空便予定」が入る。1商品を2便に分けるときは、
    # 画面側で航空便ぶんと船便ぶんの2行にして送る
    shipping: str = ""


class ExportRequest(BaseModel):
    items: List[OrderItem]


class OrderRecordItem(BaseModel):
    """発注ボタン用：発注履歴に記録する最小限の項目"""
    sku: str
    name: str = ""
    color: str = ""
    size: str = ""
    qty: int
    price: float = 0
    buy_url: str = ""
    photo_url: str = ""
    asin: str = ""
    fnsku: str = ""
    note: str = ""


class OrderRecordRequest(BaseModel):
    items: List[OrderRecordItem]


def _run_preview_job(job_id: str):
    """バックグラウンドでSP-APIデータを取得して推奨発注数を計算"""
    with _jobs_lock:
        _jobs[job_id] = {"status": "running", "result": None, "error": None, "started_at": time.time()}

    db = SessionLocal()
    try:
        products = db.query(Product).filter(
            Product.is_active == True,
            Product.is_component != True,   # noqa: E712
        ).all()
        if not products:
            with _jobs_lock:
                _jobs[job_id]["status"] = "done"
                _jobs[job_id]["result"] = []
            return

        settings_row = db.query(OrderSettings).first()
        s = _build_calc_settings(settings_row)
        ctx = order_switch.context(db, settings_row, s)

        from app.core.config import settings as app_settings
        if app_settings.SP_API_REFRESH_TOKEN:
            from app.services.amazon_api import fetch_inventory, fetch_all_sales
            from concurrent.futures import ThreadPoolExecutor
            asin_list = [p.asin for p in products if p.asin]
            with ThreadPoolExecutor(max_workers=2) as ex:
                f_inv   = ex.submit(fetch_inventory)
                f_sales = ex.submit(fetch_all_sales, asin_list, getattr(settings_row, 'order_qty_cap', 0) or 0)
            inventory = f_inv.result()
            sales_7, sales_15, sales_30, sales_60, sales_90 = f_sales.result()
        else:
            inventory = {}
            sales_7 = sales_15 = sales_30 = sales_60 = sales_90 = {}

        from sqlalchemy import func as sqlfunc
        ordered_qty_by_sku = dict(
            db.query(OrderHistory.sku, sqlfunc.sum(OrderHistory.qty))
            .filter(OrderHistory.is_deleted == False)
            .filter(_not_shipped())
            .group_by(OrderHistory.sku)
            .all()
        )

        # 船便・航空便の振り分けに使う日数。FBA納品プランと同じ設定を見る
        plan, sea_lead, air_lead = _plan_leads(db)

        result = []
        for p in products:
            inv = inventory.get(p.fnsku, {})
            available   = inv.get("available", 0)
            inbound     = inv.get("inbound", 0)
            # FC間移動中は「まだ売れない在庫」ではなくFBA在庫なので販売可能側に足す
            available  += inv.get("transshipment", 0)
            processing  = inv.get("processing", 0)
            ordered     = ordered_qty_by_sku.get(p.sku, 0)
            s7  = sales_7.get(p.asin, 0)
            s15 = sales_15.get(p.asin, 0)
            s30 = sales_30.get(p.asin, 0)
            s60 = sales_60.get(p.asin, 0)
            s90 = sales_90.get(p.asin, 0)

            # 発注数は設定で選んだ計算（日別実績／前の加重平均）で出す
            calc = order_switch.compute(
                ctx, db, p, available, inbound + ordered, processing,
                p.extra_stock or 0, s7, s15, s30, s60, s90, s)
            daily = calc.daily
            stock = available + inbound + ordered + processing + (p.extra_stock or 0)
            ship_method, air_sets, pipeline_days = _shipping_split(
                plan, sea_lead, daily, stock, max(0, calc.qty), p.set_size)

            result.append({
                "product_id": p.id,
                "sku": p.sku or "",
                "name": p.name or "",
                "asin": p.asin or "",
                "fnsku": p.fnsku or "",
                "buy_url": p.buy_url or "",
                "photo_url": p.photo_url or "",
                "color": p.color or "",
                "size": p.size or "",
                "spec": p.spec or "",
                "customer_memo": p.customer_memo or "",
                "price": p.price or 0,
                "repack": p.repack or "",
                "note": p.note or "",
                "category": p.category or "標準",
                "amazon_url": p.amazon_url or (f"https://www.amazon.co.jp/dp/{p.asin}" if p.asin else ""),
                "set_size": p.set_size or 1,
                "available": available,
                "inbound": inbound,
                # セラーセントラルの「入出荷作業中」は庫内作業＋出荷準備中の合計
                "processing": processing + inv.get("pending_order", 0),
                "ordered": ordered,
                "sales_7": s7,
                "sales_15": s15,
                "sales_30": s30,
                "sales_60": s60,
                "sales_90": s90,
                "days_left": calc.days_left,
                "daily": calc.daily,
                "stock": calc.stock,
                # 今後発注しない商品は推奨に出さない
                "recommended_qty": 0 if getattr(p, "discontinued", False) else calc.qty,
                "qty": 0 if getattr(p, "discontinued", False) else calc.qty,
                "needs_order": calc.qty > 0 and not getattr(p, "discontinued", False),
                "growth_rate": growth_rate_pct(s7, s15, s90),
                # 仕入先の最小ロット（個）。同じ仕入れ先ページの✔の合計で比べる
                "order_lot": getattr(p, "order_lot", None) or None,
                "order_lot_each": bool(getattr(p, "order_lot_each", False)),
                # 船便・航空便の振り分け（全在庫リストと同じ）
                "ship_method": ship_method,
                "air_qty": air_sets,
                "pipeline_days": pipeline_days,
                "sea_lead_days": sea_lead,
                "air_lead_days": air_lead,
                "air_threshold_days": plan["air_threshold_days"],
            })

        # 自動の✔と、外した理由（赤字・今後✔しない）
        from app.services.order_check import annotate
        result = annotate(db, result)

        with _jobs_lock:
            _jobs[job_id]["status"] = "done"
            _jobs[job_id]["result"] = result

    except Exception as e:
        with _jobs_lock:
            _jobs[job_id]["status"] = "error"
            _jobs[job_id]["error"] = str(e)
    finally:
        db.close()


def _run_stock_job(job_id: str):
    """全在庫一覧用バックグラウンドジョブ（推奨発注数マイナス含む全商品）"""
    with _jobs_lock:
        _jobs[job_id] = {"status": "running", "result": None, "error": None, "started_at": time.time()}

    db = SessionLocal()
    try:
        products = db.query(Product).filter(
            Product.is_active == True,
            Product.is_component != True,   # noqa: E712
        ).all()
        if not products:
            with _jobs_lock:
                _jobs[job_id]["status"] = "done"
                _jobs[job_id]["result"] = []
            return

        settings_row = db.query(OrderSettings).first()
        s = _build_calc_settings(settings_row)
        ctx = order_switch.context(db, settings_row, s)

        from app.core.config import settings as app_settings
        if app_settings.SP_API_REFRESH_TOKEN:
            from app.services.amazon_api import fetch_inventory, fetch_all_sales
            from concurrent.futures import ThreadPoolExecutor
            asin_list = [p.asin for p in products if p.asin]
            from app.services.amazon_api import fetch_catalog_info
            with ThreadPoolExecutor(max_workers=3) as ex:
                f_inv   = ex.submit(fetch_inventory)
                f_sales = ex.submit(fetch_all_sales, asin_list, getattr(settings_row, 'order_qty_cap', 0) or 0)
                # 写真はAmazonの商品画像を使う。マスタの写真は空だったり、
                # 1688の画像で他のサイトからは表示できなかったりする（1日キャッシュ）
                f_cat   = ex.submit(fetch_catalog_info, asin_list)
            inventory = f_inv.result()
            sales_7, sales_15, sales_30, sales_60, sales_90 = f_sales.result()
            try:
                catalog = f_cat.result() or {}
            except Exception:
                catalog = {}
        else:
            inventory = {}
            catalog = {}
            sales_7 = sales_15 = sales_30 = sales_60 = sales_90 = {}

        from sqlalchemy import func as sqlfunc
        ordered_qty_by_sku = dict(
            db.query(OrderHistory.sku, sqlfunc.sum(OrderHistory.qty))
            .filter(OrderHistory.is_deleted == False)
            .filter(_not_shipped())
            .group_by(OrderHistory.sku)
            .all()
        )

        plan, sea_lead, air_lead = _plan_leads(db)

        result = []
        for p in products:
            inv = inventory.get(p.fnsku, {})
            available  = inv.get("available", 0)
            inbound    = inv.get("inbound", 0)
            available += inv.get("transshipment", 0)
            processing = inv.get("processing", 0)
            ordered    = ordered_qty_by_sku.get(p.sku, 0)
            s7  = sales_7.get(p.asin, 0)
            s15 = sales_15.get(p.asin, 0)
            s30 = sales_30.get(p.asin, 0)
            s60 = sales_60.get(p.asin, 0)
            s90 = sales_90.get(p.asin, 0)

            # 発注数は設定で選んだ計算（日別実績／前の加重平均）で出す
            calc = order_switch.compute(
                ctx, db, p, available, inbound + ordered, processing,
                p.extra_stock or 0, s7, s15, s30, s60, s90, s)

            # 全商品を表示。在庫充足の場合はneeded_piecesをマイナスで計算
            daily = calc.daily
            stock = available + inbound + ordered + processing + (p.extra_stock or 0)
            ship_method, air_sets, pipeline_days = _shipping_split(
                plan, sea_lead, daily, stock, max(0, calc.qty), p.set_size)
            needed_pieces = calc.need_signed
            # 今後発注しない商品は、推奨を出さない（売り切ったら終わり）
            disc = bool(getattr(p, "discontinued", False))
            rec_qty = 0 if disc else calc.qty
            if disc and needed_pieces > 0:
                needed_pieces = 0
            # 1個あたりの利益。fba_fee は販売手数料＋FBA手数料の合計
            sp = p.selling_price or 0
            cost = p.cost_jpy
            fee = p.fba_fee
            profit = (round(sp - cost - fee) if (sp and cost is not None
                                                 and fee is not None) else None)
            margin = round(profit / sp * 100, 1) if (profit is not None and sp) else None
            try:
                comps = json.loads(p.purchase_components or "[]") or []
            except Exception:
                comps = []

            result.append({
                "product_id": p.id,
                "sku": p.sku or "",
                "name": p.name or "",
                "asin": p.asin or "",
                "fnsku": p.fnsku or "",
                "buy_url": p.buy_url or "",
                "photo_url": ((catalog.get(p.asin) or {}).get("image_url")
                              or p.photo_url or ""),
                "color": p.color or "",
                "size": p.size or "",
                "spec": p.spec or "",
                "customer_memo": p.customer_memo or "",
                "price": p.price or 0,
                "repack": p.repack or "",
                "note": p.note or "",
                "category": p.category or "標準",
                "amazon_url": p.amazon_url or (f"https://www.amazon.co.jp/dp/{p.asin}" if p.asin else ""),
                "set_size": p.set_size or 1,
                "available": available,
                "inbound": inbound,
                # セラーセントラルの「入出荷作業中」は庫内作業＋出荷準備中の合計
                "processing": processing + inv.get("pending_order", 0),
                "ordered": ordered,
                "sales_7": s7,
                "sales_15": s15,
                "sales_30": s30,
                "sales_60": s60,
                "sales_90": s90,
                "days_left": calc.days_left,
                "daily": round(daily, 2),
                "stock": stock,
                "recommended_qty": rec_qty,
                "recommended_pieces": needed_pieces,
                "qty": max(0, rec_qty),
                "selling_price": sp or None,
                "cost_jpy": cost,
                "fba_fee": fee,
                "profit": profit,
                "margin": margin,
                "components": len(comps) if isinstance(comps, list) else 0,
                "discontinued": disc,
                "order_lot": getattr(p, "order_lot", None) or None,
                "order_lot_each": bool(getattr(p, "order_lot_each", False)),
                # 販売可能だけで何日もつか（輸送中・発注済を除く）
                "fba_days": (int(available / daily) if daily > 0 else None),
                # 船便・航空便の振り分け
                "ship_method": ship_method,
                "air_qty": air_sets,
                "pipeline_days": pipeline_days,
                "sea_lead_days": sea_lead,
                "air_lead_days": air_lead,
                "air_threshold_days": plan["air_threshold_days"],
            })

        _save_snapshot(db, "amazon_stock", result)
        with _jobs_lock:
            _jobs[job_id]["status"] = "done"
            _jobs[job_id]["result"] = result

    except Exception as e:
        with _jobs_lock:
            _jobs[job_id]["status"] = "error"
            _jobs[job_id]["error"] = str(e)
    finally:
        db.close()


def _save_snapshot(db, key: str, result) -> None:
    """最後に取れた結果をDBに残す。次に開いたとき待たずに出すため。"""
    from datetime import datetime, timezone
    from app.models.page_snapshot import PageSnapshot
    try:
        row = db.get(PageSnapshot, key)
        if row is None:
            row = PageSnapshot(key=key)
            db.add(row)
        row.data = json.dumps(result, ensure_ascii=False, default=str)
        row.fetched_at = datetime.now(timezone.utc)
        db.commit()
    except Exception:
        db.rollback()


@router.get("/stock/snapshot")
def stock_snapshot(db: Session = Depends(get_db)):
    """最後に取れた全在庫一覧をすぐ返す。無ければ items は null。"""
    from app.models.page_snapshot import PageSnapshot
    row = db.get(PageSnapshot, "amazon_stock")
    if not row or not row.data:
        return {"items": None, "fetched_at": None}
    return {"items": json.loads(row.data),
            "fetched_at": row.fetched_at.isoformat() if row.fetched_at else None}


@router.post("/stock/start")
def start_stock(background_tasks: BackgroundTasks, force: bool = False):
    """全在庫一覧取得をバックグラウンドで開始"""
    _prune_jobs()
    if force:
        from app.services.amazon_api import _cache
        _cache.clear()
    job_id = str(uuid.uuid4())
    background_tasks.add_task(_run_stock_job, job_id)
    return {"job_id": job_id}


@router.post("/preview/start")
def start_preview(background_tasks: BackgroundTasks, force: bool = False):
    """SP-APIデータ取得をバックグラウンドで開始し、job_idを返す。force=TrueでキャッシュをクリアしてからAPIを叩く"""
    _prune_jobs()
    if force:
        from app.services.amazon_api import _cache
        _cache.clear()
    job_id = str(uuid.uuid4())
    background_tasks.add_task(_run_preview_job, job_id)
    return {"job_id": job_id}


@router.get("/preview/status/{job_id}")
def get_preview_status(job_id: str):
    """ジョブの状態と結果を返す"""
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="ジョブが見つかりません")
    return {
        "status": job["status"],   # "running" | "done" | "error"
        "result": job["result"],
        "error": job["error"],
        "elapsed": round(time.time() - job["started_at"], 1),
    }


class NoAutoCheckReq(BaseModel):
    value: bool


@router.patch("/no-auto-check/{product_id}")
def set_no_auto_check(product_id: int, req: NoAutoCheckReq, db: Session = Depends(get_db)):
    """「今後✔しない」を付ける・外す。発注数はそのまま出し、自動の✔だけ付けない。"""
    p = db.get(Product, product_id)
    if not p:
        raise HTTPException(status_code=404, detail="商品が見つかりません")
    p.no_auto_check = bool(req.value)
    db.commit()
    return {"product_id": product_id, "no_auto_check": p.no_auto_check}


@router.get("/preview")
def preview_orders(db: Session = Depends(get_db)):
    """後方互換：同期でSP-APIデータ取得（キャッシュ済みなら高速）"""
    products = db.query(Product).filter(
        Product.is_active == True,
        Product.is_component != True,   # noqa: E712
    ).all()
    if not products:
        return []

    settings_row = db.query(OrderSettings).first()
    s = _build_calc_settings(settings_row)
    ctx = order_switch.context(db, settings_row, s)

    from app.core.config import settings as app_settings
    if app_settings.SP_API_REFRESH_TOKEN:
        from app.services.amazon_api import fetch_inventory, fetch_all_sales
        from concurrent.futures import ThreadPoolExecutor
        asin_list = [p.asin for p in products if p.asin]
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_inv   = ex.submit(fetch_inventory)
            f_sales = ex.submit(fetch_all_sales, asin_list, getattr(settings_row, 'order_qty_cap', 0) or 0)
        inventory = f_inv.result()
        sales_7, sales_15, sales_30, sales_60, sales_90 = f_sales.result()
    else:
        inventory = {}
        sales_7 = sales_15 = sales_30 = sales_60 = sales_90 = {}

    from sqlalchemy import func as sqlfunc
    ordered_qty_by_sku = dict(
        db.query(OrderHistory.sku, sqlfunc.sum(OrderHistory.qty))
        .filter(OrderHistory.is_deleted == False)
        .filter(_not_shipped())
        .group_by(OrderHistory.sku)
        .all()
    )

    result = []
    for p in products:
        inv = inventory.get(p.fnsku, {})
        available   = inv.get("available", 0)
        inbound     = inv.get("inbound", 0)
        available  += inv.get("transshipment", 0)
        processing  = inv.get("processing", 0)
        ordered     = ordered_qty_by_sku.get(p.sku, 0)
        s7  = sales_7.get(p.asin, 0)
        s15 = sales_15.get(p.asin, 0)
        s30 = sales_30.get(p.asin, 0)
        s60 = sales_60.get(p.asin, 0)
        s90 = sales_90.get(p.asin, 0)

        # 発注数は設定で選んだ計算（日別実績／前の加重平均）で出す
        calc = order_switch.compute(
            ctx, db, p, available, inbound + ordered, processing,
            p.extra_stock or 0, s7, s15, s30, s60, s90, s)
        result.append({
            "product_id": p.id,
            "sku": p.sku or "",
            "name": p.name or "",
            "asin": p.asin or "",
            "fnsku": p.fnsku or "",
            "buy_url": p.buy_url or "",
            "photo_url": p.photo_url or "",
            "color": p.color or "",
            "size": p.size or "",
            "spec": p.spec or "",
            "customer_memo": p.customer_memo or "",
            "price": p.price or 0,
            "repack": p.repack or "",
            "note": p.note or "",
            "category": p.category or "標準",
            "amazon_url": p.amazon_url or (f"https://www.amazon.co.jp/dp/{p.asin}" if p.asin else ""),
            "set_size": p.set_size or 1,
            "available": available,
            "inbound": inbound,
            "processing": processing + inv.get("pending_order", 0),
            "ordered": ordered,
            "sales_7": s7,
            "sales_15": s15,
            "sales_30": s30,
            "sales_60": s60,
            "sales_90": s90,
            "days_left": calc.days_left,
            "daily": calc.daily,
            "stock": calc.stock,
            "recommended_qty": calc.qty,
            "qty": calc.qty,
            "needs_order": calc.qty > 0,
            "growth_rate": growth_rate_pct(s7, s15, s90),
        })

    from app.services.order_check import annotate
    return annotate(db, result)


# 付属品（is_component）は発注画面に出さない。
#
# 付属品は本体に数を入れれば _expand_purchase_components が必要数を
# 計算して発注Excelに足す。それとは別に一覧へも行が出ていたため、
# そこに数を入れると自動で付くぶんと合わせて二重に発注されてしまう
# （インコのおもちゃの替えロール a030_2_roll で気づいた）。
# 楽天の発注画面は前から付属品を外してあるので、そちらに合わせる。


def _expand_purchase_components(item: "OrderItem", db: Session) -> list:
    """本体行の下に、発注用付属品(purchase_components)を展開した行を追加する。

    楽天のrakuten.py export と同じロジック。付属品は在庫連動しない
    （FBA在庫の計算には一切関与しない）が、タオタロウへは本体と一緒に
    発注する必要がある行として出力する。
    """
    product = db.query(Product).filter(Product.sku == item.sku).first()
    if not product:
        return []

    try:
        pcomps = json.loads(getattr(product, "purchase_components", None) or "[]")
    except Exception:
        pcomps = []
    if not pcomps:
        return []

    rows = []
    for comp in pcomps:
        comp_sku = comp.get("sku")
        comp_url = comp.get("buy_url", "")
        comp_spec = comp.get("supplier_spec", "") or comp.get("spec", "")
        comp_price = comp.get("price", None)

        if not comp_url or not comp_spec or comp_price is None:
            c = db.query(Product).filter(Product.sku == comp_sku).first() if comp_sku else None
            if c and c.is_component:
                comp_url = comp_url or c.buy_url or ""
                comp_spec = comp_spec or c.spec or ""
                comp_price = comp_price if comp_price is not None else (c.price or 0)
            elif not comp_url:
                continue  # URLも商品マスタも無ければスキップ

        rows.append({
            "sku": comp_sku or "",
            "name": comp.get("name", ""),
            "amazon_url": "",
            "buy_url": comp_url,
            "photo_url": "",
            "color": "",
            "size": "",
            "spec": comp_spec,
            "customer_memo": comp.get("customer_memo", ""),
            # 必要数（本体1つに付ける数）を入数で割って切り上げる
            "qty": accessories.order_qty(item.qty, comp),
            "price": comp_price or 0,
            "repack": "",
            # 画面は楽天と同じ notes で持つ。古いデータの note も拾う
            "note": comp.get("notes") or comp.get("note") or "",
            "set_size": 1,
            "asin": "",
            "fnsku": "",
        })
    return rows


@router.post("/export")
def export_excel(req: ExportRequest, request: Request, db: Session = Depends(get_db)):
    """発注リストをタオタロウ形式のExcelとしてダウンロードし、発注履歴に保存"""
    if not req.items:
        raise HTTPException(status_code=400, detail="発注リストが空です")

    items_data = []
    for item in req.items:
        if item.qty <= 0:
            continue
        # 画面の発注数は販売単位（セット数）。仕入先へ頼むのは個数なので、
        # 入数を掛けて渡す。掛けずに出していたため、2個セットを30と入れても
        # 30個しか発注されず、15セット分しか作れなかった
        unit = item.set_size or 1
        items_data.append({
            "sku": item.sku,
            "name": item.name,
            "amazon_url": item.amazon_url,
            "buy_url": item.buy_url,
            "photo_url": item.photo_url,
            "color": item.color,
            "size": item.size,
            "spec": item.spec,
            "customer_memo": item.customer_memo,
            "qty": item.qty * unit,
            # 発注済は販売単位で持つ。個数で残すと入数のぶん多く見える
            "qty_sets": item.qty,
            "price": item.price,
            "repack": item.repack,
            # 航空便の行だけ備考に印を入れる。現場はこの欄を見て便を分ける
            "note": (("航空便予定 / " + item.note) if item.shipping == "air"
                     and "航空便予定" not in (item.note or "")
                     else item.note),
            "set_size": item.set_size,
            "asin": item.asin,
            "fnsku": item.fnsku,
        })
        # 発注用付属品（在庫連動しない）を追加行として展開する
        items_data.extend(_expand_purchase_components(item, db))

    if not items_data:
        raise HTTPException(status_code=400, detail="発注数が0の商品しかありません")

    for item in items_data:
        db.add(OrderHistory(
            sku=item["sku"],
            name=item["name"],
            color=item["color"],
            size=item["size"],
            qty=item.get("qty_sets", item["qty"]),
            price=item["price"],
            buy_url=item["buy_url"],
            photo_url=item["photo_url"],
            asin=item["asin"],
            fnsku=item["fnsku"],
            note=item["note"],
            placed_via="Excel出力",
            placed_by=get_actor(request),
        ))
    db.commit()

    from datetime import date
    excel_bytes = build_taotaro_excel(items_data)
    filename = f"{date.today().strftime('%Y%m%d')}_order.xlsx"

    return StreamingResponse(
        io.BytesIO(excel_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@router.post("/order")
def record_order(req: OrderRecordRequest, request: Request, db: Session = Depends(get_db)):
    """発注ボタン用：Excelを生成せず、指定商品だけを発注履歴に記録する。
    （Excelダウンロードは全選択分をまとめて記録するのに対し、こちらは押した商品のみ）"""
    recorded = 0
    for item in req.items:
        if item.qty <= 0:
            continue
        db.add(OrderHistory(
            sku=item.sku,
            name=item.name,
            color=item.color,
            size=item.size,
            qty=item.qty,
            price=item.price,
            buy_url=item.buy_url,
            photo_url=item.photo_url,
            asin=item.asin,
            fnsku=item.fnsku,
            note=item.note,
            placed_via="発注ボタン（記録だけ）",
            placed_by=get_actor(request),
        ))
        recorded += 1
    if recorded == 0:
        raise HTTPException(status_code=400, detail="発注数が1以上の商品がありません")
    db.commit()
    return {"recorded": recorded}


@router.get("/history")
def get_order_history(db: Session = Depends(get_db)):
    """発注済みリストを取得（未削除・新しい順）"""
    rows = db.query(OrderHistory).filter(OrderHistory.is_deleted == False).order_by(OrderHistory.ordered_at.desc()).all()
    # 入数を添える。発注数は販売単位、単価は1個あたりなので、
    # 掛け合わせるだけでは金額が入数のぶん少なく出る
    # （2個セットを50セット発注したのに、50個ぶんの金額になっていた）
    sizes = {p.sku: (p.set_size or 1)
             for p in db.query(Product.sku, Product.set_size).all() if p.sku}
    return [
        {
            "id": r.id,
            "set_size": sizes.get(r.sku, 1),
            "ordered_at": r.ordered_at.isoformat() if r.ordered_at else None,
            "sku": r.sku,
            "name": r.name,
            "color": r.color,
            "size": r.size,
            "qty": r.qty,
            "price": r.price,
            "buy_url": r.buy_url,
            "photo_url": r.photo_url,
            "asin": r.asin,
            "fnsku": r.fnsku,
            "note": r.note,
            "status": getattr(r, "status", None) or "ordered",
            "placed_via": r.placed_via or "",
            "placed_by": r.placed_by or "",
        }
        for r in rows
    ]


# 消し込みに使う納品の基準日。これより前の納品は突合しない。
# 過去の発注データと実際の納品数には食い違いがあり（7/02は発注black60/blue40に対し
# 納品black48/blue60）、そこまで遡って自動で辻褄を合わせようとすると誤って
# 消し込んでしまう。運用を始めた2026-07-27の納品以降だけを対象にする。
DELIVERY_MATCH_SINCE = "2026-07-27"


def _drop_same_day_duplicates(shipments: List[dict]) -> List[dict]:
    """同じ日・同じ数量の納品は作り直しとみなして1件に寄せる。

    Send to Amazonでは納品を作り直すと、キャンセルした分とは別に同内容の納品が
    複数できる（2026-07-28にy84_black 70個が WORKING と READY_TO_SHIP で2件）。
    両方数えると実際の倍になるため、受領済みを優先して1件だけ残す。
    """
    best: dict = {}
    for s in shipments:
        key = (s["shipped_at"], s["shipped"])
        cur = best.get(key)
        # 受領済みの実績がある方を残す（同条件なら先勝ち）
        if cur is None or (s.get("received") or 0) > (cur.get("received") or 0):
            best[key] = s
    return list(best.values())


def build_delivery_candidates(db: Session) -> dict:
    """FBAへの実発送実績と突合し、納品済みとみなせる発注の候補を作る。

    根拠は「実際にFBAへ発送した数量」（v0 getShipments の QuantityShipped）。
    納品プランは作り直すと古いものがACTIVEのまま残り実態と合わないため使わない。

    発注日より前の納品は別ロットなので数えない。同じSKUを繰り返し発注・納品して
    いるため、累計で突合すると過去の納品で新しい発注まで消えてしまう。
    """
    from app.core.config import settings as app_settings
    if not app_settings.SP_API_REFRESH_TOKEN:
        return {"candidates": [], "error": "SP-API未設定"}

    from app.services.amazon_api import fetch_inbound_shipments
    try:
        by_sku = fetch_inbound_shipments()
    except Exception as e:
        return {"candidates": [], "error": f"納品実績の取得に失敗しました: {e}"}

    orders = (
        db.query(OrderHistory)
        .filter(OrderHistory.is_deleted == False)
        .filter(_not_shipped())
        .order_by(OrderHistory.ordered_at.asc())  # 古い発注から消し込む（先入先出）
        .all()
    )

    # SKUごとに「割り当て可能な納品」を用意する。1つの納品を複数の発注へ
    # 二重に充当しないよう、割り当てた分を各納品から減らしていく。
    pool: dict = {}
    for sku, rec in by_sku.items():
        rows = [
            dict(s) for s in rec["shipments"]
            if s["shipped_at"] and s["shipped_at"] >= DELIVERY_MATCH_SINCE
        ]
        rows = _drop_same_day_duplicates(rows)
        for r in rows:
            r["left"] = r["shipped"]
        pool[sku] = sorted(rows, key=lambda x: x["shipped_at"])

    assigned_by_order: dict = {}

    def _assign(o, exact_only: bool):
        """発注oに納品を割り当てる。exact_only=Trueなら数量が完全一致する納品のみ。"""
        rows = pool.get(o.sku) or []
        ordered_day = o.ordered_at.date().isoformat() if o.ordered_at else ""
        got = assigned_by_order.setdefault(o.id, [])
        need = (o.qty or 0) - sum(a["qty"] for a in got)
        for s in rows:
            if need <= 0:
                break
            if s["left"] <= 0:
                continue
            # 発注より前に発送されたものは別ロットなので充当しない
            if ordered_day and s["shipped_at"] < ordered_day:
                continue
            if exact_only and s["left"] != need:
                continue
            take = min(s["left"], need)
            s["left"] -= take
            need -= take
            got.append({
                "date": s["shipped_at"],
                "qty": take,
                "shipment_qty": s["shipped"],
                "received": s["received"],
                "status": s["status"],
                "shipment_id": s["shipment_id"],
            })

    # 1周目: 発注数と納品数がぴったり一致するものを先に確定させる。
    # 単純な先入先出だと、7/21発注の70個に対する7/28納品の70個が
    # 先に7/02発注へ吸われてしまい、本来消えるべき発注が消せなくなる。
    for o in orders:
        _assign(o, exact_only=True)
    # 2周目: 残りを古い発注から順に充当する
    for o in orders:
        _assign(o, exact_only=False)

    candidates = []
    for o in orders:
        assigned = assigned_by_order.get(o.id) or []
        if not assigned:
            continue
        covered = sum(a["qty"] for a in assigned)
        candidates.append({
            "id": o.id,
            "sku": o.sku,
            "name": o.name,
            "qty": o.qty,
            "ordered_at": o.ordered_at.isoformat() if o.ordered_at else None,
            "covered_qty": covered,
            "full_match": covered >= (o.qty or 0),
            # 受領が終わっていない納品を含む場合は、まだFBA在庫に反映されていない
            "pending_receive": any(a["received"] < a["shipment_qty"] for a in assigned),
            "shipments": sorted(assigned, key=lambda x: x["date"], reverse=True),
        })

    return {"candidates": candidates, "match_since": DELIVERY_MATCH_SINCE}


@router.get("/delivery-candidates")
def get_delivery_candidates(db: Session = Depends(get_db)):
    """納品済みとみなせる発注の候補を返す。画面で確認して確定する用。

    数がぴったり合うものは自動の見回り（auto_mark_shipped）が消すので、
    ここに残るのは数が足りない行が中心になる。
    """
    return build_delivery_candidates(db)


def auto_mark_shipped(db: Session) -> dict:
    """数がぴったり合う発注を、自動で納品済みにする。

    Amazonへ発送した荷物はその時点でFBA在庫の「納品中」に入る。発注済の
    ままにすると同じ荷物を二重に数え、全在庫が多く見えて発注が止まる
    （洗面台ラックは販売可能14個なのに全在庫59個と出ていた）。

    数が足りない行（10個頼んで9個しか納品実績が無いなど）は欠品や破損の
    可能性があるので自動では消さない。画面の候補に残して人が確認する。
    """
    out = build_delivery_candidates(db)
    if out.get("error"):
        return {"marked": 0, "error": out["error"]}
    full = [c for c in out["candidates"] if c["full_match"]]
    if not full:
        return {"marked": 0, "pending": len(out["candidates"])}
    ids = [c["id"] for c in full]
    rows = db.query(OrderHistory).filter(OrderHistory.id.in_(ids)).all()
    marked = 0
    for r in rows:
        if getattr(r, "status", None) != "shipped":
            r.status = "shipped"
            marked += 1
    db.commit()
    return {
        "marked": marked,
        "qty": sum(c["qty"] or 0 for c in full),
        "skus": [c["sku"] for c in full],
        "pending": len(out["candidates"]) - len(full),
    }


class MarkShippedRequest(BaseModel):
    ids: List[int]


@router.post("/mark-shipped")
def mark_orders_shipped(req: MarkShippedRequest, db: Session = Depends(get_db)):
    """指定した発注を納品済み(shipped)にする。発注済みの集計から外れる。"""
    if not req.ids:
        return {"ok": True, "updated": 0}
    rows = db.query(OrderHistory).filter(OrderHistory.id.in_(req.ids)).all()
    updated = 0
    for r in rows:
        if getattr(r, "status", None) != "shipped":
            r.status = "shipped"
            updated += 1
    db.commit()
    return {"ok": True, "updated": updated}


class OrderHistoryQtyIn(BaseModel):
    qty: int


@router.patch("/history/{history_id}/qty")
def update_order_history_qty(history_id: int, data: OrderHistoryQtyIn,
                             db: Session = Depends(get_db)):
    """発注済みの数を直す。

    数え間違いや、仕入先が数を変えてきたときのため。発注済は「あと何個
    来るか」として発注数の計算に効くので、ここがずれていると次の発注が
    多すぎたり少なすぎたりする。

    直しても仕入先への注文そのものは変わらない。こちらの記録だけ。
    """
    row = db.query(OrderHistory).filter(OrderHistory.id == history_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="レコードが見つかりません")
    if data.qty <= 0:
        raise HTTPException(status_code=400,
                            detail="0以下にはできません。消す場合は削除してください")
    row.qty = data.qty
    db.commit()
    return {"ok": True, "qty": row.qty}


@router.delete("/history/{history_id}")
def delete_order_history(history_id: int, db: Session = Depends(get_db)):
    """発注済みレコードを削除（FBA納品プラン作成後に呼ぶ）"""
    row = db.query(OrderHistory).filter(OrderHistory.id == history_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="レコードが見つかりません")
    row.is_deleted = True
    db.commit()
    return {"ok": True}


def _holiday_effect(row: Optional[OrderSettings], today=None):
    """中国の長期休暇で伸びるリードタイム。

    楽天側には入っていたがAmazon側に無かった。春節は工場が3週間ほど
    止まるので、その前に多めに発注しておかないと在庫が切れる。
    休みをまたぐぶんを lead_days に足すと、近づくほど発注数が自然に増え、
    過ぎれば勝手に元へ戻る（戻し忘れが起きない）。
    """
    from app.services.china_holiday import order_lead_effect
    today = today or date.today()
    lead = (getattr(row, "lead_days", 75) or 75) if row else 75
    return order_lead_effect(
        today, lead,
        # 次に発注するまでの間隔。在庫を何日分持つかの設定をそのまま使う
        review_days=(getattr(row, "threshold_days", 75) or 75) if row else 75,
        cny_before=(getattr(row, "cny_closed_before", 7) or 0) if row else 7,
        cny_after=(getattr(row, "cny_closed_after", 15) or 0) if row else 15,
        national_days=(getattr(row, "national_closed_days", 7) or 0) if row else 7,
    )


@router.get("/china-calendar")
def china_calendar_view(db: Session = Depends(get_db)):
    """取り込んである中国の休み（タオタロウの営業日カレンダー）。"""
    import json as _json
    from app.services import china_holiday
    row = db.query(OrderSettings).first()
    raw = getattr(row, "china_calendar", None) if row else None
    saved = {}
    if raw:
        try:
            saved = _json.loads(raw)
        except Exception:
            saved = {}
    china_holiday.set_calendar(saved.get("days") or [])
    blocks = [{"name": b.name, "start": b.start.isoformat(),
               "end": b.end.isoformat(), "days": b.days}
              for b in china_holiday.calendar_blocks()]
    # 発注に効いている形（春節は前後の余裕を入れた広いほう）も返す
    from datetime import date as _d
    y = _d.today().year
    row2 = row
    periods = [{"name": p.name, "start": p.start.isoformat(),
                "end": p.end.isoformat(), "days": p.days}
               for p in china_holiday.closed_periods(
                   y, y + 1,
                   cny_before=(getattr(row2, "cny_closed_before", 7) or 0) if row2 else 7,
                   cny_after=(getattr(row2, "cny_closed_after", 15) or 0) if row2 else 15,
                   national_days=(getattr(row2, "national_closed_days", 7) or 0) if row2 else 7)
               if p.end >= _d.today()]
    return {
        "fetched_at": saved.get("fetched_at"),
        "from": saved.get("from"), "to": saved.get("to"),
        "off_days": len(saved.get("days") or []),
        "blocks": blocks,
        "periods": periods,
    }


@router.post("/china-calendar/refresh")
def china_calendar_refresh(db: Session = Depends(get_db)):
    """今すぐ取り直す。"""
    from app.services import china_calendar
    try:
        return china_calendar.refresh(db)
    except Exception as e:
        raise HTTPException(400, f"営業日カレンダーを取れません：{e}")


def _build_calc_settings(row: Optional[OrderSettings]) -> CalcSettings:
    if not row:
        return CalcSettings()
    return CalcSettings(
        lead_days=getattr(row, 'lead_days', 75) or 75,
        weight_d7=row.weight_d7,
        weight_d15=row.weight_d15,
        weight_d30=row.weight_d30,
        weight_d60=row.weight_d60,
        weight_d90=getattr(row, 'weight_d90', 0.30) or 0.30,
        growth_ratio_threshold=row.growth_ratio_threshold,
        growth_multiplier=min(row.growth_multiplier, 1.0),
        decline_ratio_threshold=row.decline_ratio_threshold,
        decline_multiplier=max(row.decline_multiplier, 0.5),
        min_order_qty=row.min_order_qty,
        sale_enabled=row.sale_enabled,
        sale_start=row.sale_start,
        sale_end=row.sale_end,
        sale_multiplier=getattr(row, 'sale_multiplier', 3.0) or 3.0,
        holiday_extra_days=_holiday_effect(row).extra_days,
        # 後方互換
        threshold_days=row.threshold_days,
        target_days_normal=row.target_days_normal,
        target_days_sale=row.target_days_sale,
    )
