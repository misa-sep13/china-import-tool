from datetime import date, datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, BackgroundTasks, UploadFile, File, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
import io
import json
import uuid
import time
import threading
import logging
import re
import shutil
import tempfile

from app.core.database import get_db, SessionLocal
from app.models.product import Product
from app.models.settings import OrderSettings
from app.models.order_history import OrderHistory
from app.models.rakuten_product import RakutenProduct
from app.services import taotaro
from app.services.calc import CalcSettings, weighted_daily, growth_mult, calc_sale_extra_days

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/fba-plan", tags=["fba-plan"])

_jobs: dict = {}
_jobs_lock = threading.Lock()


def _prune_jobs():
    now = time.time()
    with _jobs_lock:
        for jid in [j for j, v in _jobs.items() if now - v.get("started_at", now) > 1200]:
            _jobs.pop(jid, None)
        if len(_jobs) > 30:
            for jid, _ in sorted(_jobs.items(), key=lambda kv: kv[1].get("started_at", 0))[:-30]:
                _jobs.pop(jid, None)


def _build_settings(row: Optional[OrderSettings]):
    if not row:
        return {
            "lt_order_to_warehouse": 7,
            "lt_shipping_request": 7,
            "lt_sea_to_fba": 18,
            "lt_air_to_fba": 10,
            "free_storage_days": 90,
            "air_threshold_days": 18,
            "hold_daily_threshold": 0.1,
            "fba_target_days": 0,
        }
    return {
        "lt_order_to_warehouse": getattr(row, "lt_order_to_warehouse", 7) or 7,
        "lt_shipping_request": getattr(row, "lt_shipping_request", 7) or 7,
        "lt_sea_to_fba": getattr(row, "lt_sea_to_fba", 18) or 18,
        "lt_air_to_fba": getattr(row, "lt_air_to_fba", 10) or 10,
        "free_storage_days": getattr(row, "free_storage_days", 90) or 90,
        "air_threshold_days": getattr(row, "air_threshold_days", 18) or 18,
        "hold_daily_threshold": getattr(row, "hold_daily_threshold", 0.1) or 0.1,
        "fba_target_days": getattr(row, "fba_target_days", 0) or 0,
    }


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
    )


def _run_plan_job(job_id: str, only_skus: Optional[list] = None):
    with _jobs_lock:
        _jobs[job_id] = {"status": "running", "result": None, "error": None, "started_at": time.time()}

    db = SessionLocal()
    try:
        products = db.query(Product).filter(Product.is_active == True).all()
        if only_skus:
            # 便の商品だけに絞る。売上はASIN1件ずつ取りに行くので、
            # 76件ぶん待たされていたのが十数件で済む
            keep = set(only_skus)
            products = [p for p in products if p.sku in keep]
        if not products:
            with _jobs_lock:
                _jobs[job_id]["status"] = "done"
                _jobs[job_id]["result"] = {"items": [], "settings": {}}
            return

        settings_row = db.query(OrderSettings).first()
        plan_settings = _build_settings(settings_row)
        cs = _build_calc_settings(settings_row)

        from app.core.config import settings as app_settings
        if app_settings.SP_API_REFRESH_TOKEN:
            from app.services.amazon_api import fetch_inventory, fetch_all_sales
            from concurrent.futures import ThreadPoolExecutor
            asin_list = [p.asin for p in products if p.asin]
            with ThreadPoolExecutor(max_workers=2) as ex:
                f_inv = ex.submit(fetch_inventory)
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
            .group_by(OrderHistory.sku)
            .all()
        )

        free_days = plan_settings["free_storage_days"]
        lt_sea_total = plan_settings["lt_order_to_warehouse"] + plan_settings["lt_shipping_request"] + plan_settings["lt_sea_to_fba"]
        lt_air_total = plan_settings["lt_order_to_warehouse"] + plan_settings["lt_shipping_request"] + plan_settings["lt_air_to_fba"]
        air_threshold = plan_settings["air_threshold_days"]
        hold_threshold = plan_settings["hold_daily_threshold"]
        # 既定は無料保管日数から出すが、船便の間隔に合わせて
        # 決め直したいことがあるので、設定があればそちらを使う
        target_stock_days = ((plan_settings.get("fba_target_days") or 0)
                             or (free_days
                                 - plan_settings["lt_order_to_warehouse"]))
        sale_extra = calc_sale_extra_days(cs)

        result = []
        for p in products:
            inv = inventory.get(p.fnsku, {})
            available = inv.get("available", 0)
            inbound = inv.get("inbound", 0)
            processing = inv.get("processing", 0)
            transship = inv.get("transshipment", 0)
            in_working = inv.get("inbound_working", 0)
            in_shipped = inv.get("inbound_shipped", 0)
            in_receiving = inv.get("inbound_receiving", 0)
            ordered = ordered_qty_by_sku.get(p.sku, 0)
            extra = p.extra_stock or 0

            s7 = sales_7.get(p.asin, 0)
            s15 = sales_15.get(p.asin, 0)
            s30 = sales_30.get(p.asin, 0)
            s60 = sales_60.get(p.asin, 0)
            s90 = sales_90.get(p.asin, 0)

            daily = weighted_daily(s7, s15, s30, s60, s90, cs)
            g = growth_mult(s7, s15, s90, cs)

            fba_stock = available
            pipeline_stock = available + inbound + processing + ordered + extra
            fba_days = int(fba_stock / daily) if daily > 0 else 9999
            pipeline_days = int(pipeline_stock / daily) if daily > 0 else 9999

            # 配送方法判定
            #
            # 「日販が少ない→保留」は売れている商品の話。
            # 新商品はまだ売っていないので日販0だが、
            # これから売るために仕入れたものなので止めてはいけない。
            # FBA在庫も実績も無い＝初回納品とみて、保留から外す
            # （15件すべてが保留になり、合計出荷数が0個になっていた）
            is_new = (available == 0 and (s90 or 0) == 0)
            if daily < hold_threshold and not is_new:
                ship_method = "hold"
            elif pipeline_days <= air_threshold:
                ship_method = "air"
            else:
                ship_method = "sea"

            # 推奨納品数 = 目標日数 × 日販 × 成長補正 + セール上乗せ − パイプライン在庫
            target = round(daily * g * (target_stock_days + sale_extra))
            recommended = max(0, target - pipeline_stock)
            set_size = max(1, p.set_size or 1)
            recommended_sets = -(-recommended // set_size) if recommended > 0 else 0

            result.append({
                "product_id": p.id,
                "sku": p.sku or "",
                "fnsku": p.fnsku or "",
                "asin": p.asin or "",
                "name": p.name or "",
                "photo_url": p.photo_url or "",
                "color": p.color or "",
                "size": p.size or "",
                "set_size": set_size,
                "price": p.price or 0,
                "category": p.category or "標準",
                "buy_url": p.buy_url or "",
                # 販売データ
                "sales_7": s7,
                "sales_15": s15,
                "sales_30": s30,
                "sales_60": s60,
                "sales_90": s90,
                "daily": round(daily, 2),
                "growth": round(g, 2),
                # 在庫データ
                "fba_available": available,
                "fba_inbound": inbound,
                "fba_processing": processing,
                "fba_transshipment": transship,
                "fba_inbound_working": in_working,
                "fba_inbound_shipped": in_shipped,
                "fba_inbound_receiving": in_receiving,
                "ordered": ordered,
                "extra_stock": extra,
                "pipeline_stock": pipeline_stock,
                # 残日数
                "fba_days": fba_days,
                "pipeline_days": pipeline_days,
                # 判定結果
                "ship_method": ship_method,
                "target_stock": target,
                "recommended_sets": recommended_sets,
                "recommended_pieces": recommended_sets * set_size,
                "plan_qty": recommended_sets,
            })

        with _jobs_lock:
            _jobs[job_id]["status"] = "done"
            _jobs[job_id]["result"] = {
                "items": result,
                "settings": plan_settings,
                "sale_extra_days": round(sale_extra, 1),
                "target_stock_days": target_stock_days,
                "lt_sea_total": lt_sea_total,
                "lt_air_total": lt_air_total,
            }

    except Exception as e:
        with _jobs_lock:
            _jobs[job_id]["status"] = "error"
            _jobs[job_id]["error"] = str(e)
    finally:
        db.close()


@router.post("/start")
def start_plan(background_tasks: BackgroundTasks, force: bool = False,
               skus: str = ""):
    """skus を渡すと、その商品だけ在庫と売上を取りに行く（便で絞ったとき）。"""
    _prune_jobs()
    if force:
        from app.services.amazon_api import _cache
        # 在庫は消す。売上はASINごとに持っていて、消すと取り直しに
        # 何分もかかるので残す
        _cache.pop("inventory", None)
    job_id = str(uuid.uuid4())
    only = [x for x in (skus or "").split(",") if x.strip()]
    background_tasks.add_task(_run_plan_job, job_id, only)
    return {"job_id": job_id}


@router.get("/status/{job_id}")
def get_plan_status(job_id: str):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        return {"status": "not_found"}
    return {
        "status": job["status"],
        "result": job["result"],
        "error": job["error"],
        "elapsed": round(time.time() - job["started_at"], 1),
    }


class PlanExportItem(BaseModel):
    sku: str
    fnsku: str
    plan_qty: int
    set_size: int = 1


class PlanExportRequest(BaseModel):
    items: list[PlanExportItem]


@router.post("/create-inbound-plan")
def create_inbound_plan_api(req: PlanExportRequest, db: Session = Depends(get_db)):
    """画面で決めた納品数でAmazonにFBA納品プランを作成する。

    作れるのはSKUと数量まで。梱包（何箱に分けるか）や配送業者はタオタロウが
    決めるため、ここでは確定しない。作成後はセラーセントラルで商品ラベルを
    ダウンロードしてWeChatへ送る運用になる。
    """
    from app.core.config import settings as app_settings
    if not app_settings.SP_API_REFRESH_TOKEN:
        raise HTTPException(status_code=400, detail="SP-APIが設定されていません")
    if not req.items:
        raise HTTPException(status_code=400, detail="納品する商品がありません")

    from app.services.amazon_api import (
        create_inbound_plan, fetch_default_source_address,
    )

    try:
        source = fetch_default_source_address()
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"発送元住所を読めませんでした（{e}）",
        )
    if not source:
        raise HTTPException(
            status_code=400,
            detail="発送元住所を持った納品プランがありません。セラーセントラルで一度納品プランを作ると、その住所を引き継げます",
        )

    # Amazonの1個＝1セット。商品ラベル（FNSKU）をセットに
    # 1枚貼って出品しているので、バラの数を送ると水増しする
    items = [
        {"sku": it.sku, "qty": it.plan_qty}
        for it in req.items
        if it.plan_qty > 0
    ]
    if not items:
        raise HTTPException(status_code=400, detail="納品数が1以上の商品がありません")

    # 梱包カテゴリーが未設定の商品があると、できたプランが
    # 読み取り専用になって先へ進めない。新商品を出すたび
    # 手で入れていたが、忘れるとここで詰まるので自動で入れる。
    # 勝手に決めるのは未設定のものだけ。入れたSKUは必ず画面に出す
    prep_set = []
    try:
        from app.services import amazon_api as _amz
        mp = "A1VC38T7YXB528"
        known = _amz.fetch_prep_owners([it["sku"] for it in items], mp)
        prep_set = [it["sku"] for it in items
                    if (known.get(it["sku"]) or {}).get("category", "")
                    in ("", "UNKNOWN", "NONE_REQUIRED_UNKNOWN")]
        if prep_set:
            _amz.set_prep_details(prep_set, mp, "NONE")
    except Exception as e:
        logger.warning(f"[create-inbound-plan] 梱包設定を入れられず: {e}")
        prep_set = []

    try:
        result = create_inbound_plan(
            items,
            source_address=source,
            name=f"FBA納品 {date.today().strftime('%Y/%m/%d')}",
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"納品プランの作成に失敗しました: {e}")

    return {
        "ok": True,
        "inbound_plan_id": result["inbound_plan_id"],
        "operation_id": result["operation_id"],
        "total_pieces": sum(i["qty"] for i in items),
        "sku_count": len(items),
        # 自動で「梱包不要」を入れたSKU。繊維製品などで
        # 困るものがあれば、ここで気づいて直せるように出す
        "prep_set": prep_set,
        # 「納品を管理」。作業台のトップを開くと過去のSKUが全部並んで
        # この納品がどれか分からないので、納品の一覧を指す
        "seller_central_url": "https://sellercentral.amazon.co.jp/manage/shipments",
    }


@router.get("/inbound-operation/{operation_id}")
def get_inbound_operation(operation_id: str):
    """createInboundPlanは非同期なので、完了したかを確認する。"""
    from app.core.config import settings as app_settings
    if not app_settings.SP_API_REFRESH_TOKEN:
        raise HTTPException(status_code=400, detail="SP-APIが設定されていません")
    from app.services.amazon_api import get_inbound_operation_status
    try:
        d = get_inbound_operation_status(operation_id)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "status": d.get("operationStatus") or "",
        "errors": d.get("operationProblems") or [],
    }


# ---------- 納品先を決める（placement） ----------
#
# Amazonの新しい流れでは、納品プランを作ったあとすぐに
# 「どのFCに、いくつの納品に分けて送るか」を決める。
# これを確定しないと納品（FBA番号）ができず、セラセンにも
# 出てこないし、箱の中身も入れられない。

def _fee_total(option: dict) -> tuple:
    total, cur = 0.0, ""
    for f in option.get("fees") or []:
        v = f.get("value") or {}
        try:
            total += float(v.get("amount") or 0)
        except Exception:
            pass
        cur = v.get("code") or cur
    return round(total, 2), cur


@router.get("/placement/{plan_id}")
def placement_options(plan_id: str):
    """納品先の候補を出す。安い順に並べる。"""
    from app.services import amazon_api
    try:
        options = amazon_api.list_placement_options(plan_id)
    except Exception as e:
        raise HTTPException(400, f"納品先の候補が取れませんでした（{e}）")

    out = []
    for o in options:
        fee, cur = _fee_total(o)
        out.append({
            "placement_option_id": o.get("placementOptionId") or "",
            "shipment_ids": o.get("shipmentIds") or [],
            "shipment_count": len(o.get("shipmentIds") or []),
            "fee": fee,
            "currency": cur,
            "status": o.get("status") or "",
            "expires_at": o.get("expiration") or "",
        })
    out.sort(key=lambda x: (x["fee"], x["shipment_count"]))
    return {"plan_id": plan_id, "options": out}


class ConfirmPlacementIn(BaseModel):
    plan_id: str
    placement_option_id: str


@router.post("/placement/confirm")
def confirm_placement(req: ConfirmPlacementIn):
    """納品先を確定して、できた納品を返す。"""
    from app.services import amazon_api
    try:
        amazon_api.confirm_placement_option(
            req.plan_id, req.placement_option_id)
    except Exception as e:
        raise HTTPException(400, f"納品先を確定できませんでした（{e}）")

    shipments = []
    try:
        for sh in amazon_api.list_plan_shipments(req.plan_id):
            shipments.append({
                "shipment_id": sh.get("shipmentId") or "",
                # FBAで始まる番号。セラセンで探すときはこれ
                "confirmation_id": sh.get("shipmentConfirmationId") or "",
                "destination": ((sh.get("destination") or {})
                                .get("warehouseId") or ""),
                "name": sh.get("name") or "",
            })
    except Exception:
        pass
    return {"ok": True, "shipments": shipments}


@router.get("/shipment-status/{confirmation_id}")
def shipment_status(confirmation_id: str, sid: Optional[int] = None):
    """FBA番号から、納品の今の状態を読むだけで返す（受領が遅いときの調べ用）。

    ・Amazon側：ステータス、追跡番号が箱に入っているか、SKUごとの出荷数／受領数
    ・タオタロウ側（sid を渡したとき）：配送依頼の状態、追跡番号、最新の追跡
    """
    import urllib.parse
    from app.services import amazon_api as amz
    out: dict = {"confirmation_id": confirmation_id}
    mp = "A1VC38T7YXB528"
    try:
        d = amz._call_sp_api("/fba/inbound/v0/shipments?" + urllib.parse.urlencode({
            "MarketplaceId": mp, "QueryType": "SHIPMENT", "ShipmentIdList": confirmation_id}))
        rows = (d.get("payload") or {}).get("ShipmentData") or []
        out["v0"] = rows[0] if rows else None
    except Exception as e:
        out["v0_error"] = str(e)[:300]
    try:
        d = amz._call_sp_api(f"/fba/inbound/v0/shipments/{confirmation_id}/items?"
                             + urllib.parse.urlencode({"MarketplaceId": mp}))
        items = (d.get("payload") or {}).get("ItemData") or []
        out["items"] = [{"sku": i.get("SellerSKU"), "shipped": i.get("QuantityShipped"),
                         "received": i.get("QuantityReceived")} for i in items]
    except Exception as e:
        out["items_error"] = str(e)[:300]
    try:
        found = amz.find_shipment(confirmation_id)
        out["plan"] = found
        if found:
            sh = amz.get_plan_shipment(found["inbound_plan_id"], found["shipment_id"])
            out["shipment"] = {k: sh.get(k) for k in (
                "status", "trackingDetails", "selectedDeliveryWindow", "shipmentConfirmationId",
                "selectedTransportationOptionId", "source", "freightInformation")}
            boxes = amz.list_shipment_boxes(found["inbound_plan_id"], found["shipment_id"])
            out["boxes"] = [{"box_id": b.get("boxId"), "tracking": (b.get("trackingId") or
                             (b.get("trackingDetails") or {}).get("trackingId") or ""),
                             "weight": b.get("weight")} for b in boxes]
    except Exception as e:
        out["plan_error"] = str(e)[:300]
    if sid:
        try:
            t = taotaro.get_send_order(sid)
            out["taotaro"] = {"sid": sid, "sn": t.get("sn"), "state_label": t.get("state_label"),
                              "delivery_name": t.get("delivery_name"),
                              "latest_trace": t.get("latest_trace"),
                              "tracking_url": t.get("tracking_url"),
                              "airbills": [{"no": a.get("express_no"),
                                            "trace": (a.get("trace_info") or a.get("trace_info_array") or [])[-3:]}
                                           for a in (t.get("airbills") or [])]}
        except Exception as e:
            out["taotaro_error"] = str(e)[:300]
    return out


@router.get("/debug/plan/{plan_id}")
def debug_plan(plan_id: str):
    """納品プランの今の状態をそのまま返す。読むだけで何も作らない。"""
    from app.services import amazon_api
    return amazon_api.peek_inbound_plan(plan_id)


@router.get("/debug/shipments/{plan_id}")
def debug_shipments(plan_id: str):
    """納品先を確定したあとの納品をそのまま返す（確かめ用）。"""
    from app.services import amazon_api
    out = {"plan_id": plan_id}
    try:
        out["shipments"] = amazon_api.list_plan_shipments(plan_id)
    except Exception as e:
        out["shipments_error"] = str(e)[:500]
    try:
        out["placement"] = amazon_api.list_placement_options(plan_id)
    except Exception as e:
        out["placement_error"] = str(e)[:500]
    return out


@router.post("/debug/new-plan/{sid}")
def debug_new_plan(sid: int, db: Session = Depends(get_db)):
    """納品プランを作り、箱の中身まで入れて、納品先の候補を見せる（確定しない）。

    納品先によって自社手配の配送業者が選べたり選べなかったりするので、
    確定する前にどんな候補があるのか見るためのもの。
    """
    from app.services import amazon_api as amz
    d = _ship_all_items(sid, db, None)
    source = amz.fetch_default_source_address()
    r = amz.create_inbound_plan(d["items"], source_address=source,
                                name=f"FBA納品 便{sid} {date.today().strftime('%Y/%m/%d')}")
    plan_id = r["inbound_plan_id"]
    amz.wait_inbound_operation(r["operation_id"], timeout_sec=180)
    res = _send_packing(plan_id, sid, db, boxes=d["boxes"])
    out = {"plan_id": plan_id, "packing": res, "options": []}
    for o in amz.list_placement_options(plan_id):
        dests = []
        for shid in (o.get("shipmentIds") or []):
            try:
                sh = amz.get_plan_shipment(plan_id, shid)
            except Exception as e:
                dests.append({"error": str(e)[:200]})
                continue
            dst = sh.get("destination") or {}
            dests.append({"fc": dst.get("warehouseId"),
                          "type": dst.get("destinationType")})
        out["options"].append({
            "id": o.get("placementOptionId"), "status": o.get("status"),
            "fees": [(f.get("description"), f.get("value")) for f in o.get("fees") or []],
            "destinations": dests})
    return out


@router.get("/debug/plans")
def debug_plans(limit: int = 20):
    """納品プランを新しい順に返す（確かめ用・読むだけ）。"""
    from app.services import amazon_api as amz
    return [{"id": p.get("inboundPlanId"), "name": p.get("name"),
             "status": p.get("status")} for p in amz.list_inbound_plans(limit)]


@router.get("/debug/transport/{plan_id}")
def debug_transport(plan_id: str):
    """配送の候補をそのまま返す（読むだけ）。自社手配が出ないときの確かめ用。"""
    from app.services import amazon_api as amz
    out: dict = {"plan_id": plan_id}
    try:
        pl = next((o for o in amz.list_placement_options(plan_id)
                   if (o.get("status") or "").upper() in ("ACCEPTED", "CONFIRMED")), None)
        out["placement"] = pl
        pid = (pl or {}).get("placementOptionId") or ""
        out["shipments"] = amz.list_plan_shipments(plan_id)
        rows = []
        for sh in out["shipments"]:
            sid = sh.get("shipmentId") or ""
            for o in amz.list_transportation_options(plan_id, pid, sid):
                rows.append({"shipment": sid,
                             "mode": o.get("shippingMode"),
                             "solution": o.get("shippingSolution"),
                             "carrier": o.get("carrier"),
                             "id": o.get("transportationOptionId")})
        out["options"] = rows
    except Exception as e:
        out["error"] = str(e)[:600]
    return out


@router.post("/debug/regen-transport/{plan_id}")
def debug_regen_transport(plan_id: str, ready_date: str = "", contact: bool = False,
                          window: bool = False):
    """配送の候補を作り直して、出てきた候補を返す（自社手配が出ないときの確かめ用）。"""
    from app.services import amazon_api as amz
    pl = next((o for o in amz.list_placement_options(plan_id)
               if (o.get("status") or "").upper() in ("ACCEPTED", "CONFIRMED")), None)
    if not pl:
        raise HTTPException(400, "確定済みの納品先がありません")
    pid = pl.get("placementOptionId") or ""
    ids = [sh.get("shipmentId") for sh in amz.list_plan_shipments(plan_id)
           if sh.get("shipmentId")]
    rd = ready_date or date.today().strftime("%Y-%m-%d")
    out_win = {}
    if window:
        for sid in ids:
            try:
                out_win[sid] = amz.confirm_delivery_window(plan_id, sid, rd, 11)
            except Exception as e:
                out_win[sid] = f"ERR {str(e)[:200]}"
    amz.generate_transportation_options(plan_id, pid, ids, rd,
                                        with_contact=contact)
    rows = []
    for sid in ids:
        for o in amz.list_transportation_options(plan_id, pid, sid):
            rows.append({"mode": o.get("shippingMode"),
                         "solution": o.get("shippingSolution"),
                         "carrier": o.get("carrier")})
    return {"plan_id": plan_id, "options": rows, "windows": out_win}


class PrepDetailsIn(BaseModel):
    skus: list[str] = []
    category: str = "NONE"


def _mskus_not_available(msg: str) -> set:
    """Amazonが「出品していないので使えない」と名指ししたSKUを拾う。

    例: ERROR: The following MSKUs are not available for inbound.
        If these were recently added, please try again later. MSKUs: [y127].
    """
    out = set()
    for m in re.findall(r"MSKUs:\s*\[([^\]]*)\]", msg):
        for s in m.split(","):
            s = s.strip().strip("'\"")
            if s:
                out.add(s)
    return out


@router.post("/prep-details")
def set_prep_details(req: PrepDetailsIn, db: Session = Depends(get_db)):
    """SKUの梱包カテゴリーをまとめて設定する。

    未設定だと納品プランが読み取り専用になり、③から先へ進めない。
    skus を省くと、Amazonに出している生きている商品を全部対象にする。
    """
    from app.services import amazon_api

    skus = [s.strip() for s in (req.skus or []) if s and s.strip()]
    if not skus:
        skus = [p.sku for p in db.query(Product)
                .filter(Product.is_active == True).all()
                if p.sku and ((p.fnsku or "").strip() or (p.asin or "").strip())
                and not p.is_component]
    if not skus:
        raise HTTPException(400, "対象のSKUがありません")

    done, errors, dropped = 0, [], []
    for i in range(0, len(skus), 20):          # 1回に送れる数に合わせる
        chunk = skus[i:i + 20]
        for attempt in (1, 2):
            try:
                amazon_api.set_prep_details(
                    chunk, "A1VC38T7YXB528", req.category)
                done += len(chunk)
                break
            except Exception as e:
                # Amazonに出していないSKUが1つ混じると、その回の20件が
                # まるごと落ちる。名指しされたものを外して1度だけやり直す
                # （楽天専用のy127が混ざって41件すべてが入らなかった）
                bad = _mskus_not_available(str(e))
                rest = [s for s in chunk if s not in bad]
                if attempt == 1 and bad and rest:
                    dropped += sorted(bad)
                    chunk = rest
                    continue
                errors.append(f"{chunk[0]}ほか{len(chunk)}件: {e}")
                break
    return {"ok": not errors, "done": done, "total": len(skus),
            "skipped": dropped, "errors": errors[:3]}


# ---------- 追跡番号をAmazonに入れる ----------
#
# 配送依頼が出荷済みになると、タオタロウの sn がそのまま
# 追跡番号になる。業者に毎回聞かなくても、APIから取れる。
# 番号は便ごとに1つ。Amazonは箱ごとに欲しがるので、
# 全部の箱に同じ番号を入れる（1便でまとめて送っているため）。

@router.get("/tracking/{sid:int}")
def tracking_info(sid: int):
    """配送依頼の追跡番号と業者を返す。"""
    try:
        d = taotaro.get_send_order(sid)
    except Exception as e:
        raise HTTPException(400, f"配送依頼が読めませんでした（{e}）")
    return {
        "sid": sid,
        "tracking_id": d.get("sn") or "",
        "carrier": d.get("delivery_name") or "",
        "tracking_url": d.get("tracking_url") or "",
        "state": d.get("state"),
        "state_label": d.get("state_label") or "",
        "shipped": d.get("state") in (2, 3),
    }


class TrackingIn(BaseModel):
    sid: int
    shipment_confirmation_id: str
    tracking_id: str = ""


@router.post("/tracking")
def send_tracking(req: TrackingIn):
    """配送依頼の追跡番号を、FBA納品の全部の箱に入れる。"""
    from app.services import amazon_api

    num = (req.tracking_id or "").strip()
    if not num:
        try:
            num = (taotaro.get_send_order(req.sid).get("sn") or "").strip()
        except Exception as e:
            raise HTTPException(400, f"配送依頼が読めませんでした（{e}）")
    if not num:
        raise HTTPException(400, "追跡番号がまだありません（出荷前です）")

    try:
        found = amazon_api.find_shipment(req.shipment_confirmation_id)
    except Exception as e:
        raise HTTPException(400, f"納品を探せませんでした（{e}）")
    if not found:
        raise HTTPException(
            400, f"{req.shipment_confirmation_id} の納品が見つかりません")

    try:
        boxes = amazon_api.list_shipment_boxes(
            found["inbound_plan_id"], found["shipment_id"])
    except Exception as e:
        raise HTTPException(400, f"箱が読めませんでした（{e}）")
    items = [{"boxId": b.get("boxId"), "trackingId": num}
             for b in boxes if b.get("boxId")]
    if not items:
        raise HTTPException(400, "箱が1つもありませんでした")

    try:
        amazon_api.set_shipment_tracking(
            found["inbound_plan_id"], found["shipment_id"], items)
    except Exception as e:
        raise HTTPException(400, f"追跡番号を入れられませんでした（{e}）")

    return {"ok": True, "tracking_id": num, "boxes": len(items),
            "shipment": req.shipment_confirmation_id,
            "destination": found.get("destination") or ""}


@router.get("/tracking-watch")
def tracking_watch_check(db: Session = Depends(get_db)):
    """出荷済みなのに追跡番号が入っていない納品を見るだけ（入れない）。"""
    from app.services.fba_tracking_watch import check
    return check(db, dry=True)


@router.post("/tracking-watch/run")
def tracking_watch_run(db: Session = Depends(get_db)):
    """見張りを今すぐ走らせる（入れる）。"""
    from app.services.fba_tracking_watch import watch_tick
    return watch_tick(db, min_hours=0)


@router.post("/export-excel")
def export_plan_excel(req: PlanExportRequest, db: Session = Depends(get_db)):
    if not req.items:
        return {"error": "エクスポートする商品がありません"}

    import openpyxl
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "納品プラン"

    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=11)
    border = Border(
        left=Side(style='thin'), right=Side(style='thin'),
        top=Side(style='thin'), bottom=Side(style='thin'),
    )

    ws.merge_cells("A1:B1")
    ws["A1"] = "Default prep owner"
    ws["C1"] = "Seller"
    ws.merge_cells("A2:B2")
    ws["A2"] = "Default labeling owner"
    ws["C2"] = "Seller"

    headers = ["Merchant SKU", "Quantity", "Prep owner", "Labeling owner",
               "Units per box", "Number of boxes", "Box length (cm)",
               "Box width (cm)", "Box height (cm)", "Box weight (kg)", "", "FNSKU", "出荷数", "セット数"]
    for col, h in enumerate(headers, 1):
        cell = ws.cell(row=4, column=col, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center")
        cell.border = border

    total_qty = 0
    row = 5
    for item in req.items:
        if item.plan_qty <= 0:
            continue
        pieces = item.plan_qty * item.set_size
        ws.cell(row=row, column=1, value=item.sku).border = border
        ws.cell(row=row, column=2, value=pieces).border = border
        ws.cell(row=row, column=12, value=item.fnsku).border = border
        ws.cell(row=row, column=13, value=pieces).border = border
        ws.cell(row=row, column=14, value=item.set_size).border = border
        total_qty += pieces
        row += 1

    ws.cell(row=row, column=1, value="合計")
    ws.cell(row=row, column=2, value=total_qty)
    ws.cell(row=row, column=2).font = Font(bold=True)

    ws.column_dimensions["A"].width = 35
    ws.column_dimensions["B"].width = 12
    ws.column_dimensions["L"].width = 16
    ws.column_dimensions["M"].width = 10
    ws.column_dimensions["N"].width = 10

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"fba_plan_{date.today().strftime('%Y%m%d')}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get("/orders")
def get_fba_orders(db: Session = Depends(get_db)):
    rows = (
        db.query(OrderHistory)
        .filter(OrderHistory.is_deleted == False)
        .filter(
            (OrderHistory.asin != None) & (OrderHistory.asin != "")
            | (OrderHistory.fnsku != None) & (OrderHistory.fnsku != "")
        )
        .order_by(OrderHistory.ordered_at.desc())
        .all()
    )
    return [
        {
            "id": r.id,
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
            "arrived_at": r.arrived_at.isoformat() if getattr(r, "arrived_at", None) else None,
            "taotaro_order_id": getattr(r, "taotaro_order_id", None),
        }
        for r in rows
    ]


@router.post("/orders/{order_id}/status")
def update_order_status(order_id: int, body: dict, db: Session = Depends(get_db)):
    row = db.query(OrderHistory).filter(OrderHistory.id == order_id).first()
    if not row:
        return {"error": "not found"}
    new_status = body.get("status", "ordered")
    if new_status not in ("ordered", "arrived", "shipped"):
        return {"error": "invalid status"}
    row.status = new_status
    if new_status == "arrived" and not row.arrived_at:
        row.arrived_at = datetime.now(timezone.utc)
    if new_status == "shipped":
        row.is_deleted = True
    db.commit()
    return {"ok": True, "status": row.status}


def _normalize_1688_url(url: str) -> str:
    if not url:
        return ""
    import re
    m = re.search(r'(\d{10,})', url)
    return m.group(1) if m else url.strip().rstrip("/")


@router.post("/import-taotaro")
async def import_taotaro_excel(file: UploadFile = File(...), db: Session = Depends(get_db)):
    import openpyxl

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx")
    try:
        content = await file.read()
        tmp.write(content)
        tmp.close()

        wb = openpyxl.load_workbook(tmp.name)
        ws = wb.active

        headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
        col_map = {}
        for i, h in enumerate(headers):
            if h:
                col_map[h] = i + 1

        taotaro_items = []
        for r in range(2, ws.max_row + 1):
            def val(col_name):
                c = col_map.get(col_name)
                return ws.cell(r, c).value if c else None

            buy_url = val("商品URL") or ""
            taotaro_items.append({
                "taotaro_order_id": str(val("オーダー番号") or ""),
                "buy_url": buy_url,
                "buy_url_id": _normalize_1688_url(buy_url),
                "name_cn": val("商品名") or "",
                "color": val("色") or "",
                "size": val("サイズ") or "",
                "qty": val("数量") or 0,
                "unit_price": val("単価") or 0,
                "arrived_at": val("到着時間") or "",
                "status_text": val("状態") or "",
            })

        orders = (
            db.query(OrderHistory)
            .filter(OrderHistory.is_deleted == False)
            .filter(OrderHistory.status != "shipped")
            .all()
        )

        matched = 0
        unmatched_items = []
        for ti in taotaro_items:
            ti_id = ti["buy_url_id"]
            if not ti_id:
                unmatched_items.append(ti)
                continue

            found = False
            for oh in orders:
                oh_id = _normalize_1688_url(oh.buy_url or "")
                if oh_id == ti_id and oh.status != "arrived":
                    oh.status = "arrived"
                    if ti["arrived_at"]:
                        try:
                            oh.arrived_at = datetime.fromisoformat(str(ti["arrived_at"]))
                        except Exception:
                            oh.arrived_at = datetime.now(timezone.utc)
                    else:
                        oh.arrived_at = datetime.now(timezone.utc)
                    oh.taotaro_order_id = ti["taotaro_order_id"]
                    matched += 1
                    found = True
                    break
            if not found:
                unmatched_items.append(ti)

        db.commit()

        return {
            "matched": matched,
            "total_excel_rows": len(taotaro_items),
            "unmatched": [
                {
                    "name_cn": u["name_cn"],
                    "color": u["color"],
                    "size": u["size"],
                    "qty": u["qty"],
                    "buy_url": u["buy_url"],
                    "taotaro_order_id": u["taotaro_order_id"],
                }
                for u in unmatched_items
            ],
        }
    finally:
        import os
        os.unlink(tmp.name)


def _sku_candidates(db: Session, url: str) -> list:
    """1688のURLから、同じ商品ページの自社SKUを集める。

    色違いは同じoffer番号を持つので、URLだけでは決められない。
    候補を並べて画面で選んでもらう。
    """
    key = _normalize_1688_url(url)
    if not key:
        return []
    out = []
    for p in db.query(Product).filter(Product.is_active == True).all():
        if _normalize_1688_url(p.buy_url or "") == key:
            out.append({"sku": p.sku, "name": p.name or "",
                        "spec": p.spec or "", "where": "Amazon"})
    for r in db.query(RakutenProduct).filter(
            RakutenProduct.is_active == True).all():
        if _normalize_1688_url(r.buy_url or "") == key:
            out.append({"sku": r.sku, "name": r.name or "",
                        "spec": (r.supplier_spec or ""),
                        "where": "楽天"})
    out.sort(key=lambda x: x["sku"])
    return out


class AdoptArrivedItem(BaseModel):
    taotaro_order_id: str
    sku: str
    qty: int = 0
    name: str = ""
    color: str = ""
    size: str = ""
    buy_url: str = ""
    price: float = 0


class AdoptArrivedIn(BaseModel):
    items: list[AdoptArrivedItem]


@router.post("/adopt-arrived")
def adopt_arrived(req: AdoptArrivedIn, db: Session = Depends(get_db)):
    """発注済みリストに無い入庫を、SKUを指定して取り込む。

    タオタロウのサイトで直接発注すると自社SKUが付かず、
    「入庫済みを取り込む」では更新する行が無い。
    ここで行を作って「到着済」にする。
    """
    made, skipped = 0, []
    for it in req.items:
        sku = (it.sku or "").strip()
        if not sku:
            continue
        oid = (it.taotaro_order_id or "").strip()
        if oid:
            dup = (db.query(OrderHistory)
                   .filter(OrderHistory.is_deleted == False)
                   .filter(OrderHistory.taotaro_order_id == oid).first())
            if dup:
                skipped.append(oid)      # 二重で入れない
                continue
        p = db.query(Product).filter(Product.sku == sku).first()
        row = OrderHistory(
            sku=sku,
            name=it.name or (p.name if p else ""),
            color=it.color or "",
            size=it.size or "",
            qty=int(it.qty or 0),
            price=float(it.price or 0),
            buy_url=it.buy_url or (p.buy_url if p else ""),
            asin=(p.asin if p else ""),
            fnsku=(p.fnsku if p else ""),
            note="タオタロウで直接発注したものを取り込み",
            placed_via="タオタロウで直接",
            status="arrived",
            arrived_at=datetime.now(timezone.utc),
            taotaro_order_id=oid or None,
        )
        db.add(row)
        made += 1
    db.commit()
    return {"made": made, "skipped": skipped}


@router.post("/sync-arrived")
def sync_arrived(db: Session = Depends(get_db)):
    """タオタロウで入庫済みになった注文を、発注済みリストに反映する。

    これまではタオタロウのサイトでExcelを落として、この画面へ
    アップロードし直していた。APIで同じものが取れるので、
    ボタン1つで済むようにする（落とす・上げるが要らない）。

    state 4＝入庫済み。1688のURLで発注済みリストと突き合わせる。
    """
    orders = (
        db.query(OrderHistory)
        .filter(OrderHistory.is_deleted == False)
        .filter(OrderHistory.status != "shipped")
        .all()
    )
    by_url = {}
    for oh in orders:
        key = _normalize_1688_url(oh.buy_url or "")
        if key:
            by_url.setdefault(key, []).append(oh)

    matched = 0
    already = 0
    unmatched = []
    seen = 0
    for page in range(1, 6):
        try:
            d = taotaro.list_orders(page=page, limit=100)
        except Exception as e:
            raise HTTPException(400, f"タオタロウから取れませんでした（{e}）")
        items = d.get("items") or []
        for o in items:
            # 4＝入庫済み。ここに来て初めて「届いた」と言える
            if o.get("state") != 4:
                continue
            seen += 1
            key = _normalize_1688_url(o.get("url") or "")
            hit = None
            for oh in by_url.get(key, []):
                if oh.status != "arrived":
                    hit = oh
                    break
            if not hit and by_url.get(key):
                # URLでは見つかったが、もう全部「到着済」になっている。
                # 「発注済みリストに見当たらず」と出すと誤解を招く
                already += 1
                continue
            if not hit:
                unmatched.append({
                    "name_cn": o.get("title") or "",
                    "color": " / ".join(
                        str(p.get("value")) for p in (o.get("sku_props") or [])),
                    "size": "",
                    "qty": o.get("quantity") or 0,
                    "buy_url": o.get("url") or "",
                    "taotaro_order_id": str(o.get("oid") or ""),
                    "price": o.get("price") or 0,
                    # 同じ商品ページの自社SKU。色違いが同じURLに
                    # なっていることが多いので、最後は人が選ぶ
                    "candidates": _sku_candidates(db, o.get("url") or ""),
                })
                continue
            hit.status = "arrived"
            hit.arrived_at = datetime.now(timezone.utc)
            hit.taotaro_order_id = str(o.get("oid") or "")
            matched += 1
        if not d.get("has_more_pages"):
            break

    db.commit()
    return {"matched": matched, "already": already,
            "total_excel_rows": seen, "unmatched": unmatched}


@router.get("/packing/{sid:int}")
def packing(sid: int, source: str = "auto", db: Session = Depends(get_db)):
    """箱ごとの中身を返す。APIで取れるならAPIから、だめならインボイスから。

    2026-10-27版から、インボイスができると配送依頼APIに箱の情報が入る
    （箱の3辺・重量・どの箱に何が何個）。Excelを読むより確実で速い。
    取れないとき（古い便など）はインボイスから読む。
    """
    if source != "invoice":
        try:
            out = _packing_from_api(sid, db)
            if out:
                return out
        except Exception as e:
            logger.warning(f"[packing] APIから取れず、インボイスに切り替え: {e}")
    return packing_from_invoice(sid, db)


def _packing_from_api(sid: int, db: Session) -> Optional[dict]:
    """配送依頼APIの箱の情報から、箱ごとの中身を組み立てる。"""
    d = taotaro.send_order_boxes(sid)
    if not d.get("boxes_ready") or not d.get("boxes"):
        return None

    prods = {p.sku: p for p in
             db.query(Product).filter(Product.is_active == True).all()}
    by_url = {}
    for oh in db.query(OrderHistory).filter(
            OrderHistory.is_deleted == False).all():
        key = _normalize_1688_url(oh.buy_url or "")
        if key and oh.sku:
            by_url.setdefault(key, oh.sku)

    # 管理番号が商品マスタと違っていても、FNSKU・ASINが合えば同じ商品。
    # ラベル作成では既にそうしている。箱の読み取りだけ抜けていて、
    # タオタロウに a020_white で入れた銀色のポーチ（マスタは a020_silver）が
    # 「納品プランに無い商品」になり、その箱が送れなかった
    by_fnsku, by_asin = _id_tables(prods)

    # 付属品を本体と同じ管理番号・同じFNSKUで発注していると、箱の中身では
    # 本体と見分けられない（a021 のチューブ絞り40個が a021_stand に数えられ、
    # 納品数が 30→70 になっていた）。仕入先ページと仕様の文字が付属品と合い、
    # 本体の仕様とは合わない行は、付属品として扱う
    from app.services.accessories import _offer
    from app.services.restock_split import _norm as _nspec
    comps = [p for p in prods.values() if p.is_component and (p.spec or "").strip()]

    def _as_component(it, body_sku):
        vals = _nspec(it.get("spec"))
        offer = _offer(it.get("buy_url") or "")
        if not vals or not offer:
            return None
        body = prods.get(body_sku)
        if body is not None and not body.is_component:
            bs = _nspec(body.spec)
            if bs and (bs in vals or vals in bs):
                return None          # 本体の仕様と合う＝本体の行
        for c in comps:
            cs = _nspec(c.spec)
            if _offer(c.buy_url) == offer and cs and (cs in vals or vals in cs):
                return c.sku
        return None

    out_boxes, unknown = [], []
    for b in d["boxes"]:
        rows = []
        for it in b["items"]:
            sku = it["sku"]
            comp_sku = _as_component(it, sku)
            if comp_sku:
                sku = comp_sku
            elif _memo_is_component(sku):
                # 「本体SKU（付属品）」と書いてある行は付属品。仕入先URLで
                # 引き直すと、本体と同じページなので本体に化ける
                # （a021_stand_tube_squeezer（付属品）の40個が a021_stand に数えられていた）
                pass
            elif sku not in prods:
                # 自社SKUを入れずに発注した古い注文。URLで引く
                sku = by_url.get(_normalize_1688_url(it["buy_url"]), "")
            # 付属品の行は本体と同じFNSKUを持っているので、FNSKUでも引き直さない
            if sku not in prods and not _memo_is_component(sku):
                sku = (by_fnsku.get((it.get("fnsku") or "").strip())
                       or by_asin.get((it.get("asin") or "").strip())
                       or sku)
            p = prods.get(sku)
            # qtyはバラの数（仕入単位）。Amazonに入れるのは
            # セット数なので、入数で割った数も持たせる
            size = max(1, (p.set_size if p else 1) or 1)
            row = {
                "sku": sku, "qty": it["qty"],
                "set_size": size,
                "units": int(it["qty"]) // size,
                "name": (p.name if p else "") or it["name_cn"],
                "asin": (p.asin if p else "") or it["asin"],
                "fnsku": (p.fnsku if p else "") or it["fnsku"],
            }
            if not p:
                unknown.append(row)
            rows.append(row)
        out_boxes.append({
            "box_no": b["box_no"],
            "length_cm": b["length_cm"], "width_cm": b["width_cm"],
            "height_cm": b["height_cm"], "weight_kg": b["weight_kg"],
            "items": rows,
        })

    return {
        "sid": d["sid"],
        "box_count": len(out_boxes),
        "boxes": out_boxes,
        "unknown_count": len(unknown),
        "source": "api",
        # 箱が決まっていない注文。あるとAmazonに入れる数が足りなくなる
        "unassigned": d.get("unassigned") or [],
    }


def packing_from_invoice(sid: int, db: Session = Depends(get_db)):
    """便のインボイスから、箱ごとの中身を読んで返す。

    Amazonの納品プランは「何箱か」「各箱の3辺と重量」「どの箱に
    何が何個入っているか」が要る。タオタロウの配送依頼APIには
    箱の項目が無いが、インボイスの箱シートには全部入っている。

    インボイスの明細行には商品ID（箱单と同じキー）とASINが並んでいるので、
    箱单（箱→商品ID→数量）と突き合わせれば、箱ごとのSKUが出せる。
    """
    import io as _io
    import openpyxl
    from app.services import invoice_calc

    try:
        raw = taotaro.invoice_workbook(sid)
    except taotaro.TaotaroError as e:
        raise HTTPException(400, f"インボイスを取れませんでした（{e.message}）")
    except Exception:
        raise HTTPException(400, "インボイスを取れませんでした")

    try:
        wb = openpyxl.load_workbook(_io.BytesIO(raw))
    except Exception:
        raise HTTPException(400, "インボイスを開けませんでした")

    bd = invoice_calc.parse_box_sheets(wb)
    boxes = bd.get("boxes") or {}
    contents = bd.get("contents") or []
    if not boxes or not contents:
        # 小さい便は「箱规重量」だけの簡単な形で、箱ごとの中身が無い
        raise HTTPException(
            400,
            "この便のインボイスには箱ごとの中身がありません"
            "（1箱だけの便などで起きます）。Amazonの画面で入れてください")

    # 商品ID → ASIN。インボイスの明細行から拾う
    asin_of: dict = {}
    # 商品ID → 1688のURL（インボイスのL列）。
    # ASIN列は空のことが多いので、URLでも照らせるようにする
    url_of: dict = {}
    name_of: dict = {}
    for name in wb.sheetnames:
        if name not in ("发票", "invoice", "Invoice", "INVOICE"):
            continue
        ws = wb[name]
        col_asin = None
        for r in range(1, min(ws.max_row, 30) + 1):
            for c in range(1, min(ws.max_column, 30) + 1):
                v = ws.cell(row=r, column=c).value
                if v and "ASIN" in str(v).upper():
                    col_asin = c
                    break
            if col_asin:
                break
        for r in range(1, ws.max_row + 1):
            gid = ws.cell(row=r, column=13).value      # M列＝商品ID
            if not gid:
                continue
            key = str(gid).strip()
            if key.replace(".", "").isdigit():
                key = str(int(float(key)))
            if col_asin:
                a = ws.cell(row=r, column=col_asin).value
                if a:
                    asin_of[key] = str(a).strip()
            nm = ws.cell(row=r, column=2).value
            if nm:
                name_of[key] = str(nm).strip()
            u = ws.cell(row=r, column=12).value      # L列＝1688リンク
            if u:
                url_of[key] = str(u).strip()

    # 自社の商品（SKU・FNSKU）を ASIN と 1688URL の両方で引けるようにする
    def _offer(u: str) -> str:
        """1688のURLから offer 番号だけを抜く。末尾の?以降は毎回変わる"""
        import re
        m = re.search(r"offer/(\d+)", str(u or ""))
        return m.group(1) if m else ""

    # 削除済みの行も残っているので、生きているものだけで突き合わせる
    prods = db.query(Product).filter(Product.is_active == True).all()
    by_asin, by_offer = {}, {}
    for p in prods:
        if p.asin:
            by_asin.setdefault(str(p.asin).strip().upper(), p)
        o = _offer(getattr(p, "buy_url", ""))
        if o:
            by_offer.setdefault(o, p)

    out_boxes = []
    unknown = []
    for bno in sorted(boxes.keys()):
        b = boxes[bno]
        rows = []
        for c in contents:
            if c["box"] != bno:
                continue
            gid = str(c["goods_id"])
            asin = asin_of.get(gid, "")
            p = by_asin.get(asin.upper()) if asin else None
            if not p:
                # ASINが空のことが多いので、1688のURLでも探す
                p = by_offer.get(_offer(url_of.get(gid, "")))
            if p and not asin:
                asin = p.asin or ""
            size = max(1, (p.set_size if p else 1) or 1)
            row = {
                "goods_id": gid,
                "asin": asin,
                "name": name_of.get(gid, ""),
                "qty": int(c["qty"]),
                "set_size": size,
                "units": int(c["qty"]) // size,
                "sku": p.sku if p else "",
                "fnsku": (p.fnsku or "") if p else "",
            }
            if not p:
                unknown.append(row)
            rows.append(row)
        out_boxes.append({
            "box_no": bno,
            "length_cm": b.get("l"), "width_cm": b.get("w"), "height_cm": b.get("h"),
            "weight_kg": b.get("actual_weight"),
            "items": rows,
        })

    return {
        "sid": sid,
        "box_count": len(out_boxes),
        "boxes": out_boxes,
        # 商品マスタに無い・ASINが空のもの。CSVには出すが印を付ける
        "unknown_count": len(unknown),
    }


# ---------- タオタロウの納品依頼Excelに、納品時の備考を入れる ----------
#
# タオタロウから落としてくるFBA指示書の備考欄には、買付のときの指示
# （全量開封検品・写真撮影・動画撮影など）がそのまま残っている。
# 納品の段階ではもう終わっている作業なので、現場が迷う。
# 商品マスタの「納品時の備考」で置き換える。
#
# 突き合わせはタオタロウの商品IDが最優先。FNSKUとASINは使えない。
# 本体と付属品を同じ商品ページとして納品するため、同じ番号が2行に出る
# （付け髭 5825743 とシール 5839353 がどちらも X001EV26HT / B0HNJHL821）。

def _norm_spec(v: str) -> str:
    """仕様の表記ゆれを吸収する。

    タオタロウの「商品情報」は「颜色: 帽子盒黑色【42*22*17cm】」のように
    項目名が前に付く。区切りも「;」「、」「,」が混ざる。
    """
    s = str(v or "").strip()
    # 「颜色:」「规格型号:」などの頭を外す（全角・半角どちらのコロンも）
    for sep in ("：", ":"):
        if sep in s:
            s = s.split(sep, 1)[1]
    for a, b in (("；", ""), (";", ""), ("、", ""), (",", ""),
                 ("　", ""), (" ", "")):
        s = s.replace(a, b)
    return s


# 元の備考から「セット組み」の指示だけを拾う。タオタロウの備考は
# 「①全开封检品③FBA㊹与5907785组合。请尽量不要折叠袋子」のように
# 買付の指示と混ざっている。丸数字・句点で区切って、組み合わせの話だけ残す
_SET_WORDS = re.compile(r"セット組|組み合わせ|組合せ|组合|组套|同梱|一緒に入れ|\d{6,}\s*と")
_NOTE_SPLIT = re.compile(r"[。\n；;]|[①-⑳㉑-㉟㊱-㊿]")


def _keep_set_notes(text: str) -> str:
    parts = [x.strip(" 、，,") for x in _NOTE_SPLIT.split(text or "")]
    return "。".join(x for x in parts if x and _SET_WORDS.search(x))


def _join_notes(a: str, b: str) -> str:
    """マスタの納品時の指示と、元の備考から拾ったセット組みをつなぐ。同じものは重ねない。"""
    if not b or b in (a or ""):
        return a or ""
    if not a:
        return b
    return a.rstrip("。") + "。" + b


class _NoteMatcher:
    """FBA指示書の行を、商品マスタの商品に当てる。

    上から順に試す：
      1. タオタロウの商品ID（覚えてあれば一発）
      2. 商品情報（仕様）の文字
      3. FNSKU、次にASIN。ただしその番号を持つ商品が1つだけのとき

    3を最後に回しているのは、本体と付属品が同じ番号を持つことがある
    ため（付け髭とシールがどちらも X001EV26HT）。付属品はそもそも
    候補から外し、残った中で番号が1つに決まるときだけ使う。

    2か3で当たったら、商品IDを覚えて次から一発で当たるようにする。
    """

    def __init__(self, db: Session):
        prods = (db.query(Product)
                 .filter(Product.is_active == True)
                 .filter(Product.is_component != True)
                 .all())
        self.prods = prods
        self.by_tid = {str(p.taotaro_product_id): p for p in prods
                       if p.taotaro_product_id}
        self.by_spec = {}
        for p in prods:
            k = _norm_spec(p.spec)
            if k:
                self.by_spec.setdefault(k, p)
        self.by_fnsku = self._unique(prods, "fnsku")
        self.by_asin = self._unique(prods, "asin")

        # セット組みの指示を、付属品の登録から作るための表。
        # 以前は初回発注でASINが無く、タオタロウの注文番号で
        # 「5856609とセット組み」と備考に書いていた。注文番号は毎回変わるので、
        # 2回目以降は誤った指示になる。SKU（管理番号）なら初回から変わらない
        comps = (db.query(Product)
                 .filter(Product.is_active == True)
                 .filter(Product.is_component == True)
                 .all())
        self.comp_by_spec = {}
        for c in comps:
            k = _norm_spec(c.spec)
            if k:
                self.comp_by_spec.setdefault(k, c)
        spec_of = {c.sku: (c.spec or "").strip() for c in comps}
        self.comps_of, self.parents_of = {}, {}
        for p in prods:
            try:
                lst = json.loads(p.purchase_components or "[]") or []
            except (ValueError, TypeError):
                lst = []
            for x in lst if isinstance(lst, list) else []:
                csku = str((x or {}).get("sku") or "").strip()
                if not csku:
                    continue
                spec = (x.get("supplier_spec") or spec_of.get(csku) or "").strip()
                self.comps_of.setdefault(p.sku, []).append(
                    (csku, int(x.get("qty") or 1), spec))
                self.parents_of.setdefault(csku, [])
                if p.sku not in self.parents_of[csku]:
                    self.parents_of[csku].append(p.sku)

    def find_component(self, info: str):
        """付属品の行を、仕様の文字で部材に当てる（本体の候補とは別に探す）。

        商品情報に項目が2つあると（「颜色: 黑色绳; 尺码: 23*40」）完全一致しないので、
        部材の仕様が商品情報の中に含まれていれば当たりとする（短すぎる仕様は除く）。
        """
        hit = self.comp_by_spec.get(_norm_spec(info))
        if hit is not None:
            return hit
        whole = str(info or "")
        for a in ("：", ":", "；", ";", "、", ",", "　", " "):
            whole = whole.replace(a, "")
        for k, c in self.comp_by_spec.items():
            if len(k) >= 6 and k in whole:
                return c
        return None

    def set_note(self, p) -> str:
        """本体の行に出す、セット組みの指示。商品マスタの登録から作る。

        外注さんが「② 納品時の指示」に書き忘れても漏れないよう、
        付属品の登録と入数（set_size）から必ず出す。
          ・付属品があれば「本体1つに ○○×N を付けて1つにまとめる」
          ・入数が2以上なら「N個で1セットにまとめる」
        納品時の指示に同じことが書いてあれば重ねない。
        """
        dn = (getattr(p, "delivery_note", "") or "")
        out = []
        n = int(getattr(p, "set_size", 1) or 1)
        if n > 1 and "セット" not in dn:
            out.append(f"{n}個で1セットにまとめる（FBAラベルは1セットに1枚）")
        items = [x for x in (self.comps_of.get(p.sku) or []) if x[0] not in dn]
        if items:
            body = "、".join(f"{s}（{spec}）×{q}" if spec else f"{s}×{q}"
                             for s, q, spec in items)
            out.append(f"セット組み：本体1つに {body} を付けて、1つにまとめる")
        return "。".join(out)

    def twin_of(self, c):
        """部材と同じページ・同じ仕様を、単独でも売っている商品。無ければ None。"""
        from app.services.accessories import _offer
        return next((p for p in self.prods
                     if _norm_spec(c.spec) and _norm_spec(p.spec) == _norm_spec(c.spec)
                     and _offer(p.buy_url) == _offer(c.buy_url)
                     and p.sku not in (self.parents_of.get(c.sku) or [])), None)

    def comp_note(self, c) -> str:
        """付属品の行に出す指示。どの本体と組むかを書く。"""
        parents = self.parents_of.get(c.sku) or []
        if not parents:
            return ""
        return (f"{'・'.join(parents)} の付属品（{c.sku}）。"
                "本体と1つにまとめる。単体では納品しない")

    @staticmethod
    def _unique(prods, field):
        seen = {}
        for p in prods:
            v = (getattr(p, field, "") or "").strip().upper()
            if v:
                seen.setdefault(v, []).append(p)
        return {k: v[0] for k, v in seen.items() if len(v) == 1}

    def find(self, tid: str, info: str, fnsku: str = "", asin: str = ""):
        # FNSKUが1つの商品に決まるなら、それを最優先にする。
        # 単品とセット（a021_stand と a021_stand_tube_squeezer）は同じ
        # 仕入先ページ・同じ仕様なので、商品IDや仕様では見分けられず、
        # 単品の行にセットの指示が入っていた。付属品の行は呼び出し側で先に除いてある
        p = self.by_fnsku.get((fnsku or "").strip().upper())
        if p is not None:
            return p
        p = self.by_tid.get(str(tid or "").strip())
        if p is not None:
            return p
        for cand in (self.by_spec.get(_norm_spec(info)),
                     self.by_fnsku.get((fnsku or "").strip().upper()),
                     self.by_asin.get((asin or "").strip().upper())):
            if cand is not None:
                tid = str(tid or "").strip()
                if tid and not cand.taotaro_product_id:
                    cand.taotaro_product_id = tid
                return cand
        return None


@router.post("/fill-taotaro-note")
async def fill_taotaro_note(file: UploadFile = File(...),
                            db: Session = Depends(get_db)):
    """納品依頼Excelの備考を、商品マスタの「納品時の備考」で置き換える。

    当たらなかった行は触らない（消すと、手で書いたものまで消えるため）。
    """
    import json
    import urllib.parse
    import openpyxl

    try:
        wb = openpyxl.load_workbook(io.BytesIO(await file.read()))
    except Exception:
        raise HTTPException(400, "Excelとして読めませんでした")
    ws = wb.active

    # 見出しの行を探す。「備考」と「FNSKU番号」が並ぶ行が表の先頭
    head_row = None
    cols = {}
    for r in range(1, min(ws.max_row, 40) + 1):
        row = {str(ws.cell(r, c).value or "").strip(): c
               for c in range(1, ws.max_column + 1)}
        if "備考" in row and any("FNSKU" in k for k in row):
            head_row, cols = r, row
            break
    if head_row is None:
        raise HTTPException(400, "「備考」の列が見つかりませんでした")

    c_note = cols["備考"]
    c_id = next((v for k, v in cols.items() if "商品ID" in k), None)
    c_info = next((v for k, v in cols.items() if "商品情報" in k), None)
    c_fnsku = next((v for k, v in cols.items() if "FNSKU" in k), None)
    c_asin = next((v for k, v in cols.items() if "ASIN" in k), None)

    matcher = _NoteMatcher(db)

    def _cell(r, c):
        return str(ws.cell(r, c).value or "").strip() if c else ""

    filled, cleared, missed = [], [], []
    for r in range(head_row + 1, ws.max_row + 1):
        tid = _cell(r, c_id)
        info = _cell(r, c_info)
        if not tid and not info:
            continue
        # 付属品の行を先に見分ける。付属品の注文には本体と同じFNSKU・
        # 同じ仕入先ページが入っているので、本体として当てると
        # 付属品の行に本体の指示が入ってしまう。
        # ただし、付属品と同じ物をそのまま売る商品（替えロール10巻の単品など）は
        # 仕様が付属品と同じでも別の商品。FNSKU・ASINがその商品に当たり、
        # それが付属品の親でないなら、そちらを取る
        comp = matcher.find_component(info)
        same = (matcher.by_fnsku.get(_cell(r, c_fnsku).strip().upper())
                or matcher.by_asin.get(_cell(r, c_asin).strip().upper()))
        if (comp is not None and same is not None
                and same.sku not in (matcher.parents_of.get(comp.sku) or [])):
            comp = None
        p = (None if comp is not None
             else matcher.find(tid, info, _cell(r, c_fnsku), _cell(r, c_asin)))
        # 元の備考のうち、セット組みの指示だけは残す（買付の指示は消す）。
        # 「5856609とセット組みです」は納品のときに要る指示なので、
        # マスタの納品時の指示が空でも消してはいけない
        keep = _keep_set_notes(_cell(r, c_note))
        if p is None:
            # 付属品の行。登録から「どの本体と組むか」を書く。
            # 登録が無いときだけ、元の備考のセット組みの記述を残す
            c = comp
            auto = matcher.comp_note(c) if c is not None else ""
            twin = matcher.twin_of(c) if c is not None and same is None else None
            if twin is not None:
                # 緑4本セットと4色セットのように、同じ品物を2つの商品で使う。
                # FNSKUもASINも無い行では、どちらの分か決められない
                auto = (f"【確認】{twin.sku} の分か、{'・'.join(matcher.parents_of.get(c.sku) or [])}"
                        " に組む分か、注文の管理番号で確かめる")
            if c is None:
                missed.append(f"{r}行目 {tid or info[:24]}")
            # 当たらなかった行も、買付の中国語は残さない
            ws.cell(r, c_note).value = (auto or keep) or None
            continue
        auto = matcher.set_note(p)
        dn = (p.delivery_note or "").strip()
        # 付属品の登録から作れたら、注文番号で書いた古い記述（keep）は使わない。
        # 注文番号は毎回変わるので、2回目以降は誤った指示になる
        note = _join_notes(dn, auto) if auto else _join_notes(dn, keep)
        ws.cell(r, c_note).value = note or None
        (filled if note else cleared).append(p.sku)
    db.commit()          # 当たった行の商品IDを覚えておく

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    report = urllib.parse.quote(json.dumps(
        {"入れた": filled, "空にした": cleared, "当たらなかった": missed},
        ensure_ascii=False))
    # HTTPヘッダーはASCIIしか通らない。日本語のファイル名を選ばれると
    # ここで落ちるので、通らない字は落として既定の名前にする
    name = (file.filename or "taotaro.xlsx").rsplit(".", 1)[0]
    name = name.encode("ascii", "ignore").decode().strip() or "taotaro"
    return StreamingResponse(
        buf,
        media_type=("application/vnd.openxmlformats-officedocument"
                    ".spreadsheetml.sheet"),
        headers={"Content-Disposition":
                 f'attachment; filename="{name}_note.xlsx"',
                 "X-Fill-Report": report})


@router.post("/read-taotaro-note")
async def read_taotaro_note(file: UploadFile = File(...),
                            db: Session = Depends(get_db)):
    """納品依頼Excelに手で書いてある備考を、商品マスタの
    「納品時の備考」に取り込む（fill-taotaro-note の逆）。

    一度マスタに入れておけば、次の便からは ④ で入れ直せる。
    空欄の行はマスタを触らない（消すと、過去に入れたものが消えるため）。
    商品IDで当たらず仕様で当たった行は、ついでに商品IDを覚える。
    """
    import openpyxl

    try:
        wb = openpyxl.load_workbook(io.BytesIO(await file.read()))
    except Exception:
        raise HTTPException(400, "Excelとして読めませんでした")
    ws = wb.active

    head_row = None
    cols = {}
    for r in range(1, min(ws.max_row, 40) + 1):
        row = {str(ws.cell(r, c).value or "").strip(): c
               for c in range(1, ws.max_column + 1)}
        if "備考" in row and any("FNSKU" in k for k in row):
            head_row, cols = r, row
            break
    if head_row is None:
        raise HTTPException(400, "「備考」の列が見つかりませんでした")

    c_note = cols["備考"]
    c_id = next((v for k, v in cols.items() if "商品ID" in k), None)
    c_info = next((v for k, v in cols.items() if "商品情報" in k), None)

    c_fnsku = next((v for k, v in cols.items() if "FNSKU" in k), None)
    c_asin = next((v for k, v in cols.items() if "ASIN" in k), None)
    matcher = _NoteMatcher(db)

    def _cell(r, c):
        return str(ws.cell(r, c).value or "").strip() if c else ""

    saved, same, missed, blank = [], [], [], 0
    for r in range(head_row + 1, ws.max_row + 1):
        note = str(ws.cell(r, c_note).value or "").strip()
        if not note:
            blank += 1
            continue
        tid = _cell(r, c_id)
        info = _cell(r, c_info)
        p = matcher.find(tid, info, _cell(r, c_fnsku), _cell(r, c_asin))
        if p is None:
            missed.append(f"{r}行目 {tid or info[:24]}：{note[:40]}")
            continue
        if (p.delivery_note or "").strip() == note:
            same.append(p.sku)
            continue
        p.delivery_note = note
        saved.append(f"{p.sku}：{note[:40]}")
    db.commit()

    return {"入れた": saved, "元から同じ": same,
            "当たらなかった": missed, "備考が空の行": blank}


# ---------- 箱の中身をAmazonへ直接入れる ----------
#
# これまでは箱の中身をCSVに落として、セラーセントラルの「輸送の詳細」に
# 手で貼っていた。同じことがSP-APIでできるので、画面を行き来せずに済ませる。
# 箱の3辺・重量・中身はタオタロウのインボイスから読む（手入力はしない）。

class SendPackingIn(BaseModel):
    plan_id: str
    sid: int


# ---------- まとめてAmazonへ（箱の中身が出てから一度に） ----------
#
# これまでは ③ 納品プラン作成 → ④ 箱の中身 → ⑤ 納品先 を別々に押し、
# 配送モードはセラーセントラルで選んでいた。③ で箱の中身を持たないプランを
# 作ると、セラーセントラルでは「パレット輸送（LTL）かトラック配送（FTL）のみ」
# になり、個口配送（SPD）が選べない（11/13 に納品を一度キャンセルした）。
#
# 箱の中身（インボイス）が出たあとに、プラン作成 → 箱の中身 → 納品先 →
# 配送（SPD・自社手配の配送業者）→ 納品予定の期間 → 輸送箱ラベル までを
# この順に一度で行う。途中で止まったら、どこまで済んだかを返す。

def _ship_all_items(sid: int, db: Session, qty_override: Optional[dict] = None,
                    box_override: Optional[dict] = None) -> dict:
    """便の箱から、納品プランに入れるSKUと数（セット数）を組み立てる。

    qty_override は {SKU: 実際に入っている数}。タオタロウでは見かけの数量を
    変えられないので、インボイスで減らしてもらった便（100個の注文を50個だけ
    送る等）は、箱の情報が注文の数のまま出てくる。画面で直した数を箱に当てる。
    その商品が1つの箱にしか無いときだけ当てられる（複数の箱だと、どの箱を
    減らすか決められないため）。

    box_override は {SKU: 箱番号}。タオタロウが箱番号を入れ忘れると、
    2箱あるのに全部が箱1に入った形で出てくる（便729102）。そのまま送ると
    1箱ぶんのラベルしか出ず、もう1箱が受領されない。どの箱に入っているかを
    こちらで指定して直す。{SKU: {箱番号: 個数}} なら、箱ごとの数をそのまま入れる
    （同じ商品が2箱に分かれている便・数を減らしてもらった便）。
    """
    import copy
    packed = packing(sid, "auto", db)
    boxes = copy.deepcopy(packed.get("boxes") or [])
    override_problems = []

    # 箱の入れ替えを先にする（数を直すのは、どの箱に何があるかが
    # 決まってからのほうが素直）
    for sku, bno in (box_override or {}).items():
        if isinstance(bno, dict):
            rows = [it for b in boxes for it in (b.get("items") or [])
                    if (it.get("sku") or "") == sku]
            nums = {str(k): int(v or 0) for k, v in bno.items()}
            lost = [k for k, v in nums.items() if v > 0
                    and not any(str(b.get("box_no")) == k for b in boxes)]
            if not rows or lost or min(nums.values(), default=0) < 0:
                override_problems.append(f"{sku} の箱ごとの数を入れられません")
                continue
            for b in boxes:
                b["items"] = [it for it in (b.get("items") or [])
                              if (it.get("sku") or "") != sku]
                n = nums.get(str(b.get("box_no")), 0)
                if n:
                    b["items"].append({**rows[0], "units": n, "qty": n})
            continue
        try:
            bno = int(bno)
        except (TypeError, ValueError):
            continue
        dest = next((b for b in boxes
                     if str(b.get("box_no")) == str(bno)), None)
        if dest is None:
            override_problems.append(f"{sku}：箱{bno} がありません")
            continue
        moved = []
        for b in boxes:
            if b is dest:
                continue
            keep = []
            for it in (b.get("items") or []):
                if (it.get("sku") or "") == sku:
                    moved.append(it)
                else:
                    keep.append(it)
            b["items"] = keep
        if not moved:
            # もともと行き先の箱にある（直す必要がなかった）なら、それでよい
            if not any((it.get("sku") or "") == sku
                       for it in (dest.get("items") or [])):
                override_problems.append(f"{sku} は箱に見当たりません")
            continue
        dest.setdefault("items", []).extend(moved)
    for sku, want in (qty_override or {}).items():
        try:
            want = int(want)
        except (TypeError, ValueError):
            continue
        hits = [(b, it) for b in boxes for it in (b.get("items") or [])
                if (it.get("sku") or "") == sku]
        if not hits:
            override_problems.append(f"{sku} は箱に見当たりません")
            continue
        if len(hits) > 1:
            cur = sum(int(it.get("units", it.get("qty")) or 0) for _, it in hits)
            if cur != want:
                override_problems.append(
                    f"{sku} は{len(hits)}つの箱に分かれているので数を直せません"
                    "（Amazonの画面で直してください）")
            continue
        _, it = hits[0]
        it["units"] = want
        it["qty"] = want
    prods = {p.sku: p for p in db.query(Product).filter(Product.is_active == True).all()}
    totals, unknown, no_fnsku = {}, [], []
    for b in boxes:
        for it in (b.get("items") or []):
            sku = it.get("sku") or ""
            n = int(it.get("units", it.get("qty")) or 0)
            if n <= 0:
                continue
            p = prods.get(sku)
            # 付属品は本体の箱に入るもので、納品数には数えない
            if (p is not None and p.is_component) or _memo_is_component(sku):
                continue
            if p is None:
                unknown.append(f"箱{b.get('box_no')}：{sku or '（SKU不明）'} {n}")
                continue
            if not (p.fnsku or "").strip():
                if sku not in no_fnsku:
                    no_fnsku.append(sku)
                continue
            totals[sku] = totals.get(sku, 0) + n
    # 写真と名前も返す（よく似たSKUを取り違えないため）。
    # あわせて、Amazonで実際に納品できるSKUに直す。親子（バリエーション）に
    # していると、マスタが親SKU（例 y127）を持っていることがあり、
    # 親のままでは「納品できないSKU」として断られる
    items = []
    for k, v in totals.items():
        p = prods.get(k)
        msku = k
        fn = (getattr(p, "fnsku", "") or "").strip() if p else ""
        if fn:
            try:
                from app.services import amazon_api as amz
                real = amz.find_msku_by_fnsku(fn)
                if real and real != k:
                    msku = real
            except Exception as e:
                logger.warning(f"[ship-all] {k} の本当のSKUを引けません: {e}")
        items.append({"sku": msku, "our_sku": k, "qty": v,
                      "name": (getattr(p, "name", "") or "") if p else "",
                      "photo_url": (getattr(p, "photo_url", "") or "") if p else ""})
    return {"boxes": boxes, "items": items,
            "unknown": unknown, "no_fnsku": no_fnsku,
            "override_problems": override_problems,
            "unassigned": packed.get("unassigned") or [],
            "box_count": len(boxes),
            "missing_size": [b.get("box_no") for b in boxes
                             if not all([b.get("length_cm"), b.get("width_cm"),
                                         b.get("height_cm"), b.get("weight_kg")])]}


class ShipAllIn(BaseModel):
    sid: int
    ready_date: str   # 出荷できる日（YYYY-MM-DD）
    # 画面で直した数 {SKU: 実際に入っている数}。インボイスで減らしてもらった便用
    qty: Optional[dict] = None
    # 画面で直した箱 {SKU: 箱番号}。タオタロウが箱番号を入れ忘れた便用
    box_of: Optional[dict] = None
    # 二重に作ってしまったとき用。本当にもう1つ作ると決めたときだけ true
    again: bool = False


def _already_sent_plan(sid: int) -> Optional[dict]:
    """その便で、もうAmazonへ送り終えた納品プラン。

    送り終えるとプランはACTIVEでなくなるので「前のプラン」としては
    見つからない。見つからないまま押すと、同じ中身の納品がもう1つ
    できてしまう。それを止めるために、状態を問わず名前で探す。
    """
    try:
        from app.services import amazon_api as amz
        want = f"便{sid} "
        for pl in amz.list_inbound_plans(30):
            st = (pl.get("status") or "").upper()
            # 取り消したプラン（VOIDED）は送っていない。数えると、作り直しが止まる
            if want in (pl.get("name") or "") and st and st not in ("ACTIVE", "VOIDED"):
                return {"plan_id": pl.get("inboundPlanId") or "",
                        "name": pl.get("name") or "", "status": st}
    except Exception as e:
        logger.warning(f"[ship-all] 送り済みか調べられません: {e}")
    return None


def _running_job_for(sid: int) -> Optional[str]:
    """いまこの便で動いている処理。二重に押されたとき、そちらに合流させる。"""
    with _jobs_lock:
        for jid, j in _jobs.items():
            if j.get("status") == "running" and j.get("sid") == sid:
                return jid
    return None


@router.post("/ship-all/preview")
def ship_all_preview(req: ShipAllIn, db: Session = Depends(get_db)):
    """まとめて送る前の確認。何をいくつ・何箱で送るか。Amazonには何もしない。"""
    d = _ship_all_items(req.sid, db, req.qty, req.box_of)
    problems = list(d.get("override_problems") or [])
    if not d["boxes"]:
        problems.append("インボイスから箱が読めませんでした（まだインボイスができていないかもしれません）")
    if d["unknown"]:
        problems.append("商品マスタに無い商品が箱に入っています：" + "、".join(d["unknown"]))
    if d["no_fnsku"]:
        problems.append("FNSKUが入っていない商品があります：" + "、".join(d["no_fnsku"]))
    if d["missing_size"]:
        problems.append("3辺か重量が入っていない箱があります：箱" + "・".join(map(str, d["missing_size"])))
    # 中国で貼ったラベル（発注のときのFNSKU）と、いまのFNSKUが
    # 合っているか。SKUを作り直すとAmazonが新しいFNSKUを振るので、
    # 先に頼んだ在庫は古いラベルのまま届く。a020 はこれで40個が
    # 販売不可になった（10/08にa020_whiteで発注→a020_silverに作り直し）
    try:
        from app.services import taotaro as _tt
        prods = {p.sku: p for p in db.query(Product).all()}
        seen = set()
        for o in (_tt.get_send_order(req.sid).get("orders") or []):
            sku = (o.get("out_id") or "").strip()
            was = (o.get("fnsku") or "").strip()
            if not sku or not was or sku in seen:
                continue
            seen.add(sku)
            p = prods.get(sku)
            now = (p.fnsku or "").strip() if p else ""
            if now and was != now:
                problems.append(
                    f"{sku} は発注のとき {was} のラベルを貼っています。"
                    f"いまのFNSKUは {now} で、違います。"
                    "このまま納品すると、着いても販売不可になります"
                    "（a020でこれが起きました）。ラベルを貼り直すか、"
                    "古いSKUで納品してください")
            if not p:
                # 作り直して管理番号が変わった可能性。数が合わなくなる
                hit = [q for q in prods.values()
                       if (q.fnsku or "").strip() == was]
                if not hit:
                    problems.append(
                        f"{sku} は商品マスタにありません（発注のラベル {was}）。"
                        "管理番号を作り直していないか確かめてください")
    except Exception as e:
        logger.warning(f"[ship-all] ラベルを確かめられません: {e}")

    # この便で前に作った納品プランが残っていないか。残っていると、
    # 数を直してやり直しても前の中身のまま進んでしまう（作り直さない作り）。
    # 押す前に気づけるよう、中身が合っているかまで見て返す
    existing = None
    try:
        from app.services import amazon_api as amz
        pl = amz.find_active_plan_for(req.sid)
        if pl:
            pid = pl.get("inboundPlanId") or ""
            was = {x["sku"]: x["qty"] for x in amz.plan_items(pid)}
            now = {x["sku"]: x["qty"] for x in d["items"]}
            diff = sorted(
                f"{k}: プラン {was.get(k, 0)} → いま {now.get(k, 0)}"
                for k in set(was) | set(now) if was.get(k, 0) != now.get(k, 0))
            existing = {"plan_id": pid, "name": pl.get("name") or "",
                        "same": not diff, "diff": diff[:20]}
            if diff:
                problems.append(
                    f"この便には納品プラン {pid} が残っていて、中身がいまと違います。"
                    "このまま押すと前の中身のまま進みます。"
                    "下の「前の納品プランを消す」を押してからやり直してください")
    except Exception as e:
        logger.warning(f"[ship-all] 前のプランを調べられません: {e}")

    # もう送り終えていないか。二重に納品を作らないための止め金
    sent = _already_sent_plan(req.sid)
    if sent and not existing:
        problems.append(
            f"この便はすでにAmazonへ送ってあります（納品プラン {sent['plan_id']}）。"
            "もう一度押すと、同じ中身の納品がもう1つできてしまいます。"
            "輸送箱ラベルだけが要るなら、下の「できている納品の輸送箱ラベルだけ取る」"
            "にFBA番号を入れてください")

    # いま動いている処理があれば、二重に押さないよう伝える
    running = _running_job_for(req.sid)
    if running:
        problems.append("この便はいま送っている最中です。終わるまで待ってください")

    return {"items": sorted(d["items"], key=lambda x: x["sku"]),
            "units": sum(x["qty"] for x in d["items"]),
            # 箱ごとの中身。どの箱に何が入るかを押す前に見るためのもの
            # （タオタロウが箱番号を入れ忘れた便を box_of で直したとき、
            #   狙った箱に移ったか確かめられなかった）
            "boxes": [{"box_no": b.get("box_no"),
                       "weight_kg": b.get("weight_kg"),
                       "items": [{"sku": it.get("sku"),
                                  "qty": it.get("units", it.get("qty"))}
                                 for it in (b.get("items") or [])]}
                      for b in d["boxes"]],
            "box_count": d["box_count"], "problems": problems,
            "unassigned": d.get("unassigned") or [],
            "existing_plan": existing, "sent_plan": sent, "running_job": running,
            "ready_date": req.ready_date}


@router.post("/ship-all/cancel-plan")
def ship_all_cancel_plan(req: ShipAllIn):
    """その便に残っている納品プランを取り消す。

    数を直してやり直すとき、前のプランが残っていると
    前の中身のまま送られてしまうため。
    """
    from app.services import amazon_api as amz
    pl = amz.find_active_plan_for(req.sid)
    if not pl:
        raise HTTPException(404, "この便に残っている納品プランはありません")
    pid = pl.get("inboundPlanId") or ""
    out = amz.cancel_inbound_plan(pid)
    if not out.get("ok"):
        raise HTTPException(502, f"消せませんでした（{out.get('error')}）")
    return {"ok": True, "plan_id": pid}


def _run_ship_all(job_id: str, sid: int, ready_date: str, qty_override: Optional[dict] = None,
                  box_override: Optional[dict] = None):
    from app.services import amazon_api as amz
    db = SessionLocal()
    steps = []

    def step(msg):
        steps.append(msg)
        with _jobs_lock:
            _jobs[job_id]["steps"] = list(steps)

    def fail(msg, **extra):
        with _jobs_lock:
            _jobs[job_id].update(status="error", error=msg, steps=list(steps), **extra)

    plan_id = ""
    try:
        d = _ship_all_items(sid, db, qty_override, box_override)
        if not d["boxes"] or not d["items"]:
            return fail("送る箱・商品がありません（インボイスを確認してください）")
        if d["unknown"] or d["no_fnsku"] or d["missing_size"] or d.get("override_problems"):
            return fail("確認画面の問題を直してから押してください")
        step(f"箱 {d['box_count']}個・{len(d['items'])}商品・{sum(x['qty'] for x in d['items'])}個を読みました")

        # 梱包カテゴリーが未設定だとプランが読み取り専用になる。未設定のものだけ入れる
        mp = "A1VC38T7YXB528"
        try:
            known = amz.fetch_prep_owners([x["sku"] for x in d["items"]], mp)
            unset = [x["sku"] for x in d["items"]
                     if (known.get(x["sku"]) or {}).get("category", "")
                     in ("", "UNKNOWN", "NONE_REQUIRED_UNKNOWN")]
            if unset:
                amz.set_prep_details(unset, mp, "NONE")
                step("梱包カテゴリーを入れました：" + "、".join(unset))
        except Exception as e:
            step(f"（梱包カテゴリーの確認はできませんでした：{str(e)[:120]}）")

        # 同じ便で前に押して途中で止まった納品プランがあれば、作り直さずに続きから進める。
        # 作り直すと同じ中身の納品が二重にできる
        prev = None
        try:
            for pl in amz.list_inbound_plans(20):
                if ((pl.get("status") or "").upper() == "ACTIVE"
                        and f"便{sid} " in (pl.get("name") or "")):
                    prev = pl.get("inboundPlanId")
                    break
        except Exception:
            prev = None
        if prev:
            # 中身が違うなら続けない。数を直してやり直したつもりが、
            # 前の中身のまま送られてしまう（2026-12-16 まで黙って続けていた）
            was = {x["sku"]: x["qty"] for x in amz.plan_items(prev)}
            now = {x["sku"]: x["qty"] for x in d["items"]}
            if was and was != now:
                diff = sorted(f"{k}: プラン {was.get(k, 0)} → いま {now.get(k, 0)}"
                              for k in set(was) | set(now)
                              if was.get(k, 0) != now.get(k, 0))
                return fail(
                    f"前の納品プラン（{prev}）と中身が違います。"
                    "「前の納品プランを消す」を押してからやり直してください。\n"
                    + "\n".join(diff[:20]), plan_id=prev)
            plan_id = prev
            with _jobs_lock:
                _jobs[job_id]["plan_id"] = plan_id
            done = None
            try:
                done = next((o for o in amz.list_placement_options(plan_id)
                             if (o.get("status") or "").upper() in ("ACCEPTED", "CONFIRMED")), None)
            except Exception:
                done = None
            if done is not None:
                step(f"前回の納品プラン（{plan_id}）が納品先まで済んでいるので、続きから進めます")
                _ship_rest(plan_id, done.get("placementOptionId") or "",
                           list(done.get("shipmentIds") or []), ready_date, step, fail, job_id)
                return
            step(f"前回の納品プラン（{plan_id}）を使って続けます")
        else:
            source = amz.fetch_default_source_address()
            if not source:
                return fail("発送元住所が読めませんでした")
            r = amz.create_inbound_plan(d["items"], source_address=source,
                                        name=f"FBA納品 便{sid} {date.today().strftime('%Y/%m/%d')}")
            plan_id = r["inbound_plan_id"]
            amz.wait_inbound_operation(r["operation_id"], timeout_sec=180)
            with _jobs_lock:
                _jobs[job_id]["plan_id"] = plan_id
            step(f"納品プランを作りました（{plan_id}）")

        res = _send_packing(plan_id, sid, db, boxes=d["boxes"])
        if not res.get("ok"):
            return fail("箱の中身を入れられませんでした（同じ箱に別グループの商品・プランに無い商品）",
                        detail={"unknown": res.get("unknown"), "split": res.get("split")},
                        plan_id=plan_id)
        step(f"箱の中身を入れました（{res.get('sent_boxes')}箱）")

        options = amz.list_placement_options(plan_id)
        if not options:
            return fail("納品先の候補がありません", plan_id=plan_id)
        def _optimized(o) -> int:
            """1なら「Amazonにおまかせ」の納品先。

            同じFCでも AMAZON_OPTIMIZED で確定すると、配送が
            パートナーキャリアだけになり、自社手配が選べなくなる。
            手数料が同じなら AMAZON_WAREHOUSE を選ぶ。
            """
            for shid in (o.get("shipmentIds") or []):
                try:
                    sh = amz.get_plan_shipment(plan_id, shid)
                except Exception:
                    continue
                if ((sh.get("destination") or {}).get("destinationType") or "") \
                        .upper() == "AMAZON_OPTIMIZED":
                    return 1
            return 0

        chosen = pid = None
        for attempt in (0, 1):
            options.sort(key=lambda o: (_optimized(o), _fee_total(o)[0],
                                        len(o.get("shipmentIds") or [])))
            # すでに確定済みならそれを使う（作り直すと納品が二重になる）
            done = next((o for o in options
                         if (o.get("status") or "").upper() in ("ACCEPTED", "CONFIRMED")), None)
            chosen = done or options[0]
            pid = chosen.get("placementOptionId") or ""
            if done is not None:
                break
            try:
                amz.confirm_placement_option(plan_id, pid)
                break
            except Exception as e:
                # セラーセントラルの画面で途中まで進めたプランは、
                # 候補を作り直さないとAPIからは確定できない
                if attempt == 0 and "generatePlacementOptions" in str(e):
                    step("納品先の候補を作り直します（Amazonの画面で途中まで進んでいたため）")
                    options = amz.generate_placement_options(plan_id)
                    if not options:
                        return fail("納品先の候補を作り直せませんでした", plan_id=plan_id)
                    continue
                raise
        fee, cur = _fee_total(chosen)
        shipments = amz.list_plan_shipments(plan_id)
        ids = [s.get("shipmentId") for s in shipments if s.get("shipmentId")]
        step(f"納品先を確定しました（{len(ids)}納品・配置手数料 {fee} {cur}）")

        _ship_rest(plan_id, pid, ids, ready_date, step, fail, job_id)
    except HTTPException as e:
        fail(str(e.detail), plan_id=plan_id)
    except Exception as e:
        fail(str(e)[:500], plan_id=plan_id)
    finally:
        db.close()


def _ship_rest(plan_id, pid, ids, ready_date, step, fail, job_id):
    """納品先の確定より後（配送・納品予定の期間・輸送箱ラベル）。

    「続きから」でも使う。Amazonの決まりで、自社手配の配送業者は
    納品予定の期間を先に確定しないと、配送の確定が通らない。
    """
    from app.services import amazon_api as amz
    windows = {}
    if True:
        amz.generate_transportation_options(plan_id, pid, ids, ready_date)
        selections, modes = [], []
        for s in ids:
            opts = amz.list_transportation_options(plan_id, pid, s)
            o = amz.pick_spd_own_carrier(opts)
            if o is None:
                modes = sorted({f"{x.get('shippingMode')}/{x.get('shippingSolution')}" for x in opts})
                return fail(
                    "個口配送（SPD）・自社手配の配送業者の候補がありませんでした。"
                    "出てきた候補：" + ("、".join(modes) or "なし") + "。\n"
                    "セラーセントラルの「Amazonへ納品」画面で途中まで進めた納品プランは、"
                    "パートナーキャリアしか選べなくなることがあります。"
                    "「前の納品プランを消す」を押して、最初からやり直してください",
                    plan_id=plan_id)
            selections.append({"shipmentId": s,
                               "transportationOptionId": o.get("transportationOptionId")})
        # 納品予定の期間が先（「requires confirmed delivery windows」で弾かれるため）
        for s in ids:
            try:
                # 出荷日の11日後以降に始まる期間（中国からの輸送日数ぶん）
                windows[s] = amz.confirm_delivery_window(plan_id, s, ready_date, 11)
            except Exception as e:
                return fail(f"納品予定の期間を確定できませんでした（{str(e)[:300]}）", plan_id=plan_id)
        if windows:
            step("納品予定の期間を確定しました（" + "、".join(w for w in windows.values() if w) + "）")
        amz.confirm_transportation_options(plan_id, selections)
        step("配送を個口配送（SPD）・自社手配の配送業者で確定しました")

        out = []
        for sh in amz.list_plan_shipments(plan_id):
            s = sh.get("shipmentId") or ""
            conf = sh.get("shipmentConfirmationId") or ""
            row = {"shipment_id": s, "confirmation_id": conf,
                   "destination": ((sh.get("destination") or {}).get("warehouseId") or ""),
                   "window": windows.get(s, ""), "label_url": "", "note": ""}
            try:
                box_ids = [b.get("boxId") for b in amz.list_shipment_boxes(plan_id, s)
                           if b.get("boxId")]
                row["label_url"] = amz.get_box_labels(conf, box_ids)
                row["boxes"] = len(box_ids)
            except Exception as e:
                row["note"] = (row["note"] + "／" if row["note"] else "") + \
                    f"輸送箱ラベルを取れませんでした（{str(e)[:150]}）"
            out.append(row)
        step("輸送箱ラベルを用意しました" if all(r["label_url"] for r in out)
             else "輸送箱ラベルの一部が取れませんでした（セラーセントラルで印刷してください）")

        with _jobs_lock:
            _jobs[job_id].update(status="done",
                                 result={"plan_id": plan_id, "shipments": out})


def _run_ship_resume(job_id: str, plan_id: str, ready_date: str):
    """納品先の確定まで済んだ納品プランの続き（配送・納品予定の期間・ラベル）。"""
    from app.services import amazon_api as amz
    steps = []

    def step(msg):
        steps.append(msg)
        with _jobs_lock:
            _jobs[job_id]["steps"] = list(steps)

    def fail(msg, **extra):
        with _jobs_lock:
            _jobs[job_id].update(status="error", error=msg, steps=list(steps), **extra)

    try:
        opts = amz.list_placement_options(plan_id)
        chosen = next((o for o in opts
                       if (o.get("status") or "").upper() in ("ACCEPTED", "CONFIRMED")), None)
        if chosen is None:
            return fail("この納品プランは納品先がまだ確定していません。最初から「まとめてAmazonへ」を押してください",
                        plan_id=plan_id)
        pid = chosen.get("placementOptionId") or ""
        ids = list(chosen.get("shipmentIds") or [])
        with _jobs_lock:
            _jobs[job_id]["plan_id"] = plan_id
        step(f"納品プラン {plan_id} の続きから進めます（{len(ids)}納品）")
        _ship_rest(plan_id, pid, ids, ready_date, step, fail, job_id)
    except Exception as e:
        fail(str(e)[:500], plan_id=plan_id)


class ShipResumeIn(BaseModel):
    plan_id: str
    ready_date: str


@router.post("/ship-all/resume")
def ship_all_resume(req: ShipResumeIn, background_tasks: BackgroundTasks):
    """止まった納品プランを、配送の確定から続ける。"""
    try:
        datetime.strptime(req.ready_date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "出荷日は YYYY-MM-DD で入れてください")
    _prune_jobs()
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[job_id] = {"status": "running", "result": None, "error": None,
                         "steps": [], "started_at": time.time(), "plan_id": req.plan_id}
    background_tasks.add_task(_run_ship_resume, job_id, req.plan_id.strip(), req.ready_date)
    return {"job_id": job_id}


@router.post("/ship-all/start")
def ship_all_start(req: ShipAllIn, background_tasks: BackgroundTasks):
    """まとめてAmazonへ送る。数分かかるので裏で動かし、状態は /ship-all/status で見る。"""
    try:
        datetime.strptime(req.ready_date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "出荷日は YYYY-MM-DD で入れてください")
    _prune_jobs()
    # 二重に押されたとき。すでに動いているならそちらに合流させ、
    # 新しく始めない（同じ中身の納品が2つできてしまうため）
    running = _running_job_for(req.sid)
    if running:
        return {"job_id": running, "already_running": True}
    # もう送り終えた便なら止める。again=true のときだけ通す
    if not req.again:
        sent = _already_sent_plan(req.sid)
        if sent:
            raise HTTPException(
                409,
                f"この便はすでにAmazonへ送ってあります（納品プラン {sent['plan_id']}）。"
                "もう一度押すと、同じ中身の納品がもう1つできてしまいます。"
                "輸送箱ラベルだけが要るなら、FBA番号を入れて「ラベルを取る」を押してください")
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[job_id] = {"status": "running", "result": None, "error": None,
                         "steps": [], "started_at": time.time(), "sid": req.sid}
    background_tasks.add_task(_run_ship_all, job_id, req.sid, req.ready_date,
                              req.qty, req.box_of)
    return {"job_id": job_id}


@router.get("/box-labels/{confirmation_id}")
def box_labels(confirmation_id: str):
    """できている納品（FBA番号）の輸送箱ラベルを取る。読むだけで何も変えない。

    セラーセントラルの「輸送箱ラベルを印刷」と同じPDF。
    """
    from app.services import amazon_api as amz
    sh = amz.find_shipment(confirmation_id)
    if not sh:
        raise HTTPException(404, f"{confirmation_id} の納品が見つかりません")
    try:
        boxes = amz.list_shipment_boxes(sh["inbound_plan_id"], sh["shipment_id"])
        box_ids = [b.get("boxId") for b in boxes if b.get("boxId")]
        if not box_ids:
            raise HTTPException(400, "この納品には箱がまだありません（箱の中身が入っていません）")
        url = amz.get_box_labels(confirmation_id.strip().upper(), box_ids)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"輸送箱ラベルを取れませんでした（{str(e)[:300]}）")
    return {"confirmation_id": confirmation_id, "boxes": len(box_ids),
            "destination": sh.get("destination"), "label_url": url}


class DeliveryWindowIn(BaseModel):
    plan_id: str
    ship_date: str           # 出荷日（YYYY-MM-DD）
    lead_days: int = 11      # 出荷日から何日後以降に着く期間にするか


@router.post("/delivery-window")
def set_delivery_window(req: DeliveryWindowIn):
    """納品プランの各納品の「納品予定の期間」を、出荷日の lead_days 日後以降で確定し直す。"""
    from app.services import amazon_api as amz
    out = []
    for sh in amz.list_plan_shipments(req.plan_id.strip()):
        s = sh.get("shipmentId") or ""
        try:
            w = amz.confirm_delivery_window(req.plan_id.strip(), s, req.ship_date, req.lead_days)
            out.append({"confirmation_id": sh.get("shipmentConfirmationId") or "", "window": w})
        except Exception as e:
            out.append({"confirmation_id": sh.get("shipmentConfirmationId") or "",
                        "error": str(e)[:300]})
    return {"shipments": out}


@router.get("/ship-all/status/{job_id}")
def ship_all_status(job_id: str):
    with _jobs_lock:
        job = dict(_jobs.get(job_id) or {})
    if not job:
        return {"status": "not_found"}
    return {"status": job.get("status"), "steps": job.get("steps") or [],
            "result": job.get("result"), "error": job.get("error"),
            "detail": job.get("detail"), "plan_id": job.get("plan_id") or "",
            "elapsed": round(time.time() - job.get("started_at", time.time()), 1)}


@router.post("/packing/send")
def send_packing(req: SendPackingIn, db: Session = Depends(get_db)):
    """インボイスの箱情報を、そのまま納品プランへ登録する。"""
    return _send_packing(req.plan_id, req.sid, db)


def _send_packing(plan_id: str, sid: int, db: Session, boxes=None) -> dict:
    """箱の中身を納品プランへ登録する（④ と「まとめてAmazonへ」で共通）。"""
    from app.services import amazon_api

    class _R:  # 元の処理が req.plan_id / req.sid を読むので合わせる
        pass
    req = _R()
    req.plan_id, req.sid = plan_id, sid

    if boxes is None:
        packed = packing(req.sid, "auto", db)
        boxes = packed.get("boxes") or []
    if not boxes:
        raise HTTPException(400, "インボイスから箱が読めませんでした")

    try:
        options = amazon_api.list_packing_options(req.plan_id)
    except Exception as e:
        raise HTTPException(400, f"梱包オプションが取れませんでした（{e}）")
    if not options:
        raise HTTPException(400, "Amazon側に梱包オプションがありません")

    # 確定済みがあればそれを使う。無ければ最初のものを確定する
    chosen = next((o for o in options
                   if (o.get("status") or "").upper() == "ACCEPTED"), None)
    if chosen is None:
        chosen = options[0]
        try:
            amazon_api.confirm_packing_option(
                req.plan_id, chosen.get("packingOptionId") or "")
        except Exception as e:
            raise HTTPException(400, f"梱包オプションを確定できませんでした（{e}）")

    # どのSKUがどのグループかはAmazonが決める。箱はグループをまたげない
    group_of = {}
    for g in (chosen.get("packingGroups") or []):
        gid = g if isinstance(g, str) else (g.get("packingGroupId") or "")
        if not gid:
            continue
        for it in amazon_api.list_packing_group_items(req.plan_id, gid):
            msku = it.get("msku") or ""
            if msku:
                group_of[msku] = gid

    # 箱の中身はこちらのSKUで持っているが、Amazon側は親子（バリエーション）
    # のとき子SKUで持っている（例 こちら y127 ／ Amazon y127_10）。
    # そのままでは「プランに無い商品」になるので、FNSKUで引き直す
    _fn = {p.sku: (p.fnsku or "").strip()
           for p in db.query(Product).all() if (p.fnsku or "").strip()}
    _resolved: dict = {}

    def as_msku(sku: str) -> str:
        if sku in group_of or sku in _resolved:
            return _resolved.get(sku, sku)
        fn = _fn.get(sku) or ""
        real = ""
        if fn:
            try:
                real = amazon_api.find_msku_by_fnsku(fn)
            except Exception:
                real = ""
        _resolved[sku] = real if (real and real in group_of) else sku
        return _resolved[sku]

    groups, split, unknown = {}, [], []
    skipped = 0
    parts = {p.sku for p in db.query(Product)
             .filter(Product.is_component == True).all()}
    for b in boxes:
        # 付属品は本体の箱に入るものなので、納品数には数えない。
        # 商品マスタの is_component だけでは取りこぼす：ツールが配送依頼に
        # 付ける「<本体SKU>（付属品）」は商品マスタに無いSKUなので、
        # 「納品プランに無い商品」と判定されて箱ごと送れなくなっていた
        # （a019_230235（付属品）の収納袋80個で、6箱すべてが止まった）
        items = [it for it in (b.get("items") or [])
                 if it.get("sku") and (it.get("units", it.get("qty")) or 0) > 0
                 and it["sku"] not in parts
                 and not _memo_is_component(it["sku"])]
        if not items:
            skipped += 1
            continue
        for it in items:
            it["msku"] = as_msku(it["sku"])
        missing = [it["sku"] for it in items if not group_of.get(it["msku"])]
        if missing and len(missing) == len(items):
            # 箱まるごと今回の納品プランに入っていない。便には他の便ぶんも
            # 載るので、これは普通のこと。黙って飛ばす
            skipped += 1
            continue
        if missing:
            # プランの商品と、そうでない商品が同じ箱に入っている。
            # 現物の箱と納品内容が食い違うので、人が見るしかない
            unknown.append({"box_no": b.get("box_no"), "skus": missing})
            continue
        gids = {group_of.get(it["msku"], "") for it in items}
        if len(gids) > 1:
            # 1箱に別グループのSKUが混ざっている。Amazonは受け付けない
            split.append({"box_no": b.get("box_no"),
                          "skus": [it["sku"] for it in items]})
            continue
        gid = gids.pop()
        groups.setdefault(gid, []).append({
            "l": b.get("length_cm"), "w": b.get("width_cm"),
            "h": b.get("height_cm"), "weight_kg": b.get("weight_kg"),
            # Amazonの数はセット単位
            "items": [{"sku": it["msku"],
                       "qty": it.get("units", it["qty"])} for it in items],
        })

    if unknown or split:
        return {"ok": False, "unknown": unknown, "split": split,
                "skipped_boxes": skipped, "sent_boxes": 0}
    if not groups:
        raise HTTPException(
            400, "この便に、納品プランの商品が入った箱がありませんでした")

    bad = [b for gs in groups.values() for b in gs
           if not all([b["l"], b["w"], b["h"], b["weight_kg"]])]
    if bad:
        raise HTTPException(
            400, "3辺か重量が入っていない箱があります（インボイスを確認してください）")

    try:
        amazon_api.set_packing_information(
            req.plan_id,
            [{"packing_group_id": gid, "boxes": gs}
             for gid, gs in groups.items()])
    except Exception as e:
        raise HTTPException(400, f"Amazonへ登録できませんでした（{e}）")

    return {"ok": True, "sent_boxes": sum(len(gs) for gs in groups.values()),
            "groups": len(groups), "skipped_boxes": skipped}


# ---------- 配送依頼に載っている商品を出す ----------
#
# 納品プランの候補を「到着済」の印で絞っていたが、到着済はタオタロウの
# 倉庫に届いただけで、FBAへ送るかどうかとは別。何を送るかは配送依頼を
# 出した時点で決まっているので、そちらで絞るほうが分かりやすい。

@router.get("/send-order/{sid:int}/skus")
def send_order_skus(sid: int, db: Session = Depends(get_db)):
    """配送依頼1件に載っている商品を、自社SKUにして返す。

    発注時に out_id（自社SKU）を入れてあればそれをそのまま使う。
    入っていない古い発注は、1688のURLで発注済みリストから引く。
    """
    try:
        d = taotaro.send_order_rows(sid)
    except Exception as e:
        raise HTTPException(400, f"配送依頼が読めませんでした（{e}）")

    prods = {p.sku: p for p in
             db.query(Product).filter(Product.is_active == True).all()}
    by_url = {}
    for oh in db.query(OrderHistory).filter(
            OrderHistory.is_deleted == False).all():
        key = _normalize_1688_url(oh.buy_url or "")
        if key and oh.sku:
            by_url.setdefault(key, oh.sku)

    # 付属品を本体のSKUで発注してしまうことがあり（a09_1のテープを
    # a09_1 で発注）、そのままだと本体に足される。
    #
    # ただし「URLでSKUを引く」のは間違い。色違いは同じURLを共有して
    # いるので（a05_black / a05_black_meisai / a05_black_stripe など）、
    # 全部が1つの色にまとめられて消える。
    # そこでURLは「付属品かどうか」の判定にだけ使う。
    component_offers = _component_offers(prods)

    by_fnsku, by_asin = _id_tables(prods)

    found, qty_of, unknown, odd = [], {}, [], []
    # SKUごとに、どのページから来た行なのか。同じSKUに別のページから
    # 2行来たら、片方は付属品の行の可能性が高い（本体と付属品を別々に
    # 発注するため）。黙って足すと納品数が倍になるので、出しておく
    offers_of, suspect = {}, []
    for r in d.get("rows") or []:
        offer = _normalize_1688_url(r.get("buy_url") or "")
        # 付属品の行は数えない。本体の箱に入るもので、単独では売らない
        if ((offer and offer in component_offers)
                or _memo_is_component(r.get("customer_memo") or "")):
            continue
        sku, _how = _sku_from_row(r, prods, by_fnsku, by_asin, by_url, offer)
        p = prods.get(sku)
        if p is not None and not p.is_component:
            if sku not in found:
                found.append(sku)
            # 配送依頼の数は仕入単位。画面は販売単位（セット）で扱う。
            # 割り切れないときは切り捨てる。切り上げると、実際に
            # 作れない数をAmazonに伝えてしまい、受領差異になる
            # （59個・2個1セットなっ29セット。余る1個は次の便へ）
            n = int(getattr(p, "set_size", 1) or 1)
            units = int(r.get("units") or 0)
            qty_of[sku] = qty_of.get(sku, 0) + (units // n if n > 1 else units)
            seen_offers = offers_of.setdefault(sku, [])
            if offer and offer not in seen_offers:
                seen_offers.append(offer)
                if len(seen_offers) == 2:
                    suspect.append({"sku": sku,
                                    "order_no": r.get("order_no") or "",
                                    "memo": (r.get("customer_memo")
                                             or "").strip(),
                                    "qty": units})
            if n > 1 and units % n:
                odd.append({"sku": sku, "units": units, "set_size": n,
                            "sets": units // n, "left": units % n})
        elif p is not None:
            pass                      # 付属品は本体に含まれるので数えない
        else:
            unknown.append({"name_cn": r.get("name_cn") or "",
                            "color": r.get("supplier_spec") or "",
                            "qty": r.get("units") or 0})

    return {"sid": d.get("sid"), "sn": d.get("sn"),
            "state_label": d.get("state_label") or "",
            "skus": found, "qty": qty_of, "unknown": unknown,
            # 入数で割り切れなかったもの
            "odd": odd,
            # 同じSKUが別のページから2行来た＝付属品の取りこぼしの疑い
            "suspect": suspect}


def _memo_is_component(memo: str) -> bool:
    """管理番号のかっこの中に「付属品」と書いてあるか。

    セット品は本体と付属品を別々に発注する。付属品の行には
    本体と同じFNSKU・ASINが入っていることがあり（a021の挤し出し器）、
    それを本体として数えると納品数が倍になる
    """
    return any("付属品" in m for m in
               re.findall(r"[（(]([^（）()]*)[）)]", memo or ""))


def _component_offers(prods: dict) -> set:
    """付属品として頼んでいる1688ページのURL。

    付属品の見分けを管理番号の文字（「（付属品）」）だけに頼ると取り
    こぼす。手でタオタロウに発注したぶんには付かないし、本体と同じ
    管理番号で入れてあることもある。商品マスタの作りから引く：
      ・is_component の商品の仕入先URL
      ・どれかの商品の purchase_components に挙げてあるURL

    ただし「1つの1688ページに本体と収納袋が入っている」商品があり、
    付属品のURLが本体のURLと同じことがある。そのURLを付属品扱いに
    すると本体の行まで数えなくなるので、本体として登録してある
    URLは外す。
    """
    import json
    out, body = set(), set()
    for pp in prods.values():
        k = _normalize_1688_url(getattr(pp, "buy_url", "") or "")
        if getattr(pp, "is_component", False):
            if k:
                out.add(k)
        elif k:
            body.add(k)
        try:
            comps = json.loads(
                getattr(pp, "purchase_components", None) or "[]") or []
        except (ValueError, TypeError):
            comps = []
        for c in comps:
            if not isinstance(c, dict):
                continue
            ck = _normalize_1688_url((c.get("buy_url") or "").strip())
            if not ck:
                sub = prods.get((c.get("sku") or "").strip())
                ck = _normalize_1688_url(getattr(sub, "buy_url", "") or "")
            if ck:
                out.add(ck)
    return out - body


def _sku_from_row(r: dict, prods: dict, by_fnsku: dict, by_asin: dict,
                  by_url: dict, offer: str = None) -> tuple:
    """配送依頼の1行から自社SKUを引く。引けた理由も返す。

    管理番号（out_id）が本筋。ただし手で入れるものなので打ち間違いが
    ある（a020_silver を a020_white と入れてあった）。そういう行は
    FNSKU・ASINで引き直す。この2つは商品に1対1で付くので、
    URLで引くより確実（色違いは同じURLを共有していて引けない）。
    """
    sku = (r.get("customer_memo") or "").strip()
    if sku in prods:
        return sku, "管理番号"
    if _memo_is_component(sku):
        # 「（付属品）」の行は本体の箱に入るもの。本体のFNSKU・ASINが
        # 入っているので引き直すと本体に足される。仕入先URLも駄目で、
        # 発注履歴のURLは本体のSKUを指していることがある
        # （付属品を本体のSKUで発注しているため）。a021の挤牙膏器が
        # これで a021_stand に30個＋40個と足されていた
        return "", "付属品"
    # 管理番号に注記が足してあることがある。付属品以外の注記なら
    # 中身は合っているので、かっこを落として引き直す
    bare = re.sub(r"[（(][^（）()]*[）)]", "", sku).strip()
    if bare and bare in prods:
        return bare, "管理番号"
    for key, table, how in (("fnsku", by_fnsku, "FNSKU"),
                            ("asin", by_asin, "ASIN")):
        v = (r.get(key) or "").strip()
        if v and v in table:
            return table[v], how
    if offer is None:
        offer = _normalize_1688_url(r.get("buy_url") or "")
    return by_url.get(offer, ""), "仕入先URL"


def _id_tables(prods: dict) -> tuple:
    """FNSKU・ASINからSKUを引く表。同じ値が2つ以上の商品に付いて
    いたら引かない（取り違えるほうが困る）。"""
    fn, asin = {}, {}
    for pp in prods.values():
        for v, t in (((pp.fnsku or "").strip(), fn),
                     ((pp.asin or "").strip(), asin)):
            if not v:
                continue
            t[v] = None if v in t else pp.sku
    return ({k: v for k, v in fn.items() if v},
            {k: v for k, v in asin.items() if v})


# ---------- 商品ラベル（FNSKU） ----------
#
# これまではセラーセントラルで納品プランを作らないとラベルが落とせず、
# 代行会社へ渡すのが遅れていた。FNSKUはSKUごとに決まっていて納品プランとは
# 関係ないので、配送依頼に載っている商品ぶんをここで刷ってしまう。

@router.get("/send-order/{sid:int}/labels")
def send_order_labels(sid: int, skip: int = 0, db: Session = Depends(get_db)):
    """配送依頼に載っている商品の商品ラベルPDFを返す。

    skip は使いかけのラベルシートで、何枚ぶん空けてから刷るか。
    """
    from app.services.fnsku_labels import build_pdf

    try:
        d = taotaro.send_order_rows(sid)
    except Exception as e:
        raise HTTPException(400, f"配送依頼が読めませんでした（{e}）")

    prods = {p.sku: p for p in
             db.query(Product).filter(Product.is_active == True).all()}
    by_url = {}
    for oh in db.query(OrderHistory).filter(
            OrderHistory.is_deleted == False).all():
        key = _normalize_1688_url(oh.buy_url or "")
        if key and oh.sku:
            by_url.setdefault(key, oh.sku)

    by_fnsku, by_asin = _id_tables(prods)
    component_offers = _component_offers(prods)

    items, missing, renamed = [], [], []
    for r in d.get("rows") or []:
        offer = _normalize_1688_url(r.get("buy_url") or "")
        # 付属品の行はラベルを刷らない。本体の箱に入るものなので、
        # 刷ると本体のぶんが倍になる
        if ((offer and offer in component_offers)
                or _memo_is_component(r.get("customer_memo") or "")):
            continue
        sku, how = _sku_from_row(r, prods, by_fnsku, by_asin, by_url, offer)
        p = prods.get(sku)
        qty = int(r.get("units") or 0)
        # 管理番号では引けず、FNSKUやASINで引けた＝管理番号が違っている。
        # 直さないと毎回ここで引っかかるので、どれを直すか出しておく
        memo = (r.get("customer_memo") or "").strip()
        if p is not None and how in ("FNSKU", "ASIN") and memo and memo != sku:
            renamed.append(f"注文{r.get('order_no') or ''}："
                           f"{memo} → {sku}（{how}で引き直し）")
        if p is None:
            missing.append(f"{r.get('name_cn') or ''}（SKU不明）")
            continue
        if p.is_component:
            # 付属品は本体の箱の中に入るもので、単独では出品していない。
            # FNSKUが入っていても、それは本体のものを取り違えている
            continue
        if not (p.fnsku or "").strip():
            missing.append(f"{p.sku}（FNSKUが入っていません）")
            continue
        # 配送依頼の数は仕入単位（バラの個数）。ラベルは販売単位に1枚なので、
        # セット数で割る（6枚組のクリップボード240枚なら40枚）。
        # 割り切れないときは多いほうに倒す。足りないほうが現場で困る
        n = int(getattr(p, "set_size", 1) or 1)
        if n > 1:
            qty = -(-qty // n)
        # 同じSKUが複数行に分かれて載ることがあるのでまとめる
        hit = next((x for x in items if x["sku"] == p.sku), None)
        if hit:
            hit["qty"] += qty
        else:
            items.append({"fnsku": p.fnsku.strip(), "sku": p.sku,
                          "name": p.name or "", "qty": qty})

    if not items:
        raise HTTPException(
            400, "刷れる商品がありませんでした：" + "／".join(missing[:5]))

    try:
        pdf = build_pdf(items, skip=max(0, int(skip or 0)))
    except Exception as e:
        raise HTTPException(400, f"ラベルを作れませんでした（{e}）")

    import json
    import urllib.parse
    report = urllib.parse.quote(json.dumps(
        {"刷った": [f"{x['sku']} × {x['qty']}" for x in items],
         "刷れなかった": missing,
         "管理番号が違う": renamed}, ensure_ascii=False))
    return StreamingResponse(
        io.BytesIO(pdf), media_type="application/pdf",
        headers={"Content-Disposition":
                 f'attachment; filename="labels_{sid}.pdf"',
                 "X-Fill-Report": report})


# ---------- FBA指示書を便から直接取ってくる ----------
#
# 公式APIにFBA指示書は無いが、タオタロウの画面が使っているGraphQLには
# exportFBA がある。そちらから落として、そのまま備考を差し替えて返す。
# 手で落として選ぶ手間が消える。

def _fill_notes_in_workbook(wb, db: Session) -> dict:
    """開いてあるExcelの備考を、商品マスタの納品時の備考で置き換える。"""
    ws = wb.active
    head_row, cols = None, {}
    for r in range(1, min(ws.max_row, 40) + 1):
        row = {str(ws.cell(r, c).value or "").strip(): c
               for c in range(1, ws.max_column + 1)}
        if "備考" in row and any("FNSKU" in k for k in row):
            head_row, cols = r, row
            break
    if head_row is None:
        raise HTTPException(400, "「備考」の列が見つかりませんでした")

    c_note = cols["備考"]
    c_id = next((v for k, v in cols.items() if "商品ID" in k), None)
    c_info = next((v for k, v in cols.items() if "商品情報" in k), None)
    c_fnsku = next((v for k, v in cols.items() if "FNSKU" in k), None)
    c_asin = next((v for k, v in cols.items() if "ASIN" in k), None)

    matcher = _NoteMatcher(db)

    def _cell(r, c):
        return str(ws.cell(r, c).value or "").strip() if c else ""

    filled, cleared, missed = [], [], []
    for r in range(head_row + 1, ws.max_row + 1):
        tid = _cell(r, c_id)
        info = _cell(r, c_info)
        if not tid and not info:
            continue
        # 付属品の行を先に見分ける。付属品の注文には本体と同じFNSKU・
        # 同じ仕入先ページが入っているので、本体として当てると
        # 付属品の行に本体の指示が入ってしまう。
        # ただし、付属品と同じ物をそのまま売る商品（替えロール10巻の単品など）は
        # 仕様が付属品と同じでも別の商品。FNSKU・ASINがその商品に当たり、
        # それが付属品の親でないなら、そちらを取る
        comp = matcher.find_component(info)
        same = (matcher.by_fnsku.get(_cell(r, c_fnsku).strip().upper())
                or matcher.by_asin.get(_cell(r, c_asin).strip().upper()))
        if (comp is not None and same is not None
                and same.sku not in (matcher.parents_of.get(comp.sku) or [])):
            comp = None
        p = (None if comp is not None
             else matcher.find(tid, info, _cell(r, c_fnsku), _cell(r, c_asin)))
        # 元の備考のうち、セット組みの指示だけは残す（買付の指示は消す）。
        # 「5856609とセット組みです」は納品のときに要る指示なので、
        # マスタの納品時の指示が空でも消してはいけない
        keep = _keep_set_notes(_cell(r, c_note))
        if p is None:
            # 付属品の行。登録から「どの本体と組むか」を書く。
            # 登録が無いときだけ、元の備考のセット組みの記述を残す
            c = comp
            auto = matcher.comp_note(c) if c is not None else ""
            twin = matcher.twin_of(c) if c is not None and same is None else None
            if twin is not None:
                # 緑4本セットと4色セットのように、同じ品物を2つの商品で使う。
                # FNSKUもASINも無い行では、どちらの分か決められない
                auto = (f"【確認】{twin.sku} の分か、{'・'.join(matcher.parents_of.get(c.sku) or [])}"
                        " に組む分か、注文の管理番号で確かめる")
            if c is None:
                missed.append(f"{r}行目 {tid or info[:24]}")
            # 当たらなかった行も、買付の中国語は残さない
            ws.cell(r, c_note).value = (auto or keep) or None
            continue
        auto = matcher.set_note(p)
        dn = (p.delivery_note or "").strip()
        # 付属品の登録から作れたら、注文番号で書いた古い記述（keep）は使わない。
        # 注文番号は毎回変わるので、2回目以降は誤った指示になる
        note = _join_notes(dn, auto) if auto else _join_notes(dn, keep)
        ws.cell(r, c_note).value = note or None
        (filled if note else cleared).append(p.sku)
    db.commit()          # 当たった行の商品IDを覚えておく
    return {"入れた": filled, "空にした": cleared, "当たらなかった": missed}


@router.get("/send-order/{sid:int}/instruction")
def fetch_instruction(sid: int, fill: bool = True,
                      db: Session = Depends(get_db)):
    """FBA指示書をタオタロウから落とし、備考を入れ替えて返す。"""
    import json
    import urllib.parse
    import openpyxl
    from app.services import taotaro_web

    row = db.query(OrderSettings).first()
    try:
        with taotaro_web.logged_in(db, row) as sess:
            name, raw = taotaro_web.fba_instruction_file(sess, sid)
    except taotaro_web.WebError as e:
        raise HTTPException(400, str(e))

    report = {}
    if fill:
        try:
            wb = openpyxl.load_workbook(io.BytesIO(raw))
        except Exception:
            raise HTTPException(400, "落とした指示書を開けませんでした")
        report = _fill_notes_in_workbook(wb, db)
        buf = io.BytesIO()
        wb.save(buf)
        raw = buf.getvalue()
        name = name.rsplit(".", 1)[0] + "_note.xlsx"
    # ヘッダーはASCIIしか通らない。通らない字は落とす
    name = name.encode("ascii", "ignore").decode().strip() or f"FBA_{sid}.xlsx"

    return StreamingResponse(
        io.BytesIO(raw),
        media_type=("application/vnd.openxmlformats-officedocument"
                    ".spreadsheetml.sheet"),
        headers={"Content-Disposition": f'attachment; filename="{name}"',
                 "X-Fill-Report": urllib.parse.quote(
                     json.dumps(report, ensure_ascii=False))})


# ---------- 配送依頼をかける前の計算し直し ----------
#
# 発注した時点で必要だった数と、いま必要な数は違う。売れ行きが落ちれば
# 送りすぎになり、FBAで保管料を払って寝かせることになる。
# 倉庫にある在庫を、いまの売れ行きで航空便・船便・倉庫に振り分ける。

def _plan_rows(db: Session, products: list, ps: dict, cs) -> list:
    """振り分けに要るぶんだけ、日販とFBA在庫を出す。

    納品プランの計算をそのまま呼べると楽だが、あちらは全商品ぶんを
    取りに行く重い処理なので、ここでは必要な商品だけに絞る。
    """
    from app.core.config import settings as app_settings
    if not app_settings.SP_API_REFRESH_TOKEN:
        return []
    from app.services.amazon_api import fetch_inventory, fetch_all_sales

    inventory = fetch_inventory()
    asins = [p.asin for p in products if p.asin]
    cap = getattr(db.query(OrderSettings).first(), "order_qty_cap", 0) or 0
    s7, s15, s30, s60, s90 = fetch_all_sales(asins, cap)

    rows = []
    for p in products:
        inv = inventory.get(p.fnsku, {})
        a7 = s7.get(p.asin, 0)
        a15 = s15.get(p.asin, 0)
        a30 = s30.get(p.asin, 0)
        a60 = s60.get(p.asin, 0)
        a90 = s90.get(p.asin, 0)
        rows.append({
            "sku": p.sku or "",
            "daily": weighted_daily(a7, a15, a30, a60, a90, cs),
            "growth": growth_mult(a7, a15, a90, cs),
            "fba_available": inv.get("available", 0),
            "fba_inbound": inv.get("inbound", 0),
            "fba_processing": inv.get("processing", 0),
        })
    return rows


@router.get("/restock-split")
def restock_split(db: Session = Depends(get_db)):
    """倉庫の在庫を航空便・船便・倉庫に振り分けて返す。"""
    from app.services import restock_split as rs

    if not taotaro.is_configured():
        raise HTTPException(400, "タオタロウのトークンが未設定です")

    try:
        stock = rs.warehouse_stock(db)
    except Exception as e:
        raise HTTPException(400, f"倉庫の在庫が取れませんでした（{e}）")
    if not stock:
        return {"items": [], "note": "倉庫に、まだ便に入っていない在庫がありません"}

    settings_row = db.query(OrderSettings).first()
    ps = _build_settings(settings_row)
    cs = _build_calc_settings(settings_row)
    lt_sea = (ps["lt_shipping_request"] + ps["lt_sea_to_fba"])
    lt_air = (ps["lt_shipping_request"] + ps["lt_air_to_fba"])
    target = ((ps.get("fba_target_days") or 0)
              or (ps["free_storage_days"] - ps["lt_order_to_warehouse"]))
    target += calc_sale_extra_days(cs)

    # 日販とFBA在庫は、納品プランと同じ計算をそのまま使う（二重に持たない）
    skus = set(stock.keys())
    # 同じ本体を別の売り方で出しているSKU（歯ブラシスタンドの「のみ」と
    # 「チューブ絞りセット」）も一緒に計算する。倉庫の在庫はどちらにも
    # 回せるのに、倉庫在庫を持っている側しか画面に出ていなかった
    try:
        mates = rs.siblings_of(db, skus)
    except Exception as e:
        logger.warning(f"[restock-split] 別の売り方を調べられません: {e}")
        mates = {}
    want = set(skus)
    for xs in mates.values():
        want.update(xs)
    prods = [p for p in db.query(Product)
             .filter(Product.is_active == True).all() if p.sku in want]
    items = _plan_rows(db, prods, ps, cs)

    # 同じSKUで楽天にも出している商品は、中国の在庫が1つの山になる。
    # 先に楽天ぶんを取り置かないと、楽天の在庫が切れる
    rk = rs.rakuten_need(db, set(stock.keys()), lt_sea)

    # 本体と付属品は別の注文なので届く日がずれる。配送依頼は付属品が
    # 無くても通ってしまうので、揃っていないものを先に出す
    try:
        set_short = rs.set_check(db)
    except Exception as e:
        set_short = [{"error": f"セット組みの確認ができませんでした（{e}）"}]

    return {
        "items": rs.split(stock, items, lt_sea, lt_air, target, rk, mates),
        "lt_sea": lt_sea, "lt_air": lt_air, "target_days": target,
        "rakuten_count": len(rk),
        "set_short": set_short,
    }
