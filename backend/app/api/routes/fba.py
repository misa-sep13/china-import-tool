from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.models.product import Product
import time

router = APIRouter(prefix="/fba", tags=["fba"])

@router.post("/import")
def import_from_fba(db: Session = Depends(get_db)):
    try:
        from app.services.amazon_api import fetch_inventory
        inventory = fetch_inventory()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"SP-APIエラー: {str(e)}")

    added = 0
    skipped = 0
    fixed = 0
    seen_skus = set()
    for fnsku, item in inventory.items():
        asin = item.get("asin", "")
        sku = item.get("sku") or asin or fnsku
        name = item.get("name", "")

        if sku in seen_skus:
            skipped += 1
            continue

        # SKUで既存商品を検索し、FNSKU・ASINを埋める。
        # ASINを入れていなかったため、マスタに元からある商品は
        # 取り込みを押しても空のままだった（再梱包指示にも出ない）
        by_sku = db.query(Product).filter(Product.sku == sku).first()
        if by_sku:
            changed = False
            if fnsku and by_sku.fnsku != fnsku:
                by_sku.fnsku = fnsku
                changed = True
            if asin and not (by_sku.asin or "").strip():
                by_sku.asin = asin
                if not (by_sku.amazon_url or "").strip():
                    by_sku.amazon_url = f"https://www.amazon.co.jp/dp/{asin}"
                changed = True
            if changed:
                fixed += 1
            else:
                skipped += 1
            seen_skus.add(sku)
            continue

        # FNSKUで既存商品があればスキップ
        if db.query(Product).filter(Product.fnsku == fnsku).first():
            skipped += 1
            seen_skus.add(sku)
            continue

        # 新規追加
        max_no = db.query(Product).count() + added
        p = Product(sku=sku, fnsku=fnsku, asin=asin, name=name, no=max_no + 1)
        db.add(p)
        seen_skus.add(sku)
        added += 1

    db.commit()

    return {"added": added, "skipped": skipped, "fixed": fixed}


@router.post("/sync")
def sync_from_fba(db: Session = Depends(get_db)):
    try:
        from app.services.amazon_api import fetch_inventory
        inventory = fetch_inventory()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"SP-APIエラー: {str(e)}")

    updated = 0
    for fnsku, item in inventory.items():
        asin = item.get("asin", "")
        sku = item.get("sku") or asin or fnsku
        name = item.get("name", "")
        existing = db.query(Product).filter(
            (Product.fnsku == fnsku) | (Product.asin == asin)
        ).first()
        if existing:
            if sku:
                existing.sku = sku
            if name:
                existing.name = name
            updated += 1

    db.commit()
    return {"updated": updated}


@router.post("/fetch-names")
def fetch_product_names(db: Session = Depends(get_db)):
    from app.services.amazon_api import fetch_item_name

    # 非表示（旧アカウントの商品など）のASINはAmazonへ送らない
    products = db.query(Product).filter(
        Product.is_active == True,
        (Product.name == "") | (Product.name == None),
        Product.asin != "",
        Product.asin != None,
    ).all()

    updated = 0
    failed = 0
    for p in products:
        try:
            name = fetch_item_name(p.asin)
            if name:
                p.name = name
                updated += 1
            time.sleep(0.5)
        except Exception:
            failed += 1

    db.commit()
    return {"updated": updated, "failed": failed, "total": len(products)}


@router.get("/receipt-gaps")
def fba_receipt_gaps():
    """FBAの受領差異（出荷数と受領数が合わない納品）を見る。知らせは送らない。"""
    from app.services.fba_receipt_watch import find_gaps
    rows = find_gaps()
    return {"items": rows, "count": len(rows)}


@router.get("/shipment-stages")
def fba_shipment_stages():
    """納品ごとの今の段（届いた／受領中／受領完了）を見る。知らせは送らない。"""
    from app.services.fba_receipt_watch import find_stages
    rows = find_stages()
    return {"items": rows, "count": len(rows)}


@router.post("/receipt-gaps/notify")
def fba_receipt_notify(force: bool = False):
    """いまの差異をLINEで知らせる。force=true で、知らせ済みでももう一度送る。"""
    from app.core.database import SessionLocal
    from app.services.fba_receipt_watch import watch_tick
    db = SessionLocal()
    try:
        return watch_tick(db, force=force)
    finally:
        db.close()


@router.get("/inventory-detail/{sku}")
def fba_inventory_detail(sku: str):
    """1SKUのFBA在庫の内訳をそのまま見る。

    セラーセントラルの数字と合わないときに、どこに何個あるのかを
    分けて見るため（Vineに出した分は売り物から外れる）。
    """
    from app.services.amazon_api import fetch_inventory
    inv = fetch_inventory() or {}
    for v in inv.values():
        if (v.get("sku") or "") == sku:
            return v
    return {"error": f"{sku} はFBA在庫に見つかりません"}


@router.get("/fnsku-check")
def fnsku_check():
    """Amazonに並んでいるSKUとFNSKUを、商品マスタと突き合わせる。

    ラベルを別の商品のFNSKUで貼ると、着いても販売不可になる
    （a020_silver を a020_white のラベルで納品し、40個が止まった）。
    マスタに無いSKUや、同じASINに複数のSKUが居るものを拾う。
    """
    from app.core.database import SessionLocal
    from app.models.product import Product
    from app.services.amazon_api import fetch_inventory

    inv = fetch_inventory() or {}
    db = SessionLocal()
    try:
        mine = {p.sku: p for p in db.query(Product).all()}
    finally:
        db.close()

    rows = []
    by_asin: dict = {}
    for fn, v in inv.items():
        sku = (v.get("sku") or "").strip()
        asin = (v.get("asin") or "").strip()
        fn = (fn or "").strip()
        p = mine.get(sku)
        rows.append({"sku": sku, "asin": asin, "fnsku": fn,
                     "マスタ": bool(p),
                     "マスタのfnsku": (p.fnsku or "") if p else "",
                     "名前": (v.get("name") or "")[:24],
                     "在庫": v.get("available") or 0})
        if asin:
            by_asin.setdefault(asin, []).append(sku)

    return {
        "件数": len(rows),
        "マスタに無いSKU": [r for r in rows if not r["マスタ"]],
        "FNSKUがマスタと違う": [r for r in rows
                               if r["マスタ"] and r["マスタのfnsku"]
                               and r["マスタのfnsku"] != r["fnsku"]],
        "同じASINに複数SKU": {a: s for a, s in by_asin.items() if len(s) > 1},
    }
