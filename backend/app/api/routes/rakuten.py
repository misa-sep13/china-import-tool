from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Form, BackgroundTasks, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from typing import Optional, List
from datetime import date, datetime, timezone, timedelta
import csv, io, json
import uuid, time, threading
import re
from dataclasses import replace
from pydantic import BaseModel
import asyncio
from app.core.database import get_db, SessionLocal
from app.services.rakuten_rms import calc_set_avail, build_component_share_counts
from app.services.activity_log import log_activity

# 日本時間(JST)。RenderはUTCで動くため、表示用の時刻(sales_updated_at, last_sync)は
# JSTの壁時計時刻(タイムゾーンなし)で保存し、画面や報告で日本時間として正しく見えるようにする。
JST = timezone(timedelta(hours=9))
def _now_jst():
    return datetime.now(JST).replace(tzinfo=None)
from app.models.rakuten_product import RakutenProduct
from app.models.rakuten_order import RakutenOrderHistory
from app.models.rakuten_settings import RakutenSettings
from app.models.inventory_reflection_log import InventoryReflectionLog
from app.models.rakuten_sales import RakutenSalesImport, RakutenSalesSummary
from app.services import accessories, invoice_calc
from app.services.rakuten_calc import calc_rakuten_order, RakutenCalcSettings
from app.services.rakuten_season import season_out
from app.services.rakuten_sales_import import (
    build_sales_summary,
    find_table_rows,
    read_upload_table,
)

router = APIRouter(prefix="/rakuten", tags=["rakuten"])

# 商品API（Item API 2.0）のベース。在庫や受注とは別のエンドポイント
RMS_ITEMS_BASE = "https://api.rms.rakuten.co.jp/es/2.0"


def _log_inventory_reflection(db: Session, **kwargs) -> InventoryReflectionLog:
    log = InventoryReflectionLog(**kwargs)
    db.add(log)
    return log


@router.get("/rms/push-failures")
def get_rms_push_failures(include_resolved: bool = False, limit: int = 200, db: Session = Depends(get_db)):
    """RMS在庫反映に失敗したSKU一覧。既定では未解決のみ。"""
    from app.models.rms_push_failure import RmsPushFailure
    limit = max(1, min(limit, 500))
    q = db.query(RmsPushFailure)
    if not include_resolved:
        q = q.filter(RmsPushFailure.resolved == False)
    rows = q.order_by(RmsPushFailure.created_at.desc(), RmsPushFailure.id.desc()).limit(limit).all()
    name_by_sku = {}
    if rows:
        skus = list({r.sku for r in rows if r.sku})
        for p in db.query(RakutenProduct).filter(RakutenProduct.sku.in_(skus)).all():
            name_by_sku[p.sku] = p.name or ""
    return {
        "items": [
            {
                "id": r.id,
                "sku": r.sku,
                "name": name_by_sku.get(r.sku, ""),
                "manage_number": r.manage_number,
                "quantity": r.quantity,
                "http_status": r.http_status,
                "detail": r.detail,
                "attempts": r.attempts,
                "source": r.source,
                "source_label": r.source_label,
                "event_id": r.event_id,
                "resolved": r.resolved,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]
    }


class RmsResyncRequest(BaseModel):
    skus: Optional[List[str]] = None   # 未指定なら全アクティブ商品


@router.post("/rms/push-stock")
async def resync_stock_to_rms(body: RmsResyncRequest, db: Session = Depends(get_db)):
    """現在のDB在庫を楽天RMSへ再送する（DBは一切書き換えない）。
    RMS側だけ在庫がズレている状態の復旧用。失敗はrms_push_failuresに記録される。
    """
    from app.services.rakuten_rms import push_inventory_and_record

    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません。")

    all_products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    target = {(s or "").strip() for s in (body.skus or []) if (s or "").strip()}
    if target:
        known = {p.sku for p in all_products}
        unknown = sorted(target - known)
        target = target & known
        if not target:
            raise HTTPException(400, f"指定SKUが見つかりません: {', '.join(unknown)}")
    else:
        unknown = []
        target = {p.sku for p in all_products if p.sku}

    sku_stock = {p.sku: (p.stock or 0) for p in all_products}
    _recalc_dependent_set_stock(all_products, sku_stock, target)
    rms_items = _build_rms_stock_items(all_products, sku_stock, target)
    if not rms_items:
        return {"ok": True, "pushed": 0, "push_ok": 0, "push_fail": 0, "failed": [],
                "unknown_skus": unknown, "message": "送信対象がありません。"}

    result = await push_inventory_and_record(
        settings.rms_service_secret,
        settings.rms_license_key,
        rms_items,
        source="resync",
        source_label="在庫再送",
    )
    err_by_sku = {e.get("sku"): e.get("detail") for e in (result.get("errors") or [])}
    failed = [
        {**d, "detail": err_by_sku.get(d.get("sku"))}
        for d in (result.get("details") or []) if not d.get("ok")
    ]
    return {
        "ok": result.get("fail", 0) == 0,
        "pushed": len(rms_items),
        "push_ok": result.get("ok", 0),
        "push_fail": result.get("fail", 0),
        "failed": failed,
        "unknown_skus": unknown,
    }


@router.post("/rms/push-failures/retry")
async def retry_rms_push_failures(db: Session = Depends(get_db)):
    """未解決の失敗SKUを、現在のDB在庫で再push（補正push）する。"""
    from app.models.rms_push_failure import RmsPushFailure
    from app.services.rakuten_rms import push_inventory_and_record

    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません。")

    rows = db.query(RmsPushFailure).filter(RmsPushFailure.resolved == False).all()
    if not rows:
        return {"ok": True, "retried": 0, "push_ok": 0, "push_fail": 0, "failed": [],
                "message": "未解決の失敗はありません。"}

    # 在庫は「今のDBの値」を正として送る（失敗時点の古い数量は使わない）
    all_products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    by_sku = {p.sku: p for p in all_products}
    sku_stock = {p.sku: (p.stock or 0) for p in all_products}
    target_skus = {r.sku for r in rows if r.sku}
    _recalc_dependent_set_stock(all_products, sku_stock, target_skus)

    rms_items = []
    stale = []
    for r in rows:
        p = by_sku.get(r.sku)
        if not p:
            # 商品が消えている失敗は再送しようがないので解決済みにする
            stale.append(r.sku)
            r.resolved = True
            r.resolved_at = datetime.now(timezone.utc)
            continue
        if p.is_material or p.is_promo:
            # 発送資材・販促品は楽天に出品していないので再送しようがない（送るだけ無駄に失敗する）
            stale.append(r.sku)
            r.resolved = True
            r.resolved_at = datetime.now(timezone.utc)
            continue
        manage_number = p.rakuten_item_url or (p.sku or "").split("_")[0]
        rms_items.append({
            "manage_number": manage_number,
            "variant_id": p.sku,
            "quantity": sku_stock.get(p.sku, p.stock or 0),
        })
    db.commit()

    if not rms_items:
        return {"ok": True, "retried": 0, "push_ok": 0, "push_fail": 0, "failed": [],
                "stale_skus": stale, "message": "再送対象がありません。"}

    result = await push_inventory_and_record(
        settings.rms_service_secret,
        settings.rms_license_key,
        rms_items,
        source="retry",
        source_label="補正push",
    )
    err_by_sku = {e.get("sku"): e.get("detail") for e in (result.get("errors") or [])}
    failed = [
        {**d, "detail": err_by_sku.get(d.get("sku"))}
        for d in (result.get("details") or []) if not d.get("ok")
    ]
    return {
        "ok": result.get("fail", 0) == 0,
        "retried": len(rms_items),
        "push_ok": result.get("ok", 0),
        "push_fail": result.get("fail", 0),
        "failed": failed,
        "stale_skus": stale,
    }


@router.get("/inventory-reflection-logs")
def get_inventory_reflection_logs(limit: int = 100, db: Session = Depends(get_db)):
    limit = max(1, min(limit, 500))
    logs = (
        db.query(InventoryReflectionLog)
        .order_by(InventoryReflectionLog.created_at.desc(), InventoryReflectionLog.id.desc())
        .limit(limit)
        .all()
    )
    return {
        "logs": [
            {
                "id": l.id,
                "event_id": l.event_id,
                "source": l.source,
                "source_label": l.source_label,
                "source_id": l.source_id,
                "source_ref": l.source_ref,
                "sku": l.sku,
                "name": l.name,
                "supplier": l.supplier,
                "received_qty": l.received_qty,
                "stock_before": l.stock_before,
                "stock_after": l.stock_after,
                "inbound_before": l.inbound_before,
                "inbound_after": l.inbound_after,
                "standard_stock_before": l.standard_stock_before,
                "standard_stock_after": l.standard_stock_after,
                "rms_push_items": l.rms_push_items,
                "note": l.note,
                "created_at": l.created_at.isoformat() if l.created_at else None,
            }
            for l in logs
        ]
    }


@router.post("/migrate-show-in-orders")
def migrate_show_in_orders(db: Session = Depends(get_db)):
    """一時マイグレーション: show_in_ordersカラム追加＋初期値設定（実行後に削除予定）"""
    from sqlalchemy import text
    try:
        db.execute(text("ALTER TABLE rakuten_products ADD COLUMN show_in_orders BOOLEAN DEFAULT TRUE"))
        db.commit()
        added = True
    except Exception as e:
        db.rollback()
        if "already exists" in str(e).lower() or "duplicate" in str(e).lower():
            added = False
        else:
            raise HTTPException(500, str(e))
    count = db.query(RakutenProduct).filter(RakutenProduct.is_component == True).count()
    db.execute(text("UPDATE rakuten_products SET show_in_orders = FALSE WHERE is_component = TRUE"))
    db.commit()
    return {"column_added": added, "updated_count": count}


def _clean_set_components(sc: Optional[str]) -> Optional[str]:
    """set_componentsのJSON文字列から空エントリ（sku/buy_url/supplier_specが全て空）を除去。全削除なら None を返す。"""
    if not sc:
        return sc
    try:
        items = json.loads(sc)
        filtered = [it for it in items if it.get("sku") or it.get("buy_url") or it.get("supplier_spec")]
        return json.dumps(filtered, ensure_ascii=False) if filtered else None
    except Exception:
        return sc


def _is_taotaro_supplier(supplier: Optional[str]) -> bool:
    value = (supplier or "").strip().lower().replace(" ", "").replace("　", "")
    return value in {"タオタロウ", "タオ太郎", "taotaro"} or "タオタロウ" in value or "タオ太郎" in value


def _is_manufacturer_product(p: RakutenProduct) -> bool:
    supplier = (p.supplier or "").strip()
    if supplier:
        return not _is_taotaro_supplier(supplier)
    sku = (p.sku or "").strip().lower()
    return bool(re.match(r"^s\d", sku) or re.match(r"^\d+$", sku))


def _parse_components_for_stock(p: RakutenProduct):
    try:
        return json.loads(p.set_components or "[]")
    except Exception:
        return []


def _recalc_dependent_set_stock(all_products: list[RakutenProduct], sku_stock: dict, updated_skus: set[str]):
    share_counts = build_component_share_counts(all_products)
    for p in all_products:
        comps = _parse_components_for_stock(p)
        if not comps or not any(c.get("sku") in updated_skus for c in comps):
            continue
        req: dict[str, int] = {}
        for c in comps:
            c_sku = c.get("sku")
            c_qty = c.get("qty") or 1
            if c_sku:
                req[c_sku] = req.get(c_sku, 0) + c_qty
        set_qty = None
        for c_sku, c_qty in req.items():
            avail = calc_set_avail(sku_stock.get(c_sku, 0), c_qty, share_counts.get(c_sku, 0))
            set_qty = avail if set_qty is None else min(set_qty, avail)
        if set_qty is not None:
            p.stock = set_qty
            sku_stock[p.sku] = set_qty


def _build_rms_stock_items(all_products: list[RakutenProduct], sku_stock: dict, updated_skus: set[str]):
    rms_items = []
    for p in all_products:
        # RMSにページが無い内部SKU（y91_case等）はpush対象外
        if p.is_component and not p.rakuten_item_url:
            continue
        # 発送資材・販促品は楽天に出品していないのでRMSへ送る必要が無い（manage_numberも無い）
        if p.is_material or p.is_promo:
            continue
        sku = (p.sku or "").strip()
        if not sku or not re.match(r'^[a-zA-Z0-9_\-]+$', sku):
            continue
        comps = _parse_components_for_stock(p)
        if sku in updated_skus or (comps and any(c.get("sku") in updated_skus for c in comps)):
            manage_number = p.rakuten_item_url or sku.split("_")[0]
            rms_items.append({"manage_number": manage_number, "variant_id": sku, "quantity": sku_stock.get(sku, 0)})
    return rms_items



# ============================================================
# Settings
# ============================================================

class RakutenSettingsSchema(BaseModel):
    lead_days:          int   = 20
    target_days:        int   = 30
    safety_stock_rate:  float = 0.10
    threshold_days:     int   = 60
    order_qty_cap:      int   = 3
    super_sale_enabled: bool  = False
    super_sale_mode:    str   = 'A'
    super_sale_start:   Optional[date] = None
    super_sale_end:     Optional[date] = None
    cny_closed_before:  int   = 7
    cny_closed_after:   int   = 15
    national_closed_days: int = 7
    commission_rate:    float = 0.12
    default_shipping_fee: int = 180
    rms_service_secret: Optional[str] = None
    rms_license_key:    Optional[str] = None
    rms_key_expires_at: Optional[date] = None

    class Config:
        from_attributes = True

def _get_or_create_settings(db: Session) -> RakutenSettings:
    row = db.query(RakutenSettings).first()
    if not row:
        row = RakutenSettings()
        db.add(row)
        db.commit()
        db.refresh(row)
    return row

@router.get("/settings", response_model=RakutenSettingsSchema)
def get_settings(request: Request, db: Session = Depends(get_db)):
    row = _get_or_create_settings(db)
    # 手数料率・為替設定など他画面が計算に使う値は外注さんにも見せるが、
    # RMSのAPIキーだけは伏せる（設定ページ自体は外注さんには非表示だが、
    # 念のためAPIレスポンス側でも漏れないようにしておく）
    if getattr(request.state, "actor_role", None) == "contractor":
        out = RakutenSettingsSchema.model_validate(row).model_dump()
        out["rms_service_secret"] = None
        out["rms_license_key"] = None
        return out
    return row

@router.put("/settings", response_model=RakutenSettingsSchema)
def update_settings(data: RakutenSettingsSchema, db: Session = Depends(get_db)):
    row = _get_or_create_settings(db)
    for k, v in data.model_dump().items():
        setattr(row, k, v)
    db.commit()
    db.refresh(row)
    return row


# ============================================================
# Sales Management（月次売上管理・手動アップロード）
# ============================================================

def _validate_sales_period(period: str) -> str:
    value = (period or "").strip()
    if not re.match(r"^\d{4}-\d{2}$", value):
        raise HTTPException(400, "対象月は YYYY-MM 形式で指定してください。")
    return value


async def _read_sales_upload(file: UploadFile | None, candidates: list[list[str]]) -> tuple[list[dict], str | None]:
    if not file or not file.filename:
        return [], None
    data = await file.read()
    try:
        rows = read_upload_table(file.filename, data)
        last_error = None
        for required in candidates:
            try:
                return find_table_rows(rows, required), file.filename
            except Exception as e:
                last_error = e
        raise last_error or ValueError("テーブルを読み取れませんでした")
    except Exception as e:
        raise HTTPException(400, f"{file.filename} の読み込みに失敗しました: {e}")


def _sales_summary_out(row: RakutenSalesSummary) -> dict:
    return {
        "id": row.id,
        "period": row.period,
        "level": row.level,
        "product_key": row.product_key,
        "sku_key": row.sku_key,
        "product_name": row.product_name,
        "units": row.units or 0,
        "sales": row.sales or 0,
        "point_cost": row.point_cost or 0,
        "all_coupon": row.all_coupon or 0,
        "store_coupon": row.store_coupon or 0,
        "coupon_fee": row.coupon_fee or 0,
        "rpp_cost": row.rpp_cost or 0,
        "coupon_ad_cost": row.coupon_ad_cost or 0,
        "affiliate_cost": row.affiliate_cost or 0,
        "affiliate_fee": row.affiliate_fee or 0,
        "sales_store_coupon_excluded": row.sales_store_coupon_excluded or 0,
        "sales_all_coupon_excluded": row.sales_all_coupon_excluded or 0,
        "pc_sales": row.pc_sales or 0,
        "mobile_sales": row.mobile_sales or 0,
        "platform_fee": row.platform_fee or 0,
        "platform_fee_rate": row.platform_fee_rate,
        "shipping_cost": row.shipping_cost or 0,
        "product_cost": row.product_cost or 0,
        "cost_rate": row.cost_rate,
        "profit": row.profit or 0,
        "profit_rate": row.profit_rate,
        "rpp_rate": row.rpp_rate,
        "ad_rate": row.ad_rate,
    }


def _sales_import_out(row: RakutenSalesImport) -> dict:
    return {
        "id": row.id,
        "period": row.period,
        "order_file_name": row.order_file_name,
        "rpp_file_name": row.rpp_file_name,
        "coupon_ad_file_name": row.coupon_ad_file_name,
        "affiliate_file_name": row.affiliate_file_name,
        "order_rows": row.order_rows or 0,
        "rpp_rows": row.rpp_rows or 0,
        "coupon_ad_rows": row.coupon_ad_rows or 0,
        "affiliate_rows": row.affiliate_rows or 0,
        "total_units": row.total_units or 0,
        "total_sales": row.total_sales or 0,
        "total_profit": row.total_profit or 0,
        "status": row.status,
        "message": row.message,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.get("/sales/months")
def list_sales_months(db: Session = Depends(get_db)):
    rows = (
        db.query(RakutenSalesImport)
        .order_by(RakutenSalesImport.period.desc(), RakutenSalesImport.id.desc())
        .all()
    )
    return {"months": [_sales_import_out(r) for r in rows]}


@router.get("/sales/summary")
def get_sales_summary(period: str, level: str = "parent", db: Session = Depends(get_db)):
    period = _validate_sales_period(period)
    if level not in {"parent", "sku"}:
        raise HTTPException(400, "level は parent または sku を指定してください。")
    info = db.query(RakutenSalesImport).filter(RakutenSalesImport.period == period).first()
    rows = (
        db.query(RakutenSalesSummary)
        .filter(RakutenSalesSummary.period == period, RakutenSalesSummary.level == level)
        .order_by(RakutenSalesSummary.sales.desc(), RakutenSalesSummary.product_key.asc(), RakutenSalesSummary.sku_key.asc())
        .all()
    )
    totals = {
        "units": round(sum((r.units or 0) for r in rows), 2),
        "sales": round(sum((r.sales or 0) for r in rows), 2),
        "profit": round(sum((r.profit or 0) for r in rows), 2),
        "product_cost": round(sum((r.product_cost or 0) for r in rows), 2),
    }
    totals["profit_rate"] = round(totals["profit"] / totals["sales"] * 100, 2) if totals["sales"] else None

    # 梱包資材は売上原価だが、仕入時点ではどの商品に何枚使うか決まらないので
    # 商品ごとの原価には配れない。全体の原価率にだけ加算する。
    from app.models.material_cost import MaterialCost
    material_cost = (
        db.query(func.coalesce(func.sum(MaterialCost.total_cost_jpy), 0))
        .filter(MaterialCost.invoice_date.like(f"{period}%"))
        .scalar()
    ) or 0
    totals["material_cost"] = round(material_cost, 2)
    total_cost = totals["product_cost"] + material_cost
    totals["total_cost"] = round(total_cost, 2)
    totals["cost_rate"] = round(total_cost / totals["sales"] * 100, 2) if totals["sales"] else None

    return {
        "import": _sales_import_out(info) if info else None,
        "totals": totals,
        "rows": [_sales_summary_out(r) for r in rows],
    }


@router.get("/sales/order-rows-preview")
async def sales_order_rows_preview(period: str, db: Session = Depends(get_db)):
    """受注データをAPIから作れるか、先に確かめる。取り込みはしない。

    どの列を何の項目から作れたかを返す。ポイント倍率が取れないと利益が
    多めに出てしまうので、黙って進めない。
    """
    from app.services import rakuten_rms
    period = _validate_sales_period(period)
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません")
    y, m = int(period[:4]), int(period[5:7])
    out = await rakuten_rms.fetch_order_rows(
        settings.rms_service_secret, settings.rms_license_key, y, m)
    missing = [k for k, v in out["fields"].items() if not v]
    return {"period": period, "orders": out["orders"],
            "rows": len(out["rows"]), "fields": out["fields"],
            "missing": missing,
            "sample": out["rows"][:3]}


@router.post("/sales/import")
async def import_sales_month(
    period: str = Form(...),
    order_file: list[UploadFile] = File(None),
    use_api: Optional[str] = Form(None),
    # GitHub Actionsから受注の明細行をそのまま送るとき。
    # 受注APIの取得はメモリを食い、Render(512MB)ではOOMするので外で取る
    order_rows_json: Optional[str] = Form(None),
    keep_manual_ads: Optional[str] = Form(None),
    # RPPは通常枠・拡張枠(RPP-EXP)でファイルが分かれるので複数受け取る。
    # 1つしか入らないと、入れなかったぶんの広告費が丸ごと抜けて利益が多く出る
    rpp_file: list[UploadFile] = File(None),
    coupon_ad_file: list[UploadFile] = File(None),
    affiliate_file: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
):
    period = _validate_sales_period(period)
    order_rows = []
    order_names = []
    api_fields = None
    if keep_manual_ads in ("1", "true", "on"):
        # 自動取込用。その月の取込が「月が終わったあとに、広告のCSVまで
        # 入れて」済んでいるなら触らない。手で入れたクーポン広告・
        # アフィリエイトを受注だけの取込で上書きすると、その広告費が消える。
        #
        # 月の途中で様子を見るために入れたものは置き換える。売上が途中の
        # 数字で止まっているほうが害が大きい（2026-12は12/7の時点で
        # 794,656円で、月末の実績とは別物）。成果報酬は内訳書にも載るので
        # 損益表には後から実額で入る
        cur = (db.query(RakutenSalesImport)
               .filter(RakutenSalesImport.period == period).first())
        if cur and (cur.coupon_ad_file_name or cur.affiliate_file_name):
            y, mo = int(period[:4]), int(period[5:7])
            month_end = date(y + (mo == 12), (mo % 12) + 1, 1)
            done_at = cur.updated_at or cur.created_at
            if done_at and done_at.date() >= month_end:
                return {"skipped": True,
                        "reason": "月が終わってから広告のCSVまで入れてあるので触りません",
                        "import": _sales_import_out(cur)}
    if order_rows_json:
        try:
            order_rows = json.loads(order_rows_json)
        except Exception:
            raise HTTPException(400, "受注データ（JSON）が読めません")
        if not isinstance(order_rows, list) or not order_rows:
            raise HTTPException(400, "受注データ（JSON）が空です")
        order_names.append(f"受注API（{len(order_rows)}行）")
    elif use_api in ("1", "true", "on"):
        # 受注データはRMSから落とさず、受注APIから作る。列の形はCSVと同じ
        from app.services import rakuten_rms
        st = _get_or_create_settings(db)
        if not st.rms_service_secret or not st.rms_license_key:
            raise HTTPException(400, "RMS APIキーが設定されていません")
        out = await rakuten_rms.fetch_order_rows(
            st.rms_service_secret, st.rms_license_key,
            int(period[:4]), int(period[5:7]))
        order_rows = out["rows"]
        api_fields = out["fields"]
        order_names.append(f"受注API（{out['orders']}注文）")
    else:
        if not order_file:
            raise HTTPException(400, "受注データを選んでください")
        for f in order_file:
            rows, name = await _read_sales_upload(
                f,
                [["注文番号", "ステータス", "商品管理番号", "単価", "個数"]],
            )
            order_rows.extend(rows)
            if name:
                order_names.append(name)
    order_name = " + ".join(order_names) if order_names else None
    async def _read_many(files, patterns):
        """同じ種類のファイルを何枚でも受け取り、まとめて1つの明細にする。
        RPPは通常枠と拡張枠(RPP-EXP)、広告もCPA等で枚数が増えるため。"""
        rows, names = [], []
        for f in (files or []):
            r, n = await _read_sales_upload(f, patterns)
            rows.extend(r)
            if n:
                names.append(n)
        return rows, (" + ".join(names) if names else None)

    rpp_rows, rpp_name = await _read_many(
        rpp_file,
        [["商品管理番号", "実績額(合計)"], ["商品管理番号", "実績額"], ["商品ページURL", "実績額(合計)"]],
    )
    # RPPはChrome拡張がRMSの画面から毎日取り込んでいるので、CSVを
    # 入れなければそちらを使う。通常枠と拡張枠の入れ忘れも起きない
    rpp_from_db = False
    if not rpp_rows:
        from app.models.rakuten_ad import RakutenAdProduct
        ads = (db.query(RakutenAdProduct)
               .filter(RakutenAdProduct.period == period).all())
        rpp_rows = [{"商品管理番号": a.manage_number,
                     "実績額": a.cost or 0}
                    for a in ads if a.manage_number]
        if rpp_rows:
            rpp_from_db = True
            rpp_name = f"広告の取り込み（{period}）"

    # 商品ごとのレポートは「月初〜昨日」で作られるので、月が変わって
    # から取り直していないと最後の数日が欠ける。日ごとの消化（3か月分を
    # 毎回取り直す）の合計と比べて、足りなければ知らせる
    rpp_short = ""
    if rpp_from_db:
        from app.models.rakuten_ad import RakutenAdDaily
        y, mo = int(period[:4]), int(period[5:7])
        start = date(y, mo, 1)
        end = date(y + (mo == 12), (mo % 12) + 1, 1)
        daily_total = (db.query(func.coalesce(func.sum(RakutenAdDaily.cost), 0))
                       .filter(RakutenAdDaily.day >= start,
                               RakutenAdDaily.day < end).scalar()) or 0
        db_total = sum(r["実績額"] for r in rpp_rows)
        if daily_total and db_total < daily_total * 0.97:
            rpp_short = (
                f" / ※広告費が足りないかもしれません"
                f"（商品ごと {round(db_total):,}円 ≠ 日ごと {round(daily_total):,}円）。"
                f"RMSの広告画面を開いて取り直してください")

    coupon_ad_rows, coupon_ad_name = await _read_many(
        coupon_ad_file,
        [
            ["商品管理番号", "実績額(合計)"],
            ["商品管理番号", "実績額"],
            ["商品管理番号", "広告費"],
            ["商品管理番号（URL）", "実績額"],
            ["商品ページURL", "実績額"],
        ],
    )
    affiliate_rows, affiliate_name = await _read_sales_upload(
        affiliate_file,
        [["成果発生日時", "商品管理番号", "成果報酬"], ["date", "item_mng_id", "rewards"], ["受注番号", "商品管理番号", "成果報酬"]],
    )

    products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    settings = _get_or_create_settings(db)
    built = build_sales_summary(
        period=period,
        products=products,
        settings=settings,
        order_rows=order_rows,
        rpp_rows=rpp_rows,
        coupon_ad_rows=coupon_ad_rows,
        affiliate_rows=affiliate_rows,
    )

    try:
        existing = db.query(RakutenSalesImport).filter(RakutenSalesImport.period == period).first()
        if existing:
            info = existing
        else:
            info = RakutenSalesImport(period=period)
            db.add(info)
        info.order_file_name = order_name
        info.rpp_file_name = rpp_name
        info.coupon_ad_file_name = coupon_ad_name
        info.affiliate_file_name = affiliate_name
        info.order_rows = len(order_rows)
        info.rpp_rows = len(rpp_rows)
        info.coupon_ad_rows = len(coupon_ad_rows)
        info.affiliate_rows = len(affiliate_rows)
        info.total_units = built["totals"]["units"]
        info.total_sales = built["totals"]["sales"]
        info.total_profit = built["totals"]["profit"]
        info.status = "completed"
        info.message = f"受注スキップ {built['skipped_orders']}件"
        if rpp_from_db:
            info.message += f" / RPPは広告の取り込みから {len(rpp_rows)}商品"
            info.message += rpp_short
        elif not rpp_rows:
            info.message += " / RPPの広告費がゼロです"
        if order_rows_json and not affiliate_rows:
            info.message += " / アフィリエイトのCSVが入っていません（成果報酬が抜けています）"
        if api_fields:
            miss = [k for k, v in api_fields.items() if not v]
            if miss:
                info.message += f" / APIで取れなかった列: {'、'.join(miss)}"

        db.query(RakutenSalesSummary).filter(RakutenSalesSummary.period == period).delete(synchronize_session=False)
        for data in built["parent_rows"] + built["sku_rows"]:
            db.add(RakutenSalesSummary(**data))
        db.commit()
        db.refresh(info)
    except Exception as e:
        db.rollback()
        raise HTTPException(500, f"売上集計の保存に失敗しました: {e}")

    return {
        "import": _sales_import_out(info),
        "totals": built["totals"],
        "parent_count": len(built["parent_rows"]),
        "sku_count": len(built["sku_rows"]),
        "skipped_orders": built["skipped_orders"],
    }


@router.patch("/sales/change-period")
async def change_sales_period(
    from_period: str = Query(...),
    to_period: str = Query(...),
    db: Session = Depends(get_db),
):
    from_period = _validate_sales_period(from_period)
    to_period = _validate_sales_period(to_period)
    existing_to = db.query(RakutenSalesImport).filter(RakutenSalesImport.period == to_period).first()
    if existing_to:
        raise HTTPException(400, f"{to_period} には既にデータがあります。先に削除してください。")
    info = db.query(RakutenSalesImport).filter(RakutenSalesImport.period == from_period).first()
    if not info:
        raise HTTPException(404, f"{from_period} のデータが見つかりません")
    info.period = to_period
    updated = db.query(RakutenSalesSummary).filter(RakutenSalesSummary.period == from_period).update(
        {"period": to_period}, synchronize_session=False
    )
    db.commit()
    return {"message": f"{from_period} → {to_period} に変更しました（{updated}行）"}


# ============================================================
# Products (商品マスタ)
# ============================================================

class RakutenProductIn(BaseModel):
    sku:              str
    name:             Optional[str] = None
    jan_code:         Optional[str] = None
    buy_url:          Optional[str] = None
    supplier_spec:    Optional[str] = None
    price:            Optional[float] = None
    spec:             Optional[str] = None
    set_size:         int = 1
    rakuten_item_url: Optional[str] = None
    rakuten_sku_id:   Optional[str] = None
    supplier:         Optional[str] = None
    amazon_sku:       Optional[str] = None
    standard_stock:   int = 0
    stock:            int = 0
    inbound:          int = 0
    sales_30_recent:  int = 0
    sales_30_prev:    int = 0
    super_sale_qty:   int = 0            # 前回スーパーセールの販売数（反映モードで上乗せ）
    cost_jpy:         Optional[float] = None
    selling_price:    Optional[float] = None
    shipping_fee:     int = 180
    customer_memo:    Optional[str] = None
    notes:            Optional[str] = None
    memo:             Optional[str] = None
    set_components:   Optional[str] = None  # JSON文字列（在庫連動用）
    purchase_components: Optional[str] = None  # JSON文字列（発注用付属品・在庫連動しない）
    is_component:     bool = False          # 単品（セット構成用内部管理）フラグ
    is_material:      bool = False          # 発送用の梱包資材（商品原価に載せず資材費に計上）
    is_promo:         bool = False          # レビューキャンペーン等の販促品（楽天未出品・RMS push対象外）
    is_active:        bool = True
    # この商品だけの発注条件。空（None / 0）なら全体設定のまま
    lead_days_override: Optional[int] = None  # 納期（発注〜入荷の日数）
    order_lot:          Optional[int] = None  # 1回の発注数（固定ロット）
    order_lot_group:    Optional[str] = None  # ロットを合算する相手
    discontinued:       bool = False          # 終売（発注推奨に出さない）
    # 季節商品。時期外は日販0になるので、季節が近づいたら去年の実績を使う
    seasonal:           bool = False
    season_start_month: Optional[int] = None  # 売れ始める月（1〜12）
    season_end_month:   Optional[int] = None  # 売れ終わる月（1〜12）
    season_qty:         Optional[int] = None  # 1シーズンの見込み数（手入力・去年の実績が無いとき）

class RakutenProductOut(RakutenProductIn):
    id:               int
    sales_updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True

@router.get("/products")
def list_products(db: Session = Depends(get_db)):
    products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).order_by(RakutenProduct.sku.asc()).all()
    return [RakutenProductOut.model_validate(p).model_dump() for p in products]

@router.get("/review-rates")
async def review_rates(db: Session = Depends(get_db)):
    """商品ごとのレビュー率（レビュー数 ÷ 売れた数）。

    レビュー数は楽天ウェブサービスの商品検索から取る（RMSには無い）。
    売れた数は rakuten_daily_sales の残っているぶんの合計なので、
    いつからの数字かも一緒に返す。
    """
    from app.models.rakuten_daily_sales import RakutenDailySales
    from app.services import rakuten_seo

    try:
        items = await rakuten_seo.shop_items()
    except Exception as e:
        raise HTTPException(400, f"楽天から商品を取れません：{e}")

    # SKU → 商品管理番号
    mn_of = {}
    for p in db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all():  # noqa: E712
        mn = (p.rakuten_item_url or "").strip() or str(p.sku or "").split("_")[0]
        if p.sku and mn:
            mn_of[p.sku] = mn

    units: dict = {}
    first_day: dict = {}
    for r in db.query(RakutenDailySales).all():
        mn = mn_of.get(r.sku)
        if not mn:
            continue
        units[mn] = units.get(mn, 0) + int(r.qty or 0)
        d = r.sale_date.isoformat() if r.sale_date else ""
        if d and (mn not in first_day or d < first_day[mn]):
            first_day[mn] = d

    out = []
    for it in items:
        mn = it["manage_number"]
        sold = units.get(mn, 0)
        out.append({
            **it,
            "sold": sold,
            "since": first_day.get(mn, ""),
            "review_rate": round(it["review_count"] / sold * 100, 1) if sold else None,
        })
    out.sort(key=lambda x: (x["review_rate"] is None, -(x["review_rate"] or 0)))
    return {"items": out, "count": len(out)}


@router.get("/stock")
def list_stock(db: Session = Depends(get_db)):
    """在庫・損益一覧（バリエーション商品のみ、is_component=Falseを対象）。
    発送資材(is_material)・販促品(is_promo)は販売商品ではないので除外する。"""
    settings = _get_or_create_settings(db)
    commission_rate = settings.commission_rate or 0.12
    products = (
        db.query(RakutenProduct)
        .filter(
            RakutenProduct.is_active == True,
            RakutenProduct.is_component == False,
            RakutenProduct.is_material == False,
            RakutenProduct.is_promo == False,
        )
        .order_by(RakutenProduct.sku.asc())
        .all()
    )
    ordered1_by_sku, ordered2_by_sku = _ordered_by_sku_stage(db)
    result = []
    for p in products:
        order_managed = bool((p.buy_url or "").strip()) and not _is_manufacturer_product(p)
        inbound = ordered1_by_sku.get(p.sku, 0) if order_managed else (p.inbound or 0)
        standard_stock = ordered2_by_sku.get(p.sku, 0) if order_managed else (p.standard_stock or 0)
        selling_price = p.selling_price
        cost_jpy = p.cost_jpy
        shipping_fee = p.shipping_fee if p.shipping_fee is not None else 180
        commission = round(selling_price * commission_rate, 0) if selling_price else None
        profit = round(selling_price - (cost_jpy or 0) - (commission or 0) - shipping_fee, 0) if selling_price else None
        profit_rate = round(profit / selling_price * 100, 1) if (selling_price and profit is not None) else None
        result.append({
            "id": p.id,
            "sku": p.sku,
            "name": p.name,
            "spec": p.spec,
            "customer_memo": p.customer_memo,
            "stock": p.stock,
            "inbound": inbound,
            "standard_stock": standard_stock,
            "sales_30_recent": p.sales_30_recent,
            "sales_30_prev": p.sales_30_prev,
            "selling_price": selling_price,
            "cost_jpy": cost_jpy,
            "shipping_fee": shipping_fee,
            "commission": commission,
            "commission_rate": commission_rate,
            "profit": profit,
            "profit_rate": profit_rate,
            "notes": p.notes,
            "supplier": p.supplier,
            "set_components": p.set_components,
            "is_manufacturer": _is_manufacturer_product(p),
        })
    return result

@router.post("/products")
def create_product(data: RakutenProductIn, request: Request, db: Session = Depends(get_db)):
    data.set_components = _clean_set_components(data.set_components)
    existing = db.query(RakutenProduct).filter(RakutenProduct.sku == data.sku).first()
    if existing:
        if existing.is_active:
            raise HTTPException(400, "SKUが既に存在します")
        # 論理削除済みの場合は復活させて更新
        for k, v in data.model_dump().items():
            setattr(existing, k, v)
        existing.is_active = True
        log_activity(db, request, "create", "rakuten_product", existing.id, f"商品マスタ登録（復活）: {existing.sku} {existing.name or ''}", sku=existing.sku)
        db.commit()
        db.refresh(existing)
        return RakutenProductOut.model_validate(existing).model_dump()
    p = RakutenProduct(**data.model_dump())
    db.add(p)
    db.flush()
    log_activity(db, request, "create", "rakuten_product", p.id, f"商品マスタ登録: {p.sku} {p.name or ''}", sku=p.sku)
    db.commit()
    db.refresh(p)
    return RakutenProductOut.model_validate(p).model_dump()

@router.put("/products/{product_id}")
async def update_product(product_id: int, data: RakutenProductIn, request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    if "set_components" in data.model_fields_set:
        data.set_components = _clean_set_components(data.set_components)
    p = db.query(RakutenProduct).filter(RakutenProduct.id == product_id).first()
    if not p:
        raise HTTPException(404, "商品が見つかりません")
    dup = db.query(RakutenProduct).filter(
        RakutenProduct.sku == data.sku, RakutenProduct.id != product_id
    ).first()
    if dup:
        if dup.is_active:
            raise HTTPException(400, "SKUが既に存在します")
        # 削除済みの商品が同じSKUを持っている。一覧に出ていないのに
        # 「SKUが既に存在します」で止まると、直しようがなくなる。
        # 名前を退避して、こちらに使わせる（新規登録の復活と同じ考え方）
        dup.sku = f"__deleted__{dup.id}__{dup.sku}"
        db.flush()

    old_stock = p.stock
    for k, v in data.model_dump(exclude_unset=True).items():
        setattr(p, k, v)
    changed = ", ".join(sorted(data.model_fields_set - {"sku"}))
    log_activity(db, request, "update", "rakuten_product", p.id, f"商品マスタ更新: {p.sku}（{changed}）", sku=p.sku)
    db.commit()
    db.refresh(p)

    # 在庫数が送信された場合はRMSにも反映（値が同じでもセット商品の再計算が必要なため）
    if "stock" in data.model_fields_set and p.sku:
        try:
            settings = db.query(RakutenSettings).first()
            if settings and settings.rms_service_secret and settings.rms_license_key:
                from app.services.rakuten_rms import push_inventory_and_record
                rms_items = []

                # セット商品の在庫は中身の単品から決まる。画面や一括更新が古い値（作った
                # ばかりのセットは0）をそのまま送ってくると、楽天の在庫が0に上書きされる
                # （2026-11-22 Ci歯ブラシで発生）。送られた値は使わず、単品から計算し直す
                try:
                    own = json.loads(p.set_components or "[]") or []
                except Exception:
                    own = []
                if own:
                    _all = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
                    _stock = {cp.sku: (cp.stock or 0) for cp in _all}
                    _share = build_component_share_counts(
                        [cp for cp in _all if cp.set_components])
                    _q = None
                    for c in own:
                        c_sku, c_qty = c.get("sku"), (c.get("qty") or 1)
                        if not c_sku:
                            continue
                        a = calc_set_avail(_stock.get(c_sku, 0), c_qty, _share.get(c_sku, 0))
                        _q = a if _q is None else min(_q, a)
                    if _q is not None:
                        p.stock = _q
                        db.commit()

                # 自分自身をRMSに反映（発送資材・販促品は楽天に出品していないので対象外）
                if not p.is_material and not p.is_promo:
                    manage_number = p.rakuten_item_url or p.sku.split("_")[0]
                    rms_items.append({"manage_number": manage_number, "variant_id": p.sku, "quantity": p.stock})

                # この商品を参照しているセット商品の在庫も自動計算して反映（is_component問わず）
                set_products = db.query(RakutenProduct).filter(
                    RakutenProduct.is_active == True,
                    RakutenProduct.set_components != None,
                ).all()

                # 全商品の現在在庫をまとめて取得
                all_skus = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
                sku_stock = {cp.sku: (cp.stock or 0) for cp in all_skus}
                sku_stock[p.sku] = p.stock  # 今回更新した値で上書き
                share_counts = build_component_share_counts(set_products)

                for sp in set_products:
                    if sp.id == p.id:
                        continue
                    try:
                        comps = json.loads(sp.set_components or "[]")
                    except Exception:
                        continue
                    if not comps:
                        continue
                    # このセット商品が今回更新した商品を含む場合のみ計算
                    if not any(c.get("sku") == p.sku for c in comps):
                        continue
                    # セット在庫 = min(構成品在庫 ÷ 使用数) の切り捨て
                    set_qty = None
                    for c in comps:
                        c_sku = c.get("sku")
                        c_qty = c.get("qty") or 1
                        if not c_sku:
                            continue
                        avail = calc_set_avail(sku_stock.get(c_sku, 0), c_qty, share_counts.get(c_sku, 0))
                        set_qty = avail if set_qty is None else min(set_qty, avail)

                    if set_qty is not None:
                        sp.stock = set_qty
                        sp_manage = sp.rakuten_item_url or sp.sku.split("_")[0]
                        rms_items.append({"manage_number": sp_manage, "variant_id": sp.sku, "quantity": set_qty})

                db.commit()

                # RMSへのPUTは時間がかかるため、レスポンスを待たせずバックグラウンドで実行する
                # （失敗はrms_push_failuresに残り、補正pushで再送できる）
                if rms_items:
                    background_tasks.add_task(
                        push_inventory_and_record,
                        settings.rms_service_secret, settings.rms_license_key, rms_items,
                        "stock_edit", "在庫編集",
                    )
        except Exception as e:
            import logging
            logging.getLogger("rakuten").warning(f"RMS在庫反映エラー ({p.sku}): {e}")

    return RakutenProductOut.model_validate(p).model_dump()

@router.post("/products/bulk-update-stock")
async def bulk_update_stock(body: dict, request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """複数商品の在庫をまとめて更新してRMSに一括反映
    body: {"updates": [{"id": 1, "stock": 10, "inbound": 0, "standard_stock": 5}, ...]}
    RMSへの在庫反映はバックグラウンドで実行し、保存レスポンスは即座に返す。
    """
    updates = body.get("updates", [])
    if not updates:
        return {"ok": True, "updated": 0}

    settings = _get_or_create_settings(db)
    all_products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    id_to_product = {p.id: p for p in all_products}
    sku_stock = {p.sku: (p.stock or 0) for p in all_products}

    # Step1: DB更新（全件まとめて）
    updated_skus = set()
    stock_changes = []  # (sku, before, after) ログ用
    for u in updates:
        p = id_to_product.get(u.get("id"))
        if not p:
            continue
        if "stock" in u:
            before = p.stock or 0
            p.stock = int(u["stock"])
            sku_stock[p.sku] = p.stock
            updated_skus.add(p.sku)
            if before != p.stock:
                stock_changes.append((p.sku, before, p.stock))
        if "inbound" in u:
            p.inbound = int(u["inbound"])
        if "standard_stock" in u:
            p.standard_stock = int(u["standard_stock"])

    # Step2: セット商品の在庫を構成品から再計算
    def _parse(p):
        try: return json.loads(p.set_components or "[]")
        except: return []

    rms_items = []
    share_counts = build_component_share_counts(all_products)
    for p in all_products:
        comps = _parse(p)
        if not comps:
            continue
        if not any(c.get("sku") in updated_skus for c in comps):
            continue
        req: dict[str, int] = {}
        for c in comps:
            c_sku = c.get("sku")
            c_qty = c.get("qty") or 1
            if c_sku:
                req[c_sku] = req.get(c_sku, 0) + c_qty
        set_qty = None
        for c_sku, c_qty in req.items():
            avail = calc_set_avail(sku_stock.get(c_sku, 0), c_qty, share_counts.get(c_sku, 0))
            set_qty = avail if set_qty is None else min(set_qty, avail)
        if set_qty is not None:
            p.stock = set_qty
            sku_stock[p.sku] = set_qty

    for sku, before, after in stock_changes:
        log_activity(db, request, "stock_change", "rakuten_product", None, f"実在庫を一括変更: {sku} {before}→{after}", sku=sku)

    db.commit()

    # Step3: RMSに反映するitemsを組み立て（更新したSKU＋影響したセット商品）。
    # 実在庫を更新していない場合（発注済1/2のみ等）はupdated_skusが空なのでpushは発生しない。
    if settings and settings.rms_service_secret and settings.rms_license_key and updated_skus:
        for p in all_products:
            if p.is_material or p.is_promo:
                # 発送資材・販促品は楽天に出品していないのでRMSへ送る必要が無い
                continue
            if p.sku in updated_skus or (p.set_components and any(c.get("sku") in updated_skus for c in _parse(p))):
                manage_number = p.rakuten_item_url or p.sku.split("_")[0]
                rms_items.append({"manage_number": manage_number, "variant_id": p.sku, "quantity": sku_stock.get(p.sku, 0)})
        if rms_items:
            # RMSへのPUTは時間がかかるため、保存レスポンスを待たせずバックグラウンドで実行する
            # （失敗はrms_push_failuresに残り、補正pushで再送できる）
            from app.services.rakuten_rms import push_inventory_and_record
            background_tasks.add_task(
                push_inventory_and_record,
                settings.rms_service_secret, settings.rms_license_key, rms_items,
                "bulk_update", "在庫一括保存",
            )

    return {"ok": True, "updated": len(updated_skus), "rms_pushed": len(rms_items)}


def _consume_wholesale_orders(db: Session, product, qty: int) -> int:
    """卸の発注データからも、届いたぶんを消し込む。古い発注から順に。

    在庫・損益の入荷ボタンは商品マスタの発注済しか見ていなかったため、
    卸発注の受領数が更新されず、入荷待ち一覧に残り続けていた。
    """
    from app.models.wholesale import (WholesaleItem, WholesaleOrder,
                                      WholesaleOrderItem)
    if qty <= 0:
        return 0
    wids = [w.id for w in db.query(WholesaleItem)
            .filter(WholesaleItem.rakuten_product_id == product.id).all()]
    if not wids:
        return 0
    rows = (db.query(WholesaleOrderItem, WholesaleOrder)
            .join(WholesaleOrder, WholesaleOrderItem.order_id == WholesaleOrder.id)
            .filter(WholesaleOrderItem.item_id.in_(wids))
            .filter(WholesaleOrder.received_at.is_(None))
            .filter(WholesaleOrder.status == "sent")
            .order_by(WholesaleOrder.order_date.asc(),
                      WholesaleOrderItem.id.asc()).all())
    left = qty
    for x, o in rows:
        if left <= 0:
            break
        remaining = max(0, (x.qty or 0) - (x.received_qty or 0))
        take = min(left, remaining)
        if take <= 0:
            continue
        x.received_qty = (x.received_qty or 0) + take
        left -= take
    return qty - left


@router.post("/products/{product_id}/receive-manufacturer")
async def receive_manufacturer_stock(product_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """メーカー品の入荷処理。
    発注済1(inbound)を実在庫へ加算し、発注済2(旧standard_stock)を発注済1へ繰り上げる。
    輸入品は発注管理・インボイス取込が正規ルートなので、この操作では扱わない。
    """
    p = db.query(RakutenProduct).filter(
        RakutenProduct.id == product_id,
        RakutenProduct.is_active == True,
    ).first()
    if not p:
        raise HTTPException(404, "商品が見つかりません")
    if not _is_manufacturer_product(p):
        raise HTTPException(400, "メーカー品のみ在庫損益から入荷できます")

    received_qty = p.inbound or 0
    if received_qty <= 0:
        raise HTTPException(400, "発注済1が0のため入荷できません")

    next_inbound = p.standard_stock or 0
    before = {
        "stock": p.stock or 0,
        "inbound": p.inbound or 0,
        "standard_stock": p.standard_stock or 0,
    }

    all_products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    sku_stock = {item.sku: (item.stock or 0) for item in all_products}

    p.stock = (p.stock or 0) + received_qty
    p.inbound = next_inbound
    p.standard_stock = 0
    sku_stock[p.sku] = p.stock
    updated_skus = {p.sku}

    # 卸発注から出したものを、こちらの入荷ボタンで受け取ることがある。
    # 発注済だけ減らして卸の発注データを放っておくと、入荷待ち一覧に
    # 残りっぱなしになり、発注残が実際より多く見える
    _consume_wholesale_orders(db, p, received_qty)

    _recalc_dependent_set_stock(all_products, sku_stock, updated_skus)
    event_id = str(uuid.uuid4())
    _log_inventory_reflection(
        db,
        event_id=event_id,
        source="manufacturer_receive",
        source_label="メーカー入荷",
        source_id=p.id,
        source_ref="在庫・損益",
        sku=p.sku,
        name=p.name,
        supplier=p.supplier,
        received_qty=received_qty,
        stock_before=before["stock"],
        stock_after=p.stock or 0,
        inbound_before=before["inbound"],
        inbound_after=p.inbound or 0,
        standard_stock_before=before["standard_stock"],
        standard_stock_after=p.standard_stock or 0,
        rms_push_items=0,
        note="在庫・損益の入荷ボタンから反映",
    )
    db.commit()
    db.refresh(p)

    settings = _get_or_create_settings(db)
    rms_items = []
    if settings and settings.rms_service_secret and settings.rms_license_key:
        rms_items = _build_rms_stock_items(all_products, sku_stock, updated_skus)
        if rms_items:
            from app.services.rakuten_rms import push_inventory_and_record
            background_tasks.add_task(
                push_inventory_and_record,
                settings.rms_service_secret, settings.rms_license_key, rms_items,
                "manufacturer_receive", "メーカー入荷", event_id,
            )
            db.query(InventoryReflectionLog).filter(
                InventoryReflectionLog.event_id == event_id,
            ).update({"rms_push_items": len(rms_items)})
            db.commit()

    return {
        "ok": True,
        "sku": p.sku,
        "received_qty": received_qty,
        "before": before,
        "after": {
            "stock": p.stock or 0,
            "inbound": p.inbound or 0,
            "standard_stock": p.standard_stock or 0,
        },
        "rms_pushed": len(rms_items),
    }


@router.get("/products/orphan-components")
def orphan_components(db: Session = Depends(get_db)):
    """在庫があるのに、どの商品の中身にもなっていない単品を返す。

    単品（is_component）で自分のページを持たないものは、親の商品に
    中身として登録されて初めて売り物の在庫になる。登録を忘れると、
    入荷しても在庫が増えず、楽天へも送られない。数字はどこにも出ないので、
    売り逃していても気づけない。

    実際、ペット歯ブラシの3色（各50個）がこの状態で3日間眠っていた。

    組み立てに使うだけで売り物に紐づけない単品（耳栓のケース等）は、
    画面から「これは出さなくてよい」にできる。
    """
    products = (db.query(RakutenProduct)
                .filter(RakutenProduct.is_active == True).all())

    used = set()
    for p in products:
        for c in _parse_components_for_stock(p):
            if c.get("sku"):
                used.add(c["sku"])

    out = []
    for p in products:
        if not p.is_component or p.orphan_ok:
            continue
        # 自分のページを持つものは、その番号で楽天へ送られている
        if (p.rakuten_item_url or "").strip():
            continue
        # 資材・販促品は貯まって当たり前なので数えない
        if p.is_material or p.is_promo:
            continue
        if (p.stock or 0) <= 0 or p.sku in used:
            continue
        out.append({
            "id": p.id, "sku": p.sku, "name": p.name,
            "stock": p.stock or 0,
            "inbound": p.inbound or 0,
            "supplier_spec": p.supplier_spec,
            # 同じ頭のSKUに売り物があれば、そこへ登録すればよいと見当が付く
            "parent_hint": next(
                (q.sku for q in products
                 if q.sku != p.sku
                 and p.sku.split("_")[0] == q.sku.split("_")[0]
                 and (q.rakuten_item_url or "").strip()), None),
        })
    out.sort(key=lambda x: -x["stock"])
    return {"items": out, "count": len(out),
            "total_stock": sum(x["stock"] for x in out)}


class OrphanOkIn(BaseModel):
    ok: bool = True


@router.patch("/products/{product_id}/orphan-ok")
def set_orphan_ok(product_id: int, data: OrphanOkIn,
                  db: Session = Depends(get_db)):
    """この単品については警告を出さない／出すを切り替える。"""
    p = db.query(RakutenProduct).filter(RakutenProduct.id == product_id).first()
    if not p:
        raise HTTPException(404, "商品が見つかりません")
    p.orphan_ok = bool(data.ok)
    db.commit()
    return {"ok": True, "sku": p.sku, "orphan_ok": p.orphan_ok}


@router.post("/products/bulk-set-components")
def bulk_set_components(body: dict, db: Session = Depends(get_db)):
    """SKUをキー、set_componentsをJSONとして受け取り一括更新"""
    # body: {"updates": [{"sku": "y76_b-b", "set_components": "[...]"}, ...]}
    updates = body.get("updates", [])
    ok = 0
    for item in updates:
        sku = item.get("sku")
        comps = item.get("set_components")
        if not sku or comps is None:
            continue
        p = db.query(RakutenProduct).filter(RakutenProduct.sku == sku, RakutenProduct.is_active == True).first()
        if p:
            p.set_components = comps
            ok += 1
    db.commit()
    return {"updated": ok}

# SKUを名前変えするとき、一緒に書き換える先。
# この道具ではSKUの文字列そのものが「どの商品か」を表していて、
# あちこちの表が文字列で覚えている。商品マスタだけ変えると、
# 就労支援在庫や入荷の履歴が迷子になって画面から消える。
# 「誰が何をしたか」の記録（activity_logs）だけは、起きたときの
# 名前で残したいので触らない。
SKU_REFS = [
    ("welfare_inventory_items", "sku"),
    ("welfare_inventory_movements", "sku"),
    ("welfare_work_instructions", "sku"),
    ("welfare_packing_tasks", "sku"),
    ("welfare_packing_orders", "sku"),
    ("daily_sales", "sku"),
    ("rakuten_daily_sales", "sku"),
    ("cost_histories", "sku"),
    ("material_costs", "sku"),
    ("invoice_items", "sku"),
    ("invoice_item_aliases", "sku"),
    ("inventory_snapshots", "sku"),
    ("inventory_reflection_logs", "sku"),
    ("price_adjustment_log", "sku"),
    ("rms_push_failures", "sku"),
    ("image_requests", "sku"),
    ("work_statuses", "sku"),
    ("ads_launch", "sku"),
    ("taotaro_order_channels", "sku"),
    ("seo_keywords", "product_sku"),
    ("review_campaigns", "product_sku"),
]


class RenameSkuIn(BaseModel):
    old: str
    new: str
    # 楽天の商品管理番号も一緒に変える（空なら触らない）
    rakuten_item_url: Optional[str] = None


@router.post("/products/rename-sku")
def rename_sku(body: RenameSkuIn, request: Request, db: Session = Depends(get_db)):
    """商品のSKUを、参照している表ごとまとめて名前変えする。

    楽天に登録した商品管理番号と、この道具のSKUがずれると、別の商品の
    数字を見てしまう（y141 を楽天でパキラに使ったのに、道具では石鹸置きの
    ままだった）。直すには商品マスタだけでなく、文字列で覚えている表も
    一緒に変えないと履歴が切れる。
    """
    import json as _json
    from sqlalchemy import text as _text

    old = (body.old or "").strip()
    new = (body.new or "").strip()
    if not old or not new or old == new:
        raise HTTPException(400, "変える前と後のSKUを入れてください")

    p = (db.query(RakutenProduct)
         .filter(RakutenProduct.sku == old, RakutenProduct.is_active.is_(True))
         .first())
    if not p:
        raise HTTPException(404, f"{old} が見つかりません")
    if db.query(RakutenProduct).filter(RakutenProduct.sku == new).first():
        raise HTTPException(400, f"{new} は既に使われています")

    p.sku = new
    if body.rakuten_item_url is not None:
        p.rakuten_item_url = body.rakuten_item_url.strip()

    # 名前の中でSKUを呼んでいるもの（「〜 y141_1 の付属品」など）
    renamed_names = 0
    for q in db.query(RakutenProduct).filter(RakutenProduct.name.contains(old)).all():
        q.name = q.name.replace(old, new)
        renamed_names += 1

    # セット・付属品の紐付けはJSONの中にSKUで入っている
    fixed_links = 0
    for q in db.query(RakutenProduct).all():
        for field in ("set_components", "purchase_components"):
            raw = getattr(q, field, None)
            if not raw or old not in raw:
                continue
            try:
                items = _json.loads(raw)
            except Exception:
                continue
            hit = False
            for it in items if isinstance(items, list) else []:
                if isinstance(it, dict) and it.get("sku") == old:
                    it["sku"] = new
                    hit = True
            if hit:
                setattr(q, field, _json.dumps(items, ensure_ascii=False))
                fixed_links += 1
        if getattr(q, "order_lot_group", None) == old:
            q.order_lot_group = new
            fixed_links += 1

    # 文字列で覚えている表
    moved = {}
    for table, col in SKU_REFS:
        # 1表ずつ区切って流す。Postgresは1回でも失敗すると、そのあとの
        # 書き換えが全部できなくなるので、失敗した表だけ捨てて先へ進む
        try:
            with db.begin_nested():
                r = db.execute(
                    _text(f"UPDATE {table} SET {col} = :new WHERE {col} = :old"),
                    {"new": new, "old": old})
            if r.rowcount:
                moved[table] = r.rowcount
        except Exception as e:
            # まだ無い表は飛ばす。ここで止めると途中まで変えた状態で残る
            import logging
            logging.getLogger("rakuten").warning(
                f"[rename-sku] {table} は飛ばしました: {e}")

    log_activity(db, request, "update", "rakuten_product", p.id,
                 f"SKUの名前変え: {old} → {new}", sku=new)
    db.commit()
    return {"ok": True, "old": old, "new": new,
            "rakuten_item_url": p.rakuten_item_url,
            "names": renamed_names, "links": fixed_links, "moved": moved}


@router.delete("/products/{product_id}")
def delete_product(product_id: int, request: Request, db: Session = Depends(get_db)):
    p = db.query(RakutenProduct).filter(RakutenProduct.id == product_id).first()
    if not p:
        raise HTTPException(404)
    p.is_active = False
    log_activity(db, request, "delete", "rakuten_product", p.id, f"商品マスタ削除: {p.sku} {p.name or ''}", sku=p.sku)
    db.commit()
    return {"ok": True}

@router.patch("/products/{product_id}/stock")
def update_stock(product_id: int, body: dict, request: Request, db: Session = Depends(get_db)):
    p = db.query(RakutenProduct).filter(RakutenProduct.id == product_id).first()
    if not p:
        raise HTTPException(404)
    if "stock" in body:
        before = p.stock
        p.stock = body["stock"]
        log_activity(db, request, "stock_change", "rakuten_product", p.id, f"実在庫を手動変更: {p.sku} {before}→{p.stock}", sku=p.sku)
    if "inbound" in body:
        p.inbound = body["inbound"]
    if "sales_30_recent" in body:
        p.sales_30_recent = body["sales_30_recent"]
    if "sales_30_prev" in body:
        p.sales_30_prev = body["sales_30_prev"]
        p.sales_updated_at = _now_jst()
    db.commit()
    return {"ok": True}


# ============================================================
# Order Recommendations（発注推奨リスト）
# ============================================================

def _parent_ordered_from_components(product, ordered_by_sku: dict) -> int:
    """親発注品の「あと何セット来るか」を、構成品の発注済から出す。

    構成品が自分のSKUを持つ商品は、発注済もそのSKUで残る（入荷が
    そのSKUで来るため）。親のSKUだけを見ていると発注済が0に見えて、
    まだ来ていないのに次の発注を勧めてしまう。

    セットは全部の構成品が揃って初めて1セットなので、在庫の計算と
    同じく、構成品ごとのセット数のうち一番少ないものを採る。
    """
    try:
        comps = json.loads(product.set_components or "[]")
    except Exception:
        return 0
    req: dict[str, int] = {}
    for c in comps:
        c_sku = (c.get("sku") or "").strip()
        if c_sku:
            req[c_sku] = req.get(c_sku, 0) + (c.get("qty") or 1)
    if not req:
        return 0
    sets = None
    for c_sku, c_qty in req.items():
        n = int(ordered_by_sku.get(c_sku, 0) or 0) // max(1, c_qty)
        sets = n if sets is None else min(sets, n)
    return sets or 0


def _ordered_by_sku_stage(db):
    """未納品の発注数をSKU×ステージ（発注済1/発注済2）ごとに集計"""
    rows = (
        db.query(RakutenOrderHistory.sku, RakutenOrderHistory.stage, func.sum(RakutenOrderHistory.qty))
        .filter(RakutenOrderHistory.is_delivered == False, RakutenOrderHistory.is_deleted == False)
        .group_by(RakutenOrderHistory.sku, RakutenOrderHistory.stage)
        .all()
    )
    o1, o2 = {}, {}
    for sku, stage, qty in rows:
        target = o2 if stage == 2 else o1  # stageがNULLの既存データは発注済1扱い
        target[sku] = target.get(sku, 0) + (qty or 0)
    return o1, o2


def _daily_avg_from_table(db, exclude_start=None, exclude_end=None) -> dict[str, dict]:
    """rakuten_daily_salesから7日・30日・前30日(31〜60日前)のSKU別日販を算出（在庫切れ日を除外）。
    戻り値: {sku: {"avg_7": float, "avg_30": float, "avg_prev_30": float}}

    exclude_start/end を渡すと、その期間（スーパーセール等）を在庫切れ日と同じ扱いで
    除外する。分母の日数からも差し引くので、セール中の跳ねた販売数に引きずられて
    日販が過大にならない。
    """
    from app.models.rakuten_daily_sales import RakutenDailySales
    today = date.today()
    cutoff_60 = today - timedelta(days=60)
    cutoff_30 = today - timedelta(days=30)
    cutoff_7 = today - timedelta(days=7)
    rows = db.query(
        RakutenDailySales.sku,
        RakutenDailySales.sale_date,
        RakutenDailySales.qty,
        RakutenDailySales.is_stockout,
    ).filter(RakutenDailySales.sale_date >= cutoff_60).all()
    if not rows:
        return {}

    def in_excluded(d) -> bool:
        if not exclude_start or not exclude_end:
            return False
        return exclude_start <= d <= exclude_end

    sku_data: dict[str, dict] = {}
    for sku, sale_date, qty, is_stockout in rows:
        # セール期間は在庫切れ日と同様に「なかった日」として扱う
        if in_excluded(sale_date):
            is_stockout = True
        if sku not in sku_data:
            sku_data[sku] = {
                "sum_7": 0, "sum_30": 0, "sum_prev_30": 0,
                "stockout_7": 0, "stockout_30": 0, "stockout_prev_30": 0,
            }
        if sale_date >= cutoff_30:
            if is_stockout:
                sku_data[sku]["stockout_30"] += 1
                if sale_date >= cutoff_7:
                    sku_data[sku]["stockout_7"] += 1
            else:
                sku_data[sku]["sum_30"] += qty or 0
                if sale_date >= cutoff_7:
                    sku_data[sku]["sum_7"] += qty or 0
        else:
            if is_stockout:
                sku_data[sku]["stockout_prev_30"] += 1
            else:
                sku_data[sku]["sum_prev_30"] += qty or 0
    result = {}
    for sku, d in sku_data.items():
        eff_7 = max(7 - d["stockout_7"], 1)
        eff_30 = max(30 - d["stockout_30"], 1)
        eff_prev = max(30 - d["stockout_prev_30"], 1)
        result[sku] = {
            "avg_7": round(d["sum_7"] / eff_7, 2),
            "avg_30": round(d["sum_30"] / eff_30, 2),
            "avg_prev_30": round(d["sum_prev_30"] / eff_prev, 2) if d["sum_prev_30"] > 0 else 0,
        }
    return result


def _season_by_sku(db, all_products, s_base, holiday, today=None) -> dict:
    """季節商品ごとに、今が仕入れ時かと、そのときの日販を出す。

    日販はセットページのぶんも集める。脇汗パッドのように単品が
    プールになっていると、単品SKUには受注が立たず、去年の実績を
    そのSKUで探しても0件になるため。
    """
    from app.models.rakuten_daily_sales import RakutenDailySales
    from app.services.rakuten_season import season_info

    targets = [p for p in all_products if getattr(p, "seasonal", False)]
    if not targets:
        return {}

    # どのページの売上を、どの単品に足すか（set_components の逆引き）
    sources: dict[str, list] = {}
    for p in all_products:
        if not p.set_components:
            continue
        try:
            comps = json.loads(p.set_components) if isinstance(p.set_components, str) else (p.set_components or [])
        except Exception:
            comps = []
        for c in comps:
            unit_sku = c.get("sku", "")
            if not unit_sku:
                continue
            sources.setdefault(unit_sku, []).append((p.sku, c.get("qty", 1) or 1))

    # 去年の同じ時期まで遡る。季節が1年先の商品でも届くよう500日分見る
    today = today or date.today()
    cutoff = today - timedelta(days=500)
    rows = db.query(
        RakutenDailySales.sku,
        RakutenDailySales.sale_date,
        RakutenDailySales.qty,
        RakutenDailySales.is_stockout,
    ).filter(RakutenDailySales.sale_date >= cutoff).all()

    by_sku: dict[str, dict] = {}
    stockout: dict[str, set] = {}
    for sku, sale_date, qty, is_stockout in rows:
        if is_stockout:
            stockout.setdefault(sku, set()).add(sale_date)
        else:
            d = by_sku.setdefault(sku, {})
            d[sale_date] = d.get(sale_date, 0) + (qty or 0)

    out = {}
    for p in targets:
        # 自分の売上＋自分を中身に持つページの売上×個数
        sums: dict = {}
        for src_sku, mult in [(p.sku, 1)] + sources.get(p.sku, []):
            for d, q in (by_sku.get(src_sku) or {}).items():
                sums[d] = sums.get(d, 0) + q * mult
        s_item = _calc_settings_for(p, s_base, holiday)
        info = season_info(
            p, sums, stockout.get(p.sku, set()),
            lead_days=s_item.lead_days,
            target_days=s_item.target_days,
            today=today,
        )
        if info:
            out[p.sku] = info
    return out


def _season_avg(season_by_sku: dict, product) -> float:
    """発注計算へ渡す季節日販。時期外は0（今までどおりの動き）。"""
    info = season_by_sku.get(product.sku)
    if not info or info.phase == "off":
        return 0.0
    return info.daily_avg


# スーパーセールの何日前から、前回SSの販売数を自動で上乗せするか。
# 設定を入れ忘れてSSのぶんを仕入れないまま本番を迎えたことがあるので、
# 春節と同じく、何もしなくても近づいたら勝手に増えるようにする
SS_AUTO_BEFORE_DAYS = 30


def _ss_dates(y: int, m: int):
    """SSの開始日と最終日（4日20時〜11日2時なので、日付では4日〜10日）。"""
    from datetime import date as _date
    return _date(y, m, 4), _date(y, m, 10)


def _ss_auto_info(db, today=None):
    """次のSSまで SS_AUTO_BEFORE_DAYS 日以内なら、上乗せに使う前回SSを返す。

    戻り値 {next_key, next_start, prev_key, prev_start, prev_end, days_left} / 期間外なら None
    """
    from datetime import date as _date, timedelta as _td
    today = today or _date.today()
    starts = []
    for y in (today.year - 1, today.year, today.year + 1):
        for m in (3, 6, 9, 12):
            starts.append((y, m))
    nxt = next(((y, m) for y, m in starts if _ss_dates(y, m)[0] > today), None)
    if not nxt:
        return None
    nstart = _ss_dates(*nxt)[0]
    days_left = (nstart - today).days
    if days_left > SS_AUTO_BEFORE_DAYS:
        return None
    i = starts.index(nxt)
    prev = starts[i - 1]
    ps, pe = _ss_dates(*prev)
    return {
        "next_key": f"{nxt[0]}-{nxt[1]:02d}", "next_start": nstart,
        "prev_key": f"{prev[0]}-{prev[1]:02d}", "prev_start": ps, "prev_end": pe,
        "days_left": days_left,
    }


def _ss_manual_b(settings_row) -> bool:
    return bool(settings_row.super_sale_enabled
                and (settings_row.super_sale_mode or "A") == "B"
                and settings_row.super_sale_start and settings_row.super_sale_end)


def _ss_prev_sales(db, info) -> dict[str, int]:
    """前回SSのSKU別販売数。保存済みのSS集計があればそれ、無ければ日別販売から出す。"""
    from app.models.rakuten_ss_sales import RakutenSsSales
    rows = db.query(RakutenSsSales).filter(
        RakutenSsSales.ss_period == info["prev_key"]).all()
    if rows:
        return {r.sku: int(r.qty or 0) for r in rows}
    from app.models.rakuten_daily_sales import RakutenDailySales
    from sqlalchemy import func as sa_func
    rows = (
        db.query(RakutenDailySales.sku, sa_func.sum(RakutenDailySales.qty))
        .filter(RakutenDailySales.sale_date >= info["prev_start"],
                RakutenDailySales.sale_date <= info["prev_end"])
        .group_by(RakutenDailySales.sku).all()
    )
    return {sku: int(t or 0) for sku, t in rows}


def _ss_auto_out(db, settings_row, auto_by_sku: dict):
    """画面に出すための形。手動の反映モードを使っているときは出さない。"""
    if _ss_manual_b(settings_row):
        return {"enabled": False}
    info = _ss_auto_info(db)
    if not info:
        return {"enabled": False}
    return {
        "enabled": True,
        "next_key": info["next_key"],
        "next_start": info["next_start"].isoformat(),
        "days_left": info["days_left"],
        "prev_key": info["prev_key"],
        "items": sum(1 for v in auto_by_sku.values() if v > 0),
        "total": sum(auto_by_sku.values()),
    }


def _super_sale_qty_by_sku(db, settings_row) -> dict[str, int]:
    """反映モード（B）のとき、設定した期間の販売実績をSKU別に集計する。

    商品ごとに手入力させると数百件では現実的でないので、日別販売数から
    自動で出す。期間を設定するだけで発注数に反映される。
    """
    if not _ss_manual_b(settings_row):
        # 手動の設定が無くても、SSの1か月前からは前回SSの実績を自動で使う
        info = _ss_auto_info(db)
        return _ss_prev_sales(db, info) if info else {}
    start, end = settings_row.super_sale_start, settings_row.super_sale_end

    from app.models.rakuten_daily_sales import RakutenDailySales
    from sqlalchemy import func as sa_func

    rows = (
        db.query(RakutenDailySales.sku, sa_func.sum(RakutenDailySales.qty))
        .filter(RakutenDailySales.sale_date >= start, RakutenDailySales.sale_date <= end)
        .group_by(RakutenDailySales.sku)
        .all()
    )
    return {sku: int(total or 0) for sku, total in rows}


def _super_sale_add_qty(settings_row, product, auto_by_sku: dict) -> int:
    """反映モード（B）のとき、その商品に上乗せするセール販売数を返す。

    基本は期間中の実績から自動で出す。商品マスタに手入力があればそちらを優先する
    （まだ実績が無い新商品などに備えた上書き用）。
    """
    if not _ss_manual_b(settings_row) and not auto_by_sku:
        return 0
    manual = getattr(product, "super_sale_qty", 0) or 0
    if manual > 0:
        return manual
    return auto_by_sku.get(product.sku, 0)


def _china_holiday_effect(settings_row, today=None):
    """中国の長期休暇で伸びるリードタイムを出す。

    春節と国慶節は工場が止まるので、その期間をまたぐ発注は入荷が遅れる。
    遅れるぶんを lead_days に足すと、休暇が近づくほど発注数が自然に増え、
    休暇を過ぎれば勝手に元へ戻る。
    """
    from app.services.china_holiday import order_lead_effect
    from datetime import date as _date

    today = today or _date.today()
    return order_lead_effect(
        today,
        settings_row.lead_days or 0,
        # 次の発注までの間隔。在庫を何日分持つかの設定をそのまま使う
        review_days=settings_row.target_days or 30,
        cny_before=getattr(settings_row, "cny_closed_before", 7) or 0,
        cny_after=getattr(settings_row, "cny_closed_after", 15) or 0,
        national_days=getattr(settings_row, "national_closed_days", 7) or 0,
    )


def _china_holiday_out(eff):
    """画面に出すための形。"""
    return {
        "enabled":             eff.extra_days > 0,
        "base_lead_days":      eff.base_lead_days,
        "effective_lead_days": eff.effective_lead_days,
        "plan_lead_days":      eff.plan_lead_days,
        "extra_days":          eff.extra_days,
        "reason":              eff.reason,
        "arrival_date":        eff.arrival_date.isoformat() if eff.arrival_date else None,
        "next_name":           eff.next_period.name if eff.next_period else None,
        "next_start":          eff.next_period.start.isoformat() if eff.next_period else None,
        "next_end":            eff.next_period.end.isoformat() if eff.next_period else None,
    }


@router.get("/china-holiday/preview")
def china_holiday_preview(
    lead_days: int = 20,
    target_days: int = 30,
    cny_before: int = 7,
    cny_after: int = 15,
    national_days: int = 7,
):
    """設定画面用。保存前の値でも効き目を確かめられるようにする。

    画面側で同じ計算を書くと実際の発注数とズレるので、ここで出す。
    """
    from app.services.china_holiday import order_lead_effect, closed_periods
    from datetime import date as _date

    today = _date.today()
    eff = order_lead_effect(today, lead_days, target_days, cny_before, cny_after, national_days)

    upcoming = []
    for p in closed_periods(today.year, today.year + 1, cny_before, cny_after, national_days):
        if p.end < today:
            continue
        upcoming.append({
            "name": p.name, "start": p.start.isoformat(),
            "end": p.end.isoformat(), "days": p.days,
        })
    return {"today": today.isoformat(), "effect": _china_holiday_out(eff), "upcoming": upcoming[:4]}


def _calc_settings_for(p, base: RakutenCalcSettings, holiday) -> RakutenCalcSettings:
    """その商品の計算設定。納期を個別に決めている商品だけ差し替える。

    仕入先を変えて納期が変わっても、中国の長期休暇で止まるぶんは
    同じようにかかるので、休暇の延長日数は足したまま残す。
    """
    override = getattr(p, "lead_days_override", None)
    if not override:
        return base
    return replace(base, lead_days=int(override) + holiday.extra_days)


def _order_extras(kw: dict, s_item: RakutenCalcSettings, holiday) -> dict:
    """提案発注数のうち、何がいくつ増やしているかを出す。

    画面の帯には「合計で何個増やしている」としか出ておらず、1商品ごとに
    いくつ増えているかが分からなかった。式をもう一度書くとズレるので、
    条件だけ外して同じ計算をやり直し、その差を見る。
      通常 … セールの上乗せも休暇の延長も季節もしない数
      季節 … 去年の同じ時期の日販を使ったぶんで増えた数
      休暇 … 納期を伸ばしたぶんで増えた数
      SS   … 前回スーパーセールの実績を足して増えた数
    4つを足すと提案発注数になる。
    """
    plain_s = replace(s_item,
                      lead_days=max(1, s_item.lead_days - (holiday.extra_days or 0)))
    bare = {**kw, "super_sale_qty": 0, "season_daily_avg": 0}
    no_ss = {**kw, "super_sale_qty": 0}
    normal = calc_rakuten_order(**bare, s=plain_s).order_qty
    with_season = calc_rakuten_order(**no_ss, s=plain_s).order_qty
    with_cny = calc_rakuten_order(**no_ss, s=s_item).order_qty
    full = calc_rakuten_order(**kw, s=s_item).order_qty
    return {"qty_normal": normal,
            "add_season": max(0, with_season - normal),
            "add_cny": max(0, with_cny - with_season),
            "add_ss": max(0, full - with_cny)}


def _apply_order_lots(items: list, sku_to_product: dict) -> None:
    """固定ロットの商品を、ロットの数ちょうどに直す（items を書き換える）。

    「この数でしか売らない」仕入先がある。さらに、色違いを合わせて
    1ロットという買い方もある（介護シューズのグレーM・Sで合計500個）。
    order_lot_group が同じ商品を1つのまとまりとして扱い、
    どれか1つでも発注時期が来ていれば、まとまり全体を発注にする。

    振り分けは日販の比。売れている色に多く行く。日販が全部0のときは
    頭割りにする（比が出せないため）。丸めで合計がロットからずれないよう、
    最後の1件で帳尻を合わせる。
    """
    groups: dict = {}
    for it in items:
        p = sku_to_product.get(it.get("sku"))
        lot = getattr(p, "order_lot", None) if p else None
        if not lot or int(lot) <= 0:
            continue
        key = (getattr(p, "order_lot_group", None) or "").strip()
        groups.setdefault(key or f"__sku__{it['sku']}", []).append((it, int(lot)))

    for key, members in groups.items():
        if not any(it.get("needs_order") for it, _ in members):
            continue
        # 同じまとまりで違う数が入っていたら、多いほうに合わせる（足りないと買えない）
        lot = max(l for _, l in members)
        weights = [max(0.0, float(it.get("daily_avg") or 0)) for it, _ in members]
        total = sum(weights)
        if total <= 0:
            weights = [1.0] * len(members)
            total = float(len(members))
        given = 0
        last = len(members) - 1
        for i, (it, _) in enumerate(members):
            qty = lot - given if i == last else int(round(lot * weights[i] / total))
            if i != last:
                given += qty
            it["order_qty"] = max(0, qty)
            it["needs_order"] = True
            it["order_lot"] = lot
            it["order_lot_group"] = "" if key.startswith("__sku__") else key


def _super_sale_exclusion(settings_row):
    """除外モード（A）のときだけ、日販から除くセール期間を返す。

    反映モード（B）は「通常の発注数に上乗せ」なので、日販からは除かない
    （除いたうえで上乗せすると二重に補正してしまう）。
    """
    if not settings_row.super_sale_enabled:
        return None, None
    if (settings_row.super_sale_mode or "A") != "A":
        return None, None
    return settings_row.super_sale_start, settings_row.super_sale_end


@router.get("/orders/recommendations")
def get_recommendations(db: Session = Depends(get_db)):
    settings_row = _get_or_create_settings(db)
    ss_start, ss_end = _super_sale_exclusion(settings_row)
    ss_qty_by_sku = _super_sale_qty_by_sku(db, settings_row)
    sku_daily_avgs = _daily_avg_from_table(db, ss_start, ss_end)
    # 中国の長期休暇ぶんリードタイムを延ばす（休暇が無い時期は延長0で素通り）
    holiday = _china_holiday_effect(settings_row)
    s = RakutenCalcSettings(
        lead_days=holiday.plan_lead_days,
        target_days=settings_row.target_days,
        safety_stock_rate=settings_row.safety_stock_rate,
        # 入荷までの日数より早い段階で発注しないと間に合わないので、
        # リードタイムが伸びたぶんだけ発注タイミングの閾値も広げる。
        # 休暇が無い時期は extra_days が0なので、いつもの閾値のまま。
        # （max(閾値, リードタイム+目標日数) にすると、休暇と関係ない
        #   時期まで閾値が上がって、年中ずっと発注の出方が変わってしまう）
        threshold_days=(settings_row.threshold_days or 0) + holiday.extra_days,
    )

    # 発注済み（未納品）の数量をSKU×ステージごとに集計
    ordered1_by_sku, ordered2_by_sku = _ordered_by_sku_stage(db)

    # 全商品を取得
    all_products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    sku_to_product = {p.sku: p for p in all_products}
    # 季節商品。時期が近い商品だけ、去年の同じ時期の日販を持ってくる
    season_by_sku = _season_by_sku(db, all_products, s, holiday)

    # 「親発注品」= is_component=False かつ buy_url あり かつ set_components あり
    # （例: y34=3本セット、y15=天使の羽+風船セット）→ セットごと仕入れる商品
    parent_orders: dict[str, RakutenProduct] = {
        p.sku: p for p in all_products
        if not p.is_component
        and (p.buy_url or "").strip()
        and p.set_components
    }

    # 親発注品のset_components内SKU → 個別に推奨リストへ出さない
    parent_comp_skus: set[str] = set()
    for p in parent_orders.values():
        try:
            comps = json.loads(p.set_components or "[]")
            parent_comp_skus.update(c["sku"] for c in comps if c.get("sku"))
        except Exception:
            pass

    # セット商品の販売実績を構成単品SKUへ按分（親発注品は除く）
    # バリエーション（例: y76_b-w）が参照する単品（例: y76_black）は、
    # is_component=False（一覧に表示する単品）でも日販計算には合算する
    unit_sales: dict[str, dict] = {}
    referenced_skus: set[str] = set()

    for p in all_products:
        if not p.set_components:
            continue
        if p.sku in parent_orders:
            continue  # 親発注品は後で別処理
        try:
            comps = json.loads(p.set_components or "[]")
        except Exception:
            comps = []
        for c in comps:
            unit_sku = c.get("sku", "")
            qty = c.get("qty", 1) or 1
            if not unit_sku:
                continue
            referenced_skus.add(unit_sku)
            if unit_sku not in unit_sales:
                unit_sales[unit_sku] = {"recent": 0, "prev": 0}
            unit_sales[unit_sku]["recent"] += (p.sales_30_recent or 0) * qty
            unit_sales[unit_sku]["prev"]   += (p.sales_30_prev   or 0) * qty

    # 親発注品の販売数 = 親自身の直販 + コンポーネントSKUの直販合計
    for p_sku, p in parent_orders.items():
        try:
            comps = json.loads(p.set_components or "[]")
        except Exception:
            comps = []
        comp_recent = sum(
            (sku_to_product[c["sku"]].sales_30_recent or 0) * (c.get("qty", 1) or 1)
            for c in comps if c.get("sku") and c["sku"] in sku_to_product
        )
        comp_prev = sum(
            (sku_to_product[c["sku"]].sales_30_prev or 0) * (c.get("qty", 1) or 1)
            for c in comps if c.get("sku") and c["sku"] in sku_to_product
        )
        unit_sales[p_sku] = {
            "recent": (p.sales_30_recent or 0) + comp_recent,
            "prev":   (p.sales_30_prev   or 0) + comp_prev,
        }

    # buy_url あり + 親発注品のコンポーネントでない + (内部管理SKU or バリエーションから参照される単品 or 通常単品)
    singles = [
        p for p in all_products
        if (p.buy_url or "").strip()
        and p.sku not in parent_comp_skus
        and p.sku not in parent_orders
        and not (not p.is_component and p.set_components)  # セット販売商品（parent_ordersに入らなかったもの）は除外
        and not getattr(p, "is_material", False)  # 発送資材は販売商品ではないので発注推奨に出さない
        and not getattr(p, "is_promo", False)  # 販促品も同様に発注推奨対象外
        # 終売。在庫は売り切るが、もう仕入れないので推奨には出さない
        and not getattr(p, "discontinued", False)
    ]

    # 通常単品 + 親発注品を合わせて計算
    all_order_items = singles + list(parent_orders.values())

    items = []
    for p in all_order_items:
        ordered_1 = ordered1_by_sku.get(p.sku, 0)
        ordered_2 = ordered2_by_sku.get(p.sku, 0)
        # 親発注品は、構成品のSKUで残った発注済も自分のぶんとして数える
        if p.sku in parent_orders:
            ordered_1 += _parent_ordered_from_components(p, ordered1_by_sku)
            ordered_2 += _parent_ordered_from_components(p, ordered2_by_sku)
        ordered = ordered_1 + ordered_2
        agg = unit_sales.get(p.sku, {})
        sales_recent = agg.get("recent", 0)
        sales_prev   = agg.get("prev",   0)
        da = sku_daily_avgs.get(p.sku, {})
        kw = dict(
            stock=p.stock or 0,
            inbound=0,
            ordered=ordered,
            sales_30_recent=sales_recent,
            sales_30_prev=sales_prev,
            super_sale_qty=_super_sale_add_qty(settings_row, p, ss_qty_by_sku),
            sales_90=p.sales_90 or 0,
            stockout_days_90=p.stockout_days_90 or 0,
            daily_avg_7=da.get("avg_7", 0),
            daily_avg_30=da.get("avg_30", 0),
            daily_avg_prev_30=da.get("avg_prev_30", 0),
            season_daily_avg=_season_avg(season_by_sku, p),
        )
        # 納期をこの商品だけ変えている場合はそちらで計算する
        s_item = _calc_settings_for(p, s, holiday)
        calc = calc_rakuten_order(**kw, s=s_item)
        extras = _order_extras(kw, s_item, holiday)
        try:
            sc_parsed = json.loads(p.set_components) if p.set_components else []
        except Exception:
            sc_parsed = []
        # 発注時期が来ていない行も、いったん全部入れておく。固定ロットは
        # 色違いを合算するので、片方だけ時期が来ている場合に、もう片方の
        # 行がここで落ちていると振り分けられない。絞るのはロットを当てたあと
        items.append({
            "product_id":      p.id,
            "sku":             p.sku or "",
            "name":            p.name or "",
            "jan_code":        p.jan_code or "",
            "buy_url":         p.buy_url or "",
            "set_size":        p.set_size or 1,
            "set_components":  sc_parsed,
            "stock":           p.stock or 0,
            "inbound":         ordered,
            "inbound_1":       ordered_1,
            "inbound_2":       ordered_2,
            "ordered":         ordered,
            "ordered_1":       ordered_1,
            "ordered_2":       ordered_2,
            "total_stock":     calc.total_stock,
            "daily_avg":       calc.daily_avg,
            "daily_avg_7":     calc.daily_avg_7,
            "daily_avg_30":    calc.daily_avg_30,
            "days_left":       calc.days_left,
            "growth_rate":     calc.growth_rate,
            "predicted_30":    calc.predicted_30,
            "lead_sales":      calc.lead_sales,
            "safety_stock":    calc.safety_stock,
            "order_qty":       calc.order_qty,
            "needs_order":     calc.needs_order,
            # 提案発注数の内訳。何でいくつ増えているかを行ごとに出す
            "qty_normal":      extras["qty_normal"],
            "add_season":      extras["add_season"],
            "add_cny":         extras["add_cny"],
            "add_ss":          extras["add_ss"],
            "season":          season_out(season_by_sku.get(p.sku)),
            "season_applied":  calc.season_applied,
            "sales_30_recent": sales_recent,
            "sales_30_prev":   sales_prev,
            # 固定ロットの商品だけ、下で数と印が入る
            "order_lot":       None,
            "order_lot_group": "",
        })

    # 固定ロット（「この数でしか買えない」仕入先）をここで当てる
    _apply_order_lots(items, sku_to_product)
    items = [x for x in items if x["needs_order"]]

    return {
        "items": items,
        "settings": RakutenSettingsSchema.model_validate(settings_row),
        "china_holiday": _china_holiday_out(holiday),
        "super_sale_auto": _ss_auto_out(db, settings_row, ss_qty_by_sku),
    }


@router.get("/orders/all-products")
def get_all_products_order(db: Session = Depends(get_db)):
    """全商品（is_component=False）を発注推奨リストと同じ形式で返す"""
    settings_row = _get_or_create_settings(db)
    ss_start, ss_end = _super_sale_exclusion(settings_row)
    ss_qty_by_sku = _super_sale_qty_by_sku(db, settings_row)
    sku_daily_avgs = _daily_avg_from_table(db, ss_start, ss_end)
    # 中国の長期休暇ぶんリードタイムを延ばす（休暇が無い時期は延長0で素通り）
    holiday = _china_holiday_effect(settings_row)
    s = RakutenCalcSettings(
        lead_days=holiday.plan_lead_days,
        target_days=settings_row.target_days,
        safety_stock_rate=settings_row.safety_stock_rate,
        # 入荷までの日数より早い段階で発注しないと間に合わないので、
        # リードタイムが伸びたぶんだけ発注タイミングの閾値も広げる。
        # 休暇が無い時期は extra_days が0なので、いつもの閾値のまま。
        # （max(閾値, リードタイム+目標日数) にすると、休暇と関係ない
        #   時期まで閾値が上がって、年中ずっと発注の出方が変わってしまう）
        threshold_days=(settings_row.threshold_days or 0) + holiday.extra_days,
    )
    ordered1_by_sku, ordered2_by_sku = _ordered_by_sku_stage(db)
    all_products = db.query(RakutenProduct).filter(
        RakutenProduct.is_active == True,
    ).all()
    season_by_sku = _season_by_sku(db, all_products, s, holiday)

    internalSkus = set(p.sku for p in all_products if p.is_component)

    # セット商品の販売実績を構成単品SKUへ按分（recommendationsと同じロジック）
    unit_sales: dict[str, dict] = {}
    for p in all_products:
        if not p.set_components:
            continue
        try:
            comps = json.loads(p.set_components or "[]")
        except Exception:
            comps = []
        for c in comps:
            unit_sku = c.get("sku", "")
            qty = c.get("qty", 1) or 1
            if not unit_sku:
                continue
            if unit_sku not in unit_sales:
                unit_sales[unit_sku] = {"recent": 0, "prev": 0}
            unit_sales[unit_sku]["recent"] += (p.sales_30_recent or 0) * qty
            unit_sales[unit_sku]["prev"]   += (p.sales_30_prev   or 0) * qty

    # is_component=False・buy_urlあり（内部SKUのみ除外、セット組・本体はすべて表示）
    # 発送資材(is_material)・販促品(is_promo)は販売商品ではないので在庫一覧にも出さない
    targets = sorted(
        [
            p for p in all_products
            if not p.is_component
            and not getattr(p, "is_material", False)
            and not getattr(p, "is_promo", False)
            and (p.buy_url or "").strip()
        ],
        key=lambda p: p.sku or ""
    )
    items = []
    for p in targets:
        ordered_1 = ordered1_by_sku.get(p.sku, 0)
        ordered_2 = ordered2_by_sku.get(p.sku, 0)
        # 親発注品（セットごと仕入れる商品）は、構成品のSKUで残った
        # 発注済も自分のぶんとして数える。発注推奨リストと条件を揃える
        if not p.is_component and (p.buy_url or "").strip() and p.set_components:
            ordered_1 += _parent_ordered_from_components(p, ordered1_by_sku)
            ordered_2 += _parent_ordered_from_components(p, ordered2_by_sku)
        ordered = ordered_1 + ordered_2
        agg = unit_sales.get(p.sku, {})
        sales_recent = agg.get("recent", 0) or (p.sales_30_recent or 0)
        sales_prev   = agg.get("prev",   0) or (p.sales_30_prev   or 0)
        da = sku_daily_avgs.get(p.sku, {})
        kw = dict(
            stock=p.stock or 0,
            inbound=0,
            ordered=ordered,
            sales_30_recent=sales_recent,
            sales_30_prev=sales_prev,
            super_sale_qty=_super_sale_add_qty(settings_row, p, ss_qty_by_sku),
            sales_90=getattr(p, 'sales_90', None) or 0,
            stockout_days_90=getattr(p, 'stockout_days_90', None) or 0,
            daily_avg_7=da.get("avg_7", 0),
            daily_avg_30=da.get("avg_30", 0),
            daily_avg_prev_30=da.get("avg_prev_30", 0),
            season_daily_avg=_season_avg(season_by_sku, p),
        )
        # 納期をこの商品だけ変えている場合はそちらで計算する
        s_item = _calc_settings_for(p, s, holiday)
        calc = calc_rakuten_order(**kw, s=s_item)
        # 終売は発注数を出さないので、内訳も出さない
        extras = ({"qty_normal": 0, "add_season": 0, "add_cny": 0, "add_ss": 0}
                  if getattr(p, "discontinued", False)
                  else _order_extras(kw, s_item, holiday))
        sc_parsed = []
        if p.set_components:
            try:
                sc_parsed = json.loads(p.set_components) if isinstance(p.set_components, str) else (p.set_components or [])
            except Exception:
                sc_parsed = []
        items.append({
            "product_id":      p.id,
            "sku":             p.sku or "",
            "name":            p.name or "",
            "buy_url":         p.buy_url or "",
            "set_components":  sc_parsed,
            "stock":           p.stock or 0,
            "inbound":         ordered,
            "inbound_1":       ordered_1,
            "inbound_2":       ordered_2,
            "ordered":         ordered,
            "ordered_1":       ordered_1,
            "ordered_2":       ordered_2,
            "total_stock":     calc.total_stock,
            "daily_avg":       calc.daily_avg,
            "daily_avg_7":     calc.daily_avg_7,
            "daily_avg_30":    calc.daily_avg_30,
            "days_left":       calc.days_left,
            "growth_rate":     calc.growth_rate,
            # 終売は在庫を売り切るだけなので、発注数を出さない。
            # ここから数を拾って発注してしまうのを防ぐ
            "order_qty":       0 if getattr(p, "discontinued", False) else calc.order_qty,
            "needs_order":     False if getattr(p, "discontinued", False) else calc.needs_order,
            "discontinued":    bool(getattr(p, "discontinued", False)),
            # 提案発注数の内訳。何でいくつ増えているかを行ごとに出す
            "qty_normal":      extras["qty_normal"],
            "add_season":      extras["add_season"],
            "add_cny":         extras["add_cny"],
            "add_ss":          extras["add_ss"],
            "season":          season_out(season_by_sku.get(p.sku)),
            "season_applied":  calc.season_applied,
            "sales_30_recent": sales_recent,
            "sales_30_prev":   sales_prev,
            "order_lot":       None,
            "order_lot_group": "",
        })
    # 固定ロット（「この数でしか買えない」仕入先）を、この一覧にも当てる
    _apply_order_lots(items, {p.sku: p for p in all_products})
    return {
        "items": items,
        "settings": RakutenSettingsSchema.model_validate(settings_row),
        "china_holiday": _china_holiday_out(holiday),
        "super_sale_auto": _ss_auto_out(db, settings_row, ss_qty_by_sku),
    }


# ============================================================
# Order History（発注済みリスト）
# ============================================================

class RakutenOrderIn(BaseModel):
    sku:       str
    name:      Optional[str] = None
    qty:       int
    stage:     Optional[int] = None  # 未指定なら自動振り分け（未納品ありなら発注済2）
    ordered_at: Optional[date] = None
    memo:      Optional[str] = None

class RakutenOrderOut(BaseModel):
    id:          int
    sku:         str
    name:        Optional[str] = None
    qty:         int
    stage:       Optional[int] = 1
    ordered_at:  Optional[date] = None
    is_delivered: bool
    memo:        Optional[str] = None

    class Config:
        from_attributes = True

@router.get("/orders/history", response_model=List[RakutenOrderOut])
def list_orders(db: Session = Depends(get_db)):
    return (
        db.query(RakutenOrderHistory)
        .filter(
            RakutenOrderHistory.is_deleted == False,
            RakutenOrderHistory.is_delivered == False,
        )
        .order_by(RakutenOrderHistory.ordered_at.desc())
        .all()
    )

@router.post("/orders/history", response_model=RakutenOrderOut)
def create_order(data: RakutenOrderIn, db: Session = Depends(get_db)):
    if data.stage in (1, 2):
        stage = data.stage
    else:
        # 同一SKUに未納品の発注が残っていれば追加発注 → 発注済2
        has_pending = db.query(RakutenOrderHistory).filter(
            RakutenOrderHistory.sku == data.sku,
            RakutenOrderHistory.is_deleted == False,
            RakutenOrderHistory.is_delivered == False,
        ).first() is not None
        stage = 2 if has_pending else 1
    o = RakutenOrderHistory(
        sku=data.sku,
        name=data.name,
        qty=data.qty,
        stage=stage,
        ordered_at=data.ordered_at or date.today(),
        memo=data.memo,
    )
    db.add(o)
    db.commit()
    db.refresh(o)
    return o

@router.patch("/orders/history/{order_id}/stage")
def update_order_stage(order_id: int, body: dict, db: Session = Depends(get_db)):
    """発注済1⇔発注済2の切り替え"""
    stage = body.get("stage")
    if stage not in (1, 2):
        raise HTTPException(400, "stageは1か2を指定してください")
    o = db.query(RakutenOrderHistory).filter(RakutenOrderHistory.id == order_id).first()
    if not o:
        raise HTTPException(404)
    o.stage = stage
    db.commit()
    return {"ok": True, "stage": stage}

@router.patch("/orders/history/{order_id}/qty")
def update_order_qty(order_id: int, body: dict, db: Session = Depends(get_db)):
    qty = body.get("qty")
    if qty is None or not isinstance(qty, (int, float)) or int(qty) < 0:
        raise HTTPException(400, "qtyは0以上の整数を指定してください")
    o = db.query(RakutenOrderHistory).filter(RakutenOrderHistory.id == order_id).first()
    if not o:
        raise HTTPException(404)
    o.qty = int(qty)
    db.commit()
    return {"ok": True, "qty": o.qty}

# 出荷から日本着までの実測は最長19日、発注から着くまでで最長29日。
# それを大きく超えて出荷済みのままの便は、記録が無いだけで届いている
_SHIPPED_ARRIVED_DAYS = 45


def _shipped_long_ago(send_order: dict) -> bool:
    from datetime import datetime as _dt, timezone as _tz
    raw = send_order.get("updated_at") or send_order.get("created_at")
    if not raw:
        return False
    try:
        t = _dt.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return False
    if t.tzinfo is None:
        t = t.replace(tzinfo=_tz.utc)
    return (_dt.now(_tz.utc) - t).days > _SHIPPED_ARRIVED_DAYS


def _send_arrived_map(db: Session, pages: int = 5) -> tuple:
    """便ごとに「もう日本にあるか」を返す。 (届いた便のsid集合, 見えている便のsid集合)

    タオタロウの便は「出荷済み」で止まる。「受け取り済み」は使っていないので、
    その状態だけを見ると、出荷したものが全部まだ来ていないことになる。
    実際、突き合わせで36件すべてが「足りない」と出ていた。

    日本に着いた日はこちらの配送依頼が持っているので、そちらを正とする。
    """
    from app.models.shipment_order import ShipmentOrder
    from app.services import taotaro

    ours = (db.query(ShipmentOrder)
            .filter(ShipmentOrder.received_at.isnot(None)).all())
    received_keys = set()
    for o in ours:
        for k in (str(o.order_no or ""), str(o.tracking_no or "")):
            if k:
                received_keys.add(k)

    arrived, known = set(), set()
    for page in range(1, max(1, pages) + 1):
        d = taotaro.list_send_orders(page=page, limit=100)
        for x in d.get("items") or []:
            sid = x.get("sid")
            if sid is None:
                continue
            known.add(sid)
            state, sn = x.get("state"), str(x.get("sn") or "")
            if state == 3:                       # 受け取り済み
                arrived.add(sid)
            elif state == 2:                     # 出荷済み。着いたかはこちらの記録で
                if str(sid) in received_keys or (sn and sn in received_keys):
                    arrived.add(sid)
                elif _shipped_long_ago(x):
                    # 配送依頼の記録を付け始める前の古い便。記録が無いだけで
                    # とっくに届いている。実測の最長29日を大きく超えたものは
                    # 届いたものとして扱う（残すと発注済が何倍にも膨らむ）
                    arrived.add(sid)
        if not d.get("has_more_pages"):
            break
    return arrived, known


def _taotaro_open_by_sku(db: Session, days: int = 120, max_pages: int = 12) -> dict:
    """タオタロウの注文を自社SKUに割り当てて、「まだ届いていない数」を数える。

    管理番号（out_id）で引ければ確実だが、入れずに出した古い注文が大半なので、
    URLと色・サイズでも引く。荷受けの取り込みと同じ照合を使うので、
    同じURLの色違いも見分けられる（同じ便で28明細すべて当たっている）。

    注文には「日本に着いた」という状態が無く、便に載ったあとは
    配送依頼提出済のまま止まる。便の状態まで見ないと、到着済みのものを
    「まだ来る」と数えてしまう。
    """
    from datetime import datetime as _dt, timedelta as _td
    from app.services import taotaro
    from app.api.routes.welfare import _match_product, _product_indexes

    coming_states = {1, 2, 3, 4, 7, 8, 9}   # 買付中〜倉庫内
    in_send_state = 5                        # 便に載った
    # 便が日本に着いたかどうか。タオタロウ側は「出荷済み」で止まるので、
    # こちらの配送依頼の入荷日も見る。
    # 一覧に見当たらない便は古い便なので、届いたものとして扱う。
    # 「分からないから、まだ来る」にすると、何か月も前の注文まで
    # 発注済に数えてしまう（実際それで18,800個と出た）
    arrived_sids, known_sids = _send_arrived_map(db, pages=5)

    start = int((_dt.now() - _td(days=days)).timestamp())

    idx = _product_indexes(db)
    found: dict = {}
    for page in range(1, max_pages + 1):
        d = taotaro.list_orders(page=page, limit=100, start_time=start)
        for o in d["items"]:
            product, _ = _match_product(taotaro.order_match_row(o), *idx)
            if not product:
                continue
            st = o.get("state")
            if st in coming_states:
                coming = True
            elif st == in_send_state:
                sid = o.get("sid")
                coming = (sid in known_sids) and (sid not in arrived_sids)
            else:
                coming = False
            e = found.setdefault(product.sku, {"found": 0, "open": 0})
            e["found"] += 1
            if coming:
                # タオタロウの数量は「個」。発注済は販売単位なので割る
                unit = product.set_size or 1
                qty = int(o.get("quantity") or 0)
                e["open"] += qty // unit if unit > 1 else qty
        if not d["has_more_pages"]:
            break
    return found


class SyncTaotaroIn(BaseModel):
    # 既定は見るだけ。閉じるときだけ明示的に false にする
    dry_run: bool = True


@router.post("/orders/sync-taotaro")
def sync_orders_with_taotaro(data: SyncTaotaroIn, request: Request,
                             db: Session = Depends(get_db)):
    """発注済をタオタロウの実際の注文と突き合わせる。

    発注済は「あと何個来るか」として発注数の計算に効く。閉じ忘れが残ると
    足りているように見えて、次の発注が遅れる。実際、37件1,125個ぶんが
    何か月も残っていた。

    タオタロウ側には注文ごとの状態があるので、そちらを正として比べる。
    多すぎるぶんは古い発注から閉じる。少ないぶんは記録漏れなので、
    こちらでは足さずに報告だけする（勝手に発注を作ると事故になる）。

    自社の管理番号（out_id）で引く。入れずに出した古い注文は引けないので、
    1件も見つからないSKUは触らない。0個と「分からない」は違う。
    """
    from app.services import taotaro
    if not taotaro.is_configured():
        raise HTTPException(502, "タオタロウのトークンが未設定です")

    rows = (db.query(RakutenOrderHistory)
            .filter(RakutenOrderHistory.is_delivered == False,
                    RakutenOrderHistory.is_deleted == False)
            .order_by(RakutenOrderHistory.ordered_at.asc(),
                      RakutenOrderHistory.id.asc()).all())
    by_sku: dict = {}
    for r in rows:
        by_sku.setdefault(r.sku or "", []).append(r)

    try:
        stat = _taotaro_open_by_sku(db)
    except taotaro.TaotaroError as e:
        raise HTTPException(502, e.message)

    # 付属品は本体と一緒に発注するもので、数が合わないのが普通。
    # （y91_case は耳栓のケース。本体より多く発注する）
    # 「足りない」と毎回出ても手の打ちようがないので、報告から外す。
    comp_skus = {p.sku for p in db.query(RakutenProduct)
                 .filter(RakutenProduct.is_component == True).all() if p.sku}

    over, short, unknown, closed = [], [], [], []
    for sku, recs in by_sku.items():
        info = stat.get(sku) or {}
        ours = sum(int(r.qty or 0) for r in recs)
        if info.get("error") or not info.get("found"):
            unknown.append({"sku": sku, "ours": ours,
                            "reason": info.get("error")
                            or "タオタロウ側に見当たらない（注文が古いか、商品の仕入URLが違う）"})
            continue
        theirs = int(info.get("open") or 0)
        if theirs == ours:
            continue
        if theirs > ours:
            # 付属品は本体と別に発注するので、多いのは正常
            if sku not in comp_skus:
                short.append({"sku": sku, "ours": ours, "theirs": theirs,
                              "missing": theirs - ours})
            continue

        gap = ours - theirs
        picked, left = [], gap
        for r in recs:                       # 古い順
            if left <= 0:
                break
            picked.append(r)
            left -= int(r.qty or 0)
        # 端数が出る組み合わせは触らない。中途半端に閉じると数が合わなくなる
        if left != 0:
            unknown.append({"sku": sku, "ours": ours, "theirs": theirs,
                            "reason": "発注の単位が合わず、きれいに閉じられない"})
            continue
        over.append({
            "sku": sku, "ours": ours, "theirs": theirs, "close": gap,
            "records": [{"id": r.id, "qty": r.qty,
                         "ordered_at": r.ordered_at.isoformat()
                         if r.ordered_at else None} for r in picked],
        })
        if not data.dry_run:
            for r in picked:
                r.is_deleted = True
                log_activity(db, request, "delete", "rakuten_order", r.id,
                             f"タオタロウと突き合わせて発注済を解消: {r.sku} 数量{r.qty}",
                             sku=r.sku)
                closed.append(r.id)

    if closed:
        db.commit()
    return {
        "dry_run": data.dry_run,
        "over": over, "short": short, "unknown": unknown,
        "closed": len(closed),
        "over_qty": sum(x["close"] for x in over),
    }


@router.get("/orders/pending-taotaro")
def pending_orders_taotaro(db: Session = Depends(get_db)):
    """未納品の発注が、タオタロウ側で今どうなっているかを返す。

    入荷記録から推測すると「どの発注に対する入荷か」が決められない。
    タオタロウには注文ごとの状態・入庫日・どの便に入ったかが残っているので、
    推測せずに確かめられる。

    自社の管理番号（out_id）で引く。発注時に入れていない古い注文は
    引けないので、その場合は「タオタロウ側に見つからない」と返す。
    """
    from app.services import taotaro
    if not taotaro.is_configured():
        raise HTTPException(502, "タオタロウのトークンが未設定です")

    pending = (db.query(RakutenOrderHistory)
               .filter(RakutenOrderHistory.is_delivered == False,
                       RakutenOrderHistory.is_deleted == False)
               .order_by(RakutenOrderHistory.ordered_at.asc()).all())
    skus = sorted({o.sku for o in pending if o.sku})

    # 倉庫まで届いている状態。ここから先は「発注したものが存在する」ことが確か
    at_warehouse = {4, 5, 7, 8, 9}
    on_the_way = {1, 2, 3}

    by_sku: dict = {}
    for sku in skus:
        try:
            orders = taotaro.find_orders_by_out_id(sku, limit=50)
        except taotaro.TaotaroError as e:
            by_sku[sku] = {"error": e.message, "orders": []}
            continue
        by_sku[sku] = {"error": "", "orders": orders}

    out = []
    for o in pending:
        info = by_sku.get(o.sku or "", {"error": "", "orders": []})
        orders = info["orders"]
        arrived = sum(int(x.get("quantity") or 0) for x in orders
                      if x.get("state") in at_warehouse)
        coming = sum(int(x.get("quantity") or 0) for x in orders
                     if x.get("state") in on_the_way)
        out.append({
            "id": o.id, "sku": o.sku, "name": o.name, "qty": o.qty,
            "stage": o.stage,
            "ordered_at": o.ordered_at.isoformat() if o.ordered_at else None,
            "error": info["error"],
            "found": len(orders),
            "qty_at_warehouse": arrived,
            "qty_on_the_way": coming,
            "orders": [{
                "oid": x.get("oid"), "sid": x.get("sid"),
                "qty": x.get("quantity"),
                "state": x.get("state"), "state_label": x.get("state_label"),
                "created_at": (x.get("created_at") or "")[:10],
                "arrived_at": (x.get("arrived_at") or "")[:10],
            } for x in orders][:10],
        })
    return {"items": out, "count": len(out),
            "note": "倉庫到着＝入庫済み・配送依頼提出済など。途中＝買付中・ショップから出荷など"}


@router.get("/orders/stale-pending")
def stale_pending_orders(db: Session = Depends(get_db)):
    """入荷したのに閉じていない発注を探す。

    入荷処理では発注履歴を古い順に消し込んでいるが、発注の記録を
    あとから入れた場合など、消し込まれずに残ることがある。
    実際、マウスピースケースの120個が入荷後も発注済に残っていた。

    発注済は「あと何個来るか」として発注数の計算に効くので、
    残っていると足りているように見えて、次の発注が遅れる。

    判定は「その発注日より後に、発注数以上の入荷がある」。
    別の発注ぶんの入荷を数えてしまうことがあるので、自動では閉じない。
    """
    from app.models.inventory_reflection_log import InventoryReflectionLog

    pending = (db.query(RakutenOrderHistory)
               .filter(RakutenOrderHistory.is_delivered == False,
                       RakutenOrderHistory.is_deleted == False)
               .all())
    if not pending:
        return {"items": [], "count": 0}

    skus = {o.sku for o in pending if o.sku}
    logs = (db.query(InventoryReflectionLog)
            .filter(InventoryReflectionLog.sku.in_(skus)).all()) if skus else []
    by_sku: dict = {}
    for lg in logs:
        by_sku.setdefault(lg.sku, []).append(lg)

    out = []
    for o in pending:
        if not o.sku or not o.ordered_at:
            continue
        after = [lg for lg in by_sku.get(o.sku, [])
                 if lg.created_at and lg.created_at.date() > o.ordered_at]
        got = sum(int(lg.received_qty or 0) for lg in after)
        if got < (o.qty or 0):
            continue
        out.append({
            "id": o.id, "sku": o.sku, "name": o.name,
            "qty": o.qty, "stage": o.stage,
            "ordered_at": o.ordered_at.isoformat() if o.ordered_at else None,
            "received_after": got,
            # 何を見てそう判断したのかを出す。これが無いと信じて押せない
            "receipts": [{
                "date": lg.created_at.date().isoformat() if lg.created_at else None,
                "qty": lg.received_qty,
                "source": lg.source_label,
            } for lg in sorted(after, key=lambda x: x.created_at)][:5],
        })
    out.sort(key=lambda x: (x["ordered_at"] or "", x["sku"]))
    return {"items": out, "count": len(out)}


@router.patch("/orders/history/{order_id}/deliver")
def mark_delivered(order_id: int, db: Session = Depends(get_db)):
    o = db.query(RakutenOrderHistory).filter(RakutenOrderHistory.id == order_id).first()
    if not o:
        raise HTTPException(404)
    o.is_delivered = True
    db.commit()
    return {"ok": True}

@router.delete("/orders/history/{order_id}")
def delete_order(order_id: int, request: Request, db: Session = Depends(get_db)):
    o = db.query(RakutenOrderHistory).filter(RakutenOrderHistory.id == order_id).first()
    if not o:
        raise HTTPException(404)
    o.is_deleted = True
    log_activity(db, request, "delete", "rakuten_order", o.id, f"発注削除: {o.sku} 数量{o.qty}", sku=o.sku)
    db.commit()
    return {"ok": True}


@router.post("/orders/migrate-legacy-inbound")
def migrate_legacy_inbound(body: Optional[dict] = None, db: Session = Depends(get_db)):
    """商品マスタに残っている旧発注済1/2を発注済みリストへ移行する。
    body: {"dry_run": true} ならプレビューのみ。{"dry_run": false} で移行して旧値を0にする。
    """
    body = body or {}
    dry_run = body.get("dry_run", True)
    ordered_at = date.today()
    if body.get("ordered_at"):
        try:
            ordered_at = date.fromisoformat(str(body.get("ordered_at"))[:10])
        except Exception:
            ordered_at = date.today()

    products = db.query(RakutenProduct).filter(
        RakutenProduct.is_active == True,
        RakutenProduct.is_component == False,
        RakutenProduct.is_material == False,  # 発送資材は発注対象に含めない
        RakutenProduct.is_promo == False,  # 販促品も発注対象に含めない
    ).order_by(RakutenProduct.sku.asc()).all()

    rows = []
    for p in products:
        if not (p.buy_url or "").strip() or _is_manufacturer_product(p):
            continue
        inbound_1 = p.inbound or 0
        inbound_2 = p.standard_stock or 0
        if inbound_1 <= 0 and inbound_2 <= 0:
            continue
        rows.append({
            "id": p.id,
            "sku": p.sku,
            "name": p.name,
            "inbound_1": inbound_1,
            "inbound_2": inbound_2,
        })
        if dry_run:
            continue
        if inbound_1 > 0:
            db.add(RakutenOrderHistory(
                sku=p.sku,
                name=p.name,
                qty=inbound_1,
                stage=1,
                ordered_at=ordered_at,
                memo=body.get("memo") or "旧発注済1から移行",
            ))
        if inbound_2 > 0:
            db.add(RakutenOrderHistory(
                sku=p.sku,
                name=p.name,
                qty=inbound_2,
                stage=2,
                ordered_at=ordered_at,
                memo=body.get("memo") or "旧発注済2から移行",
            ))
        p.inbound = 0
        p.standard_stock = 0

    if not dry_run:
        db.commit()

    return {
        "dry_run": dry_run,
        "count": len(rows),
        "total_inbound_1": sum(r["inbound_1"] for r in rows),
        "total_inbound_2": sum(r["inbound_2"] for r in rows),
        "rows": rows,
    }


# ============================================================
# Excel発注書ダウンロード（タオタロウ形式）
# ============================================================

@router.post("/orders/excel")
def download_order_excel(body: dict, db: Session = Depends(get_db)):
    """発注リストをタオタロウ形式Excelで出力

    航空便と船便が混ざっていてもExcelは1つにまとめ、航空便の行だけ備考に
    「航空便予定」を入れて区別する。同じ商品を航空5・船5のように分けたい場合は、
    items に同じSKUを shipping 違いで2件入れる。
    """
    from app.services.excel_export import build_rakuten_taotaro_excel
    order_items = body.get("items", [])  # [{sku, qty, shipping}, ...]
    record_history = bool(body.get("record_history"))
    default_shipping = (body.get("shipping") or "").strip()   # "air" | "sea" | ""

    def with_shipping_note(note: str, shipping: str) -> str:
        """航空便の行だけ備考に印を付ける。元の備考があれば後ろに足す。"""
        if shipping != "air":
            return note or ""
        mark = "航空便予定"
        note = (note or "").strip()
        return f"{note} {mark}" if note else mark
    ordered_at = date.today()
    if body.get("ordered_at"):
        try:
            ordered_at = date.fromisoformat(str(body.get("ordered_at"))[:10])
        except Exception:
            ordered_at = date.today()

    excel_items = []
    history_items: dict[str, dict] = {}
    for oi in order_items:
        sku = oi.get("sku")
        try:
            qty = int(float(oi.get("qty", 0)))
        except Exception:
            qty = 0
        if not sku or not qty:
            continue
        item_shipping = (oi.get("shipping") or default_shipping or "").strip()
        p = db.query(RakutenProduct).filter(RakutenProduct.sku == sku).first()
        if not p:
            continue
        # 発注済をどのSKUで残すか。入荷するSKUと揃えないと、いつまでも
        # 消えずに「まだ来る」と誤解したまま次の発注が止まる。
        # 構成品が自分のSKUを持つなら、そのSKUでそのまま入ってくるので
        # 構成品ごとに残す。自分のSKUを持たない部材は親のSKUで入るので、
        # 発注1件につき親で1行だけ残す（部材の数だけ増やさない）。
        # 同じ商品を航空・船に分けたときは、便ごとに別の発注として残す。
        recorded_parent = False

        def _hist(h_sku: str, h_name: str, h_qty: int):
            if not record_history or h_qty <= 0:
                return
            key = (h_sku, item_shipping)
            h = history_items.setdefault(
                key, {"sku": h_sku, "name": h_name, "qty": 0, "shipping": item_shipping}
            )
            h["qty"] += h_qty
        # 本体行（set_componentsありかつspec空の場合はスキップ）
        if not (p.set_components and not (p.spec or "").strip()):
            _hist(sku, p.name, qty)           # 販売単位（セット数）で残す
            recorded_parent = True
            # 発注数は販売単位（セット数）。タオタロウへ渡す数量は仕入単位（個数）なので
            # セット入数(set_size)を掛ける（例: y79 2枚セット×40 → 80個）。
            # セット商品(set_components)は構成品行の qty×comp_qty 側で換算されるため、
            # この掛け算は単体商品（set_sizeで管理・セット商品はset_size=1運用）にだけ効く
            excel_items.append({
                "buy_url":       p.buy_url or "",
                "supplier_spec": getattr(p, "supplier_spec", "") or "",
                "spec":          p.spec or "",
                "qty":           qty * (p.set_size or 1),
                "price":         p.price or 0,
                "customer_memo": p.customer_memo or "",
                "notes":         with_shipping_note(p.notes, item_shipping),
            })
        # set_components + purchase_componentsを展開して追加行として出力
        try:
            comps = json.loads(p.set_components or "[]")
        except Exception:
            comps = []
        try:
            pcomps = json.loads(getattr(p, 'purchase_components', None) or "[]")
        except Exception:
            pcomps = []
        def _resolve_x(c):
            """この構成品がどの仕入先商品・どの色かを、マスタも見て確定する。"""
            u = c.get("buy_url", "") or ""
            sp = c.get("supplier_spec", "") or ""
            cs = c.get("sku")
            if cs and (not u or not sp):
                cp = db.query(RakutenProduct).filter(RakutenProduct.sku == cs).first()
                if cp and cp.is_component:
                    u = u or cp.buy_url or ""
                    sp = sp or getattr(cp, "supplier_spec", "") or ""
            return u, sp

        for comp in _merge_purchase_components(comps, pcomps, _resolve_x):
            comp_sku = comp.get("sku")
            # set_components内に直接情報がある場合はそちらを使う
            comp_url  = comp.get("buy_url", "")
            comp_spec = comp.get("supplier_spec", "")
            comp_price = comp.get("price", None)
            # なければ商品マスタから補完（is_componentのもののみ）
            if not comp_url or not comp_spec or comp_price is None:
                c = db.query(RakutenProduct).filter(RakutenProduct.sku == comp_sku).first() if comp_sku else None
                if c and c.is_component:
                    comp_url   = comp_url   or c.buy_url or ""
                    comp_spec  = comp_spec  or getattr(c, "supplier_spec", "") or ""
                    comp_price = comp_price if comp_price is not None else (c.price or 0)
                elif not comp_url:
                    continue  # URLも商品マスタもなければスキップ
            excel_items.append({
                "buy_url":       comp_url,
                "supplier_spec": comp_spec,
                "spec":          "",
                # 必要数を入数で割って切り上げる（10巻で1つのページから2巻だけ要るとき）
                "qty":           accessories.order_qty(qty, comp),
                "price":         comp_price or 0,
                "customer_memo": comp.get("customer_memo", ""),
                "notes":         with_shipping_note(comp.get("notes", ""), item_shipping),
            })
            if comp_sku:
                # その構成品のSKUでそのまま入荷する
                cp = db.query(RakutenProduct).filter(RakutenProduct.sku == comp_sku).first()
                _hist(comp_sku, (cp.name if cp else comp_sku),
                      accessories.order_qty(qty, comp))
            elif not recorded_parent:
                # 自分のSKUを持たない部材は親のSKUで入る。発注1件につき1行
                _hist(sku, p.name, qty)
                recorded_parent = True

    xls = build_rakuten_taotaro_excel(excel_items)
    if record_history and history_items:
        for item in history_items.values():
            has_pending = db.query(RakutenOrderHistory).filter(
                RakutenOrderHistory.sku == item["sku"],
                RakutenOrderHistory.is_deleted == False,
                RakutenOrderHistory.is_delivered == False,
            ).first() is not None
            # 便を履歴にも残す。同じ商品を航空・船に分けたとき、
            # どちらで何個頼んだのか後から追えないと入荷照合で困る
            # 船便が既定なので、印を付けるのは航空便だけにする
            ship_label = "航空便予定" if item.get("shipping") == "air" else ""
            base_memo = body.get("memo") or "発注Excelから登録"
            db.add(RakutenOrderHistory(
                sku=item["sku"],
                name=item["name"],
                qty=item["qty"],
                stage=2 if has_pending else 1,
                ordered_at=ordered_at,
                memo=f"{base_memo}（{ship_label}）" if ship_label else base_memo,
            ))
        db.commit()
    return StreamingResponse(
        io.BytesIO(xls),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=rakuten_order.xlsx"},
    )


# ============================================================
# CSV インポート / テンプレートDL
# ============================================================

CSV_COLUMNS = [
    "sku", "name", "jan_code", "spec", "buy_url", "supplier_spec", "price",
    "set_size", "rakuten_item_url", "rakuten_sku_id", "supplier", "standard_stock",
    "stock", "inbound", "sales_30_recent", "sales_30_prev",
    "customer_memo", "notes", "memo", "set_components", "purchase_components", "is_component",
    "is_material", "is_promo",
]

CSV_COLUMN_LABELS = {
    "sku":              "商品管理番号(URL)※必須",
    "name":             "商品名",
    "jan_code":         "JANコード",
    "spec":             "システム連携用SKU番号",
    "buy_url":          "仕入れURL",
    "supplier_spec":    "仕入れ仕様(中国語)",
    "price":            "単価(元)",
    "set_size":         "セット入数",
    "rakuten_item_url": "在庫管理番号",
    "rakuten_sku_id":   "楽天SKU管理番号",
    "supplier":         "仕入先",
    "standard_stock":   "発注済2",
    "stock":            "実在庫(手持ち)",
    "inbound":          "発注済1",
    "sales_30_recent":  "直近30日販売数",
    "sales_30_prev":    "60日前〜31日前の販売数",
    "customer_memo":    "お客様専用メモ",
    "notes":            "備考",
    "memo":             "内部メモ",
    "set_components":   "セット構成JSON(在庫連動用)",
    "purchase_components": "発注用付属品JSON(在庫連動しない)",
    "is_component":     "単品フラグ(TRUE/FALSE)",
    "is_material":      "発送資材フラグ(TRUE/FALSE)",
    "is_promo":         "販促品フラグ(TRUE/FALSE)",
}

@router.get("/products/csv/template")
def download_csv_template():
    """CSVテンプレートをダウンロード"""
    output = io.StringIO()
    writer = csv.writer(output)
    # ヘッダー行（日本語ラベル）
    writer.writerow([CSV_COLUMN_LABELS[c] for c in CSV_COLUMNS])
    # サンプル行
    writer.writerow([
        "ITEM-001", "サンプル商品A", "4900000000001", "レッド",
        "https://item.taobao.com/xxx", "12.5",
        "1", "https://item.rakuten.co.jp/shop/xxx/", "12345678-A", "タオタロウ", "50",
        "100", "0", "45", "40",
        "お客様専用メモ例", "備考例", "内部メモ例", "", "", "FALSE", "FALSE",
    ])
    output.seek(0)
    # BOM付きUTF-8でExcelで文字化けしないように
    content = "﻿" + output.getvalue()
    return StreamingResponse(
        io.BytesIO(content.encode("utf-8")),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=rakuten_products_template.csv"},
    )

@router.get("/products/csv/export")
def export_products_csv(db: Session = Depends(get_db)):
    """現在の商品マスタをCSVエクスポート"""
    products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).order_by(RakutenProduct.id).all()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([CSV_COLUMN_LABELS[c] for c in CSV_COLUMNS])
    for p in products:
        writer.writerow([
            p.sku or "", p.name or "", p.jan_code or "", p.spec or "",
            p.buy_url or "", getattr(p, "supplier_spec", "") or "",
            p.price if p.price is not None else "",
            p.set_size or 1,
            getattr(p, 'rakuten_item_url', '') or "",
            getattr(p, 'rakuten_sku_id', '') or "",
            getattr(p, 'supplier', '') or "",
            getattr(p, 'standard_stock', 0) or 0,
            p.stock or 0, p.inbound or 0,
            p.sales_30_recent or 0, p.sales_30_prev or 0,
            getattr(p, 'customer_memo', '') or "",
            getattr(p, 'notes', '') or "",
            p.memo or "",
            p.set_components or "",
            getattr(p, 'purchase_components', '') or "",
            "TRUE" if p.is_component else "FALSE",
            "TRUE" if getattr(p, "is_material", False) else "FALSE",
            "TRUE" if getattr(p, "is_promo", False) else "FALSE",
        ])
    output.seek(0)
    content = "﻿" + output.getvalue()
    return StreamingResponse(
        io.BytesIO(content.encode("utf-8")),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=rakuten_products.csv"},
    )

@router.post("/products/csv/import")
def import_products_csv(file: UploadFile = File(...), db: Session = Depends(get_db)):
    """CSVをアップロードして商品を一括登録・更新"""
    try:
        raw = file.file.read()
        # BOM除去 + デコード（UTF-8 / Shift-JIS 両対応）
        for enc in ("utf-8-sig", "shift_jis", "utf-8"):
            try:
                text = raw.decode(enc)
                break
            except Exception:
                continue
        else:
            raise HTTPException(400, "文字コードの読み取りに失敗しました（UTF-8またはShift-JISで保存してください）")
    except Exception as e:
        raise HTTPException(400, f"ファイル読み込みエラー: {e}")

    reader = csv.DictReader(io.StringIO(text))

    # ヘッダーを内部キー名にマッピング（日本語ラベル or 英語キー どちらでも受け付ける）
    label_to_key = {v: k for k, v in CSV_COLUMN_LABELS.items()}
    label_to_key["規定在庫数"] = "standard_stock"
    # 旧ラベル（輸送中系）のCSVも引き続き取り込めるようにエイリアスを残す
    label_to_key["輸送中"] = "inbound"
    label_to_key["輸送中1"] = "inbound"
    label_to_key["輸送中2"] = "standard_stock"
    label_to_key.update({k: k for k in CSV_COLUMNS})  # 英語キーもOK

    created = updated = skipped = 0
    errors = []

    for i, row in enumerate(reader, start=2):  # 2行目から（1行目はヘッダー）
        # ヘッダーを正規化
        normalized = {}
        for col, val in row.items():
            key = label_to_key.get((col or "").strip())
            if key:
                normalized[key] = (val or "").strip()

        sku = normalized.get("sku", "")
        if not sku:
            errors.append(f"{i}行目: SKUが空のためスキップ")
            skipped += 1
            continue

        def to_int(v, default=0):
            try: return int(float(v)) if v else default
            except: return default

        def to_float(v, default=None):
            try: return float(v) if v else default
            except: return default

        is_comp_raw = normalized.get("is_component", "").upper()
        is_component = is_comp_raw in ("TRUE", "1", "YES", "はい")
        data = {
            "name":             normalized.get("name") or None,
            "jan_code":         normalized.get("jan_code") or None,
            "spec":             normalized.get("spec") or None,
            "buy_url":          normalized.get("buy_url") or None,
            "supplier_spec":    normalized.get("supplier_spec") or None,
            "price":            to_float(normalized.get("price")),
            "set_size":         to_int(normalized.get("set_size"), 1),
            "rakuten_item_url": normalized.get("rakuten_item_url") or None,
            "rakuten_sku_id":   normalized.get("rakuten_sku_id") or None,
            "supplier":         normalized.get("supplier") or None,
            "standard_stock":   to_int(normalized.get("standard_stock"), 0),
            "stock":            to_int(normalized.get("stock"), 0),
            "inbound":          to_int(normalized.get("inbound"), 0),
            "sales_30_recent":  to_int(normalized.get("sales_30_recent"), 0),
            "sales_30_prev":    to_int(normalized.get("sales_30_prev"), 0),
            "customer_memo":    normalized.get("customer_memo") or None,
            "notes":            normalized.get("notes") or None,
            "memo":             normalized.get("memo") or None,
            "set_components":   normalized.get("set_components") or None,
            "purchase_components": normalized.get("purchase_components") or None,
            "is_component":     is_component,
        }
        # is_material列が無い古いCSVで既存の資材フラグを消さないよう、
        # 列が存在するときだけ更新対象に含める
        if "is_material" in normalized:
            data["is_material"] = normalized.get("is_material", "").upper() in ("TRUE", "1", "YES", "はい")
        if "is_promo" in normalized:
            data["is_promo"] = normalized.get("is_promo", "").upper() in ("TRUE", "1", "YES", "はい")

        existing = db.query(RakutenProduct).filter(RakutenProduct.sku == sku).first()
        if existing:
            for k, v in data.items():
                setattr(existing, k, v)
            updated += 1
        else:
            p = RakutenProduct(sku=sku, **data)
            db.add(p)
            created += 1

    db.commit()
    return {
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "errors": errors,
    }


# ============================================================
# 仕入れ管理（インボイスExcel読み込み）
# ============================================================

class RakutenInvoiceItemIn(BaseModel):
    sku: str
    name_jp: str = ""
    qty: int
    unit_price_cny: float
    buy_url: str = ""
    asin_memo: str = ""  # J列（ASIN/商品番号）：商品内訳メモ
    permit_col: int | None = None  # 手動で指定した申告欄番号（1始まり）
    goods_id: str = ""   # M列（商品ID）：箱单シートと突き合わせて送料を重量配賦する

class PermitColumnIn(BaseModel):
    col_no: int
    item_name: str = ""
    hs_code: str = ""
    cif_jpy: int = 0
    tariff_rate: float = 0.0
    tariff_rate_str: str = ""
    duty_jpy: int = 0
    # 欄ごとの内国消費税の実額。税率から再計算せずこの額を按分する
    consumption_tax_jpy: int = 0
    local_tax_jpy: int = 0
    bpr_coeff: float = 0.0

class RakutenInvoiceIn(BaseModel):
    invoice_no: str = ""
    invoice_date: str = ""
    exchange_rate: float
    domestic_freight: float = 0
    international_freight: float = 0
    import_tax_jpy: float = 0  # 輸入税合計（円）：関税＋消費税＋地方消費税
    items: List[RakutenInvoiceItemIn]
    permit_columns: List[PermitColumnIn] = []  # 許可書の申告欄情報（空=従来の一律按分）
    force_save: bool = False  # 検算NGでも承知の上で保存する
    # 箱シートから読んだ箱の計費重量と中身。あれば送料を重量で配る
    box_data: dict | None = None
    # 通関料（円）。船便は一律2000円、航空便は無し。許可書には載らない費用
    customs_fee_jpy: float = 0


def _num(value, default=0.0):
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace(",", "").strip())
    except Exception:
        return default


def _text(value) -> str:
    return str(value or "").strip()


def _code(value) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)) and float(value).is_integer():
        return str(int(value))
    return str(value).strip()


def _row_value(row, index, default=None):
    return row[index] if len(row) > index else default


def _url_key(url: str) -> str:
    value = (url or "").strip()
    if not value:
        return ""
    offer = re.search(r"/offer/(\d+)\.html", value)
    if offer:
        return f"1688:{offer.group(1)}"
    item = re.search(r"[?&]id=(\d+)", value)
    if item:
        return f"id:{item.group(1)}"
    return value.split("#", 1)[0].rstrip("/")


def _invoice_sheet(wb):
    for ws in wb.worksheets:
        if str(ws.title).strip().lower() in {"发票", "發票", "invoice"}:
            return ws
    for ws in wb.worksheets:
        for row in ws.iter_rows(min_row=1, max_row=80, values_only=True):
            joined = " ".join(_text(c) for c in row)
            if "Name of Commodity" in joined:
                return ws
    return wb.active


def _invoice_data_start(ws):
    candidate = None
    for i, row in enumerate(ws.iter_rows(min_row=1, max_row=100, values_only=True), 1):
        cells = [_text(c) for c in row]
        joined = " ".join(cells)
        if "Name of Commodity" in joined:
            candidate = i + 2
        if (
            any(c.upper() == "PCS" for c in cells)
            and any("Unit Price" in c or "单价" in c or "單價" in c for c in cells)
            and any("TOTAL Price" in c or "总价" in c or "總價" in c for c in cells)
        ):
            return i + 1
    return candidate


def _invoice_fee_amount(row):
    for value in reversed(row):
        amount = _num(value, None)
        if amount is not None:
            return amount
    return 0.0


def _parse_rakuten_invoice_workbook(wb):
    ws = _invoice_sheet(wb)

    invoice_no = ""
    for row in ws.iter_rows(min_row=1, max_row=20, values_only=True):
        for cell in row:
            value = _text(cell)
            if value.startswith("VIP") or value.startswith("GBVIP") or "VIP" in value:
                invoice_no = value
                break
        if invoice_no:
            break

    data_start = _invoice_data_start(ws)
    if not data_start:
        raise HTTPException(400, "インボイスの商品データが見つかりません")

    items = []
    for row in ws.iter_rows(min_row=data_start, values_only=True):
        first = _text(_row_value(row, 0))
        if first.startswith("TOTAL") or first.startswith("MADE IN"):
            break

        qty = _num(_row_value(row, 6))
        unit_price = _num(_row_value(row, 7))
        total_price = _num(_row_value(row, 8))
        if qty <= 0 or unit_price <= 0:
            continue

        invoice_code = _code(_row_value(row, 9))
        fallback_sku = _code(_row_value(row, 12)) or invoice_code
        # 商品URLはK列(SKU/URL)が基本だが、便によってはL列(1688链接)にしか
        # 記入されないことがあるため、URLらしい方を採用する
        buy_url = _text(_row_value(row, 10))
        if "http" not in buy_url:
            alt_url = _text(_row_value(row, 11))
            if "http" in alt_url:
                buy_url = alt_url
        items.append({
            "sku": fallback_sku,
            "name_jp": _text(_row_value(row, 2)) or _text(_row_value(row, 1)),
            "qty": int(qty),
            "unit_price_cny": unit_price,
            "total_price_cny": total_price or round(qty * unit_price, 2),
            "buy_url": buy_url,
            "asin_memo": invoice_code,
            # 箱单シートと突き合わせるキー。送料を重量で配るのに使う
            "goods_id": _code(_row_value(row, 12)),
        })

    if not items:
        raise HTTPException(400, "インボイスの商品データが見つかりません")

    added_value = domestic_freight = international_freight = 0.0
    for row in ws.iter_rows(min_row=data_start, values_only=True):
        joined = " ".join(_text(c) for c in row)
        if "Added Value" in joined or "增值" in joined or "増値" in joined:
            added_value += _invoice_fee_amount(row)
        elif "Domestic Freight" in joined or "国内运费" in joined or "国内送料" in joined:
            domestic_freight += _invoice_fee_amount(row)
        elif "International" in joined and ("Freight" in joined or "运费" in joined or "送料" in joined):
            international_freight += _invoice_fee_amount(row)

    # 箱シート（箱规・箱单）があれば送料を重量で配れる。無ければ従来の金額比
    box_data = invoice_calc.parse_box_sheets(wb)

    return {
        "invoice_no": invoice_no,
        # Added Value(増値費用=検品・ラベル貼付などの加工費)は便全体で1行にまとまっており
        # 商品ごとの内訳が無いため、国内送料と同じく金額比で按分する
        "domestic_freight": round(domestic_freight + added_value, 2),
        "added_value": round(added_value, 2),  # 内訳確認用
        "international_freight": round(international_freight, 2),
        "items": items,
        "box_data": box_data,
        "has_box_data": box_data.get("available", False),
        # 船便のインボイスには海運用の記入要点シートが付く。確実ではないので
        # 画面の初期値としてだけ使い、ユーザーが確認・変更できるようにする
        "shipping_method": invoice_calc.guess_shipping_method(wb),
        "customs_fee_sea_jpy": invoice_calc.CUSTOMS_FEE_SEA_JPY,
    }


def _permit_text(content: bytes) -> str:
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            return "\n".join(page.extract_text() or "" for page in pdf.pages)
    except Exception as e:
        raise HTTPException(400, f"輸入許可書読み込みエラー: {str(e)}")


def _permit_values(text: str):
    cny = 0.0
    m = re.search(r"仕入書価格\s+[A-Z]\s+-\s+CIF\s+-\s+CNY\s+-\s+([\d,\.]+)", text)
    if not m:
        m = re.search(r"CIF\s*-\s*CNY\s*-\s*([\d,\.]+)", text)
    if m:
        cny = float(m.group(1).replace(",", ""))

    exchange_rate = 0.0
    m = re.search(r"通貨レート\s+CNY\s*-\s*([0-9]+(?:\.[0-9]+)?)", text)
    if not m:
        m = re.search(r"CNY\s*-\s*([0-9]+(?:\.[0-9]+)?)", text)
    if m:
        exchange_rate = float(m.group(1))

    tax_total = 0
    m = re.search(r"納税額合計\s*[\\¥￥]?\s*([0-9,]+)", text)
    if m:
        tax_total = int(m.group(1).replace(",", ""))

    tax_values = sorted(
        [int(v.replace(",", "")) for v in re.findall(r"[\\¥￥]\s*([0-9]{1,3}(?:,[0-9]{3})+)", text)],
        reverse=True,
    )
    if not tax_total and tax_values:
        tax_total = max(tax_values)

    return {
        "permit_cny": cny,
        "exchange_rate": exchange_rate,
        "import_tax_jpy": tax_total,
        "tax_breakdown": tax_values[:10],
    }


def _parse_permit_columns(text: str) -> list[dict]:
    """輸入許可書から申告欄ごとの関税率等を抽出する（共通サービスへ委譲）。"""
    return invoice_calc.parse_permit_columns(text)


def _match_items_to_columns(items: list[dict], columns: list[dict]) -> list[int | None]:
    """インボイス商品を許可書の申告欄にマッチングする（共通サービスへ委譲）。"""
    return invoice_calc.match_items_to_columns(items, columns)


def _rakuten_products_by_unique_url(db: Session):
    rows = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    grouped = {}
    for p in rows:
        key = _url_key(p.buy_url or "")
        if key:
            grouped.setdefault(key, []).append(p)
    return {key: products[0] for key, products in grouped.items() if len(products) == 1}


def _find_invoice_product(db: Session, item: RakutenInvoiceItemIn):
    product = db.query(RakutenProduct).filter(
        RakutenProduct.sku == item.sku,
        RakutenProduct.is_active == True,
    ).first()
    if product:
        return product
    key = _url_key(item.buy_url)
    if not key:
        return None
    matches = db.query(RakutenProduct).filter(
        RakutenProduct.is_active == True,
        RakutenProduct.buy_url != None,
    ).all()
    matched = [p for p in matches if _url_key(p.buy_url or "") == key]
    return matched[0] if len(matched) == 1 else None


async def _permit_bytes(permit_file, permit_id, db) -> bytes:
    """許可書のPDFを、アップロードか保管済みかのどちらかから取る。"""
    if permit_file is not None:
        return await permit_file.read()
    if permit_id:
        from app.models.import_permit import ImportPermit
        row = db.query(ImportPermit).filter(ImportPermit.id == permit_id).first()
        if not row or not row.pdf:
            raise HTTPException(404, "保管された許可書が見つかりません")
        if (row.kind or "permit") != "permit":
            raise HTTPException(400, "これは輸入許可書ではありません（請求書です）")
        return row.pdf
    raise HTTPException(400, "輸入許可書を選んでください")


@router.post("/invoices/validate-pair")
async def rakuten_validate_pair(
    invoice_file: UploadFile = File(...),
    permit_file: Optional[UploadFile] = File(None),
    permit_id: Optional[int] = Form(None),
    db: Session = Depends(get_db),
):
    """インボイスXLSと輸入許可書のCNY合計が一致するか検証する。

    許可書はアップロードでも、保管してあるもの（permit_id）でもよい。
    メールから自動で貯めているので、ふだんは選ぶだけで済む。
    """
    import openpyxl
    inv_content = await invoice_file.read()
    try:
        wb = openpyxl.load_workbook(io.BytesIO(inv_content))
    except Exception as e:
        raise HTTPException(400, f"インボイス読み込みエラー: {str(e)}")

    parsed = _parse_rakuten_invoice_workbook(wb)
    goods_cny = sum((item["total_price_cny"] or item["qty"] * item["unit_price_cny"]) for item in parsed["items"])
    with_fees = goods_cny + (parsed["domestic_freight"] or 0) + (parsed["international_freight"] or 0)

    permit_content = await _permit_bytes(permit_file, permit_id, db)
    permit = _permit_values(_permit_text(permit_content))
    permit_cny = permit["permit_cny"]

    # 輸入許可書のCIFは商品代のみ(旧)／商品代＋諸費用(新)の両パターンがあるため近い方で判定
    goods_cny = round(goods_cny, 2)
    with_fees = round(with_fees, 2)
    if abs(with_fees - permit_cny) <= abs(goods_cny - permit_cny):
        total_cny = with_fees
    else:
        total_cny = goods_cny
    diff = abs(total_cny - permit_cny)
    ok = diff <= 1.0

    return {
        "ok": ok,
        "invoice_cny": total_cny,
        "permit_cny": permit_cny,
        "diff": round(diff, 2),
        "message": "照合OK" if ok else f"金額不一致（インボイス: {total_cny}元、輸入許可書: {permit_cny}元、差額: {round(diff,2)}元）",
    }


@router.post("/invoices/parse-pdf")
async def rakuten_parse_pdf(file: UploadFile = File(...)):
    """輸入許可証PDFから納税額合計・為替レート・申告欄ごとの関税率を抽出"""
    content = await file.read()
    text = _permit_text(content)
    values = _permit_values(text)
    permit_columns = _parse_permit_columns(text)
    return {
        "import_tax_jpy": values["import_tax_jpy"],
        "exchange_rate": values["exchange_rate"],
        "tax_breakdown": values["tax_breakdown"],
        "permit_columns": permit_columns,
    }


class RakutenTaotaroInvoiceIn(BaseModel):
    sid: int


def _fill_unmatched_from_taotaro(parsed: dict, db: Session) -> int:
    """インボイスで照合できなかった行を、同じ便のタオタロウ明細で埋める。

    インボイスの商品名は「Box」「Seat cushion」のように英語名だけのことがあり、
    URLも色違いで共通なので、インボイス単体では商品を決められない。
    同じ便の明細をAPIから取れば、色とサイズまで見て照合できる
    （実際この便では28明細すべて当たっている）。

    数量とURLが同じ行が複数あるときは、まだ使われていない商品から順に割り当てる。
    そうしないと、先に当たっている色をもう一度当ててしまう
    （例: 4折りクッションのブルーとグレーは同じURL・同じ数量・同じ単価）。
    """
    from app.services import taotaro
    from app.api.routes.welfare import _match_product, _product_indexes

    todo = [i for i in parsed["items"] if not i.get("sku")]
    if not todo or not taotaro.is_configured():
        return 0

    sn = (parsed.get("invoice_no") or "").strip()
    if not sn:
        return 0
    try:
        found = taotaro.list_send_orders(page=1, limit=20, keyword=sn)
        sid = next((x.get("sid") for x in (found.get("items") or [])
                    if str(x.get("sn") or "") == sn), None)
        if not sid:
            return 0
        rows = (taotaro.send_order_rows(sid) or {}).get("rows") or []
    except taotaro.TaotaroError:
        # APIが使えなくても、これまでどおり手で選べる。ここで止めない
        return 0

    idx = _product_indexes(db)
    pool: dict = {}
    for row in rows:
        product, _ = _match_product(row, *idx)
        if not product:
            continue
        key = (_url_key(row.get("buy_url") or ""), int(row.get("units") or 0))
        pool.setdefault(key, []).append(product)

    # すでにインボイス側で当たっているぶんは、その分だけ候補から外す
    for item in parsed["items"]:
        if not item.get("sku"):
            continue
        key = (_url_key(item.get("buy_url") or ""), int(item.get("qty") or 0))
        for p in pool.get(key, []):
            if p.sku == item["sku"]:
                pool[key].remove(p)
                break

    filled = 0
    for item in todo:
        key = (_url_key(item.get("buy_url") or ""), int(item.get("qty") or 0))
        cands = pool.get(key) or []
        if not cands:
            continue
        product = cands.pop(0)
        item["sku"] = product.sku
        item["name_jp"] = product.name or item.get("name_jp") or ""
        item["asin_memo"] = f"{item.get('asin_memo') or ''} -> {product.sku}（便の明細から）"
        filled += 1
    return filled


@router.post("/invoices/from-taotaro")
def rakuten_invoice_from_taotaro(data: RakutenTaotaroInvoiceIn,
                                 db: Session = Depends(get_db)):
    """インボイスのExcelを、手で落とさずAPIから取って解析する。

    仕様書には「請求書PDF」と書かれているが、実際に落ちてくるのは
    いつも添付してもらっているインボイスのExcelそのもので、
    箱ごとの寸法・重量まで入っている。つまり手で落としたものと同じ結果になり、
    国際送料も実測重量で配れる。

    解析はアップロードと同じ関数を通す。片方だけ直して結果がずれると、
    経路によって原価が変わってしまう。
    """
    from app.services import taotaro
    try:
        raw = taotaro.invoice_workbook(data.sid)
    except taotaro.TaotaroError as e:
        raise HTTPException(502, e.message)

    parsed = _rakuten_invoice_payload(raw, db)
    # 便の費用の内訳は画面で見せたい。確定値なので突き合わせの材料にもなる
    try:
        d = taotaro.get_send_order(data.sid)
        parsed["taotaro"] = {
            "sid": d.get("sid"), "sn": d.get("sn"),
            "state_label": d.get("state_label"),
            "count_weight": d.get("count_weight"),
            "delivery_name": d.get("delivery_name"),
            "fees": {"send_price": d.get("send_price"),
                     "server_fee": d.get("server_fee"),
                     "freight": d.get("freight"),
                     "customs_fee": d.get("customs_fee"),
                     "remote_fee": d.get("remote_fee"),
                     "total_send_fee": d.get("total_send_fee")},
        }
    except taotaro.TaotaroError:
        parsed["taotaro"] = None
    return parsed


@router.get("/invoices/stored-permit/{permit_id}")
def rakuten_stored_permit(permit_id: int, db: Session = Depends(get_db)):
    """保管してある輸入許可書を読む。

    戻り値は parse-pdf と同じ形。メールから自動で貯めているので、
    毎回ファイルを探して添付する必要がなくなる。
    """
    from app.models.import_permit import ImportPermit
    row = (db.query(ImportPermit)
           .filter(ImportPermit.id == permit_id).first())
    if not row or not row.pdf:
        raise HTTPException(404, "保管された許可書が見つかりません")
    if (row.kind or "permit") != "permit":
        raise HTTPException(400, "これは輸入許可書ではありません（請求書です）")
    text = _permit_text(row.pdf)
    values = _permit_values(text)
    return {
        "import_tax_jpy": values["import_tax_jpy"],
        "exchange_rate": values["exchange_rate"],
        "tax_breakdown": values["tax_breakdown"],
        "permit_columns": _parse_permit_columns(text),
        "permit_no": row.permit_no,
        "permit_date": row.permit_date,
        "permit_cny": row.permit_cny,
    }


# 便のインボイスから出した箱の要約。同じ便を何度も落とさないよう覚えておく。
# 出荷済みの便のインボイスは後から変わらないので、期限は設けない
_BOX_SUMMARY_CACHE: dict[int, dict] = {}


def _send_order_box_summary(sid: int) -> dict:
    """便のインボイスから実重量の合計と箱数を出す。

    輸入許可書に載っているのは実重量と個数。タオタロウの一覧に出ている
    重量は請求用（容積ぶんを含む）なので、そのままでは照合に使えない。
    箱シートの実重量を足したものが、許可書の貨物重量に当たる。
    """
    sid = int(sid)
    if sid in _BOX_SUMMARY_CACHE:
        return _BOX_SUMMARY_CACHE[sid]
    from app.services import taotaro
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(taotaro.invoice_workbook(sid)))
    except Exception:
        return {"ok": False, "actual_weight": 0.0, "box_count": 0}
    bd = invoice_calc.parse_box_sheets(wb)
    boxes = bd.get("boxes") or {}
    out = {
        "ok": bool(boxes),
        "actual_weight": round(
            sum(float(b.get("actual_weight") or 0) for b in boxes.values()), 3),
        "billing_weight": bd.get("total_billing_weight") or 0.0,
        "box_count": len(boxes),
    }
    if out["ok"]:
        _BOX_SUMMARY_CACHE[sid] = out
    return out


@router.get("/invoices/auto-waiting")
def rakuten_cost_auto_waiting(db: Session = Depends(get_db)):
    """自動で原価を出せなかった許可書。理由つきで返す。"""
    from app.services import rakuten_cost_watch
    return rakuten_cost_watch.waiting_list(db)


@router.post("/invoices/auto-skip/{permit_id}")
def rakuten_cost_auto_skip(permit_id: int, db: Session = Depends(get_db)):
    """この許可書はもう原価に配らない。手が要るものから外す。"""
    from app.services import rakuten_cost_watch
    return rakuten_cost_watch.skip(db, permit_id)


@router.post("/invoices/auto-retry/{permit_id}")
def rakuten_cost_auto_retry(permit_id: int, db: Session = Depends(get_db)):
    """止まっていた許可書を、もう一度自動で進めてみる。"""
    from app.services import rakuten_cost_watch
    return rakuten_cost_watch.retry(db, permit_id)


@router.get("/invoices/match-permit")
def rakuten_match_permit(permit_id: int, limit: int = 6,
                         db: Session = Depends(get_db)):
    """この輸入許可書がどの便のものかを探す。

    許可書の貨物重量・貨物個数と、便の実重量の合計・箱数を突き合わせる。
    金額より確実で、日付の推測も要らない。

    便のインボイスは1件ずつ落とすことになるので、入港日より前に出された便を
    日付の近い順に limit 件だけ見る。一度見た便は覚えておく。
    """
    from app.models.import_permit import ImportPermit
    from app.services import taotaro
    from app.services.permit_mail import parse_permit_cargo

    row = db.query(ImportPermit).filter(ImportPermit.id == permit_id).first()
    if not row or not row.pdf:
        raise HTTPException(404, "保管された許可書が見つかりません")

    # TWの許可書は、ファイル名（メールの件名）に便の追跡番号が入っている
    # （VIP6003075704_JBX1TW61986_許可書.pdf）。重さで探すより確実なので先に見る。
    # 重さは、許可書の貨物重量と便の実重量が数十kgずれることがあり外していた
    import re as _re
    m_sn = _re.search(r"(VIP\d{8,}|EA\d{9}CN)", f"{row.filename or ''} {row.mail_subject or ''}")
    if m_sn:
        want_sn = m_sn.group(1)
        try:
            for page in range(1, 4):
                d = taotaro.list_send_orders(page=page, limit=100)
                hit = next((o for o in d.get("items") or [] if (o.get("sn") or "") == want_sn), None)
                if hit:
                    return {"ok": True, "best_sid": hit.get("sid"), "by": "filename",
                            "candidates": [{"sid": hit.get("sid"), "sn": want_sn,
                                            "state_label": hit.get("state_label"),
                                            "weight_diff": 0}],
                            "message": f"許可書の名前にある便（{want_sn}）に決めました"}
                if not d.get("has_more_pages"):
                    break
        except taotaro.TaotaroError:
            pass

    cargo = parse_permit_cargo(_permit_text(row.pdf))
    if not cargo.get("cargo_weight"):
        return {"ok": False, "permit": cargo, "candidates": [],
                "message": "許可書から貨物重量を読めませんでした。便は手で選んでください。"}

    try:
        orders = taotaro.list_send_orders(page=1, limit=30).get("items") or []
    except taotaro.TaotaroError as e:
        raise HTTPException(502, e.message)

    arrival = cargo.get("arrival_date") or ""
    def _key(o):
        # 入港日に近い便から見る。作成日しか無いので、そこからの日数で測る
        d = str(o.get("created_at") or "")[:10]
        if not (arrival and d):
            return (1, 9999)
        return (0, abs((_d(arrival) - _d(d)).days)) if _d(arrival) and _d(d) else (1, 9999)

    def _d(v):
        try:
            return datetime.strptime(v, "%Y-%m-%d")
        except (ValueError, TypeError):
            return None

    ordered = sorted(orders, key=_key)[:max(1, min(int(limit), 12))]

    want_w = float(cargo["cargo_weight"])
    want_n = int(cargo.get("package_count") or 0)
    candidates = []
    for o in ordered:
        sid = o.get("sid")
        if not sid:
            continue
        b = _send_order_box_summary(sid)
        if not b.get("ok"):
            continue
        diff = round(b["actual_weight"] - want_w, 3)
        candidates.append({
            "sid": sid, "sn": o.get("sn"),
            "state_label": o.get("state_label"),
            "created_at": str(o.get("created_at") or "")[:10],
            "actual_weight": b["actual_weight"],
            "billing_weight": b["billing_weight"],
            "box_count": b["box_count"],
            "weight_diff": diff,
            "box_match": bool(want_n and b["box_count"] == want_n),
            # 1kg以内に収まり、箱数も合うものだけを「一致」と呼ぶ
            "match": bool(abs(diff) <= 1.0 and (not want_n or b["box_count"] == want_n)),
        })
        if candidates[-1]["match"]:
            break
    candidates.sort(key=lambda c: (not c["match"], abs(c["weight_diff"])))
    best = candidates[0] if candidates and candidates[0]["match"] else None
    return {"ok": bool(best), "permit": cargo, "candidates": candidates,
            "best_sid": best["sid"] if best else None,
            "message": "" if best else "合う便が見つかりませんでした。手で選んでください。"}


@router.get("/invoices/weight-check")
def rakuten_weight_check(sid: int, permit_id: int | None = None,
                         db: Session = Depends(get_db)):
    """便の重量を突き合わせる。

    タオタロウの請求は「計費重量」で立つ。かさばる荷物は箱の大きさで料金が
    決まるので、実重量より大きくなるのが普通。ただし実重量でも容積重量でも
    説明がつかない数字が入っていたら、それは請求のミスなので指摘したい。

    あわせて、実重量の合計が輸入許可書の貨物重量と合っているかも見る。
    合わなければ、税関に申告した荷物とこちらの荷物が食い違っている。
    """
    from app.models.import_permit import ImportPermit
    from app.services import taotaro
    from app.services.permit_mail import parse_permit_cargo
    import openpyxl

    try:
        raw = taotaro.invoice_workbook(int(sid))
    except taotaro.TaotaroError as e:
        raise HTTPException(502, e.message)
    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw))
    except Exception as e:
        raise HTTPException(400, f"Excel読み込みエラー: {e}")

    parsed = _parse_rakuten_invoice_workbook(wb)
    permit = {}
    if permit_id:
        row = db.query(ImportPermit).filter(ImportPermit.id == permit_id).first()
        if row and row.pdf:
            permit = parse_permit_cargo(_permit_text(row.pdf))

    out = invoice_calc.check_box_weights(
        parsed.get("box_data") or {},
        parsed.get("international_freight") or 0,
        permit.get("cargo_weight") or 0,
        permit.get("package_count") or 0,
    )
    out["invoice_no"] = parsed.get("invoice_no")
    out["permit"] = permit
    try:
        d = taotaro.get_send_order(int(sid))
        out["sn"] = d.get("sn")
        out["delivery_name"] = d.get("delivery_name")
        # 便の一覧に出ている重量。請求の根拠がこれで合っているかを見る
        out["taotaro_weight"] = d.get("count_weight")
    except taotaro.TaotaroError:
        pass
    return out


@router.post("/invoices/parse-excel")
async def rakuten_parse_excel(file: UploadFile = File(...), db: Session = Depends(get_db)):
    """タオタロウ形式ExcelをパースしてSKU・単価を返す"""
    return _rakuten_invoice_payload(await file.read(), db)


def _rakuten_invoice_payload(content: bytes, db: Session) -> dict:
    """インボイスのExcelを解析して、SKU照合まで済ませた形で返す。

    アップロードされたファイルでも、APIから落としたものでも同じ道を通す。
    片方だけ直して結果がずれると、経路によって原価が変わってしまう。
    """
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content))
    except Exception as e:
        raise HTTPException(400, f"Excel読み込みエラー: {str(e)}")

    parsed = _parse_rakuten_invoice_workbook(wb)
    unique_by_url = _rakuten_products_by_unique_url(db)

    # 同じ便の配送依頼（追跡番号＝インボイス番号）で照合済みの明細から商品を引き継ぐ。
    # 配送依頼側は色・仕様も使って照合しているため、色違いで同じURLの商品
    # （インボイスのURLだけでは区別できない行）もここで解決できる。
    # キーは (URL, 数量)。同URL同数量の色違いは単価も原価も同じため、残りを順に割り当てる。
    #
    # 航空便などで急ぎの分だけ別の配送依頼として提出し、実際の箱には他の便と
    # 一緒に梱包される場合、その配送依頼の「追跡番号」欄には実際のVIP番号ではなく
    # 「(相手の配送依頼No)に梱包」のようなメモが入る。そのままだと相手側の
    # インボイスをパースしたときに照合されず、未発注の行として見えてしまうため、
    # 主たる配送依頼のNoを含む追跡番号を持つ配送依頼（＝同梱されたもの）も
    # あわせて拾う。
    from app.models.shipment_order import ShipmentOrder, ShipmentOrderItem
    ship_pool: dict = {}
    if parsed["invoice_no"]:
        primary_orders = (
            db.query(ShipmentOrder)
            .filter(ShipmentOrder.tracking_no == parsed["invoice_no"])
            .all()
        )
        order_ids = [o.id for o in primary_orders]
        for o in primary_orders:
            if o.order_no:
                combined = (
                    db.query(ShipmentOrder)
                    .filter(
                        ShipmentOrder.tracking_no.contains(o.order_no),
                        ShipmentOrder.tracking_no != parsed["invoice_no"],
                    )
                    .all()
                )
                order_ids.extend(c.id for c in combined)

        ship_rows = (
            db.query(ShipmentOrderItem)
            .filter(
                ShipmentOrderItem.shipment_order_id.in_(order_ids),
                ShipmentOrderItem.product_id.isnot(None),
            )
            .all()
        ) if order_ids else []
        for si in ship_rows:
            key = (_url_key(si.buy_url or ""), int(si.qty or 0))
            ship_pool.setdefault(key, [])
            if si.product_id not in ship_pool[key]:
                ship_pool[key].append(si.product_id)

    matched = unmatched = 0
    for item in parsed["items"]:
        if db.query(RakutenProduct).filter(
            RakutenProduct.sku == item["sku"],
            RakutenProduct.is_active == True,
        ).first():
            matched += 1
            continue
        product = unique_by_url.get(_url_key(item.get("buy_url", "")))
        if not product and ship_pool:
            key = (_url_key(item.get("buy_url", "")), int(item["qty"]))
            pids = ship_pool.get(key) or []
            if pids:
                pid = pids.pop(0)  # 同キーが複数行あるときは1件ずつ消費
                product = db.query(RakutenProduct).filter(
                    RakutenProduct.id == pid, RakutenProduct.is_active == True
                ).first()
        if product:
            original_code = item.get("asin_memo") or item["sku"]
            item["sku"] = product.sku
            item["name_jp"] = product.name or item["name_jp"]
            item["asin_memo"] = f"{original_code} -> {product.sku}"
            matched += 1
        else:
            # 照合できなかった行はSKUを空にして画面で手動選択させる
            # （订单号のままだと保存時に静かにスキップされて紛らわしい）
            item["sku"] = ""
            unmatched += 1

    # インボイスだけでは決められなかった行を、同じ便のタオタロウ明細で埋める。
    # 商品名が「Box」のような英語名だけの行がここで当たる
    filled = _fill_unmatched_from_taotaro(parsed, db)
    parsed["matched"] = matched + filled
    parsed["unmatched"] = unmatched - filled
    parsed["filled_from_taotaro"] = filled
    return parsed

def _calc_tariff_tax(
    items_with_totals: list[tuple[int, float]],
    data: "RakutenInvoiceIn",
    columns: list["PermitColumnIn"],
) -> dict[int, dict]:
    """税率別計算（共通サービスへ委譲）。Amazon側と同じロジックを使う。"""
    return invoice_calc.calc_tariff_tax(
        items_with_totals,
        exchange_rate=data.exchange_rate,
        domestic_freight=data.domestic_freight,
        international_freight=data.international_freight,
        permit_cols_by_index={idx: data.items[idx].permit_col for idx, _ in items_with_totals},
        columns=columns,
        # 実際に払った納税額へ合わせて配る（欄の合計には端数が残っているため）
        actual_total_tax_jpy=data.import_tax_jpy or 0,
    )


def _rakuten_build_cost_rows(data: "RakutenInvoiceIn", db: Session):
    """明細ごとの原価を計算する。calculate と save で同じ結果になるよう共通化する。

    1便に楽天商品・Amazon商品・発送資材が混載されるため、両方のマスタを照合して
    便の実額（送料・税）を全明細へ配り切る。楽天マスタだけを見ていた頃は、
    Amazon商品の明細が按分の分母には残るのに原価には反映されず、その分が消えていた。
    """
    total_cny = sum(i.qty * i.unit_price_cny for i in data.items)
    total_freight = data.domestic_freight + data.international_freight
    import_tax_jpy = data.import_tax_jpy or 0
    use_tariff = bool(data.permit_columns)

    classified = invoice_calc.classify_invoice_lines(db, data.items, url_key_fn=_url_key)
    kind_by_index = {c["index"]: c["kind"] for c in classified}
    product_by_index = {c["index"]: c["product"] for c in classified}

    item_totals = [i.qty * i.unit_price_cny for i in data.items]
    coverage = invoice_calc.calc_coverage(classified, item_totals)

    # 送料は箱の実測重量で配る。金額比だと安くて嵩張るものが送料をほとんど
    # 負担しない（実測で17倍の差が出た）。箱データが無い便は金額比に落ちる
    freight_res = invoice_calc.calc_freight_by_weight(
        [i.goods_id for i in data.items], item_totals, data.box_data, total_freight,
    )
    freight_by_index = freight_res["alloc"]

    # 通関料は書類1件あたりの手続き費用なので、重量ではなく金額比で配る
    customs_fee = data.customs_fee_jpy or 0
    customs_fee_by_index = invoice_calc.calc_customs_fee_alloc(item_totals, customs_fee)

    # 税額の按分対象は全明細。資材や相手側商品を外すと、その分の税が宙に浮く
    valid_items = [(idx, total) for idx, total in enumerate(item_totals)]

    tariff_info = {}
    if use_tariff and valid_items:
        tariff_info = _calc_tariff_tax(valid_items, data, data.permit_columns)

    rows = []
    material_rows = []
    unknown = 0
    # マスタに無い明細へ配られた額。検算の期待値に使う。
    # 送料は重量で配るので、未登録の明細が「金額は小さいが大きい箱」だと
    # 金額のカバー率からは出せない
    unknown_alloc = {"freight_cny": 0.0, "tax_jpy": 0.0, "customs_fee_jpy": 0.0}
    for idx, item in enumerate(data.items):
        item_total = item_totals[idx]
        freight_alloc = freight_by_index.get(idx, 0.0)

        ti = tariff_info.get(idx) if use_tariff else None
        tax_alloc_jpy = ti["total_tax_jpy"] if ti else (
            (item_total / total_cny * import_tax_jpy) if total_cny > 0 else 0
        )

        kind = kind_by_index.get(idx, invoice_calc.KIND_UNKNOWN)
        product = product_by_index.get(idx)
        fee_alloc = customs_fee_by_index.get(idx, 0.0)
        total_cost_jpy = (
            (item_total + freight_alloc) * data.exchange_rate + tax_alloc_jpy + fee_alloc
        )

        if kind == invoice_calc.KIND_MATERIAL:
            material_rows.append({
                "index": idx, "item": item, "product": product,
                "total_price_cny": round(item_total, 2),
                "freight_alloc_cny": round(freight_alloc, 2),
                "tax_alloc_jpy": round(tax_alloc_jpy, 1),
                "customs_fee_alloc_jpy": round(fee_alloc, 1),
                "total_cost_jpy": round(total_cost_jpy, 1),
            })
            continue

        if kind == invoice_calc.KIND_UNKNOWN:
            unknown += 1
            unknown_alloc["freight_cny"] += freight_alloc
            unknown_alloc["tax_jpy"] += tax_alloc_jpy
            unknown_alloc["customs_fee_jpy"] += fee_alloc
            continue

        set_size = (product.set_size or 1) if product else 1
        sell_units = item.qty / set_size if item.qty > 0 else 0
        cost_jpy = (total_cost_jpy / sell_units) if sell_units > 0 else 0

        rows.append({
            "index": idx, "item": item, "product": product, "kind": kind,
            "total_price_cny": round(item_total, 2),
            "freight_alloc_cny": round(freight_alloc, 2),
            "tax_alloc_jpy": round(tax_alloc_jpy, 0),
            "customs_fee_alloc_jpy": round(fee_alloc, 1),
            "cost_jpy": round(cost_jpy, 1),
            "set_size": set_size,
            "tariff": ti,
        })

    verification = invoice_calc.verify_allocation(
        rows, material_rows, coverage,
        total_freight_cny=total_freight,
        import_tax_jpy=import_tax_jpy,
        permit_columns=data.permit_columns,
        customs_fee_jpy=customs_fee,
        unknown_alloc=unknown_alloc,
    )

    return {
        "rows": rows, "material_rows": material_rows, "skipped": unknown,
        "coverage": coverage, "verification": verification, "total_cny": total_cny,
        "total_freight_cny": total_freight, "import_tax_jpy": import_tax_jpy,
        "use_tariff": use_tariff, "freight_method": freight_res,
        "customs_fee_jpy": customs_fee,
    }


@router.post("/invoices/calculate")
def rakuten_calculate_cost(data: RakutenInvoiceIn, db: Session = Depends(get_db)):
    calc = _rakuten_build_cost_rows(data, db)

    result = []
    for r in calc["rows"]:
        item, product, ti = r["item"], r["product"], r["tariff"]
        result_item = item.model_dump()
        result_item["sku"] = product.sku if product else item.sku
        if product and product.name:
            result_item["name_jp"] = product.name
        row = {
            **result_item,
            "total_price_cny": r["total_price_cny"],
            "freight_alloc_cny": r["freight_alloc_cny"],
            "tax_alloc_jpy": r["tax_alloc_jpy"],
            "customs_fee_alloc_jpy": r["customs_fee_alloc_jpy"],
            "cost_jpy": r["cost_jpy"],
            "customer_memo": getattr(product, "customer_memo", None) if product else None,
            "matched_sku": product.sku if product else "",
            "kind": r["kind"],
        }
        if ti:
            row["tariff_rate"] = ti["tariff_rate"]
            row["tariff_rate_str"] = ti["tariff_rate_str"]
            row["duty_jpy"] = ti["duty_jpy"]
            row["col_no"] = ti["col_no"]
            row["hs_code"] = ti["hs_code"]
        result.append(row)

    materials = [
        {
            "sku": r["item"].sku,
            "name": (r["product"].name if r["product"] else "") or r["item"].name_jp,
            "qty": r["item"].qty,
            "total_price_cny": r["total_price_cny"],
            "freight_alloc_cny": r["freight_alloc_cny"],
            "tax_alloc_jpy": r["tax_alloc_jpy"],
            "customs_fee_alloc_jpy": r["customs_fee_alloc_jpy"],
            "total_cost_jpy": r["total_cost_jpy"],
        }
        for r in calc["material_rows"]
    ]

    total_cny = calc["total_cny"]
    total_freight = calc["total_freight_cny"]
    return {
        "items": result,
        "materials": materials,
        "material_total_jpy": round(sum(m["total_cost_jpy"] for m in materials), 0),
        "coverage": calc["coverage"],
        "verification": calc["verification"],
        "freight_method": {
            "reason": calc["freight_method"]["reason"],
            "fallback": calc["freight_method"]["fallback"],
        },
        "total_cny": round(total_cny, 2),
        "total_freight_cny": round(total_freight, 2),
        "import_tax_jpy": calc["import_tax_jpy"],
        "customs_fee_jpy": calc["customs_fee_jpy"],
        "grand_total_jpy": round(
            (total_cny + total_freight) * data.exchange_rate
            + calc["import_tax_jpy"] + calc["customs_fee_jpy"], 0
        ),
        "skipped": calc["skipped"],
        "use_tariff": calc["use_tariff"],
    }

@router.post("/invoices/save")
def rakuten_save_invoice(data: RakutenInvoiceIn, db: Session = Depends(get_db)):
    calc = _rakuten_build_cost_rows(data, db)

    # 検算NGのまま保存すると、誤った原価が最新版として値付け・発注判断に使われる。
    # 保存を止めて、何が合わないかを画面に返す（force_save で承知の上の強行は可能）
    v = calc["verification"]
    if not v["ok"] and not data.force_save:
        ng = [c for c in v["checks"] if not c["ok"] and c["level"] == "error"]
        raise HTTPException(400, {
            "message": "検算に失敗したため保存しませんでした",
            "failed": ng,
            "verification": v,
        })

    updated = 0
    updated_amazon = 0
    skipped = calc["skipped"]
    updated_skus: dict[str, float] = {}  # sku -> cost_jpy（セット商品の再計算に使う）

    # 同じ商品が1つの便に2行以上あるときは、後ろの行で上書きせず個数で平均する
    avg_cost: dict = {}
    for r in calc["rows"]:
        p = r["product"]
        if p is None or not r.get("cost_jpy"):
            continue
        k = (r["kind"], p.id)
        q = max(1, int(r["item"].qty or 0))
        a = avg_cost.setdefault(k, [0.0, 0])
        a[0] += r["cost_jpy"] * q
        a[1] += q

    for r in calc["rows"]:
        item, product = r["item"], r["product"]
        if not product:
            skipped += 1
            continue
        a = avg_cost.get((r["kind"], product.id))
        cost_jpy = round(a[0] / a[1], 1) if a and a[1] else r["cost_jpy"]
        product.cost_jpy = cost_jpy
        product.price = item.unit_price_cny if item.unit_price_cny else product.price
        if r["kind"] == invoice_calc.KIND_RAKUTEN:
            updated_skus[product.sku] = cost_jpy
            updated += 1
        else:
            # 同じ便に混載されたAmazon商品。Amazonマスタ側の原価も更新する
            updated_amazon += 1

    # 便ごとの原価実績を残す。商品マスタのcost_jpyは最後の便で上書きされるため、
    # ここに積んでおかないと後から加重平均に切り替えられない。
    # 混載便なので、楽天商品は rakuten・Amazon商品は amazon として分けて記録する
    fm = "money" if calc["freight_method"]["fallback"] else "weight"
    for src, kind in (("rakuten", invoice_calc.KIND_RAKUTEN),
                      ("amazon", invoice_calc.KIND_AMAZON)):
        invoice_calc.record_cost_history(
            db, [r for r in calc["rows"] if r["kind"] == kind],
            source=src,
            invoice_no=data.invoice_no,
            invoice_date=data.invoice_date,
            exchange_rate=data.exchange_rate,
            coverage=calc["coverage"],
            freight_method=fm,
        )

    # 発送資材は商品原価に載せず、資材費として月次集計用に記録する
    from app.models.material_cost import MaterialCost
    for r in calc["material_rows"]:
        item, product = r["item"], r["product"]
        db.add(MaterialCost(
            invoice_no=data.invoice_no,
            invoice_date=data.invoice_date,
            source="rakuten",
            sku=item.sku,
            name=(product.name if product else "") or item.name_jp,
            qty=item.qty,
            unit_price_cny=item.unit_price_cny,
            total_price_cny=r["total_price_cny"],
            freight_alloc_cny=r["freight_alloc_cny"],
            tax_alloc_jpy=r["tax_alloc_jpy"],
            customs_fee_alloc_jpy=r["customs_fee_alloc_jpy"],
            total_cost_jpy=r["total_cost_jpy"],
            exchange_rate=data.exchange_rate,
        ))

    # set_componentsを持つセット商品の原価を自動再計算
    set_products = db.query(RakutenProduct).filter(
        RakutenProduct.is_active == True,
        RakutenProduct.is_component == False,
        RakutenProduct.set_components != None,
    ).all()
    for sp in set_products:
        try:
            comps = json.loads(sp.set_components or "[]")
        except Exception:
            continue
        total_cost = 0.0
        all_found = True
        for c in comps:
            comp_sku = c.get("sku", "")
            qty = c.get("qty", 1)
            # 更新されたSKUの原価を優先、なければDB値を使用
            if comp_sku in updated_skus:
                comp_cost = updated_skus[comp_sku]
            else:
                comp_product = db.query(RakutenProduct).filter(
                    RakutenProduct.sku == comp_sku, RakutenProduct.is_active == True
                ).first()
                if comp_product and comp_product.cost_jpy:
                    comp_cost = comp_product.cost_jpy
                else:
                    all_found = False
                    break
            total_cost += comp_cost * qty
        if all_found and total_cost > 0:
            sp.cost_jpy = round(total_cost, 1)
            updated += 1

    db.commit()
    return {
        "updated": updated,
        "updated_amazon": updated_amazon,
        "material_count": len(calc["material_rows"]),
        "coverage": calc["coverage"],
        "skipped": skipped,
    }


# ============================================================
# RMS API 連携
# ============================================================

@router.get("/rms/debug-orders")
async def debug_rms_orders(db: Session = Depends(get_db)):
    """デバッグ用: searchOrderの生レスポンスを返す（直近3日）"""
    import json, base64, httpx
    from datetime import datetime, timedelta
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "APIキーが設定されていません")
    token = base64.b64encode(f"{settings.rms_service_secret}:{settings.rms_license_key}".encode()).decode()
    headers = {"Authorization": f"ESA {token}", "Content-Type": "application/json; charset=utf-8"}
    now = datetime.now()
    body = {
        "dateType": 1,
        "startDatetime": (now - timedelta(days=3)).strftime("%Y-%m-%dT00:00:00+0900"),
        "endDatetime": now.strftime("%Y-%m-%dT23:59:59+0900"),
        "PaginationRequestModel": {"requestRecordsAmount": 10, "requestPage": 1},
    }
    async with httpx.AsyncClient(timeout=30) as client:
        res = await client.post(
            "https://api.rms.rakuten.co.jp/es/2.0/order/searchOrder",
            headers=headers,
            content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        )
    return {"status": res.status_code, "body": res.json()}


@router.get("/shipping/targets")
async def rakuten_shipping_targets(days: int = 45, db: Session = Depends(get_db)):
    """発送待ちの注文と、入っている発送情報を返す。

    RMSの画面は一度に299件しかメールを送れないので、伝票番号CSVを上げた
    あとの確認と発送完了報告をこちらでできるようにする。まずは確認だけ。

    サブステータス（本日発送分・あざみ分・在庫切れ1 など）で分けて見たいので、
    注文ごとのサブステータスも返す。
    """
    from app.services import rakuten_rms

    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません")

    sub_res = await rakuten_rms.fetch_sub_statuses(
        settings.rms_service_secret, settings.rms_license_key)
    subs = sub_res["items"]
    # 一覧を取るAPIは権限が無く401になる。こちらで付けた名前があれば使う
    try:
        saved_names = json.loads(settings.sub_status_names or "{}")
    except (ValueError, TypeError):
        saved_names = {}
    data = await rakuten_rms.fetch_shipping_targets(
        settings.rms_service_secret, settings.rms_license_key, days=days)

    name_by_id = {str(s["id"]): s["name"] for s in subs}
    name_by_id.update({str(k): v for k, v in saved_names.items() if v})
    counts: dict[str, int] = {}
    for o in data["orders"]:
        sid = o.get("sub_status_id")
        key = str(sid) if sid is not None else ""
        if not o.get("sub_status_name"):
            o["sub_status_name"] = name_by_id.get(key, "")
        counts[key] = counts.get(key, 0) + 1

    groups = [{"id": "", "name": "サブステータスなし", "count": counts.get("", 0)}]
    for s in subs:
        key = str(s["id"])
        groups.append({"id": key, "name": name_by_id.get(key, s["name"]),
                       "count": counts.get(key, 0)})
    # 一覧に無いサブステータスが注文側に出ていたら、それも出す。
    # 名前が取れなかったものは空のままにする（番号を名前として入れてしまうと、
    # 画面が「取れた」と判断して理由を出さなくなる）
    for key, n in counts.items():
        if key and key not in {g["id"] for g in groups}:
            groups.append({"id": key, "name": name_by_id.get(key, ""), "count": n})

    # サブステータスの名前が取れなかったときに気づけるよう、様子も返す
    return {**data, "groups": groups, "sub_status_debug": sub_res.get("debug")}


class SubStatusNamesIn(BaseModel):
    names: dict


@router.put("/shipping/sub-status-names")
def rakuten_save_sub_status_names(data: SubStatusNamesIn,
                                  db: Session = Depends(get_db)):
    """サブステータスの名前を覚える。

    一覧を取るAPI（getSubStatusList）は、この店舗の鍵では権限が無く401に
    なる。番号のままだと見分けられないので、こちらで名前を付けられるように
    した。RMSで権限が付いたら、そちらの名前が優先される。
    """
    settings = _get_or_create_settings(db)
    clean = {str(k).strip(): str(v).strip()
             for k, v in (data.names or {}).items() if str(k).strip()}
    settings.sub_status_names = json.dumps(clean, ensure_ascii=False)
    db.commit()
    return {"ok": True, "names": clean}


@router.get("/shipping/can-report")
async def rakuten_can_report(db: Session = Depends(get_db)):
    """発送メールと受注承諾メールのAPIが使えるかを確かめる。何も変えない。"""
    from app.services import rakuten_rms
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません")
    return await rakuten_rms.check_api_allowed(
        settings.rms_service_secret, settings.rms_license_key)


class ShippingSendIn(BaseModel):
    order_numbers: List[str]
    # 空欄なら、いま入っている値をそのまま使う
    shipping_date: Optional[str] = None
    delivery_company: Optional[str] = None


@router.post("/shipping/confirm-orders")
async def rakuten_confirm_orders(data: ShippingSendIn,
                                 db: Session = Depends(get_db)):
    """注文確認（受注承諾メール）を送る。"""
    from app.services import rakuten_rms
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません")
    nums = [n.strip() for n in (data.order_numbers or []) if n.strip()]
    if not nums:
        raise HTTPException(400, "注文が選ばれていません")
    return await rakuten_rms.confirm_orders(
        settings.rms_service_secret, settings.rms_license_key, nums)


@router.post("/shipping/report")
async def rakuten_report_shipping(data: ShippingSendIn,
                                  db: Session = Depends(get_db)):
    """発送完了報告（発送メール）を送る。

    送る中身は、画面から渡された注文番号をもとに、その場で getOrder を
    取り直して組み立てる。発送明細IDを指定せずに送ると発送情報が「追加」に
    なり、伝票番号が二重に並ぶため、既にある明細のIDを必ず付ける。
    """
    from app.services import rakuten_rms
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません")
    nums = [n.strip() for n in (data.order_numbers or []) if n.strip()]
    if not nums:
        raise HTTPException(400, "注文が選ばれていません")

    date = (data.shipping_date or "").strip()
    company = (data.delivery_company or "").strip()

    headers = rakuten_rms._auth_header(settings.rms_service_secret,
                                       settings.rms_license_key)
    models, skipped = [], []
    for i in range(0, len(nums), 100):
        batch = nums[i:i + 100]
        res = await rakuten_rms._post_rms(
            "/2.0/order/getOrder", {"orderNumberList": batch, "version": 10},
            headers)
        if not res.is_success:
            raise HTTPException(502, f"注文の取り直しに失敗しました（{res.status_code}）")
        for o in (res.json().get("OrderModelList") or []):
            baskets = []
            for pkg in o.get("PackageModelList") or []:
                basket_id = pkg.get("basketId")
                if basket_id is None:
                    continue
                ships = []
                for sh in (pkg.get("ShippingModelList") or []):
                    m = {"shippingDetailId": sh.get("shippingDetailId")}
                    c = company or str(sh.get("deliveryCompany") or "")
                    if c:
                        m["deliveryCompany"] = c
                    d = date or str(sh.get("shippingDate") or "")
                    if d:
                        m["shippingDate"] = d
                    ships.append(m)
                if not ships:
                    # まだ発送情報が無い送付先。配送会社と日付が分かるときだけ足す
                    if company and date:
                        ships.append({"deliveryCompany": company,
                                      "shippingDate": date})
                    else:
                        continue
                baskets.append({"basketId": basket_id,
                                "ShippingModelList": ships})
            num = str(o.get("orderNumber") or "")
            if baskets:
                models.append({"orderNumber": num,
                               "BasketidModelList": baskets})
            else:
                skipped.append(num)
        if i + 100 < len(nums):
            await asyncio.sleep(1.0)

    if not models:
        raise HTTPException(
            400, "送れる注文がありませんでした。発送情報が無い注文は、"
                 "配送会社と発送日を指定してください。")

    out = await rakuten_rms.report_shipping(
        settings.rms_service_secret, settings.rms_license_key, models)
    return {**out, "skipped": skipped, "target": len(models)}


@router.get("/shipping/report-result")
async def rakuten_report_result(request_id: str,
                                db: Session = Depends(get_db)):
    """発送完了報告（非同期）の処理結果を見る。"""
    from app.services import rakuten_rms
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません")
    return await rakuten_rms.get_shipping_result(
        settings.rms_service_secret, settings.rms_license_key, request_id)


@router.get("/rms/debug-order-detail")
async def debug_rms_order_detail(db: Session = Depends(get_db)):
    """デバッグ用: getOrderの生レスポンスを返す（直近3日の先頭1件）"""
    import json, base64, httpx
    from datetime import datetime, timedelta
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "APIキーが設定されていません")
    token = base64.b64encode(f"{settings.rms_service_secret}:{settings.rms_license_key}".encode()).decode()
    headers = {"Authorization": f"ESA {token}", "Content-Type": "application/json; charset=utf-8"}
    now = datetime.now()
    # まず注文番号を1件取得
    search_body = {
        "dateType": 1,
        "startDatetime": (now - timedelta(days=3)).strftime("%Y-%m-%dT00:00:00+0900"),
        "endDatetime": now.strftime("%Y-%m-%dT23:59:59+0900"),
        "PaginationRequestModel": {"requestRecordsAmount": 1, "requestPage": 1},
    }
    async with httpx.AsyncClient(timeout=30) as client:
        res = await client.post(
            "https://api.rms.rakuten.co.jp/es/2.0/order/searchOrder",
            headers=headers,
            content=json.dumps(search_body, ensure_ascii=False).encode("utf-8"),
        )
        data = res.json()
    order_numbers = data.get("orderNumberList", [])
    if not order_numbers:
        return {"error": "注文なし"}
    # getOrderで詳細取得
    async with httpx.AsyncClient(timeout=30) as client:
        res2 = await client.post(
            "https://api.rms.rakuten.co.jp/es/2.0/order/getOrder",
            headers=headers,
            content=json.dumps({"orderNumberList": order_numbers[:1], "version": 10}, ensure_ascii=False).encode("utf-8"),
        )
    return {"status": res2.status_code, "body": res2.json()}


@router.get("/rms/debug-inventory")
async def debug_rms_inventory(
    manage_number: str = "s08",
    db: Session = Depends(get_db),
):
    """デバッグ用: 指定manageNumber配下の在庫bulk-get生レスポンスを返す（DB書き換えなし・読み取り専用）。

    ツールが実際に送る形（variantId=DBのsku）と、variantIdを送らずmanageNumberだけ送る形の
    両方で楽天に問い合わせ、楽天が返す実variantIdと数量を生のまま表示する。
    これにより「DBのsku(244)が楽天のvariantId(シトラスミント)と食い違うときpullが取れているか」を確定できる。
    """
    import json, base64, httpx
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "APIキーが設定されていません")
    token = base64.b64encode(f"{settings.rms_service_secret}:{settings.rms_license_key}".encode()).decode()
    headers = {"Authorization": f"ESA {token}", "Content-Type": "application/json"}
    url = "https://api.rms.rakuten.co.jp/es/2.0/inventories/bulk-get"

    # この manageNumber に紐づくDB商品（送っているvariantId=skuを把握するため）
    db_products = db.query(RakutenProduct).filter(
        RakutenProduct.rakuten_item_url == manage_number,
        RakutenProduct.is_active == True,
    ).all()
    db_rows = [
        {"id": p.id, "sku": p.sku, "rakuten_sku_id": p.rakuten_sku_id, "db_stock": p.stock}
        for p in db_products
    ]
    sent_variant_ids = [p.sku for p in db_products if p.sku]

    async def _call(inventories: list[dict]):
        body = json.dumps({"inventories": inventories}, ensure_ascii=False).encode("utf-8")
        async with httpx.AsyncClient(timeout=30) as client:
            res = await client.post(url, headers=headers, content=body)
        try:
            parsed = res.json()
        except Exception:
            parsed = res.text[:500]
        return {"status": res.status_code, "body": parsed}

    # ① ツールが実際に送る形: variantId=DBのsku（244など）
    as_sent = await _call([{"manageNumber": manage_number, "variantId": vid} for vid in sent_variant_ids]) if sent_variant_ids else {"skipped": "DBにこのmanageNumberのskuなし"}
    # ② variantIdを送らずmanageNumberだけ（楽天が配下全variantを返すか確認）
    mn_only = await _call([{"manageNumber": manage_number}])

    return {
        "manage_number": manage_number,
        "db_products": db_rows,
        "sent_variant_ids": sent_variant_ids,
        "result_as_tool_sends": as_sent,
        "result_manage_number_only": mn_only,
    }


@router.get("/rms/debug-pull-missing")
async def debug_rms_pull_missing(db: Session = Depends(get_db)):
    """デバッグ用: pull対象の全SKUを楽天へ問い合わせ、楽天が返さないSKU（取りこぼし）を一覧する。
    DB書き換えなし・読み取り専用。_pull_rms_stock と同じitems組み立てで、sent/returned/missingの差分を返す。
    """
    import re as _re
    from app.services.rakuten_rms import fetch_inventory_from_rms
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "APIキーが設定されていません")

    products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    sku_to_product = {p.sku: p for p in products}

    # _pull_rms_stock と同一ロジックで送信items を組み立てる
    items = []
    for p in products:
        sku = (p.sku or "").strip()
        if not sku:
            continue
        if p.is_component and not p.rakuten_item_url:
            continue
        if not _re.match(r'^[a-zA-Z0-9_\-]+$', sku):
            continue
        manage_number = (p.rakuten_item_url or sku.split("_")[0]).strip()
        if not manage_number:
            continue
        items.append({"manage_number": manage_number, "variant_id": sku})

    rms_stock = await fetch_inventory_from_rms(
        settings.rms_service_secret, settings.rms_license_key, items
    )

    sent_skus = {it["variant_id"] for it in items}
    returned_skus = set(rms_stock.keys())
    missing_skus = sent_skus - returned_skus
    # 楽天は返したがDBにそのskuが無い（マッチ先がない）ケースも拾う
    unmatched_returned = returned_skus - {p.sku for p in products}

    missing_detail = []
    for sku in sorted(missing_skus):
        p = sku_to_product.get(sku)
        missing_detail.append({
            "sku": sku,
            "manage_number": (p.rakuten_item_url or sku.split("_")[0]) if p else None,
            "rakuten_sku_id": p.rakuten_sku_id if p else None,
            "db_stock": p.stock if p else None,
            "name": p.name if p else None,
        })

    return {
        "sent": len(sent_skus),
        "returned": len(returned_skus),
        "missing_count": len(missing_skus),
        "missing": missing_detail,
        "unmatched_returned": sorted(unmatched_returned),
    }


@router.post("/rms/test")
async def test_rms_connection(db: Session = Depends(get_db)):
    """RMS API 接続テスト"""
    from app.services.rakuten_rms import test_connection
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "APIキーが設定されていません")
    result = await test_connection(settings.rms_service_secret, settings.rms_license_key)
    if not result["ok"]:
        raise HTTPException(502, f"接続失敗 (HTTP {result.get('status')}): {result.get('detail', '')}")
    return {"ok": True}


_price_sync_status = {"running": False, "result": None}

@router.get("/rms/sync-prices/status")
def get_price_sync_status():
    return _price_sync_status

@router.post("/rms/sync-prices")
async def sync_prices_from_rms(db: Session = Depends(get_db)):
    """RMS Items Search APIから商品の売価をバックグラウンドで取得"""
    import base64, httpx, asyncio
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません。")

    if _price_sync_status["running"]:
        return {"ok": True, "message": "同期中です。しばらくお待ちください。", **_price_sync_status}

    token = base64.b64encode(
        f"{settings.rms_service_secret}:{settings.rms_license_key}".encode()
    ).decode()
    headers = {"Authorization": f"ESA {token}"}
    products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    product_data = [(p.id, p.sku or "") for p in products]

    from app.core.database import SessionLocal

    async def do_sync():
        _price_sync_status["running"] = True
        _price_sync_status["result"] = None
        sku_price_map = {}
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                offset = 0
                retry = 0
                while True:
                    res = await client.get(
                        "https://api.rms.rakuten.co.jp/es/2.0/items/search",
                        headers=headers,
                        params={"offset": offset},
                    )
                    if res.status_code == 429:
                        if retry >= 5:
                            break
                        await asyncio.sleep(2 ** retry)
                        retry += 1
                        continue
                    if res.status_code != 200:
                        break
                    retry = 0
                    data = res.json()
                    results = data.get("results", [])
                    if not results:
                        break
                    for entry in results:
                        item = entry.get("item", {})
                        for variant_key, variant_data in item.get("variants", {}).items():
                            price = variant_data.get("standardPrice")
                            if price is not None:
                                sku_price_map[variant_key] = float(price)
                            merchant_sku_id = variant_data.get("merchantDefinedSkuId")
                            if merchant_sku_id:
                                sku_price_map[f"__spec__{variant_key}"] = merchant_sku_id
                    total = data.get("numFound", 0)
                    offset += len(results)
                    if offset >= total:
                        break
                    await asyncio.sleep(0.3)

            updated = 0
            session = SessionLocal()
            try:
                for pid, key in product_data:
                    if not key:
                        continue
                    p = session.query(RakutenProduct).filter(RakutenProduct.id == pid).first()
                    if not p:
                        continue
                    if key in sku_price_map:
                        p.selling_price = sku_price_map[key]
                        updated += 1
                    spec_val = sku_price_map.get(f"__spec__{key}")
                    if spec_val and not p.spec:
                        p.spec = spec_val
                session.commit()
            finally:
                session.close()

            _price_sync_status["result"] = {"ok": True, "fetched_variants": len(sku_price_map), "updated_products": updated}
        except Exception as e:
            _price_sync_status["result"] = {"ok": False, "error": str(e)}
        finally:
            _price_sync_status["running"] = False

    asyncio.create_task(do_sync())
    return {"ok": True, "message": "バックグラウンドで売価取得を開始しました。/status で進捗確認できます。"}


@router.post("/rms/sync-sku-mapping")
async def sync_sku_mapping_from_rms(db: Session = Depends(get_db)):
    """RMS Items APIから商品管理番号(rakuten_item_url)とSKU番号(rakuten_sku_id)を一括取得してDBに保存"""
    import base64, httpx, asyncio
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません。")

    token = base64.b64encode(
        f"{settings.rms_service_secret}:{settings.rms_license_key}".encode()
    ).decode()
    headers = {"Authorization": f"ESA {token}"}

    # RMSから全商品のmanageNumber・variantId・merchantDefinedSkuIdを取得
    # variant_key(SKU管理番号) -> {manage_number, merchant_sku_id}
    sku_map: dict[str, dict] = {}

    async with httpx.AsyncClient(timeout=60) as client:
        offset = 0
        retry = 0
        while True:
            res = await client.get(
                "https://api.rms.rakuten.co.jp/es/2.0/items/search",
                headers=headers,
                params={"offset": offset},
            )
            if res.status_code == 429:
                if retry >= 5:
                    break
                await asyncio.sleep(2 ** retry)
                retry += 1
                continue
            if res.status_code != 200:
                raise HTTPException(502, f"RMS API エラー: {res.status_code}")
            retry = 0
            data = res.json()
            results = data.get("results", [])
            if not results:
                break
            for entry in results:
                item = entry.get("item", {})
                manage_number = item.get("manageNumber", "")
                for variant_key, variant_data in item.get("variants", {}).items():
                    merchant_sku_id = variant_data.get("merchantDefinedSkuId") or ""
                    sku_map[variant_key] = {
                        "manage_number": manage_number,
                        "merchant_sku_id": merchant_sku_id,
                    }
            total = data.get("numFound", 0)
            offset += len(results)
            if offset >= total:
                break
            await asyncio.sleep(0.3)

    # DBの商品と照合してrakuten_item_url・rakuten_sku_idを更新
    products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    updated = 0
    for p in products:
        if not p.sku:
            continue
        info = sku_map.get(p.sku)
        if info:
            p.rakuten_item_url = info["manage_number"]
            if info["merchant_sku_id"]:
                p.rakuten_sku_id = info["merchant_sku_id"]
            updated += 1
    db.commit()

    return {"ok": True, "fetched_variants": len(sku_map), "updated": updated}


@router.get("/rms/item-lookup")
async def rms_item_lookup(prefix: str, db: Session = Depends(get_db)):
    """商品マスタに無い楽天の商品を、商品番号の頭文字で楽天から直接読む。

    店に出ているのにツールへ登録していない商品（昔売っていたものなど）は、
    在庫も売価もツール側から見えない。発注数を決めるときに毎回RMSの画面を
    開いて写すのは続かないので、読み取りだけできる口を用意する。

    何も書き換えない。返すのは 商品番号・商品名・SKU・売価・在庫数 だけ。
    """
    import base64, httpx
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません。")
    prefix = (prefix or "").strip()
    if not prefix:
        raise HTTPException(400, "商品番号の頭文字を指定してください")

    token = base64.b64encode(
        f"{settings.rms_service_secret}:{settings.rms_license_key}".encode()).decode()
    headers = {"Authorization": f"ESA {token}", "Content-Type": "application/json"}

    found: list[dict] = []
    async with httpx.AsyncClient(timeout=60) as client:
        offset, limit = 0, 100
        while offset < 2000:
            r = await client.get(f"{RMS_ITEMS_BASE}/items/search",
                                 headers=headers,
                                 params={"offset": offset, "limit": limit})
            if r.status_code != 200:
                raise HTTPException(502, f"楽天の商品検索が失敗しました: {r.status_code} {r.text[:200]}")
            body = r.json()
            results = body.get("results") or []
            for row in results:
                item = row.get("item") or {}
                mn = item.get("manageNumber") or ""
                if not mn.startswith(prefix):
                    continue
                for vid, v in (item.get("variants") or {}).items():
                    found.append({
                        "manage_number": mn,
                        "title": item.get("title"),
                        "variant_id": vid,
                        "price": v.get("standardPrice"),
                        "hidden": bool(v.get("hidden")),
                        "hide_item": bool(item.get("hideItem")),
                    })
            if len(results) < limit or offset + limit >= (body.get("numFound") or 0):
                break
            offset += limit

        # 在庫はbulk-getで別に聞く。1回に送れる数に限りがあるので小分けにする
        stock: dict[tuple, int] = {}
        pairs = [(f["manage_number"], f["variant_id"]) for f in found]
        for i in range(0, len(pairs), 50):
            chunk = pairs[i:i + 50]
            r = await client.post(
                f"{RMS_ITEMS_BASE}/inventories/bulk-get", headers=headers,
                json={"inventories": [{"manageNumber": m, "variantId": v}
                                      for m, v in chunk]})
            if r.status_code != 200:
                continue
            for inv in (r.json() or {}).get("inventories") or []:
                stock[(inv.get("manageNumber"), inv.get("variantId"))] = inv.get("quantity")

    for f in found:
        f["stock"] = stock.get((f["manage_number"], f["variant_id"]))
    found.sort(key=lambda f: (f["manage_number"], f["variant_id"]))
    return {"prefix": prefix, "count": len(found), "items": found}


@router.get("/rms/item-sample")
async def rms_item_sample(db: Session = Depends(get_db)):
    """Item API 2.0のレスポンス構造確認用（先頭1件取得）"""
    import base64, httpx
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません。")
    token = base64.b64encode(f"{settings.rms_service_secret}:{settings.rms_license_key}".encode()).decode()
    headers = {"Authorization": f"ESA {token}"}
    async with httpx.AsyncClient(timeout=30) as client:
        res = await client.get(
            "https://api.rms.rakuten.co.jp/es/2.0/items/search",
            headers=headers,
            params={"offset": 0, "limit": 1},
        )
    return {"status": res.status_code, "body": res.json() if res.status_code == 200 else res.text[:1000]}


@router.post("/rms/import-stock")
async def import_stock_from_rms(db: Session = Depends(get_db)):
    """RMSから在庫数を一括取得してDBのstockに保存"""
    from app.services.rakuten_rms import fetch_inventory_from_rms
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません。")

    # 在庫計算には内部SKU（is_component=True: 構成品）も含めた全商品が必要。
    # 内部SKUはRMSに在庫が無い（発注→入荷処理でDBにのみ在庫が入る）ため、
    # RMS問い合わせ対象(items)からは除外しつつ、セット計算用のsku_to_productには含める。
    products = db.query(RakutenProduct).filter(
        RakutenProduct.is_active == True,
        RakutenProduct.sku != None,
    ).all()

    import re
    items = []
    sku_to_product = {}
    for p in products:
        sku = (p.sku or "").strip()
        if not sku:
            continue
        sku_to_product[sku] = p
        if p.is_component and not p.rakuten_item_url:
            continue
        # RMSのvariantIdに使えない文字（スペース等）を含むSKUは問い合わせ対象から除外
        if not re.match(r'^[a-zA-Z0-9_\-]+$', sku):
            continue
        # manageNumber: rakuten_item_url優先、なければskuの"_"前
        if p.rakuten_item_url:
            manage_number = p.rakuten_item_url.strip()
        elif "_" in sku:
            manage_number = sku.split("_")[0]
        else:
            manage_number = sku
        items.append({"manage_number": manage_number, "variant_id": sku})

    if not items:
        raise HTTPException(400, "対象商品がありません。")

    try:
        rms_stock = await fetch_inventory_from_rms(
            settings.rms_service_secret,
            settings.rms_license_key,
            items,
        )
    except Exception as e:
        raise HTTPException(502, f"楽天APIエラー: {str(e)}")

    # Step1: RMSから取得できた在庫を上書き（内部SKUはRMS対象外なのでDB在庫を保持）
    updated = 0
    for sku, qty in rms_stock.items():
        p = sku_to_product.get(sku)
        if p:
            p.stock = qty
            updated += 1
    # RMS問い合わせ対象だったのに在庫が返らなかった販売SKU数
    not_found = sum(
        1 for sku, p in sku_to_product.items()
        if not p.is_component and sku not in rms_stock
    )

    # セット販売SKU（is_component=false）の在庫はRMSが基盤（Step1で上書き済み）。
    # 内部SKU（is_component=true）の在庫はRMSに無く、入荷処理で入ったDB在庫をそのまま維持する。
    # → 構成品⇔セット間の在庫計算（旧Step2/Step3）は、RMSの正値を潰すため廃止。
    db.commit()
    not_found_skus = [
        sku for sku, p in sku_to_product.items()
        if not p.is_component and sku not in rms_stock
    ]
    return {
        "ok": True,
        "updated": updated,
        "not_found": not_found,
        "total_from_rms": len(rms_stock),
        "not_found_skus": not_found_skus[:50],
    }


# ===== 売上同期（バックグラウンドジョブ） =====
# 受注60日分の取得は数分かかり1リクエストでは502になるため、
# バックグラウンドで実行し、フロントはjob_idでポーリングする。
_sync_jobs: dict = {}
_sync_jobs_lock = threading.Lock()


def _prune_sync_jobs():
    """古い同期ジョブをメモリから掃除（_sync_jobsの肥大化＝メモリリーク防止）"""
    now = time.time()
    with _sync_jobs_lock:
        for jid in [j for j, v in _sync_jobs.items() if now - v.get("started_at", now) > 3600]:
            _sync_jobs.pop(jid, None)
        if len(_sync_jobs) > 20:
            for jid, _ in sorted(_sync_jobs.items(), key=lambda kv: kv[1].get("started_at", 0))[:-20]:
                _sync_jobs.pop(jid, None)


def _run_sales_sync_job(job_id: str, service_secret: str, license_key: str):
    """バックグラウンドで楽天RMSから受注を取得し、各商品の販売数を更新する"""
    with _sync_jobs_lock:
        _sync_jobs[job_id] = {"status": "running", "result": None, "error": None, "started_at": time.time()}

    from app.services.rakuten_rms import fetch_sales_by_sku
    db = SessionLocal()
    try:
        # 60日分取得（元の設計値）。直近30日=recent、31〜60日前=prevで成長率も算出でき、
        # sales_90(=60日合計)が発注計算の日販ベースになる。
        # 並列取得＋100件/回でメモリは同時リクエスト分で頭打ちのため60日でも落ちない。
        sku_sales = asyncio.run(fetch_sales_by_sku(service_secret, license_key, days=60))

        products = db.query(RakutenProduct).filter(
            RakutenProduct.is_active == True,
            RakutenProduct.is_component == False,
        ).all()

        updated = 0
        for p in products:
            # 楽天SKU管理番号 または 商品管理番号(sku)で照合
            sales = sku_sales.get(p.rakuten_sku_id or "") or sku_sales.get(p.sku or "") or {}
            if sales:
                p.sales_30_recent  = sales.get("recent", 0)
                p.sales_30_prev    = sales.get("prev",   0)
                p.sales_90         = sales.get("total_90", 0)
                p.stockout_days_90 = sales.get("stockout_days", 0)
                p.sales_updated_at = _now_jst()
                updated += 1
        db.commit()

        with _sync_jobs_lock:
            _sync_jobs[job_id]["status"] = "done"
            _sync_jobs[job_id]["result"] = {
                "synced_skus": len(sku_sales),
                "updated_products": updated,
                "last_sync": _now_jst().isoformat(),
            }
    except Exception as e:
        db.rollback()
        with _sync_jobs_lock:
            _sync_jobs[job_id]["status"] = "error"
            _sync_jobs[job_id]["error"] = str(e)
    finally:
        db.close()


@router.post("/rms/sync/start")
def start_sales_sync(background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """売上同期をバックグラウンドで開始し、job_idを返す（処理は数分かかる）"""
    _prune_sync_jobs()
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません。楽天設定から登録してください。")
    job_id = str(uuid.uuid4())
    background_tasks.add_task(
        _run_sales_sync_job, job_id,
        settings.rms_service_secret, settings.rms_license_key,
    )
    return {"job_id": job_id}


@router.get("/rms/sync/status/{job_id}")
def get_sales_sync_status(job_id: str):
    """売上同期ジョブの状態と結果を返す"""
    with _sync_jobs_lock:
        job = _sync_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "ジョブが見つかりません")
    return {
        "status": job["status"],
        "result": job["result"],
        "error": job["error"],
        "elapsed": round(time.time() - job["started_at"], 1),
    }


class SalesApplyRequest(BaseModel):
    # {sku or rakuten_sku_id: {"recent":int,"prev":int,"total_90":int,"stockout_days":int}}
    sales: dict


@router.post("/rms/sales/apply")
def apply_sales(req: SalesApplyRequest, db: Session = Depends(get_db)):
    """GitHub Actions側で集計済みのSKU別販売数を受け取り、商品の販売数を更新する。
    重い受注取得はGitHub側(メモリ7GB)で行い、Renderは軽いDB書き込みだけを担当する
    （60日分の受注取得をRenderで走らせると512MB超過でOOMするため）。"""
    sales = req.sales or {}
    products = db.query(RakutenProduct).filter(
        RakutenProduct.is_active == True,
        RakutenProduct.is_component == False,
    ).all()
    updated = 0
    for p in products:
        s = sales.get(p.rakuten_sku_id or "") or sales.get(p.sku or "") or {}
        if s:
            p.sales_30_recent  = s.get("recent", 0)
            p.sales_30_prev    = s.get("prev", 0)
            p.sales_90         = s.get("total_90", 0)
            p.stockout_days_90 = s.get("stockout_days", 0)
            p.sales_updated_at = _now_jst()
            updated += 1
    db.commit()
    return {
        "synced_skus": len(sales),
        "updated_products": updated,
        "last_sync": _now_jst().isoformat(),
    }


# ============ 日別販売数 ============

class DailySalesApplyRequest(BaseModel):
    # {sku: {date_str: qty, ...}, ...}
    daily: dict


@router.post("/rms/daily-sales/apply")
def apply_daily_sales(req: DailySalesApplyRequest, db: Session = Depends(get_db)):
    """GitHub Actions から日別×SKU の販売数を受け取り rakuten_daily_sales に upsert する。"""
    from app.models.rakuten_daily_sales import RakutenDailySales
    from datetime import date as _date
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    rows_to_upsert = []
    for sku, day_map in (req.daily or {}).items():
        for day_str, qty in day_map.items():
            try:
                sale_date = _date.fromisoformat(day_str)
            except Exception:
                continue
            rows_to_upsert.append({"sale_date": sale_date, "sku": sku, "qty": qty})

    upserted = 0
    CHUNK = 500
    for i in range(0, len(rows_to_upsert), CHUNK):
        chunk = rows_to_upsert[i:i + CHUNK]
        stmt = pg_insert(RakutenDailySales).values(chunk)
        stmt = stmt.on_conflict_do_update(
            index_elements=["sale_date", "sku"],
            set_={"qty": stmt.excluded.qty},
        )
        db.execute(stmt)
        upserted += len(chunk)
    db.commit()
    return {"upserted": upserted}


@router.get("/daily-sales")
def get_daily_sales(days: int = 7, db: Session = Depends(get_db)):
    """日別×商品の販売数を返す。商品名はrakuten_productsから結合。"""
    from app.models.rakuten_daily_sales import RakutenDailySales
    from datetime import date as _date, timedelta as _td
    cutoff = _date.today() - _td(days=days)
    rows = db.query(RakutenDailySales).filter(
        RakutenDailySales.sale_date >= cutoff,
    ).order_by(RakutenDailySales.sale_date.desc()).all()

    products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    sku_name = {}
    for p in products:
        sku_name[p.sku] = p.name
        if p.rakuten_sku_id:
            sku_name[p.rakuten_sku_id] = p.name

    # {sku: {date: qty}}
    result: dict[str, dict] = {}
    for r in rows:
        d = r.sale_date.isoformat()
        if r.sku not in result:
            result[r.sku] = {}
        result[r.sku][d] = r.qty

    sku_list = []
    for sku, days_data in result.items():
        sku_list.append({
            "sku": sku,
            "name": sku_name.get(sku, sku),
            "daily": days_data,
            "total": sum(days_data.values()),
        })
    sku_list.sort(key=lambda x: x["total"], reverse=True)
    return {"data": sku_list, "days": days}


@router.post("/rms/daily-sales/mark-stockouts")
def mark_stockouts(db: Session = Depends(get_db)):
    """在庫0のSKUについて今日のrakuten_daily_salesにis_stockout=Trueを設定する。"""
    from app.models.rakuten_daily_sales import RakutenDailySales
    today = date.today()
    zero_stock_skus = [
        p.sku for p in db.query(RakutenProduct).filter(
            RakutenProduct.is_active == True,
            RakutenProduct.stock <= 0,
        ).all()
        if p.sku
    ]
    marked = 0
    for sku in zero_stock_skus:
        existing = db.query(RakutenDailySales).filter(
            RakutenDailySales.sale_date == today,
            RakutenDailySales.sku == sku,
        ).first()
        if existing:
            existing.is_stockout = True
        else:
            db.add(RakutenDailySales(sale_date=today, sku=sku, qty=0, is_stockout=True))
        marked += 1
    db.commit()
    return {"marked_stockouts": marked, "date": today.isoformat()}


# ============ スーパーセール(SS)販売数の集計・保存 ============

def _run_ss_sync_job(job_id: str, service_secret: str, license_key: str, period_key: str,
                     ss_start, ss_end):
    """SS期間の販売数を集計してrakuten_ss_salesに保存する（バックグラウンド）"""
    from app.services.rakuten_rms import fetch_ss_sales
    from app.models.rakuten_ss_sales import RakutenSsSales
    with _sync_jobs_lock:
        _sync_jobs[job_id] = {"status": "running", "result": None, "error": None, "started_at": time.time()}
    db = SessionLocal()
    try:
        sku_qty = asyncio.run(fetch_ss_sales(service_secret, license_key, ss_start, ss_end))

        # 表示対象商品（is_component=False）のSKUに紐付けて保存
        products = db.query(RakutenProduct).filter(
            RakutenProduct.is_active == True,
            RakutenProduct.is_component == False,
        ).all()

        saved = 0
        for p in products:
            qty = sku_qty.get(p.rakuten_sku_id or "")
            if qty is None:
                qty = sku_qty.get(p.sku or "")
            if qty is None:
                continue
            row = db.query(RakutenSsSales).filter(
                RakutenSsSales.sku == p.sku,
                RakutenSsSales.ss_period == period_key,
            ).first()
            if row:
                row.qty = qty
            else:
                db.add(RakutenSsSales(sku=p.sku, ss_period=period_key, qty=qty))
            saved += 1
        db.commit()

        with _sync_jobs_lock:
            _sync_jobs[job_id]["status"] = "done"
            _sync_jobs[job_id]["result"] = {
                "period": period_key,
                "matched_skus": len(sku_qty),
                "saved_products": saved,
            }
    except Exception as e:
        db.rollback()
        with _sync_jobs_lock:
            _sync_jobs[job_id]["status"] = "error"
            _sync_jobs[job_id]["error"] = str(e)
    finally:
        db.close()


@router.post("/rms/ss-sync/start")
def start_ss_sync(background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """直近に終了したSS期間の販売数を集計・保存するジョブを開始する。
    SS期間は3/6/9/12月の4日20:00〜11日2:00固定。楽天APIは63日前までしか遡れないため、
    SS終了後63日以内に実行する必要がある。"""
    from app.services.rakuten_rms import ss_period_for
    _prune_sync_jobs()
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません。楽天設定から登録してください。")

    from datetime import timezone, timedelta
    jst = timezone(timedelta(hours=9))
    now = datetime.now(jst)
    period = ss_period_for(now)
    if not period:
        raise HTTPException(400, "対象となるSS期間が見つかりません。")
    period_key, ss_start, ss_end = period

    # SS終了から63日を超えていたらAPIで遡れない
    if (now - ss_end).days > 62:
        raise HTTPException(
            400,
            f"直近SS({period_key})は終了から63日を超えているため、楽天APIで遡れません。",
        )

    job_id = str(uuid.uuid4())
    background_tasks.add_task(
        _run_ss_sync_job, job_id,
        settings.rms_service_secret, settings.rms_license_key,
        period_key, ss_start, ss_end,
    )
    return {"job_id": job_id, "period": period_key}


@router.get("/ss-sales")
def get_ss_sales(period: Optional[str] = None, db: Session = Depends(get_db)):
    """保存済みのSS販売数を返す。period省略時は最新期間。
    戻り値: {"period": "2026-06", "sales": {sku: qty, ...}}"""
    from app.models.rakuten_ss_sales import RakutenSsSales
    if not period:
        latest = db.query(RakutenSsSales.ss_period).order_by(
            RakutenSsSales.ss_period.desc()
        ).first()
        period = latest[0] if latest else None
    if not period:
        return {"period": None, "sales": {}}
    rows = db.query(RakutenSsSales).filter(RakutenSsSales.ss_period == period).all()
    return {"period": period, "sales": {r.sku: r.qty for r in rows}}


# ===== 段階的push検証（段階2） =====


def _resolve_push_group(component_sku: str, db: Session) -> dict:
    """単品SKUを起点に、関連セットを探索し、単品在庫からセット在庫を再計算する。
    戻り値: {
      "component": {"sku", "stock", "manage_number", "name"},
      "sets": [{"sku", "db_stock", "calculated_stock", "manage_number", "name", "components"}, ...],
    }
    """
    import re as _re
    all_products = db.query(RakutenProduct).filter(
        RakutenProduct.is_active == True,
    ).all()
    sku_to_product = {p.sku: p for p in all_products}

    comp_product = sku_to_product.get(component_sku)
    if not comp_product:
        return None

    comp_stock = comp_product.stock or 0

    def parse_comps(p):
        try:
            return json.loads(p.set_components or "[]")
        except Exception:
            return []

    sets = []
    share_counts = build_component_share_counts(all_products)
    for p in all_products:
        comps = parse_comps(p)
        if not comps:
            continue
        comp_skus_in_set = [c.get("sku") for c in comps]
        if component_sku not in comp_skus_in_set:
            continue
        if p.is_component:
            continue
        s = (p.sku or "").strip()
        if not s or not _re.match(r'^[a-zA-Z0-9_\-]+$', s):
            continue

        merged = {}
        for c in comps:
            c_sku = c.get("sku")
            c_qty = c.get("qty") or 1
            merged[c_sku] = merged.get(c_sku, 0) + c_qty
        set_qty = None
        for c_sku, total_qty in merged.items():
            avail = calc_set_avail(sku_to_product.get(c_sku).stock or 0, total_qty, share_counts.get(c_sku, 0)) if sku_to_product.get(c_sku) else 0
            set_qty = avail if set_qty is None else min(set_qty, avail)

        manage_number = (p.rakuten_item_url or s.split("_")[0]).strip()
        sets.append({
            "sku": s,
            "db_stock": p.stock or 0,
            "calculated_stock": set_qty if set_qty is not None else 0,
            "manage_number": manage_number,
            "name": p.name,
            "components": comps,
        })

    comp_has_rms = bool((comp_product.rakuten_item_url or "").strip())
    comp_mn = (comp_product.rakuten_item_url or component_sku.split("_")[0]).strip()
    return {
        "component": {
            "sku": component_sku,
            "stock": comp_stock,
            "manage_number": comp_mn,
            "name": comp_product.name,
            "is_rms_sku": comp_has_rms,
        },
        "sets": sets,
    }


def _set_stock_diffs(db: Session):
    """セット商品の在庫が、構成品から計算した値とずれていないか調べる。

    セット商品の在庫は構成品から自動計算される。ところが在庫を戻す処理で
    計算し直しを忘れると、構成品だけ戻ってセット商品に古い（多い）在庫が
    残る。多い方向にずれると売り越しになるため、気づけるようにしておく。
    """
    products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    sku_stock = {p.sku: (p.stock or 0) for p in products}
    share_counts = build_component_share_counts(products)
    diffs = []
    for p in products:
        comps = _parse_components_for_stock(p)
        if not comps:
            continue
        req: dict[str, int] = {}
        for c in comps:
            if c.get("sku"):
                req[c["sku"]] = req.get(c["sku"], 0) + (c.get("qty") or 1)
        expected = None
        for c_sku, c_qty in req.items():
            avail = calc_set_avail(sku_stock.get(c_sku, 0), c_qty, share_counts.get(c_sku, 0))
            expected = avail if expected is None else min(expected, avail)
        if expected is None:
            continue
        current = p.stock or 0
        if current != expected:
            diffs.append({
                "id": p.id, "sku": p.sku, "name": p.name,
                "current": current, "expected": expected,
                "diff": current - expected,
                "components": req,
            })
    return diffs


@router.get("/set-stock/audit")
def audit_set_stock(db: Session = Depends(get_db)):
    """セット商品の在庫ズレを一覧で返す（変更はしない）。"""
    diffs = _set_stock_diffs(db)
    over = [d for d in diffs if d["diff"] > 0]
    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "diff_count": len(diffs),
        "oversell_risk_count": len(over),   # 多い方向のずれ＝売り越しになりうる
        "diffs": diffs,
    }


@router.post("/set-stock/repair")
async def repair_set_stock(db: Session = Depends(get_db)):
    """ずれているセット商品を構成品から計算した値に直し、楽天へ送る。"""
    diffs = _set_stock_diffs(db)
    if not diffs:
        return {"ok": True, "fixed": 0, "diffs": [], "message": "ずれはありません"}

    by_id = {p.id: p for p in db.query(RakutenProduct)
             .filter(RakutenProduct.id.in_([d["id"] for d in diffs])).all()}
    fixed = []
    for d in diffs:
        p = by_id.get(d["id"])
        if not p:
            continue
        p.stock = d["expected"]
        fixed.append({"sku": p.sku, "before": d["current"], "after": d["expected"]})
    db.commit()

    push = {"items": 0, "ok": 0, "fail": 0}
    settings = _get_or_create_settings(db)
    if fixed and settings and settings.rms_service_secret and settings.rms_license_key:
        from app.services.rakuten_rms import push_inventory_and_record
        all_products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
        sku_stock = {p.sku: (p.stock or 0) for p in all_products}
        target = {f["sku"] for f in fixed}
        items = _build_rms_stock_items(all_products, sku_stock, target)
        if items:
            res = await push_inventory_and_record(
                settings.rms_service_secret, settings.rms_license_key, items,
                source="set_stock_repair", source_label="セット在庫の修復",
            )
            push = {"items": len(items), "ok": res.get("ok", 0), "fail": res.get("fail", 0)}

    return {"ok": True, "fixed": len(fixed), "diffs": fixed, "rms_push": push}


@router.get("/rms/debug-push-preview")
async def debug_push_preview(
    component_sku: str = "",
    db: Session = Depends(get_db),
):
    """単品SKUを指定 → 関連セットを自動探索 → 単品在庫からセット在庫を再計算して楽天値と比較。
    component_sku: 単品SKU（例: 244）。関連セットは自動で含まれる。
    """
    import re as _re
    from app.services.rakuten_rms import fetch_inventory_from_rms

    if not component_sku.strip():
        raise HTTPException(400, "component_sku を指定してください（例: 244）")

    sku_val = component_sku.strip()
    check_p = db.query(RakutenProduct).filter(RakutenProduct.sku == sku_val, RakutenProduct.is_active == True).first()
    if check_p and check_p.set_components and check_p.set_components != "[]":
        raise HTTPException(400, f"'{sku_val}' はセットSKUです。構成品の単品SKUを指定してください")

    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "APIキーが設定されていません")

    group = _resolve_push_group(sku_val, db)
    if not group:
        raise HTTPException(404, f"SKU '{component_sku}' が見つかりません")

    comp = group["component"]
    sets = group["sets"]
    comp_is_rms = comp["is_rms_sku"]

    fetch_items = []
    if comp_is_rms:
        fetch_items.append({"manage_number": comp["manage_number"], "variant_id": comp["sku"]})
    for s in sets:
        fetch_items.append({"manage_number": s["manage_number"], "variant_id": s["sku"]})

    rms_stock = await fetch_inventory_from_rms(
        settings.rms_service_secret, settings.rms_license_key, fetch_items
    ) if fetch_items else {}

    rms_comp = rms_stock.get(comp["sku"]) if comp_is_rms else None
    comp_result = {
        "sku": comp["sku"],
        "manage_number": comp["manage_number"],
        "name": comp["name"],
        "role": "component (RMS販売SKU)" if comp_is_rms else "component (内部構成品・push対象外)",
        "is_rms_sku": comp_is_rms,
        "db_stock": comp["stock"],
        "push_value": comp["stock"] if comp_is_rms else None,
        "rms_stock": rms_comp,
        "diff": comp["stock"] - rms_comp if comp_is_rms and rms_comp is not None else None,
    }

    push_count = (1 if comp_is_rms else 0) + len(sets)
    set_results = []
    for s in sets:
        rms_qty = rms_stock.get(s["sku"])
        set_results.append({
            "sku": s["sku"],
            "manage_number": s["manage_number"],
            "name": s["name"],
            "role": "set",
            "db_stock": s["db_stock"],
            "push_value": s["calculated_stock"],
            "rms_stock": rms_qty,
            "diff": s["calculated_stock"] - rms_qty if rms_qty is not None else None,
            "components": s["components"],
        })

    return {
        "component": comp_result,
        "sets": set_results,
        "summary": {
            "total_push_targets": push_count,
            "component_pushable": comp_is_rms,
        },
    }


class DebugPushRequest(BaseModel):
    component_sku: str


@router.post("/rms/debug-push-execute")
async def debug_push_execute(
    req: DebugPushRequest,
    db: Session = Depends(get_db),
):
    """単品SKUを指定 → 関連セットを再計算 → 単品+セットをまとめてRMSにpush。
    RMS_PUSH_ENABLEDフラグを無視。push前後の楽天値と時刻を記録。
    """
    import re as _re, base64, httpx, asyncio
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td

    component_sku = req.component_sku.strip()
    if not component_sku:
        raise HTTPException(400, "component_sku を指定してください")

    check_p = db.query(RakutenProduct).filter(RakutenProduct.sku == component_sku, RakutenProduct.is_active == True).first()
    if check_p and check_p.set_components and check_p.set_components != "[]":
        raise HTTPException(400, f"'{component_sku}' はセットSKUです。構成品の単品SKUを指定してください")

    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "APIキーが設定されていません")

    group = _resolve_push_group(component_sku, db)
    if not group:
        raise HTTPException(404, f"SKU '{component_sku}' が見つかりません")

    comp = group["component"]
    sets = group["sets"]
    comp_is_rms = comp["is_rms_sku"]

    push_items = []
    if comp_is_rms:
        push_items.append({
            "manage_number": comp["manage_number"],
            "variant_id": comp["sku"],
            "quantity": comp["stock"],
            "role": "component",
        })
    for s in sets:
        push_items.append({
            "manage_number": s["manage_number"],
            "variant_id": s["sku"],
            "quantity": s["calculated_stock"],
            "role": "set",
        })

    if not push_items:
        raise HTTPException(400, "push対象がありません（内部構成品で関連セットもなし）")
    if len(push_items) > 30:
        raise HTTPException(400, f"push対象が{len(push_items)}件と多すぎます（上限30）")

    from app.services.rakuten_rms import fetch_inventory_from_rms

    fetch_items = [{"manage_number": i["manage_number"], "variant_id": i["variant_id"]} for i in push_items]
    rms_before = await fetch_inventory_from_rms(
        settings.rms_service_secret, settings.rms_license_key, fetch_items
    )

    jst = _tz(_td(hours=9))
    time_before = _dt.now(jst).strftime("%Y-%m-%d %H:%M:%S")

    token = base64.b64encode(
        f"{settings.rms_service_secret}:{settings.rms_license_key}".encode()
    ).decode()
    headers = {"Authorization": f"ESA {token}", "Content-Type": "application/json"}

    results = []
    async with httpx.AsyncClient(timeout=30) as client:
        for idx, item in enumerate(push_items):
            if idx > 0:
                await asyncio.sleep(0.5)
            mn = item["manage_number"]
            vid = item["variant_id"]
            qty = item["quantity"]
            url = f"https://api.rms.rakuten.co.jp/es/2.0/inventories/manage-numbers/{mn}/variants/{vid}"
            body = json.dumps({"mode": "ABSOLUTE", "quantity": qty}, ensure_ascii=False).encode("utf-8")
            attempts = 0
            last_status = None
            last_detail = None
            ok = False
            for attempt in range(4):
                attempts = attempt + 1
                try:
                    res = await client.put(url, headers=headers, content=body)
                    last_status = res.status_code
                    if res.status_code == 204:
                        ok = True
                        last_detail = None
                        break
                    elif res.status_code == 429:
                        last_detail = "429 Rate Limit"
                        await asyncio.sleep(2 ** attempt)
                    else:
                        last_detail = res.text[:200]
                        break
                except Exception as e:
                    last_detail = str(e)
                    break
            results.append({
                "sku": vid,
                "manage_number": mn,
                "role": item["role"],
                "pushed_qty": qty,
                "rms_before": rms_before.get(vid),
                "http_status": last_status,
                "ok": ok,
                "attempts": attempts,
                "detail": last_detail,
            })

    time_after = _dt.now(jst).strftime("%Y-%m-%d %H:%M:%S")

    rms_after = await fetch_inventory_from_rms(
        settings.rms_service_secret, settings.rms_license_key, fetch_items
    )
    time_verified = _dt.now(jst).strftime("%Y-%m-%d %H:%M:%S")

    for r in results:
        r["rms_after"] = rms_after.get(r["sku"])

    ok_count = sum(1 for r in results if r["ok"])

    try:
        import json as _json_ie
        from app.models.inventory_event import InventoryEvent
        pushed_list = [{"sku": r["sku"], "qty": r["pushed_qty"], "http": r["http_status"], "ok": r["ok"]} for r in results]
        sb = {r["sku"]: r["rms_before"] for r in results if r["rms_before"] is not None}
        sa = {r["sku"]: r["rms_after"] for r in results if r["rms_after"] is not None}
        errs = [{"sku": r["sku"], "detail": r["detail"]} for r in results if r["detail"]]
        ev_time = _dt.now(jst).replace(tzinfo=None)
        db.add(InventoryEvent(
            event_time=ev_time,
            event_type="debug_push",
            pushed=_json_ie.dumps(pushed_list, ensure_ascii=False),
            push_ok=ok_count,
            push_fail=len(results) - ok_count,
            errors=_json_ie.dumps(errs, ensure_ascii=False) if errs else None,
            stock_before=_json_ie.dumps(sb, ensure_ascii=False) if sb else None,
            stock_after=_json_ie.dumps(sa, ensure_ascii=False) if sa else None,
        ))
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass

    return {
        "ok": ok_count,
        "fail": len(results) - ok_count,
        "time_before_push": time_before,
        "time_after_push": time_after,
        "time_verified": time_verified,
        "results": results,
    }


@router.get("/rms/debug-item-permissions")
async def rms_debug_item_permissions(db: Session = Depends(get_db)):
    """商品APIのどこまで通るかを確かめる。

    商品登録が401になるとき、原因が「APIキーの権限不足」なのか
    「呼び方が違う」のか切り分けられないと先へ進めない。
    実際に商品を作らずに、参照系と更新系を順に叩いて結果だけ返す。

    更新系は、存在しない商品番号への更新を試す。権限があれば404か
    バリデーションエラー、権限が無ければ401が返るので区別できる。
    """
    import base64, httpx
    settings = _get_or_create_settings(db)
    if not settings.rms_service_secret or not settings.rms_license_key:
        raise HTTPException(400, "RMS APIキーが設定されていません。")
    token = base64.b64encode(
        f"{settings.rms_service_secret}:{settings.rms_license_key}".encode()).decode()
    headers = {"Authorization": f"ESA {token}", "Content-Type": "application/json"}

    checks = []
    async with httpx.AsyncClient(timeout=30) as client:
        # 参照。ここが通れば認証自体は生きている
        r = await client.get(f"{RMS_ITEMS_BASE}/items/search",
                             headers=headers, params={"offset": 0, "limit": 1})
        checks.append({"名前": "商品検索（参照）", "method": "GET",
                       "path": "/2.0/items/search", "status": r.status_code,
                       "body": r.text[:300]})

        # 更新。存在しない商品番号なので実際には何も変わらない
        probe = "zzz-permission-probe-do-not-use"
        r = await client.patch(f"{RMS_ITEMS_BASE}/items/manage-numbers/{probe}",
                               headers=headers, json={"title": "権限確認"})
        checks.append({"名前": "商品更新（PATCH）", "method": "PATCH",
                       "path": f"/2.0/items/manage-numbers/{probe}",
                       "status": r.status_code, "body": r.text[:300]})

        # 登録。同じくprobe番号なので、通れば消す
        r = await client.post(f"{RMS_ITEMS_BASE}/items/manage-numbers/{probe}",
                              headers=headers, json={"title": "権限確認"})
        checks.append({"名前": "商品登録（POST）", "method": "POST",
                       "path": f"/2.0/items/manage-numbers/{probe}",
                       "status": r.status_code, "body": r.text[:300]})
        if r.status_code in (200, 201, 204):
            # 通ってしまったら後片付けする。確認のために商品を残さない
            d = await client.delete(
                f"{RMS_ITEMS_BASE}/items/manage-numbers/{probe}", headers=headers)
            checks.append({"名前": "後片付け（DELETE）", "method": "DELETE",
                           "path": f"/2.0/items/manage-numbers/{probe}",
                           "status": d.status_code, "body": d.text[:200]})

    read_ok = checks[0]["status"] == 200
    write_401 = any(c["status"] == 401 for c in checks[1:])
    if read_ok and write_401:
        verdict = ("参照はできるが更新ができない。APIキーの権限に"
                   "「商品」の更新が入っていない可能性が高い")
    elif not read_ok:
        verdict = "参照からできない。APIキーそのものを確認してください"
    else:
        verdict = "更新系も401ではない。呼び方の問題として調べられる"

    return {"判定": verdict, "結果": checks}


# ============================================================
# タオタロウAPIで直接発注する
# ============================================================
#
# これまではExcelを作って管理画面へ手で上げていた。APIで注文を作れば
# 転記が消えるが、代わりに「どの色・どのサイズを買うか」を機械が決める
# ことになる。違う色が届いても取り返しがつかないので、
#   ・一度人が確かめた組み合わせは商品マスタに覚える
#   ・自動で決められなかったものは発注せず、画面で選んでもらう
# という形にしてある。Amazon側（api/routes/taotaro.py）と同じ考え方。
#
# 楽天はセット商品と付属品を展開する必要があるので、Excelと同じ論理を
# _taotaro_rows() にまとめ、Excel出力と食い違わないようにしている。

def _join_notes(*parts) -> str:
    """現場へ渡す指示をひとつにまとめる。

    Excelでは「お客様専用メモ」と「備考」に分かれているが、APIの備考は
    1つしかない。どちらも読んでもらう必要があるので、続けて入れる。
    """
    out = []
    for x in parts:
        x = str(x or "").strip()
        if x and x not in out:
            out.append(x)
    return " / ".join(out)


def _offer_key(url: str) -> str:
    """1688・淘宝の商品番号だけ取り出す。同じ商品でもURLのパラメータが
    違うことがあるので、番号で同じものかどうかを見る。"""
    u = (url or "").strip()
    m = re.search(r"/offer/(\d+)", u) or re.search(r"[?&]id=(\d+)", u)
    return m.group(1) if m else u.split("?")[0]


def _merge_purchase_components(comps: list, pcomps: list, resolve) -> list:
    """構成品（set_components）と発注用付属品（purchase_components）をつなぐ。

    同じ仕入先商品・同じ色が両方に登録されていると、同じ色を2回頼んで
    しまう（y34のペット歯ブラシが実際に3色とも倍の数で出ていた）。
    set_components 側はSKUを持っていて入荷の照合に使えるので残し、
    purchase_components 側の重複は落とす。ただし備考と単価は
    purchase_components 側にしか無いことがあるので、残す行へ移しておく。

    同じリストの中の重複はそのままにする。2組セットを同じSKU2行で
    表している商品（y76・y83など）があり、まとめると数が半分になる。
    """
    seen = {}
    for c in comps:
        url, spec = resolve(c)
        seen.setdefault((_offer_key(url), (spec or "").strip()), c)
    out = list(comps)
    for c in pcomps:
        url, spec = resolve(c)
        hit = seen.get((_offer_key(url), (spec or "").strip()))
        if hit is None:
            out.append(c)
            continue
        # 落とす側にしか無い情報は、残す行へ引き継ぐ
        for src, dst in (("notes", "notes"), ("customer_memo", "customer_memo"),
                         ("price", "price")):
            if not (hit.get(dst) or "") and (c.get(src) or ""):
                hit[dst] = c[src]
    return out


def _taotaro_rows(order_items: list, db: Session) -> list:
    """発注リストを、1688の商品1件ずつの行にほどく。

    Excel出力（/orders/excel）と同じ展開をする:
      ・本体は set_size を掛けて仕入単位（個数）に直す
      ・set_components / purchase_components を別の行として足す
    構成品は本体とは別の1688商品なので、それぞれのSKUで覚える。
    """
    rows = []
    for oi in order_items:
        sku = oi.get("sku")
        try:
            qty = int(float(oi.get("qty", 0)))
        except Exception:
            qty = 0
        if not sku or not qty:
            continue
        shipping = (oi.get("shipping") or "").strip()
        p = db.query(RakutenProduct).filter(RakutenProduct.sku == sku).first()
        if not p:
            continue

        try:
            comps = json.loads(p.set_components or "[]")
        except Exception:
            comps = []
        try:
            pcomps = json.loads(getattr(p, "purchase_components", None) or "[]")
        except Exception:
            pcomps = []

        # 本体行を出すか。構成品を持っていて、本体に仕入先の仕様が無いものは
        # 「まとまりの名前」でしかなく、買う対象ではない（y47の4色セットなど）。
        # どの色を買うか指定できないうえ、出すと構成品と二重に頼むことになる。
        skip_parent = bool(comps or pcomps) and not (
            (getattr(p, "supplier_spec", "") or "").strip()
        )
        # set_componentsありかつspec空のものは、従来どおり構成品だけを頼む
        if p.set_components and not (p.spec or "").strip():
            skip_parent = True

        if not skip_parent:
            rows.append({
                "sku": sku, "name": p.name or sku,
                "buy_url": p.buy_url or "",
                "spec": getattr(p, "supplier_spec", "") or "",
                "qty": qty * (p.set_size or 1),
                "is_part": False, "shipping": shipping,
                # 発注済に残すのは販売単位の数。ここで展開した個数から
                # 割り戻そうとすると、部材ごとに行が増えたぶんだけ
                # 二重に数えてしまう（4色セット30個が120個になっていた）
                "origin_sku": sku, "origin_qty": qty,
                # Excelは「お客様専用メモ」と「備考」の両方を出している。
                # どちらも現場への指示なので、まとめて備考として送る
                "note": _join_notes(p.customer_memo, p.notes),
            })

        def _resolve_t(c):
            """この構成品がどの仕入先商品・どの色かを、マスタも見て確定する。"""
            u = c.get("buy_url", "") or ""
            sp = c.get("supplier_spec", "") or ""
            cs = c.get("sku")
            if cs and (not u or not sp):
                cp = db.query(RakutenProduct).filter(RakutenProduct.sku == cs).first()
                if cp and cp.is_component:
                    u = u or cp.buy_url or ""
                    sp = sp or getattr(cp, "supplier_spec", "") or ""
            return u, sp

        for comp in _merge_purchase_components(comps, pcomps, _resolve_t):
            comp_sku = comp.get("sku")
            comp_url = comp.get("buy_url", "")
            comp_spec = comp.get("supplier_spec", "")
            if not comp_url or not comp_spec:
                c = (db.query(RakutenProduct)
                     .filter(RakutenProduct.sku == comp_sku).first()) if comp_sku else None
                if c and c.is_component:
                    comp_url = comp_url or c.buy_url or ""
                    comp_spec = comp_spec or getattr(c, "supplier_spec", "") or ""
                elif not comp_url:
                    continue
            rows.append({
                "sku": comp_sku or sku,
                "name": comp.get("name", "") or comp_sku or "",
                "buy_url": comp_url, "spec": comp_spec,
                # 必要数を入数で割って切り上げる
                "qty": accessories.order_qty(qty, comp),
                "origin_sku": sku, "origin_qty": qty, "shipping": shipping,
                # 自分のSKUを持たない部材は、親のSKUで並ぶ。
                # 覚えた組み合わせを共有すると、4色セットの4行すべてに
                # 同じ色が入ってしまうので、印を付けて区別する
                "is_part": not comp_sku,
                "note": _join_notes(comp.get("customer_memo"), comp.get("notes")),
            })
    return rows


@router.post("/orders/taotaro-preview")
def rakuten_taotaro_preview(body: dict, db: Session = Depends(get_db)):
    """発注の下調べ。商品詳細を取り直し、SKUの候補と単価・在庫を返す。

    仕様書のとおり、価格と在庫はキャッシュされるので発注の直前に取り直す。
    ここで ok=false のものは、画面でSKUを選んでもらうまで発注できない。
    """
    from app.services import taotaro

    out = []
    for r in _taotaro_rows(body.get("items", []), db):
        # 商品マスタは row を組み立てる前に引く。master_price で参照するため
        p = db.query(RakutenProduct).filter(RakutenProduct.sku == r["sku"]).first()
        row = {
            "sku": r["sku"], "name": r["name"], "qty": r["qty"],
            # どの発注から展開された行か。発注済を販売単位で残すのに使う
            "origin_sku": r.get("origin_sku") or r["sku"],
            "origin_qty": r.get("origin_qty"),
            "is_part": bool(r.get("is_part")),
            "shipping": r.get("shipping") or "",
            "buy_url": r["buy_url"], "color": r["spec"], "size": "",
            "ok": False, "error": "", "skus": [], "chosen": None,
            "product_id": None, "platform": "", "title": "",
            "min_order_quantity": 1, "remembered": False, "inspect": {},
            # 商品マスタの備考。「ケースのみ購入」のように現場へ伝えないと
            # 困ることが書いてあるので、そのまま発注の備考へ持っていく
            "note": r.get("note") or "",
            # 商品マスタの単価（元）。仕入先の実売価と大きく違えば、
            # 円で入れてしまっている可能性がある
            "master_price": (p.price if p else None),
        }

        if not r["buy_url"]:
            row["error"] = "仕入URLがありません"
            out.append(row)
            continue
        if not taotaro._platform_of(r["buy_url"]):
            row["error"] = "1688・淘宝以外のURLです（このAPIでは発注できません）"
            out.append(row)
            continue

        try:
            d = taotaro.goods_detail(r["buy_url"])
        except taotaro.TaotaroError as e:
            # 1688で商品が消えているとサーバーエラーになる。仕様書の指示どおり
            # リトライせず、この商品だけ飛ばす
            row["error"] = e.message
            out.append(row)
            continue

        row.update({
            "product_id": d["product_id"], "platform": d["platform"],
            # 仕入先の商品名は原文のまま使う。訳は「純綿の蜂の巣は吸水して
            # 厚い雑巾を厚くします」のように意味の通らない日本語になり、
            # それがそのままタオタロウの注文名になってしまう
            "title": d.get("title") or d.get("title_trans") or "",
            "skus": d["skus"], "min_order_quantity": d["min_order_quantity"],
            "status": d.get("status"),
        })

        chosen = None
        # 覚えた組み合わせは、その商品そのものの行にだけ使う。
        # 4色セットのように親のSKUで4行並ぶ場合に共有すると、
        # 4行とも同じ色になってしまう（実際にそれで4色すべてが
        # 浅灰色で発注され、出荷まで進んでしまった）
        if p and p.taotaro_sku_id and not r.get("is_part"):
            for s in d["skus"]:
                if s["sku_id"] == p.taotaro_sku_id:
                    chosen = s
                    row["remembered"] = True
                    break
        if not chosen:
            # 楽天は色とサイズが分かれておらず、中国語の仕様がそのまま入る
            chosen = taotaro.match_sku(d["skus"], r["spec"], "", "")

        if not chosen:
            # なぜ決められなかったかも出す。たいていは仕入先のページが
            # 色とサイズの2本立てで、マスタに片方しか入っていない
            why = taotaro.unmatched_reason(d["skus"], r["spec"], "", "")
            row["error"] = why or (
                "色・サイズがどれに当たるか決められませんでした。選んでください")
            out.append(row)
            continue

        row["chosen"] = chosen
        if d.get("status") and d["status"] != "published":
            row["error"] = f"掲載状態が {d['status']} です（購入できない可能性）"
        # 1688の最低数は止めない。同じページの合計で比べ、画面で注意だけ出す
        elif chosen.get("stock") is not None and r["qty"] > (chosen["stock"] or 0):
            row["error"] = f"在庫 {chosen['stock']} 個を超えています"
        else:
            row["ok"] = True

        row["inspect"] = taotaro.inspect_options(p.taotaro_inspect if p else None)
        out.append(row)

    return {"items": out,
            "ok_count": len([x for x in out if x["ok"]]),
            "ng_count": len([x for x in out if not x["ok"]])}


@router.post("/orders/taotaro-submit")
def rakuten_taotaro_submit(body: dict, db: Session = Depends(get_db)):
    """発注を実行する。taotaro-preview で確認したものだけを渡すこと。

    タオタロウには goods_list を20件ずつに分けて送る。途中で止まったときは
    そこまでの分だけを発注履歴に残し、何件目まで入ったかを返す。
    """
    from app.services import taotaro

    items = body.get("items") or []
    if not items:
        raise HTTPException(status_code=400, detail="発注する商品がありません")

    goods_list = []
    sent = []
    for it in items:
        try:
            qty = int(it.get("qty") or 0)
        except Exception:
            qty = 0
        if qty <= 0:
            continue
        g = {
            "platform": it.get("platform"),
            "product_id": int(it.get("product_id")),
            "sku_id": str(it.get("sku_id")),
            "title": it.get("title") or it.get("sku"),
            "url": it.get("buy_url"),
            "quantity": qty,
            # 自社SKUを入れておくと、配送依頼の取り込みで照合が要らなくなる
            "out_id": it.get("sku"),
        }
        if it.get("remark"):
            g["remark"] = it["remark"]
        g.update(taotaro.inspect_options(it.get("inspect")))
        goods_list.append(g)
        # 数が0の行は送らないので並びがずれる。送った行だけを同じ順で
        # 持っておき、途中で止まったときに「どこまで入ったか」で切る
        sent.append(it)

    if not goods_list:
        raise HTTPException(status_code=400, detail="発注数が1以上の商品がありません")

    try:
        r = taotaro.create_orders(goods_list)
    except taotaro.TaotaroError as e:
        raise HTTPException(status_code=502, detail=e.message)

    # 途中で止まったときは、作られた分だけを記録する。
    # 間の1行だけ断られたときは「先頭から何件」では表せないので、
    # 通った行の位置で受け取る（Amazon側と同じ）
    if r.get("failed"):
        items = [sent[i] for i in (r.get("ok_index") or [])]
        done = len(items)
    else:
        done = int(r.get("done") or len(goods_list))
        items = sent[:done]

    # 発注できたので、確かめた組み合わせと検品オプションを覚える。
    # 次からは自動で決まり、確認画面で選び直す手間が消える
    for it in items:
        p = db.query(RakutenProduct).filter(RakutenProduct.sku == it.get("sku")).first()
        if not p:
            continue
        # 親のSKUで並ぶ部材は覚えない。覚えると次の発注で、
        # その色が4行すべてに入る
        if it.get("remember_sku", True) and not it.get("is_part"):
            p.taotaro_product_id = int(it.get("product_id"))
            p.taotaro_sku_id = str(it.get("sku_id"))
        if it.get("remember_inspect"):
            p.taotaro_inspect = json.dumps(
                taotaro.inspect_options(it.get("inspect")), ensure_ascii=False)

    # 発注履歴に残す。発注済は「あと何個来るか」を販売単位で持つので、
    # ここへ入れる数はタオタロウへ送った個数ではなく、発注画面で入れた数。
    #
    # 送る側は1688の商品ごとに行が分かれている。4色セットのように部材へ
    # ほどける商品は、同じSKUの行が色の数だけ並ぶ。行ごとに残すと
    # 30セットの発注が120として記録され、まだ在庫があると誤解して
    # 次の発注が止まる（実際にそうなった）。
    #
    # 一方、耳栓のケースのように構成品が自分のSKUを持っている場合は、
    # そのSKUの在庫として本当に入ってくるので、行ごとに残すのが正しい。
    # 親と同じSKUの行だけ、発注1件につき1行にまとめる。
    ordered_at = date.today()
    recorded = 0
    seen_origin = set()
    for it in items:
        sku = (it.get("sku") or "").strip()
        origin = (it.get("origin_sku") or sku).strip()
        p = db.query(RakutenProduct).filter(RakutenProduct.sku == sku).first()
        if not p:
            continue

        shipping = (it.get("shipping") or "").strip()
        if sku == origin:
            # 便ごとに別の発注として残す。まとめると、どちらの便で何個
            # 頼んだのかが入荷のときに分からなくなる
            if (origin, shipping) in seen_origin:
                continue                      # 同じ発注の別部材。数はもう残した
            seen_origin.add((origin, shipping))
            oq = it.get("origin_qty")
            if oq:
                qty = int(oq)                 # 発注画面で入れた数（販売単位）
            else:
                # 古い画面から来た場合の保険。割り切れるときだけ戻す
                q, unit = int(it.get("qty") or 0), (p.set_size or 1)
                qty = q // unit if unit > 1 and q % unit == 0 else q
        else:
            qty = int(it.get("qty") or 0)     # 構成品はその個数がそのまま入る

        if qty <= 0:
            continue
        has_pending = db.query(RakutenOrderHistory).filter(
            RakutenOrderHistory.sku == p.sku,
            RakutenOrderHistory.is_deleted == False,
            RakutenOrderHistory.is_delivered == False,
        ).first() is not None
        # 船便が既定なので、印を付けるのは航空便だけにする（Excelと揃える）
        ship_label = "航空便予定" if shipping == "air" else ""
        db.add(RakutenOrderHistory(
            sku=p.sku, name=p.name, qty=qty,
            stage=2 if has_pending else 1,
            ordered_at=ordered_at,
            memo=f"タオタロウAPIで発注（{ship_label}）" if ship_label else "タオタロウAPIで発注",
        ))
        recorded += 1
    db.commit()

    return {"ordered": done, "sent": len(goods_list),
            "oids": r.get("oids") or [], "recorded": recorded,
            "error": r.get("error"), "failed": r.get("failed") or []}


@router.get("/orders/lead-time")
def rakuten_lead_time(refresh: int = 0, db: Session = Depends(get_db)):
    """発注から入荷までの実績。設定のリードタイムが実態と合っているか見る。

    タオタロウのAPIは1分100回までで、便の明細を1件ずつ引くため、
    結果は12時間持っておく。refresh=1 で取り直す。
    """
    from app.services import taotaro, lead_time
    if not taotaro.is_configured():
        raise HTTPException(502, "タオタロウのトークンが未設定です")
    s = _get_or_create_settings(db)
    out = lead_time.cached(db, refresh=bool(refresh))
    out["current_lead_days"] = s.lead_days
    return out


class CompassThemeReport(BaseModel):
    action: str = ""          # applied / removed / none / error
    theme: str = ""           # 付けた（外した）テーマ名
    before: str = ""          # それまで使っていたテーマ名
    note: str = ""


@router.post("/compass/theme-report")
def compass_theme_report(body: CompassThemeReport):
    """compassのテーマを拡張機能が切り替えたら、LINEで知らせる。

    店の看板下のバナーが変わる操作なので、黙ってやらない。
    何もしなかったとき（action=none）は送らない。毎朝鳴ると見なくなる。
    """
    from app.services import secretary_line
    act = (body.action or "").strip()
    if act not in ("applied", "removed", "error"):
        return {"ok": True, "sent": False}
    if act == "applied":
        head = ("🏳️ 楽天の看板バナーを通常のものに戻しました（compass）"
                if body.note == "base"
                else "🏳️ 楽天の看板バナーを切り替えました（compass）")
        lines = [head, body.theme or ""]
        if body.before:
            lines.append(f"前: {body.before}")
    elif act == "removed":
        lines = ["🏳️ 楽天の看板バナーを外しました（compass）",
                 "期間が終わったので元に戻しました。"]
        if body.before:
            lines.append(f"外した: {body.before}")
    else:
        lines = ["⚠ compassのテーマを切り替えられませんでした",
                 body.note or "", "ご自分で切り替えてください。"]
    lines.append("https://www.compass-next.com/menu?theme=1")
    try:
        secretary_line.push("\n".join([x for x in lines if x]))
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"[compass] LINEに送れません: {e}")
        return {"ok": False, "sent": False}
    return {"ok": True, "sent": True}
