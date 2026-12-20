from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import List, Optional
from pydantic import BaseModel, field_validator
from datetime import datetime, timezone
from app.core.database import get_db
from app.models.product import Product
from app.services.activity_log import log_activity

router = APIRouter(prefix="/products", tags=["products"])


class ProductCreate(BaseModel):
    sku: str
    fnsku: Optional[str] = ""
    asin: Optional[str] = ""
    name: Optional[str] = ""
    amazon_url: Optional[str] = ""
    buy_url: Optional[str] = ""
    supplier: Optional[str] = "タオタロウ"
    photo_url: Optional[str] = ""
    color: Optional[str] = ""
    size: Optional[str] = ""
    price: Optional[float] = 0
    # 発注単価（元）とは別物。仕入管理のインボイス取込でも自動で入るが、
    # 手で直したいこともあるので受け取れるようにしておく
    cost_jpy: Optional[float] = None
    repack: Optional[str] = ""
    spec: Optional[str] = ""
    customer_memo: Optional[str] = ""
    note: Optional[str] = ""
    set_size: Optional[int] = 1
    extra_stock: Optional[int] = 0
    amazon_fee_rate: Optional[float] = 0.1
    category: Optional[str] = "標準"
    purchase_components: Optional[str] = None  # JSON文字列（発注用付属品・在庫連動しない）
    is_component: Optional[bool] = False       # 付属品（他商品から参照される側）フラグ
    is_material: Optional[bool] = False        # 発送用の梱包資材（商品原価に載せず資材費に計上）
    # タオタロウ発注の検品オプション（JSON文字列）。
    # 発注画面で選んで覚えさせるほか、マスタから直接登録できるようにしてある
    taotaro_inspect: Optional[str] = None
    # 納品時の備考。買付の備考（note）とは別で、FBA指示書に出す
    delivery_note: Optional[str] = ""

    # 画面の数字の欄を空にすると "" で届く。空欄は「未設定」として受け取る
    @field_validator("price", "cost_jpy", "amazon_fee_rate",
                     "set_size", "extra_stock", mode="before")
    @classmethod
    def _blank_to_none(cls, v):
        if isinstance(v, str) and not v.strip():
            return None
        return v


def _restore_deleted_product(existing: Product, data: ProductCreate, db: Session) -> Product:
    for k, v in data.model_dump().items():
        setattr(existing, k, v)
    existing.is_active = True
    if existing.no is None:
        existing.no = db.query(Product).count() + 1
    db.commit()
    db.refresh(existing)
    return existing

def _retire_deleted_sku(product: Product):
    product.sku = f"__deleted__{product.id}__{product.sku or 'sku'}"

class ProductUpdate(BaseModel):
    sku: Optional[str] = None
    fnsku: Optional[str] = None
    asin: Optional[str] = None
    name: Optional[str] = None
    amazon_url: Optional[str] = None
    buy_url: Optional[str] = None
    supplier: Optional[str] = None
    photo_url: Optional[str] = None
    color: Optional[str] = None
    size: Optional[str] = None
    price: Optional[float] = None
    cost_jpy: Optional[float] = None
    repack: Optional[str] = None
    spec: Optional[str] = None
    customer_memo: Optional[str] = None
    note: Optional[str] = None
    delivery_note: Optional[str] = None
    set_size: Optional[int] = None
    extra_stock: Optional[int] = None
    amazon_fee_rate: Optional[float] = None
    selling_price: Optional[float] = None
    fba_fee: Optional[float] = None
    category: Optional[str] = None
    purchase_components: Optional[str] = None
    is_component: Optional[bool] = None
    is_material: Optional[bool] = None
    taotaro_product_id: Optional[int] = None
    taotaro_sku_id: Optional[str] = None
    taotaro_inspect: Optional[str] = None
    discontinued: Optional[bool] = None
    order_lot: Optional[int] = None
    order_lot_each: Optional[bool] = None
    # 非表示にした商品を戻す（作り直さずに戻せるように。作り直すと全項目が入れ替わる）
    is_active: Optional[bool] = None

    # 画面の数字の欄は、空にすると "" で届く。そのままだと
    # 「数字として読めません」で保存ごと弾かれ、どの欄が原因かも
    # 分からない（売価を空にしただけで商品が保存できなくなっていた）。
    # 空欄は「未設定」として受け取る
    @field_validator("price", "cost_jpy", "amazon_fee_rate", "selling_price",
                     "fba_fee", "set_size", "extra_stock", "order_lot",
                     mode="before")
    @classmethod
    def _blank_to_none(cls, v):
        if isinstance(v, str) and not v.strip():
            return None
        return v


class ProductOut(ProductCreate):
    id: int
    no: Optional[int] = None
    order_qty: int = 0
    is_active: bool = True
    selling_price: Optional[float] = None
    fba_fee: Optional[float] = None
    fees_updated_at: Optional[datetime] = None
    category: Optional[str] = "標準"
    cost_jpy: Optional[float] = None  # 仕入管理で算出した1個あたり原価（円）
    discontinued: Optional[bool] = False
    order_lot: Optional[int] = None
    order_lot_each: Optional[bool] = None
    # 梱包後の重さ・サイズ（SP-API。仕入管理の送料の配分に使う）
    unit_weight_kg: Optional[float] = None
    pkg_l_cm: Optional[float] = None
    pkg_w_cm: Optional[float] = None
    pkg_h_cm: Optional[float] = None
    dims_updated_at: Optional[str] = None

    class Config:
        from_attributes = True

# 画像を取りに行って空だったASIN。毎回取りに行かないよう覚えておく
# （処理が止まるまで。入れ直せばまた取りに行く）
_IMAGE_TRIED: set = set()


def _fill_missing_images(ids: list) -> None:
    """ASINから商品画像を埋める。画面の裏で動く。

    名前がほとんど同じ商品があり（介護シューズのグレーM/Sなど）、
    文字だけだと一覧でも発注でも取り違える。
    ボタンを押させると押し忘れるので、一覧を開いたときに裏で入れる。
    """
    from app.core.database import SessionLocal
    from app.services.amazon_api import fetch_catalog_info

    db = SessionLocal()
    try:
        rows = db.query(Product).filter(Product.id.in_(ids)).all()
        asins = sorted({(p.asin or "").strip() for p in rows if (p.asin or "").strip()})
        if not asins:
            return
        info = fetch_catalog_info(asins)
        for p in rows:
            a = (p.asin or "").strip()
            url = ((info.get(a) or {}).get("image_url") or "").strip()
            if url:
                p.photo_url = url
            else:
                _IMAGE_TRIED.add(a)
        db.commit()
    except Exception:
        # 画像が入らなくても一覧は出したい。失敗しても黙って終わる
        pass
    finally:
        db.close()


@router.get("/", response_model=List[ProductOut])
def list_products(background: BackgroundTasks, db: Session = Depends(get_db)):
    rows = (db.query(Product).filter(Product.is_active == True)
            .order_by(Product.no).all())
    # 画像の無いものを裏で埋める。一覧はすぐ返す（次に開いたときに出る）。
    # 一度取りに行って空だったASINは、もう取りに行かない
    need = [p.id for p in rows
            if (p.asin or "").strip() and not (p.photo_url or "").strip()
            and (p.asin or "").strip() not in _IMAGE_TRIED]
    if need:
        background.add_task(_fill_missing_images, need[:60])
    return rows

@router.get("/lookup")
def lookup_product(sku: str, db: Session = Depends(get_db)):
    """SKUで引く。削除済み（is_active=False）も返す。

    一覧は生きている商品しか返さないので、「見当たらないのに
    既に存在しますと言われる」ときに中を見るため。変更はしない。
    """
    key = (sku or "").strip()
    rows = (db.query(Product)
            .filter(Product.sku.ilike(f"%{key}%")).all()) if key else []
    return {"sku": key, "found": [{
        "id": r.id, "sku": r.sku, "name": r.name, "asin": r.asin,
        "fnsku": r.fnsku, "is_active": r.is_active,
    } for r in rows]}


@router.post("/fba-import", response_model=dict)
def import_from_fba(db: Session = Depends(get_db)):
    try:
        from app.services.amazon_api import fetch_inventory
        inventory = fetch_inventory()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"SP-APIエラー: {str(e)}")

    added = 0
    skipped = 0
    fixed = 0
    for fnsku, item in inventory.items():
        asin = item.get("asin", "")
        api_sku = item.get("sku", "")

        # SKUで既存商品を検索してFNSKUを修正
        if api_sku:
            by_sku = db.query(Product).filter(Product.sku == api_sku).first()
            if by_sku:
                if by_sku.fnsku != fnsku:
                    by_sku.fnsku = fnsku
                    fixed += 1
                else:
                    skipped += 1
                continue

        # FNSKUで既存商品があればスキップ
        if db.query(Product).filter(Product.fnsku == fnsku).first():
            skipped += 1
            continue

        # 新規追加（SKUはSP-APIのSKUを使用）
        sku = api_sku or fnsku
        if db.query(Product).filter(Product.sku == sku).first():
            skipped += 1
            continue
        max_no = db.query(Product).count()
        p = Product(sku=sku, fnsku=fnsku, asin=asin, name="", no=max_no + 1)
        db.add(p)
        added += 1

    db.commit()
    return {"added": added, "skipped": skipped, "fixed": fixed}

@router.post("/", response_model=ProductOut)
def create_product(data: ProductCreate, request: Request, db: Session = Depends(get_db)):
    existing = db.query(Product).filter(Product.sku == data.sku).first()
    if existing:
        if existing.is_active:
            raise HTTPException(status_code=400, detail="SKUが既に存在します")
        return _restore_deleted_product(existing, data, db)
    if data.purchase_components:
        data.purchase_components = _fill_accessory_skus(
            db, data.purchase_components, data.sku)
    max_no = db.query(Product).count()
    p = Product(**data.model_dump(), no=max_no + 1)
    db.add(p)
    db.flush()
    log_activity(db, request, "create", "amazon_product", p.id, f"商品マスタ登録: {p.sku} {p.name or ''}", sku=p.sku)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="SKUが既に存在します")
    db.refresh(p)
    return p

@router.post("/restore", response_model=ProductOut)
def restore_product(data: ProductCreate, db: Session = Depends(get_db)):
    existing = db.query(Product).filter(Product.sku == data.sku).first()
    if not existing:
        return create_product(data, db)
    if existing.is_active:
        raise HTTPException(status_code=400, detail="SKUが既に存在します")
    return _restore_deleted_product(existing, data, db)

def _fill_accessory_skus(db: Session, comps_json: str, base_sku: str) -> str:
    """付属品（JSON文字列）のうちSKUが空のものに番号を付けて返す。"""
    import json as _json
    from app.services import accessories
    try:
        comps = _json.loads(comps_json or "[]")
    except (ValueError, TypeError):
        return comps_json
    if not isinstance(comps, list) or not comps:
        return comps_json
    filled, _ = accessories.ensure_skus(db, comps, base_sku)
    return _json.dumps(filled, ensure_ascii=False)


def _sheet_rate(db: Session) -> tuple:
    """リサーチシートの決済レートと輸入関連費（%）。

    原価はシートの設定（市場為替・補正・輸入関連費）で計算されている。
    サーバーの設定表（amazon_research_settings）は為替が空のままで、
    輸入関連費も古い値だったため、そちらを見るとレートが0になり
    何も計算できなかった。シートの値を正とする。
    """
    import json as _json
    from app.models.amazon_research import AmazonResearchSheet
    row = (db.query(AmazonResearchSheet)
           .filter(AmazonResearchSheet.workspace == "default").first())
    try:
        st = (_json.loads(row.data) or {}).get("settings") or {} if row and row.data else {}
    except (ValueError, TypeError):
        st = {}

    def f(k):
        try:
            return float(st.get(k) or 0)
        except (TypeError, ValueError):
            return 0.0
    rate = f("exchangeRate") * (1 + f("rateAdjust") / 100)
    return rate, f("tariffRate")


def _cost_per_yuan(db: Session) -> float:
    """1688代金が1元増えると、原価（円）がいくら増えるか。

    原価 ＝ (中国側 ＋ 送料) × (1＋輸入関連費)、中国側 ＝ 1688代金 × 決済レート
    なので、1元あたりは 決済レート × (1＋輸入関連費)。
    """
    rate, tariff = _sheet_rate(db)
    if rate <= 0:
        return 0.0
    return rate * (1 + tariff / 100)


@router.get("/rate")
def product_rate(db: Session = Depends(get_db)):
    """商品マスタの画面で「≒ 〇円」を出すための決済レート（シートと同じ）。"""
    rate, _ = _sheet_rate(db)
    return {"rate": round(rate, 2), "cost_per_yuan": round(_cost_per_yuan(db), 3)}


@router.put("/{product_id}", response_model=ProductOut)
def update_product(product_id: int, data: ProductUpdate, request: Request, db: Session = Depends(get_db)):
    p = db.query(Product).filter(Product.id == product_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="商品が見つかりません")
    updates = data.model_dump(exclude_none=True)
    if updates.get("sku") and updates["sku"] != p.sku:
        existing = db.query(Product).filter(Product.sku == updates["sku"], Product.id != product_id).first()
        if existing:
            if existing.is_active:
                raise HTTPException(status_code=400, detail="SKUが既に存在します")
            # 退避を先に書き出す。同じトランザクションに入れたままだと
            # UPDATEの順が逆になることがあり、削除済みの行とSKUがぶつかって
            # 「SKUが既に存在します」になる（消したはずの名前に戻せない）
            _retire_deleted_sku(existing)
            db.flush()
    # 単価（元）かセット数が変わったら、原価をその分だけ直す。
    # 原価はリサーチの1行から一度だけ入るので、サイズ違いで単価が違う
    # 商品や、あとで単価を直した商品では、古い単価の原価のままになっていた
    # （a026_4040：単価4.3元なのに原価は5.2元で計算した391円）。
    # 原価は1688代金に対して直線なので、差分だけ足し引きすれば正確に直る。
    # 原価を同時に手で入れたときは、そちらを優先する
    old_goods = (p.price or 0) * (p.set_size or 1)
    # 付属品にSKUが無ければ自動で付け、部材として作る（管理番号の取り違え防止）
    if updates.get("purchase_components"):
        updates["purchase_components"] = _fill_accessory_skus(
            db, updates["purchase_components"], updates.get("sku") or p.sku)
    for k, v in updates.items():
        setattr(p, k, v)
    if (("price" in updates or "set_size" in updates)
            and "cost_jpy" not in updates and p.cost_jpy):
        new_goods = (p.price or 0) * (p.set_size or 1)
        if new_goods != old_goods:
            per_yuan = _cost_per_yuan(db)
            if per_yuan:
                p.cost_jpy = round(p.cost_jpy + (new_goods - old_goods) * per_yuan, 1)
    log_activity(db, request, "update", "amazon_product", p.id, f"商品マスタ更新: {p.sku}（{', '.join(sorted(updates.keys()))}）", sku=p.sku)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="SKUが既に存在します")
    db.refresh(p)
    return p

@router.post("/refresh-dims")
def refresh_dims(force: bool = False, limit: int = 80, db: Session = Depends(get_db)):
    """ASINのある商品の、梱包後の重さ・サイズをSP-APIから取る。

    仕入管理で、同じ箱の中の送料を「個数」ではなく「重さ」で配るのに使う。
    取得済みのものは飛ばす（force=true で取り直す）。
    """
    import time
    from app.core.config import settings as app_settings
    from app.services import amazon_api
    if not app_settings.SP_API_REFRESH_TOKEN:
        raise HTTPException(status_code=400, detail="SP-API未設定")
    q = db.query(Product).filter(Product.asin.isnot(None), Product.asin != "")
    # 削除済み（__deleted__…）は旧アカウントのASINなどで取れないので飛ばす
    rows = [p for p in q.all()
            if not (p.sku or "").startswith("__deleted__") and (force or not p.unit_weight_kg)]
    got, missing, errors = 0, [], []
    for p in rows[:max(1, min(limit, 200))]:
        try:
            d = amazon_api.fetch_package_dims(p.asin)
        except Exception as e:
            errors.append(f"{p.sku}: {type(e).__name__}")
            time.sleep(0.6)
            continue
        if d.get("ok"):
            p.unit_weight_kg = d.get("weight_kg")
            p.pkg_l_cm, p.pkg_w_cm, p.pkg_h_cm = d.get("l"), d.get("w"), d.get("h")
            p.dims_updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            got += 1
        else:
            missing.append(p.sku)
        time.sleep(0.6)   # カタログAPIは毎秒2回まで
    db.commit()
    return {"ok": True, "target": len(rows), "got": got,
            "missing": missing[:30], "errors": errors[:20],
            "left": max(0, len(rows) - limit)}


@router.post("/refresh-fees")
def refresh_fees(db: Session = Depends(get_db)):
    """全商品の販売価格・FBA手数料をSP-APIから取得してDBに保存"""
    from app.core.config import settings as app_settings
    if not app_settings.SP_API_REFRESH_TOKEN:
        raise HTTPException(status_code=400, detail="SP-API未設定")

    products = db.query(Product).filter(Product.is_active == True, Product.sku != None).all()
    sku_list = [p.sku for p in products if p.sku]
    if not sku_list:
        return {"updated": 0}

    from app.services.amazon_api import fetch_prices_and_fees
    asin_map = {p.sku: p.asin for p in products if p.sku and p.asin}
    fallback_prices = {
        p.sku: p.selling_price
        for p in products
        if p.sku and p.selling_price and p.selling_price > 0
    }
    fees_map = fetch_prices_and_fees(
        sku_list,
        asin_map=asin_map,
        fallback_prices=fallback_prices,
    )

    now = datetime.now(timezone.utc)
    updated = 0
    price_updated = 0
    fee_updated = 0
    price_missing = 0
    fee_missing = 0
    rate_updated = 0
    price_sources = {}
    fee_sources = {}
    for p in products:
        info = fees_map.get(p.sku)
        if not info:
            continue
        if info["selling_price"] is not None:
            p.selling_price = info["selling_price"]
            price_updated += 1
        else:
            price_missing += 1
        if info["fba_fee"] is not None:
            p.fba_fee = info["fba_fee"]
            fee_updated += 1
        else:
            fee_missing += 1
        # 手数料の内訳が取れたら、商品ごとの本当の販売手数料率とFBA配送代行の
        # 実額を入れる。これまでは率が取れず 10% の仮置きだったので、
        # 値下げ提案の最低売価が安く出ていた
        if info.get("fee_rate"):
            p.amazon_fee_rate = info["fee_rate"]
            rate_updated += 1
        if info.get("fba_ship_fee") is not None:
            p.fba_ship_fee = info["fba_ship_fee"]
        source = info.get("price_source") or "missing"
        price_sources[source] = price_sources.get(source, 0) + 1
        fee_source = info.get("fee_source") or "missing"
        fee_sources[fee_source] = fee_sources.get(fee_source, 0) + 1
        p.fees_updated_at = now
        updated += 1

    db.commit()
    return {
        "updated": updated,
        "price_updated": price_updated,
        "fee_updated": fee_updated,
        "price_missing": price_missing,
        "fee_missing": fee_missing,
        "rate_updated": rate_updated,
        "price_sources": price_sources,
        "fee_sources": fee_sources,
    }


@router.get("/fee-detail")
def fee_detail(sku: str = "", asin: str = "", db: Session = Depends(get_db)):
    """手数料の見積もりの中身を、そのまま見る道具。

    合計しか読んでいなかったのを内訳（販売手数料・FBA配送代行）も
    読むようにしたので、カテゴリによって内訳が入っているかを
    1商品ずつ確かめられるようにしておく。
    """
    from app.services.amazon_api import _fetch_fee_parts
    p = None
    if sku:
        p = db.query(Product).filter(Product.sku == sku).first()
        if not p:
            raise HTTPException(404, f"{sku} が見つかりません")
    ident = (asin or (p.asin if p else "") or "").strip()
    if not ident:
        raise HTTPException(400, "SKUかASINを指定してください")
    price = float((p.selling_price if p else 0) or 0)
    if price <= 0:
        raise HTTPException(400, "出品価格が分からないと手数料は出せません")
    parts = _fetch_fee_parts("A1VC38T7YXB528", ident, price, "asin")
    def _r(v):
        return round(v / price, 4) if v is not None and price > 0 else None
    return {
        "sku": sku, "asin": ident, "selling_price": price,
        "parts": parts,
        "fee_rate": _r(parts.get("referral")),              # 割引前（これを持つ）
        "fee_rate_now": _r(parts.get("referral_final")),    # いま実際に引かれている率
        "now_rate": (p.amazon_fee_rate if p else None),
        "note": ("内訳が取れました" if parts.get("detail")
                 else "内訳が入っていません（合計だけ。率はこれまでどおりの仮置き）"),
    }


@router.get("/old-account/candidates")
def old_account_candidates(db: Session = Depends(get_db)):
    """旧アカウントの商品と思われるものを拾う。

    アカウントを作り直し、同じ商品を新しいJANで出し直している。
    マスタに旧アカウントの行が有効のまま残っていると、定期実行が
    そのASINを新しいアカウントでAmazonに問い合わせてしまう。

    新アカウントのFBA在庫（ASIN・FNSKU・SKUの一覧）と、このツールで
    出品した子のSKU・ASINのどちらにも無いものを候補にする。
    ここで新たにAmazonへ渡すのは在庫一覧の取得だけで、
    旧商品のASINやSKUは送らない。
    """
    from app.services.amazon_api import fetch_inventory
    from app.models.amazon_listing import AmazonListingChild
    try:
        inv = fetch_inventory()
    except Exception as e:
        raise HTTPException(502, f"新アカウントの在庫一覧を取れませんでした: {str(e)[:200]}")
    if not inv:
        # 空で返ってきたときに全部を旧扱いにしないよう止める
        raise HTTPException(502, "新アカウントの在庫一覧が空でした。少し置いてから試してください")
    fnskus = {k for k in inv.keys() if k}
    asins = {v.get("asin") for v in inv.values() if v.get("asin")}
    skus = {v.get("sku") for v in inv.values() if v.get("sku")}
    for c in db.query(AmazonListingChild).all():
        if c.sku:
            skus.add(c.sku.strip())
        if c.asin:
            asins.add(c.asin.strip())

    out = []
    for p in (db.query(Product).filter(Product.is_active == True)
              .order_by(Product.no).all()):
        if p.is_component or p.is_material:
            continue  # 部材・付属品はAmazonに問い合わせない
        a, f, k = (p.asin or "").strip(), (p.fnsku or "").strip(), (p.sku or "").strip()
        if not a and not f:
            continue  # 問い合わせる材料が無いので害が無い
        if (f and f in fnskus) or (a and a in asins) or (k and k in skus):
            continue
        out.append({"id": p.id, "no": p.no, "sku": k, "name": p.name or "",
                    "asin": a, "fnsku": f, "photo_url": p.photo_url or "",
                    "color": p.color or "", "size": p.size or ""})
    return {"items": out, "checked": len(fnskus)}


class _HideIn(BaseModel):
    ids: List[int]


@router.post("/old-account/hide")
def old_account_hide(body: _HideIn, request: Request, db: Session = Depends(get_db)):
    """選んだ旧アカウントの商品を非表示にする（消さない。あとで戻せる）。

    非表示にした商品は定期実行の問い合わせ対象から外れる。
    """
    n = 0
    for p in db.query(Product).filter(Product.id.in_(body.ids or [])).all():
        if p.is_active:
            p.is_active = False
            log_activity(db, request, "delete", "amazon_product", p.id,
                         f"旧アカウントの商品として非表示: {p.sku} {p.name or ''}", sku=p.sku)
            n += 1
    db.commit()
    return {"ok": True, "hidden": n}


@router.post("/old-account/clear-ids")
def old_account_clear_ids(request: Request, dry_run: bool = True,
                          db: Session = Depends(get_db)):
    """「旧アカウントの商品として非表示」にした商品のASIN・FNSKUを空にする。

    非表示にした時点でAmazonへは送られないが、記録ごと消しておきたい
    という希望があった。対象は上のボタンで非表示にしたものだけ
    （操作履歴で特定する）。いまも非表示のままのものに限る。
    SKU・商品名・原価・セット構成は残す。元には戻せない。
    """
    from app.models.activity_log import ActivityLog
    ids = set()
    for a in (db.query(ActivityLog)
              .filter(ActivityLog.entity_type == "amazon_product",
                      ActivityLog.summary.like("旧アカウントの商品として非表示%"))
              .all()):
        try:
            ids.add(int(a.entity_id))
        except (TypeError, ValueError):
            continue
    rows = [p for p in db.query(Product).filter(Product.id.in_(ids)).all()
            if not p.is_active and ((p.asin or "").strip() or (p.fnsku or "").strip())]
    target = [{"id": p.id, "sku": p.sku, "name": (p.name or "")[:40],
               "asin": p.asin, "fnsku": p.fnsku} for p in rows]
    if dry_run:
        return {"dry_run": True, "count": len(target), "items": target}
    for p in rows:
        log_activity(db, request, "update", "amazon_product", p.id,
                     f"旧アカウントのASIN・FNSKUを消去: {p.sku} ASIN={p.asin} FNSKU={p.fnsku}",
                     sku=p.sku)
        p.asin = None
        p.fnsku = None
    db.commit()
    return {"dry_run": False, "count": len(target), "items": target}


@router.delete("/{product_id}")
def delete_product(product_id: int, request: Request, db: Session = Depends(get_db)):
    p = db.query(Product).filter(Product.id == product_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="商品が見つかりません")
    p.is_active = False
    log_activity(db, request, "delete", "amazon_product", p.id, f"商品マスタ削除: {p.sku} {p.name or ''}", sku=p.sku)
    db.commit()
    return {"ok": True}


@router.get("/export/t4s-cost")
def export_t4s_cost(db: Session = Depends(get_db)):
    """Tool4Seller コスト一括入力用Excelを生成してダウンロード"""
    from fastapi.responses import StreamingResponse
    from openpyxl import Workbook
    from openpyxl.styles import Font
    import io
    from app.models.settings import OrderSettings

    settings_row = db.query(OrderSettings).first()
    exchange_rate = getattr(settings_row, 'exchange_rate', 21.0) or 21.0

    products = db.query(Product).filter(Product.is_active == True).order_by(Product.no).all()

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"

    # 行1: タイトル
    ws.cell(row=1, column=1, value="Cost_Template")

    # 行2: ヘッダー
    headers = ["セラーアカウント", "店舗名", "セラーID", "マーケットプレイスID",
               "商品名", "子ASIN", "SKU", "仕入れ単価", "物流単価", "通貨"]
    for i, h in enumerate(headers, 1):
        cell = ws.cell(row=2, column=i, value=h)
        cell.font = Font(bold=True)

    # アカウントを切り替えたときに直し忘れないよう、設定から取る。
    # 以前はここに旧アカウントのIDを直書きしていた
    from app.core.config import settings as cfg
    from app.models.amazon_research import AmazonResearchSettings

    st = db.query(AmazonResearchSettings).first()
    SELLER_ACCOUNT = (st.brand_name if st and st.brand_name else "") or "Aqualiora"
    SHOP_NAME = "Japan"
    SELLER_ID = cfg.SP_API_SELLER_ID or ""
    MARKETPLACE_ID = "A1VC38T7YXB528"   # Amazon.co.jp。国が変わらない限り固定

    # 行3以降: 商品データ
    for row_idx, p in enumerate(products, 3):
        # Tool4Sellerのコスト欄は円。price は発注用の単価（元）なので、
        # そのまま入れると桁が合わない。円の原価（cost_jpy）を使う
        cost_jpy = round(p.cost_jpy or 0)
        ws.cell(row=row_idx, column=1, value=SELLER_ACCOUNT)
        ws.cell(row=row_idx, column=2, value=SHOP_NAME)
        ws.cell(row=row_idx, column=3, value=SELLER_ID)
        ws.cell(row=row_idx, column=4, value=MARKETPLACE_ID)
        ws.cell(row=row_idx, column=5, value=p.name or "")
        ws.cell(row=row_idx, column=6, value=p.asin or "")
        ws.cell(row=row_idx, column=7, value=p.sku or "")
        ws.cell(row=row_idx, column=8, value=cost_jpy)
        ws.cell(row=row_idx, column=9, value=0)
        ws.cell(row=row_idx, column=10, value="JPY")

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=t4s_cost.xlsx"}
    )


@router.get("/t4s-cost/plan")
def t4s_cost_plan(db: Session = Depends(get_db)):
    """tool4seller のコストセンターへ送るものを数える（まだ送らない）。"""
    from app.services import t4s_cost_sync
    try:
        return t4s_cost_sync.plan(db)
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/t4s-cost/sync")
def t4s_cost_sync_now(db: Session = Depends(get_db)):
    """tool4seller のコストセンターへ、違うものだけいま送る。"""
    from app.services import t4s_cost_sync
    try:
        p = t4s_cost_sync.plan(db)
        p["sent"] = t4s_cost_sync.push(p["changes"])
        return p
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/reset-amazon-ids")
def reset_amazon_ids(dry_run: bool = True, db: Session = Depends(get_db)):
    """ASINとFNSKUを消す。商品そのものは残す。

    Amazonのアカウントを切り替えると、ASIN・FNSKUは前のアカウントの
    ものになる。古いASINのまま在庫を取りに行っても見つからず、0が
    返り続ける（実際にそうなった）。

    SKU・商品名・原価・セット構成は使い続けるので消さない。
    新しいASINは、出品してから商品マスタで入れ直す。

    既定は dry_run=true。何が消えるか見てから実行する。
    """
    rows = (db.query(Product)
            .filter((Product.asin.isnot(None)) | (Product.fnsku.isnot(None)))
            .all())
    target = [{"sku": p.sku, "name": (p.name or "")[:40],
               "asin": p.asin, "fnsku": p.fnsku} for p in rows]

    if dry_run:
        return {"dry_run": True, "件数": len(target), "対象": target,
                "説明": "dry_run=false で実行します。商品そのものは消えません"}

    for p in rows:
        p.asin = None
        p.fnsku = None
    db.commit()
    return {"dry_run": False, "消した件数": len(target), "対象": target}


@router.get("/inspect-options")
def list_inspect_options():
    """タオタロウ発注の検品オプション一覧。

    商品マスタから手で登録できるようにするために、名前と中身の対応を
    画面へ渡す。発注画面で選ぶものと同じ並び。
    """
    from app.services import taotaro
    return {
        "flags": [{"key": k, "label": v}
                  for k, v in taotaro.INSPECT_FLAGS.items()],
        "texts": [{"key": k, "label": v}
                  for k, v in taotaro.INSPECT_TEXT.items()],
    }


@router.post("/fetch-images")
def fetch_images(force: bool = False, db: Session = Depends(get_db)):
    """ASINから商品画像を取り込む。

    発注の画面でもマスタでも、文字だけだと似た商品を取り違える
    （介護シューズのグレーM/Sのように、名前がほとんど同じものがある）。
    画像があれば一目で分かる。

    既定では画像の無いものだけを埋める。force=true で全部取り直す。
    """
    from app.services.amazon_api import fetch_catalog_info

    rows = [p for p in db.query(Product).filter(Product.is_active == True).all()
            if (p.asin or "").strip()
            and (force or not (p.photo_url or "").strip())]
    if not rows:
        return {"ok": True, "targets": 0, "filled": 0,
                "message": "取り込む対象がありません"}

    asins = sorted({(p.asin or "").strip() for p in rows})
    try:
        info = fetch_catalog_info(asins)
    except Exception as e:
        raise HTTPException(502, f"Amazonから取れませんでした（{type(e).__name__}: {str(e)[:120]}）")

    filled, missing = 0, []
    for p in rows:
        url = ((info.get((p.asin or "").strip()) or {}).get("image_url") or "").strip()
        if url:
            p.photo_url = url
            filled += 1
        else:
            missing.append(p.sku)
    db.commit()
    return {"ok": True, "targets": len(rows), "filled": filled,
            "missing": missing[:30]}
