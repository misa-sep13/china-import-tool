from collections import defaultdict
from datetime import datetime, timedelta, timezone
import base64
import io
import json
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile, File
from pydantic import BaseModel
from sqlalchemy.orm import Session, defer

from app.core.database import get_db
from app.models.rakuten_product import RakutenProduct
from app.models.welfare import (
    WelfareInventoryItem, WelfareInventoryMovement, WelfareWorkInstruction,
    WelfarePackingTask, WelfarePackingOrder, WelfareSetting,
)


router = APIRouter(prefix="/welfare", tags=["welfare"])


def _norm_url(url: str | None) -> str:
    """照合用にURLを揃える。

    前後の空白を必ず落とす。商品マスタに貼り付けたURLの先頭へ空白が
    紛れ込むことがあり、これを残すと同じ商品でも別のURLとして扱われ、
    荷受けが紐づかなくなる（実際 y136 の3色がそれで未照合になった）。
    """
    if not url:
        return ""
    return str(url).strip().split("?")[0].strip().rstrip("/").lower()


def _multi_spec_count(product: RakutenProduct) -> int:
    """発注構成にある色（仕様）の数。2以上なら「色をそろえて1セット」。"""
    try:
        comps = json.loads(getattr(product, "purchase_components", None) or "[]")
    except (ValueError, TypeError):
        return 0
    specs = {(c.get("supplier_spec") or "").strip()
             for c in comps if isinstance(c, dict)}
    specs.discard("")
    return len(specs)


def _is_multi_spec_set(product: RakutenProduct) -> bool:
    """発注構成に色（仕様）が2種類以上あるセットか。

    「キッチンタオル4枚 4色セット」のように、違う色を1枚ずつ詰めるもの。
    同じ色を4枚入れる「4枚セット ブラウン」とは数え方が逆になる
    """
    try:
        comps = json.loads(getattr(product, "purchase_components", None) or "[]")
    except (ValueError, TypeError):
        return False
    specs = {(c.get("supplier_spec") or "").strip()
             for c in comps if isinstance(c, dict)}
    specs.discard("")
    return len(specs) >= 2


def _unit_per_set(product: RakutenProduct | None) -> int:
    if not product:
        return 1
    # 色違いを1つずつ詰めるセットは、荷受けの1行が1色ぶん。
    # セットの枚数で割ってはいけない（4色セットの灰色30枚は、
    # 他の3色も30枚ずつ来るので30セットぶんになる）
    if _is_multi_spec_set(product):
        return 1
    if product.set_size and product.set_size > 1:
        return int(product.set_size)
    try:
        comps = json.loads(product.set_components or "[]")
    except Exception:
        comps = []
    if len(comps) == 1:
        qty = comps[0].get("qty") or 1
        try:
            return max(1, int(qty))
        except Exception:
            return 1
    return 1


def _cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _image_data_url(image) -> str:
    try:
        raw = image._data()
    except Exception:
        return ""
    if not raw:
        return ""
    fmt = (getattr(image, "format", "") or "").lower()
    mime = "image/jpeg" if fmt in ("jpeg", "jpg") else f"image/{fmt or 'png'}"
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _sheet_images_by_row(ws) -> dict[int, str]:
    images = {}
    for image in getattr(ws, "_images", []):
        try:
            row_no = image.anchor._from.row + 1
        except Exception:
            continue
        images.setdefault(row_no, _image_data_url(image))
    return {row_no: data for row_no, data in images.items() if data}


def _shipment_no_of_sheet(ws) -> str:
    """配送依頼No（便の番号）をシート上部のヘッダ部分から拾う。

    商品一覧の表より上に「配送依赖No | 709482」のように入っている。
    同じ発注を2便に分けて送ることがあり、便が分からないと2便目を
    重複と誤判定してしまうため、重複判定のキーに使う。
    表記ゆれ（依赖／依頼）と、追跡番号しか無いファイルに備えている。
    """
    labels = ("配送依赖no", "配送依頼no", "追跡番号")
    found = {}
    for row in ws.iter_rows(min_row=1, max_row=12, values_only=True):
        vals = [str(c).strip() if c is not None else "" for c in row]
        for i, v in enumerate(vals):
            key = v.replace(" ", "").lower()
            if key not in labels:
                continue
            for nxt in vals[i + 1:]:
                if nxt:
                    found.setdefault(key, nxt)
                    break
    for key in labels:
        if found.get(key):
            return found[key]
    return ""


def _parse_excel(content: bytes):
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Excel読み込みエラー: {str(e)}")

    parsed = []
    for ws in wb.worksheets:
        image_by_row = _sheet_images_by_row(ws)
        shipment_no = _shipment_no_of_sheet(ws)
        header_row_idx = None
        col_map = {}
        for i, row in enumerate(ws.iter_rows(values_only=True), 1):
            vals = [str(c).strip() if c is not None else "" for c in row]
            if "商品名" in vals and "数量" in vals:
                header_row_idx = i
                col_map = {v: idx for idx, v in enumerate(vals) if v}
                break
        if header_row_idx is None:
            continue

        def col(name):
            return col_map.get(name, -1)

        for row_idx, row in enumerate(ws.iter_rows(min_row=header_row_idx + 1, values_only=True), header_row_idx + 1):
            if all(c is None for c in row):
                continue
            def cell(name):
                idx = col(name)
                if idx < 0 or idx >= len(row):
                    return None
                return row[idx]

            name_cn = _cell_text(cell("商品名"))
            if not name_cn:
                continue
            buy_url = _cell_text(cell("商品URL"))
            if "?" in buy_url:
                buy_url = buy_url.split("?")[0]
            try:
                units = int(float(cell("数量") or 0))
            except Exception:
                units = 0
            if units <= 0:
                continue
            remaining_raw = cell("残")
            try:
                remaining_units = int(float(remaining_raw)) if remaining_raw not in (None, "") else None
            except Exception:
                remaining_units = None
            parsed.append({
                "sheet": ws.title,
                "shipment_no": shipment_no,
                "order_date": _cell_text(cell("発注時間"))[:10],
                "order_no": _cell_text(cell("オーダー番号")),
                "name_cn": name_cn,
                "supplier_spec": _cell_text(cell("色")),
                "size": _cell_text(cell("サイズ")),
                "buy_url": buy_url,
                "image_data_url": image_by_row.get(row_idx, ""),
                "unit_price": _cell_text(cell("単価")),
                "units": units,
                "instruction": _cell_text(cell("指示")),
                "note": "",
                "remaining_units": remaining_units,
            })
    return parsed


def _product_indexes(db: Session):
    products = db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()
    by_url_spec = {}
    by_url = {}
    by_url_all = {}
    url_counts = {}
    for p in products:
        url = _norm_url(p.buy_url)
        if not url:
            continue
        spec = (p.supplier_spec or "").strip()
        if spec:
            by_url_spec[(url, spec)] = p
        url_counts[url] = url_counts.get(url, 0) + 1
        by_url[url] = p
        by_url_all.setdefault(url, []).append(p)
    unique_url = {url: p for url, p in by_url.items() if url_counts.get(url) == 1}
    # タオタロウの out_id（自社の管理番号）で引くための索引。
    # 発注時にSKUを入れておけば、URLや仕様からの推測が要らなくなる
    by_sku = {}
    for p in products:
        if p.sku:
            by_sku[p.sku.strip().lower()] = p
    return by_url_spec, unique_url, by_url_all, by_sku


def _match_product(row: dict, by_url_spec: dict, unique_url: dict,
                   by_url_all: dict | None = None, by_sku: dict | None = None):
    # タオタロウの out_id に自社の管理番号（SKU）が入っていれば、それが正。
    # URLや色から推測する必要がなく、取り違えようがない
    memo = str(row.get("customer_memo") or "").strip().lower()
    if memo and by_sku and memo in by_sku:
        return by_sku[memo], "out_id"

    # 「（付属品）」と書いてある行は本体の箱に入るもので、
    # 本体と同じFNSKU・ASINが入っていることがある。
    # 本体に引き直すと、本体の原価・在庫に足されてしまう
    is_comp = any("付属品" in m for m in
                  re.findall(r"[（(]([^（）()]*)[）)]", memo))

    # 管理番号は手で入れるものなので、注記が足してあったり
    # 打ち間違えていたりする（a020_silver を a020_white）。
    # かっこを落として引き直す
    if memo and by_sku and not is_comp:
        bare = re.sub(r"[（(][^（）()]*[）)]", "", memo).strip()
        if bare and bare in by_sku:
            return by_sku[bare], "out_id"

    # それでも駄目なら FNSKU・ASIN で引く。この2つは商品に1対1で付くので、
    # URLや色から推測するより確実（色違いは同じURLを共有している）。
    # 同じ値が2商品に付いていたら引かない。取り違えるほうが困る
    if by_sku and not is_comp:
        for key, attr in (("fnsku", "fnsku"), ("asin", "asin")):
            v = str(row.get(key) or "").strip()
            if not v:
                continue
            hits = {p.sku: p for p in by_sku.values()
                    if str(getattr(p, attr, "") or "").strip() == v}
            if len(hits) == 1:
                return next(iter(hits.values())), key

    url = _norm_url(row.get("buy_url"))
    spec = (row.get("supplier_spec") or "").strip()
    size = (row.get("size") or "").strip()
    color = (row.get("color") or "").strip()
    # 色とサイズの両方が一致するものを先に見る。
    # 同じ1688URLに、色だけを仕様に持つ商品（レビュー特典など）と
    # 色＋サイズを持つ商品が並ぶと、色だけで先に当たってしまう。
    # 実際「香槟色 / 30*30cm-拷边加厚」の200枚が、4枚セット(y104_gold)ではなく
    # レビュー特典の1枚もの(review_cloth_gold)に紐づいた。
    for combo in (f"{spec}、{size}", f"{color}、{size}"):
        combo = combo.strip("、 ")
        if url and combo and (url, combo) in by_url_spec:
            return by_url_spec[(url, combo)], "url+spec"
    if url and spec and (url, spec) in by_url_spec:
        return by_url_spec[(url, spec)], "url+spec"
    if url and url in unique_url:
        return unique_url[url], "url"
    if by_url_all and url and url in by_url_all:
        color = (row.get("color") or "").strip()
        size = (row.get("size") or "").strip()
        candidates = by_url_all[url]
        for combo in [f"{spec}、{size}", f"{color}、{size}", spec, color]:
            combo = combo.strip("、 ")
            if not combo:
                continue
            for p in candidates:
                p_spec = (p.supplier_spec or "").strip()
                if p_spec and (p_spec.startswith(combo) or combo in p_spec):
                    return p, "url+fuzzy"
    return None, None


def _import_key(product: RakutenProduct | None, row: dict):
    return (
        product.sku if product else None,
        _norm_url(row.get("buy_url")),
        row.get("order_no") or "",
        row.get("supplier_spec") or "",
        int(row.get("units") or 0),
        row.get("sheet") or "",
    )


def _same_shipment(existing_no, existing_file, new_no, new_file) -> bool:
    """既に取り込んだ行と、今回の行が同じ便かどうか。

    同じ発注を2便に分けて送ることがある（航空便に一部だけ回した等）。
    その場合はSKU・オーダー番号・個数まで全部同じ行が再び出てくるので、
    便まで見ないと2便目を重複と誤判定して取りこぼす（実際に起きた）。

    既存側に配送依頼Noがあれば、それだけで判断できる。
    無いのは配送依頼Noを記録する前に取り込んだ古い行なので、
    そのときだけファイル名で代用する（同じファイルの再取込は今までどおり弾く）。
    """
    if (existing_no or "").strip():
        return (existing_no or "").strip() == (new_no or "").strip()
    return (existing_file or "").strip() == (new_file or "").strip()


IMAGE_CACHE = "public, max-age=31536000, immutable"


def _image_url(kind: str, row, has_image=None) -> Optional[str]:
    """一覧に載せる画像の場所。

    画像はbase64のまま列に入っている。これを一覧に混ぜると、
    荷受け954行で3.5MBのうち3.2MBが画像になり、施設の画面が
    60秒ごとにそれを取り直していた（月147GB。無料枠は5.5GB）。
    場所だけ返してブラウザに任せると、2回目からは通信が起きない。
    """
    # 一覧では画像の列を読まずに済ませたいので、has_image を渡してもらう。
    # 単票を返すところは行が全部読めているので、そのまま見てよい
    ok = has_image if has_image is not None else bool(row.image_data_url)
    return f"/api/welfare/{kind}/{row.id}/image" if ok else None


_REMOTE_IMG_CACHE: dict = {}


def _image_response(data_url: Optional[str]):
    """data:URL を画像そのものとして返す。

    行は取り込みのたびに新しく作られるので、同じidの画像が
    差し替わることはない。長く持たせてよい。
    """
    if not data_url:
        raise HTTPException(status_code=404, detail="画像がありません")

    # タオタロウから取り込んだ行は、data:URLではなく仕入先の画像URLを持つ。
    # 仕入先（cbu01.alicdn.com）はよそから直接読むと画像をくれないので、
    # こちらで取ってきて渡す。一度取れたものは覚えておく
    src = str(data_url).strip()
    if src.startswith("http://") or src.startswith("https://"):
        hit = _REMOTE_IMG_CACHE.get(src)
        if hit:
            return Response(content=hit[0], media_type=hit[1],
                            headers={"Cache-Control": IMAGE_CACHE})
        import httpx
        try:
            r = httpx.get(src, timeout=20, follow_redirects=True, headers={
                "Referer": "https://detail.1688.com/",
                "User-Agent": "Mozilla/5.0",
            })
        except Exception:
            raise HTTPException(status_code=404, detail="画像を取れませんでした")
        if r.status_code != 200 or not r.content:
            raise HTTPException(status_code=404, detail="画像を取れませんでした")
        mime = r.headers.get("content-type", "image/jpeg").split(";")[0]
        if len(_REMOTE_IMG_CACHE) >= 300:
            _REMOTE_IMG_CACHE.clear()
        _REMOTE_IMG_CACHE[src] = (r.content, mime)
        return Response(content=r.content, media_type=mime,
                        headers={"Cache-Control": IMAGE_CACHE})

    head, _, b64 = str(data_url).partition(",")
    if not b64:
        raise HTTPException(status_code=404, detail="画像がありません")
    media = "image/jpeg"
    if head.startswith("data:") and ";" in head:
        media = head[5:head.index(";")] or media
    try:
        raw = base64.b64decode(b64)
    except Exception:
        raise HTTPException(status_code=404, detail="画像を読めませんでした")
    return Response(content=raw, media_type=media,
                    headers={"Cache-Control": IMAGE_CACHE})


# 施設の画面に「いつ届いたぶんか」を出す日数。作業は平均1週間かかるので、
# それを過ぎたものは作業が済んでいるはずで、出しても判断の足しにならない
RECEIPT_NOTICE_DAYS = 7

JST = timezone(timedelta(hours=9))


def _jst_day(dt) -> Optional[str]:
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(JST).date().isoformat()


def _recent_receipts(received: list, limit: str) -> list:
    """この1週間に届いた便だけを、日付ごとにまとめる。

    received は (入荷日, 便, 個数) を古い順に並べたもの。届いた数を
    そのまま出す。残量と突き合わせたりはしない。
    """
    lines = []
    for day, ship, qty in received:
        if not day or day < limit:
            continue
        if lines and lines[-1]["date"] == day:
            lines[-1]["qty"] += qty
            if ship and ship not in lines[-1]["shipment_no"]:
                lines[-1]["shipment_no"] += "・" + ship
        else:
            lines.append({"date": day, "shipment_no": ship, "qty": qty})
    return lines


def _receipt_breakdown(db: Session, items) -> dict:
    """この1週間に届いたぶんを、便ごとに出す。

    在庫反映は便の区別を残さず remaining_qty に足し込むだけなので、
    施設側からは「いま何個あるか」しか見えなかった。作業は平均1週間
    かかるため、今日届いたぶんと先週届いたぶんが同じ数字に混ざり、
    在庫はあるのに「ありません」になることがあった。
    """
    ids = [i.id for i in items if i.id]
    if not ids:
        return {}
    rows = db.query(
        WelfareInventoryMovement.item_id,
        WelfareInventoryMovement.qty,
        WelfareInventoryMovement.shipment_no,
        WelfareInventoryMovement.created_at,
    ).filter(
        WelfareInventoryMovement.item_id.in_(ids),
        WelfareInventoryMovement.movement_type == "import",
        WelfareInventoryMovement.qty > 0,
    ).order_by(WelfareInventoryMovement.created_at.asc(),
               WelfareInventoryMovement.id.asc()).all()

    got = defaultdict(list)
    for item_id, qty, shipment_no, created in rows:
        got[item_id].append((_jst_day(created), shipment_no or "",
                             int(qty or 0)))

    limit = (datetime.now(JST).date()
             - timedelta(days=RECEIPT_NOTICE_DAYS - 1)).isoformat()
    out = {}
    for it in items:
        lines = _recent_receipts(got.get(it.id) or [], limit)
        if lines:
            out[it.id] = lines
    return out


def _out(item: WelfareInventoryItem, has_image=None):
    return {
        "id": item.id,
        "product_id": item.product_id,
        "sku": item.sku,
        "name_jp": item.name_jp,
        "name_cn": item.name_cn,
        "supplier_spec": item.supplier_spec,
        "buy_url": item.buy_url,
        "image_url": _image_url("inventory", item, has_image),
        "unit_per_set": item.unit_per_set or 1,
        "total_received_units": item.total_received_units or 0,
        "total_received_qty": item.total_received_qty or 0,
        "withdrawn_qty": item.withdrawn_qty or 0,
        "remaining_qty": item.remaining_qty or 0,
        "instruction": item.instruction or "",
        "note": item.note or "",
        "last_received_at": item.last_received_at.isoformat() if item.last_received_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


@router.get("/version")
def data_version(db: Session = Depends(get_db)):
    """中身が変わったかどうかだけを返す、ごく軽い問い合わせ。

    施設の画面は60秒ごとに更新している。毎回一覧を取り直すと
    通信量が無料枠を大きく超えるので、まずここを見て、
    変わっていなければ取り直さない。
    """
    from sqlalchemy import func as sqlfunc

    def one(model):
        n, mx = db.query(sqlfunc.count(model.id),
                         sqlfunc.max(model.updated_at)).first()
        return {"count": n or 0, "updated_at": mx.isoformat() if mx else None}

    return {"work": one(WelfareWorkInstruction),
            "inventory": one(WelfareInventoryItem)}


@router.get("/work-instructions/{row_id}/image")
def work_instruction_image(row_id: int, db: Session = Depends(get_db)):
    row = (db.query(WelfareWorkInstruction.image_data_url)
           .filter(WelfareWorkInstruction.id == row_id).first())
    return _image_response(row[0] if row else None)


@router.get("/inventory/{item_id}/image")
def inventory_image(item_id: int, db: Session = Depends(get_db)):
    row = (db.query(WelfareInventoryItem.image_data_url)
           .filter(WelfareInventoryItem.id == item_id).first())
    return _image_response(row[0] if row else None)


@router.post("/backfill-images")
async def backfill_images(limit: int = 100, db: Session = Depends(get_db)):
    """写真が無い行に、仕入先の画像URLを入れる。

    タオタロウから取り込んだ行は、以前は画像を持たせていなかったので
    写真の欄が「-」のままになっている（Excel取込の行は貼られた画像が入る）。
    仕入先URLから取り直して埋める。仕様（色）が合うものを選ぶ。
    """
    import asyncio
    from app.services import taotaro

    rows = [r for r in db.query(WelfareInventoryItem).all()
            if not (r.image_data_url or "").strip() and (r.buy_url or "").strip()]
    rows = rows[:max(1, min(limit, 500))]

    done, failed, cache = 0, [], {}
    for r in rows:
        url = (r.buy_url or "").strip()
        try:
            if url not in cache:
                cache[url] = taotaro.goods_detail(url)
                await asyncio.sleep(1.0)   # 続けて叩くと止められる
            d = cache[url]
        except Exception as e:
            failed.append(f"{r.sku}: {type(e).__name__}")
            continue
        img = ""
        spec = (r.supplier_spec or "").strip()
        if spec:
            for sk in d.get("skus") or []:
                for key in ("label", "label_raw", "label_ja"):
                    v = str(sk.get(key) or "")
                    if v and (v in spec or spec in v):
                        img = sk.get("image") or ""
                        break
                if img:
                    break
        if not img:
            pics = d.get("images") or []
            img = pics[0] if pics else ""
        img = str(img or "").strip()
        if img.startswith("//"):
            img = "https:" + img
        if not img:
            failed.append(f"{r.sku}: 画像なし")
            continue
        r.image_data_url = img
        done += 1
    db.commit()
    return {"ok": not failed, "done": done, "total": len(rows), "failed": failed[:10]}


@router.get("/inventory")
def list_inventory(q: Optional[str] = None, db: Session = Depends(get_db)):
    query = db.query(WelfareInventoryItem)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (WelfareInventoryItem.sku.ilike(like)) |
            (WelfareInventoryItem.name_jp.ilike(like)) |
            (WelfareInventoryItem.name_cn.ilike(like)) |
            (WelfareInventoryItem.supplier_spec.ilike(like))
        )
    # 画像はbase64で列に入っている。一覧で読むとDBからの通信量がそのぶん増え、
    # Supabaseの無料枠をすぐ使い切る。持っているかどうかだけを別に聞く
    rows = query.options(defer(WelfareInventoryItem.image_data_url)).order_by(
        WelfareInventoryItem.remaining_qty.desc(), WelfareInventoryItem.sku.asc()).all()
    # 空文字が入っている行がある。NULLだけを外すと「画像あり」と見てしまい、
    # 開いたときに404になって画面が欠けたように見える
    have = {i for (i,) in db.query(WelfareInventoryItem.id).filter(
        WelfareInventoryItem.image_data_url.isnot(None),
        WelfareInventoryItem.image_data_url != "").all()}
    pids = [r.product_id for r in rows if r.product_id]
    products = {p.id: p for p in db.query(RakutenProduct).filter(RakutenProduct.id.in_(pids)).all()} if pids else {}
    receipts = _receipt_breakdown(db, rows)
    result = []
    for r in rows:
        d = _out(r, r.id in have)
        p = products.get(r.product_id)
        d["product_unit_per_set"] = _unit_per_set(p) if p else (r.unit_per_set or 1)
        # SKU・名称は登録時点のコピーではなく、常に商品マスタの最新値を見せる
        # （マスタ側でSKUをリネームしたときに就労支援側が古いままにならないように）
        if p:
            d["sku"] = p.sku
            if p.name:
                d["name_jp"] = p.name
        # 楽天「在庫・損益」に登録されている実在庫。就労支援の手元の残量とは別物
        # （手元にあっても出品在庫に入れていない分などがあるため）
        d["rakuten_stock"] = (p.stock if p else None)
        # この1週間に届いたぶん。作業待ちかどうかの手がかり
        d["recent_receipts"] = receipts.get(r.id, [])
        result.append(d)
    return result


def _work_out(row: WelfareWorkInstruction, has_image=None):
    return {
        "id": row.id,
        "product_id": row.product_id,
        "sku": row.sku,
        "order_date": row.order_date,
        "source_file": row.source_file,
        "source_sheet": row.source_sheet,
        "source_order_no": row.source_order_no,
        "name_jp": row.name_jp,
        "source_product_name": row.source_product_name,
        "color": row.color or row.supplier_spec,
        "size": row.size,
        "supplier_spec": row.supplier_spec,
        "buy_url": row.buy_url,
        "image_url": _image_url("work-instructions", row, has_image),
        "unit_price": row.unit_price,
        "units": row.units or 0,
        "unit_per_set": row.unit_per_set or 1,
        "qty": row.qty or 0,
        "instruction": row.instruction or "",
        "remaining_units": row.remaining_units if row.remaining_units is not None else (row.remaining_qty or 0) * (row.unit_per_set or 1),
        "remaining_qty": row.remaining_qty or 0,
        "note": row.note or "",
        "is_reflected": bool(row.is_reflected),
        "reflected_at": row.reflected_at.isoformat() if row.reflected_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.get("/work-instructions")
def list_work_instructions(q: Optional[str] = None, db: Session = Depends(get_db)):
    query = db.query(WelfareWorkInstruction)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (WelfareWorkInstruction.sku.ilike(like)) |
            (WelfareWorkInstruction.name_jp.ilike(like)) |
            (WelfareWorkInstruction.source_product_name.ilike(like)) |
            (WelfareWorkInstruction.color.ilike(like)) |
            (WelfareWorkInstruction.size.ilike(like)) |
            (WelfareWorkInstruction.supplier_spec.ilike(like)) |
            (WelfareWorkInstruction.source_order_no.ilike(like))
        )
    rows = query.options(defer(WelfareWorkInstruction.image_data_url)).order_by(
        WelfareWorkInstruction.order_date.desc(),
        WelfareWorkInstruction.id.desc(),
    ).limit(2000).all()
    have = {i for (i,) in db.query(WelfareWorkInstruction.id).filter(
        WelfareWorkInstruction.image_data_url.isnot(None),
        WelfareWorkInstruction.image_data_url != "").all()}
    pids = [r.product_id for r in rows if r.product_id]
    products = {p.id: p for p in db.query(RakutenProduct).filter(RakutenProduct.id.in_(pids)).all()} if pids else {}
    result = []
    for r in rows:
        d = _work_out(r, r.id in have)
        p = products.get(r.product_id)
        # SKU・名称は商品マスタの最新値を見せる（マスタ側でSKUをリネームしても
        # 就労支援側の表示が古いSKUのままにならないように）
        if p:
            d["sku"] = p.sku
            if p.name:
                d["name_jp"] = p.name
        result.append(d)
    return result


@router.post("/preview-excel")
async def preview_excel(file: UploadFile = File(...), db: Session = Depends(get_db)):
    rows = _parse_excel(await file.read())
    by_url_spec, unique_url, by_url_all, by_sku = _product_indexes(db)
    result = []
    matched = 0
    # 取り込みと同じ数え方にする（詰め合わせは全行を足してから割る）
    paired = [(row, _match_product(row, by_url_spec, unique_url,
                                   by_url_all, by_sku)) for row in rows]
    assorted_units: dict[int, int] = {}
    for row, (product, _) in paired:
        if product and not (product.supplier_spec or "").strip():
            assorted_units[product.id] = (assorted_units.get(product.id, 0)
                                          + int(row.get("units") or 0))
    assorted_units = {pid: n for pid, n in assorted_units.items()
                      if sum(1 for _, (p, _) in paired if p and p.id == pid) > 1}
    assorted_done: set[int] = set()

    for row, (product, match_type) in paired:
        unit = _unit_per_set(product)
        if product and product.id in assorted_units:
            if product.id in assorted_done:
                qty = 0
            else:
                qty = assorted_units[product.id] // unit
                assorted_done.add(product.id)
        else:
            qty = row["units"] // unit
        if product:
            matched += 1
        result.append({
            **row,
            "matched": bool(product),
            "match_type": match_type,
            "product_id": product.id if product else None,
            "sku": product.sku if product else None,
            "name_jp": product.name if product else None,
            "unit_per_set": unit,
            "qty": qty,
            "remainder_units": row["units"] % unit,
        })
    return {"rows": result, "matched": matched, "unmatched": len(result) - matched}


class WelfareTaotaroImportIn(BaseModel):
    sid: int


@router.post("/import-taotaro")
def import_taotaro(data: WelfareTaotaroImportIn, db: Session = Depends(get_db)):
    """配送依頼をタオタロウのAPIから直接取り込む。

    Excelを解析する経路と同じ形に整えてから同じ処理へ渡すので、
    照合・重複判定・指示の引き継ぎは今までどおり動く。
    違うのは、推測の材料が増えることと便の番号が確実になること:
      ・out_id（自社の管理番号）が入っていれば、そのSKUをそのまま使う
      ・便は配送依頼ID(sid)で一意に決まるので、二重取り込みを確実に防げる
    """
    from app.services import taotaro

    # 配送依頼のあとに届いた注文は、別の配送依頼にして「723360に同梱してください」と
    # 書いて先の便へ同梱してもらうことがある。荷物は1つで届くので、親か子の
    # どちらを選んでも、まとめて同じ荷受けタブへ入れる（子の取りこぼしを防ぐ）
    try:
        group = taotaro.bundle_group(data.sid)
    except taotaro.TaotaroError:
        group = {"main": data.sid, "children": []}
    sids = [group["main"]] + [c for c in group["children"] if c != group["main"]]

    try:
        main = taotaro.send_order_rows(sids[0])
    except taotaro.TaotaroError as e:
        raise HTTPException(status_code=502, detail=e.message)
    source_file = f"taotaro:{main.get('sn') or sids[0]}"

    result = None
    parts = []
    for i, sid in enumerate(sids):
        try:
            d = main if i == 0 else taotaro.send_order_rows(sid)
        except taotaro.TaotaroError as e:
            raise HTTPException(status_code=502,
                                detail=f"同梱の配送依頼 {sid} を取れませんでした（{e.message}）")
        rows = d.get("rows") or []
        parts.append({"sid": sid, "rows": len(rows), "bundled": i > 0})
        if not rows:
            continue
        r = _import_rows(rows, db, source_file=source_file)
        if result is None:
            result = r
        else:
            # 件数は足し、一覧は続けてつなぐ
            for k, v in r.items():
                if isinstance(v, (int, float)) and isinstance(result.get(k), (int, float)):
                    result[k] += v
                elif isinstance(v, list) and isinstance(result.get(k), list):
                    result[k] += v
    if result is None:
        raise HTTPException(status_code=404, detail="この配送依頼に明細がありません")
    result["send_order"] = {
        "sid": main.get("sid"), "sn": main.get("sn"),
        "state_label": main.get("state_label"),
        "count_weight": main.get("count_weight"), "fees": main.get("fees"),
    }
    result["bundle"] = parts
    return result


@router.post("/import-excel")
async def import_excel(file: UploadFile = File(...), db: Session = Depends(get_db)):
    rows = _parse_excel(await file.read())
    return _import_rows(rows, db, source_file=file.filename, clear_existing=False)


class WelfareGoogleImportIn(BaseModel):
    url: str
    clear_existing: bool = False


def _clear_welfare_data(db: Session):
    db.query(WelfareWorkInstruction).delete()
    db.query(WelfareInventoryMovement).delete()
    db.query(WelfareInventoryItem).delete()


def _import_rows(rows: list[dict], db: Session, *, source_file: str, clear_existing: bool = False):
    if clear_existing:
        _clear_welfare_data(db)
        db.flush()

    by_url_spec, unique_url, by_url_all, by_sku = _product_indexes(db)
    now = datetime.now(timezone.utc)
    imported = 0
    unmatched = 0
    work_imported = 0
    # キー -> その内容で既に取り込んである便の一覧 [(配送依頼No, ファイル名), ...]
    existing_movement_keys: dict[tuple, list] = {}
    for m in db.query(WelfareInventoryMovement).filter(WelfareInventoryMovement.movement_type == "import").all():
        existing_movement_keys.setdefault((
            m.sku,
            _norm_url(m.buy_url),
            m.source_order_no or "",
            m.supplier_spec or "",
            int(m.units or 0),
            m.source_sheet or "",
        ), []).append((m.shipment_no, m.source_file))
    existing_work_keys: dict[tuple, list] = {}
    for w in db.query(WelfareWorkInstruction).options(
            defer(WelfareWorkInstruction.image_data_url)).all():
        existing_work_keys.setdefault((
            w.sku,
            _norm_url(w.buy_url),
            w.source_order_no or "",
            w.supplier_spec or "",
            int(w.units or 0),
            w.source_sheet or "",
        ), []).append((w.shipment_no, w.source_file, w))

    # 同じ商品は前回と同じ指示（保管／戻し等）である場合が多いので、
    # 過去（一番新しいもの）の指示をデフォルト値として引き継ぐ。
    # Excel側に指示が入っている行はそちらを優先する。
    last_instruction_by_product: dict[int, str] = {}
    for pid, instruction in (
        db.query(WelfareWorkInstruction.product_id, WelfareWorkInstruction.instruction)
        .filter(
            WelfareWorkInstruction.product_id.isnot(None),
            WelfareWorkInstruction.instruction.isnot(None),
            WelfareWorkInstruction.instruction != "",
        )
        .order_by(WelfareWorkInstruction.id.asc())
        .all()
    ):
        last_instruction_by_product[pid] = instruction

    # 新しい色が初めて届いたときは、その商品の過去が無いので指示が空になる。
    # 空のままだと作業依頼の候補に出てこず、気づかないまま埋もれる
    # （実際 y91_black の20個がそうなった）。同じ商品ページの別の色に
    # 付いている指示を引き継ぐ。
    product_code: dict[int, str] = {}
    for p_ in db.query(RakutenProduct).all():
        code = (p_.rakuten_item_url or "").strip() or re.split(
            r"[_-]", (p_.sku or ""), maxsplit=1)[0]
        if code:
            product_code[p_.id] = code
    last_instruction_by_code: dict[str, str] = {}
    for pid, instruction in last_instruction_by_product.items():
        code = product_code.get(pid)
        if code:
            last_instruction_by_code[code] = instruction

    unmatched_items = []
    imported_items = []
    skipped_items = []

    # 詰め合わせ（4色セットなど）は、1セットが色ごとの行に分かれて届く。
    # 行ごとに入数で割ると、そのたびに端数が切り捨てられる
    # （30個÷4＝7が4行で28組。本当は120個で30組）。
    # 先に全行を足してから割り、1行目にまとめて計上する。
    # 色を持たない＝仕様（中国語）が空、が詰め合わせの目印
    paired = [(row, _match_product(row, by_url_spec, unique_url,
                                   by_url_all, by_sku)[0]) for row in rows]
    assorted_units: dict[int, int] = {}
    for row, product in paired:
        if product and not (product.supplier_spec or "").strip():
            assorted_units[product.id] = (assorted_units.get(product.id, 0)
                                          + int(row.get("units") or 0))
    assorted_units = {pid: n for pid, n in assorted_units.items()
                      if sum(1 for _, p in paired if p and p.id == pid) > 1}
    assorted_done: set[int] = set()

    for row, product in paired:
        if not product:
            unmatched += 1
            unmatched_items.append({
                "name_cn": row.get("name_cn", ""),
                "supplier_spec": row.get("supplier_spec", ""),
                "units": row.get("units", 0),
                "buy_url": row.get("buy_url", ""),
                "sheet": row.get("sheet", ""),
            })
        unit = _unit_per_set(product)
        # 詰め合わせは、同じ商品の行をまとめて1行目だけに計上する
        assorted_extra = False
        units_for_qty = int(row.get("units") or 0)
        if product and product.id in assorted_units:
            if product.id in assorted_done:
                assorted_extra = True
            else:
                units_for_qty = assorted_units[product.id]
                assorted_done.add(product.id)
        qty = 0 if assorted_extra else units_for_qty // unit
        remaining_units = row.get("remaining_units")
        remaining_units_value = row["units"] if remaining_units is None else remaining_units
        if assorted_extra:
            remaining_qty = 0
        elif product and product.id in assorted_units:
            remaining_qty = units_for_qty // unit
        else:
            remaining_qty = remaining_units_value // unit
        if product and qty <= 0 and not assorted_extra:
            continue
        key = _import_key(product, row)
        ship_no = row.get("shipment_no") or ""
        already_imported = any(
            _same_shipment(no, f, ship_no, source_file)
            for no, f in existing_movement_keys.get(key, ())
        )
        # 同じ内容の行が既にあるか。あれば、その行そのものを持っておく。
        # まだ在庫へ反映していない行なら、数え方を直したときに
        # 取り込み直しで更新できるようにするため
        same_work = [w for no, f, w in existing_work_keys.get(key, ())
                     if _same_shipment(no, f, ship_no, source_file)]
        already_work = bool(same_work)

        fallback_name = None
        if not product:
            raw_url = row.get("buy_url") or ""
            if raw_url:
                prev = db.query(WelfareWorkInstruction.name_jp).filter(
                    WelfareWorkInstruction.buy_url == raw_url,
                    WelfareWorkInstruction.name_jp.isnot(None),
                    WelfareWorkInstruction.name_jp != "",
                ).first()
                if prev:
                    fallback_name = prev[0]

        if already_work:
            # まだ在庫に入れていないなら、計算し直した数で上書きする。
            # 在庫へ反映済みの行は触らない（在庫がずれるため）。
            # 人が入れた指示・備考・残の手直しは残す
            for w in same_work:
                if w.is_reflected:
                    continue
                if (w.qty or 0) != qty:
                    # 残を手で直していなければ、残も合わせて直す
                    if (w.remaining_qty or 0) == (w.qty or 0):
                        w.remaining_qty = qty
                    w.qty = qty
                    w.units = int(row.get("units") or 0)
                    if assorted_extra and not (w.note or "").strip():
                        w.note = "まとめて1行目に計上（詰め合わせ）"
        if not already_work:
            new_work = WelfareWorkInstruction(
                product_id=product.id if product else None,
                sku=product.sku if product else None,
                order_date=row.get("order_date") or None,
                source_file=source_file,
                source_sheet=row.get("sheet"),
                source_order_no=row.get("order_no"),
                shipment_no=ship_no or None,
                name_jp=product.name if product else fallback_name,
                source_product_name=row.get("name_cn"),
                color=row.get("supplier_spec"),
                size=row.get("size"),
                supplier_spec=row.get("supplier_spec"),
                buy_url=row.get("buy_url"),
                image_data_url=row.get("image_data_url"),
                unit_price=row.get("unit_price"),
                units=row["units"],
                unit_per_set=unit,
                qty=qty,
                instruction=(
                    row.get("instruction")
                    or (last_instruction_by_product.get(product.id, "")
                        if product else "")
                    # 同じ商品ページの別の色に付いている指示を引き継ぐ
                    or (last_instruction_by_code.get(
                        product_code.get(product.id, ""), "") if product else "")
                ),
                remaining_units=remaining_units_value,
                remaining_qty=remaining_qty,
                note=("まとめて1行目に計上（詰め合わせ）" if assorted_extra
                      else None),
                is_reflected=False,
            )
            db.add(new_work)
            work_imported += 1
            if product and new_work.instruction:
                last_instruction_by_product[product.id] = new_work.instruction
                code = product_code.get(product.id)
                if code:
                    last_instruction_by_code[code] = new_work.instruction
        if not product:
            continue
        # 取込では就労支援在庫へ加算しない。
        # 「こっちに持ち帰る分(戻し)」と「施設で保管する分」は荷受け処理で仕分けるため、
        # 指示と残を確定したあとに POST /welfare/work-instructions/reflect で残の数量だけ在庫化する。
        if already_imported:
            skipped_items.append({
                "sku": product.sku,
                "name_jp": product.name,
                "units": row["units"],
                "qty": qty,
                "status": "既取込済",
            })
            continue
        existing_movement_keys.setdefault(key, []).append((ship_no, source_file))
    db.commit()
    return {
        "imported": imported,
        "work_imported": work_imported,
        "unmatched": unmatched,
        "imported_items": imported_items,
        "skipped_items": skipped_items,
        "unmatched_items": unmatched_items,
    }


class WelfareReflectIn(BaseModel):
    ids: Optional[list[int]] = None   # 未指定なら未反映の全行


def _is_full_return(instruction: Optional[str]) -> bool:
    """指示が「全量こちらに戻す」かどうか。

    戻しの行でも「残」には返す個数を入れたままにする運用（施設側が何個返すか分かるように）なので、
    在庫へ入れるかどうかは残の値ではなく指示で判定する。
    - 「戻し」           → 全量戻し（在庫化しない）
    - 「作業後戻し」等   → 施設で作業してから戻すので在庫化する
    - 「30戻し」「戻し10」→ 一部だけ戻す。残が施設に置く数なので在庫化する
    """
    import re
    s = (instruction or "").strip()
    if "戻し" not in s:
        return False
    if "作業" in s:
        return False
    if re.search(r"\d", s):
        return False
    return True


@router.post("/work-instructions/reflect")
def reflect_work_instructions(data: WelfareReflectIn, db: Session = Depends(get_db)):
    """荷受け行の「残」の数量だけを就労支援在庫へ反映する。

    取込時点では在庫化せず、指示（保管／戻し）と残を確定したあとにこれを実行する。
    残が0の行（＝全部こちらに持ち帰る＝戻し）は在庫化されない。
    反映済みの行は対象外なので、何度押しても二重計上しない。
    """
    q = db.query(WelfareWorkInstruction).filter(
        WelfareWorkInstruction.is_reflected == False,
        WelfareWorkInstruction.product_id != None,
    )
    if data.ids:
        q = q.filter(WelfareWorkInstruction.id.in_(data.ids))
    rows = q.all()
    if not rows:
        return {"reflected": 0, "skipped_zero": 0, "skipped_return": 0, "items": [],
                "message": "反映できる行がありません（すべて反映済み、または商品未照合です）"}

    now = datetime.now(timezone.utc)
    reflected = 0
    skipped_zero = 0
    skipped_return = 0
    results = []
    for w in rows:
        product = db.query(RakutenProduct).filter(RakutenProduct.id == w.product_id).first()
        if not product:
            continue
        unit = w.unit_per_set or 1
        keep_units = w.remaining_units if w.remaining_units is not None else (w.remaining_qty or 0) * unit
        keep_qty = (w.remaining_qty if w.remaining_qty is not None else keep_units // unit) or 0

        # 「戻し」の行は残に返す個数が入っていても在庫化しない
        if _is_full_return(w.instruction):
            w.is_reflected = True
            w.reflected_at = now
            skipped_return += 1
            results.append({"sku": w.sku, "name_jp": w.name_jp, "keep_qty": 0,
                            "instruction": w.instruction or "", "status": "在庫化せず（戻し）"})
            continue

        # 残0＝施設に置かない。在庫は作らず反映済みにして次回対象から外す。
        if keep_qty <= 0:
            w.is_reflected = True
            w.reflected_at = now
            skipped_zero += 1
            results.append({"sku": w.sku, "name_jp": w.name_jp, "keep_qty": 0,
                            "instruction": w.instruction or "", "status": "在庫化せず（残0）"})
            continue

        item = db.query(WelfareInventoryItem).filter(WelfareInventoryItem.product_id == product.id).first()
        is_new = item is None
        before_qty = (item.remaining_qty or 0) if item else 0
        if not item:
            item = WelfareInventoryItem(
                product_id=product.id,
                sku=product.sku,
                name_jp=product.name,
                name_cn=w.source_product_name,
                supplier_spec=w.supplier_spec,
                buy_url=w.buy_url,
                image_data_url=w.image_data_url,
                unit_per_set=unit,
                total_received_units=0,
                total_received_qty=0,
                withdrawn_qty=0,
                remaining_qty=0,
            )
            db.add(item)
            db.flush()

        item.name_cn = w.source_product_name or item.name_cn
        item.supplier_spec = w.supplier_spec or item.supplier_spec
        item.buy_url = w.buy_url or item.buy_url
        item.image_data_url = w.image_data_url or item.image_data_url
        item.unit_per_set = unit
        item.total_received_units = (item.total_received_units or 0) + keep_units
        item.total_received_qty = (item.total_received_qty or 0) + keep_qty
        item.remaining_qty = (item.remaining_qty or 0) + keep_qty
        item.last_received_at = now
        if w.instruction:
            item.instruction = w.instruction

        db.add(WelfareInventoryMovement(
            item_id=item.id,
            product_id=item.product_id,
            sku=item.sku,
            movement_type="import",
            source_file=w.source_file,
            source_sheet=w.source_sheet,
            source_order_no=w.source_order_no,
            shipment_no=w.shipment_no,
            name_cn=w.source_product_name,
            supplier_spec=w.supplier_spec,
            buy_url=w.buy_url,
            units=keep_units,
            qty=keep_qty,
            note=f"荷受け反映（{w.instruction or '指示なし'}）",
        ))
        w.is_reflected = True
        w.reflected_at = now
        reflected += 1
        results.append({
            "sku": w.sku, "name_jp": w.name_jp, "keep_qty": keep_qty,
            "instruction": w.instruction or "",
            "before_qty": before_qty, "after_qty": item.remaining_qty,
            "status": "新規" if is_new else "追加",
        })
    db.commit()
    return {"reflected": reflected, "skipped_zero": skipped_zero,
            "skipped_return": skipped_return, "items": results}


@router.post("/import-google-sheet")
async def import_google_sheet(data: WelfareGoogleImportIn, db: Session = Depends(get_db)):
    import re
    import httpx

    m = re.search(r"/spreadsheets/d/([^/]+)", data.url or "")
    if not m:
        raise HTTPException(status_code=400, detail="GoogleスプレッドシートURLを指定してください")
    sheet_id = m.group(1)
    export_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=xlsx"
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            res = await client.get(export_url)
        res.raise_for_status()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Googleスプレッドシート取得エラー: {str(e)}")
    rows = _parse_excel(res.content)
    return _import_rows(rows, db, source_file="google-sheet", clear_existing=data.clear_existing)


class WelfareClearIn(BaseModel):
    confirm: str


@router.post("/clear")
def clear_welfare(data: WelfareClearIn, db: Session = Depends(get_db)):
    if data.confirm != "CLEAR":
        raise HTTPException(status_code=400, detail="confirm に CLEAR を指定してください")
    _clear_welfare_data(db)
    db.commit()
    return {"ok": True}


class WelfareMemoIn(BaseModel):
    name_jp: Optional[str] = None
    instruction: Optional[str] = None
    note: Optional[str] = None
    unit_per_set: Optional[int] = None


@router.patch("/inventory/{item_id}")
def update_inventory_item(item_id: int, data: WelfareMemoIn, db: Session = Depends(get_db)):
    item = db.query(WelfareInventoryItem).filter(WelfareInventoryItem.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="就労支援在庫が見つかりません")
    if data.name_jp is not None:
        item.name_jp = data.name_jp
    if data.instruction is not None:
        item.instruction = data.instruction
    if data.note is not None:
        item.note = data.note
    if data.unit_per_set is not None and data.unit_per_set >= 1:
        item.unit_per_set = data.unit_per_set
    db.commit()
    db.refresh(item)
    return _out(item)


class WelfareWithdrawIn(BaseModel):
    qty: int
    note: Optional[str] = None


class WelfareAdjustIn(BaseModel):
    remaining_qty: int
    note: Optional[str] = None


class WelfareWorkInstructionIn(BaseModel):
    product_id: Optional[int] = None
    sku: Optional[str] = None
    name_jp: Optional[str] = None
    source_product_name: Optional[str] = None
    instruction: Optional[str] = None
    # どの便（タブ）に置くか。配送依頼Noがそのままタブ名になることがあり、
    # あとで正しい便へ移せるようにしておく
    source_sheet: Optional[str] = None
    remaining_units: Optional[int] = None
    remaining_qty: Optional[int] = None
    note: Optional[str] = None


@router.delete("/inventory/{item_id}")
def delete_inventory_item(item_id: int, db: Session = Depends(get_db)):
    item = db.query(WelfareInventoryItem).filter(WelfareInventoryItem.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="就労支援在庫が見つかりません")
    db.query(WelfareInventoryMovement).filter(WelfareInventoryMovement.item_id == item_id).delete()
    db.delete(item)
    db.commit()
    return {"ok": True}


@router.post("/inventory/{item_id}/withdraw")
def withdraw_inventory(item_id: int, data: WelfareWithdrawIn, db: Session = Depends(get_db)):
    item = db.query(WelfareInventoryItem).filter(WelfareInventoryItem.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="就労支援在庫が見つかりません")
    if data.qty <= 0:
        raise HTTPException(status_code=400, detail="減算数は1以上で入力してください")
    if data.qty > (item.remaining_qty or 0):
        raise HTTPException(status_code=400, detail="残量を超えて減算できません")
    item.remaining_qty = (item.remaining_qty or 0) - data.qty
    item.withdrawn_qty = (item.withdrawn_qty or 0) + data.qty
    db.add(WelfareInventoryMovement(
        item_id=item.id,
        product_id=item.product_id,
        sku=item.sku,
        movement_type="withdraw",
        name_cn=item.name_cn,
        supplier_spec=item.supplier_spec,
        buy_url=item.buy_url,
        units=data.qty * (item.unit_per_set or 1),
        qty=-data.qty,
        note=data.note,
    ))
    db.commit()
    db.refresh(item)
    return _out(item)


@router.post("/inventory/{item_id}/adjust")
def adjust_inventory(item_id: int, data: WelfareAdjustIn, db: Session = Depends(get_db)):
    item = db.query(WelfareInventoryItem).filter(WelfareInventoryItem.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="就労支援在庫が見つかりません")
    if data.remaining_qty < 0:
        raise HTTPException(status_code=400, detail="残量は0以上で入力してください")

    before = item.remaining_qty or 0
    after = data.remaining_qty
    diff = after - before
    if diff == 0:
        return _out(item)

    item.remaining_qty = after
    db.add(WelfareInventoryMovement(
        item_id=item.id,
        product_id=item.product_id,
        sku=item.sku,
        movement_type="adjust",
        name_cn=item.name_cn,
        supplier_spec=item.supplier_spec,
        buy_url=item.buy_url,
        units=diff * (item.unit_per_set or 1),
        qty=diff,
        note=data.note or f"残量修正: {before} -> {after}",
    ))
    db.commit()
    db.refresh(item)
    return _out(item)


@router.patch("/work-instructions/{instruction_id}")
def update_work_instruction(instruction_id: int, data: WelfareWorkInstructionIn, db: Session = Depends(get_db)):
    row = db.query(WelfareWorkInstruction).filter(WelfareWorkInstruction.id == instruction_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="作業指示が見つかりません")
    if data.product_id is not None:
        row.product_id = data.product_id
    if data.sku is not None:
        row.sku = data.sku
    if data.name_jp is not None:
        row.name_jp = data.name_jp
    if data.source_product_name is not None:
        row.source_product_name = data.source_product_name
    if data.instruction is not None:
        row.instruction = data.instruction
    if data.source_sheet is not None:
        row.source_sheet = data.source_sheet
    if data.remaining_units is not None:
        if data.remaining_units < 0:
            raise HTTPException(status_code=400, detail="残は0以上で入力してください")
        row.remaining_units = data.remaining_units
        row.remaining_qty = data.remaining_units // (row.unit_per_set or 1)
    if data.remaining_qty is not None:
        if data.remaining_qty < 0:
            raise HTTPException(status_code=400, detail="残は0以上で入力してください")
        row.remaining_qty = data.remaining_qty
        row.remaining_units = data.remaining_qty * (row.unit_per_set or 1)
    if data.note is not None:
        row.note = data.note
    db.commit()
    db.refresh(row)
    return _work_out(row)


@router.post("/work-instructions/backfill-products")
def backfill_work_instruction_products(db: Session = Depends(get_db)):
    """product_id未設定の荷受けレコードをbuy_urlで再照合し、SKU・日本語名を埋める"""
    by_url_spec, unique_url, by_url_all, by_sku = _product_indexes(db)
    rows = db.query(WelfareWorkInstruction).filter(WelfareWorkInstruction.product_id.is_(None)).all()
    updated = 0
    for row in rows:
        product, _ = _match_product({
            "buy_url": row.buy_url,
            "supplier_spec": row.supplier_spec or row.color or "",
            "color": row.color or "",
            "size": row.size or "",
        }, by_url_spec, unique_url, by_url_all, by_sku)
        if product:
            row.product_id = product.id
            row.sku = product.sku
            row.name_jp = product.name
            row.unit_per_set = _unit_per_set(product)
            if row.units and row.unit_per_set:
                row.qty = row.units // row.unit_per_set
                row.remaining_qty = (row.remaining_units or row.units) // row.unit_per_set
            updated += 1
    db.commit()
    return {"ok": True, "checked": len(rows), "updated": updated}


@router.post("/work-instructions/rematch")
def rematch_work_instructions(db: Session = Depends(get_db)):
    """未反映の荷受けを、いまの商品マスタでもう一度照合し直す。

    照合は行を作るときに1回だけ走る。あとから商品を登録したり、
    URLの空白を直したり、照合の規則を直しても、既に取り込んだ行は
    古いままになる。ファイルを取り込み直しても、重複防止で行が
    作られないので直らない（実際にここで詰まった）。

    在庫へ反映済みの行は触らない。反映後に紐づけを変えると、
    どの商品の在庫を増やしたのか分からなくなるため。
    """
    by_url_spec, unique_url, by_url_all, by_sku = _product_indexes(db)
    rows = (db.query(WelfareWorkInstruction)
            .filter(WelfareWorkInstruction.is_reflected == False).all())
    changed = []
    for row in rows:
        product, how = _match_product({
            "buy_url": row.buy_url,
            "supplier_spec": row.supplier_spec or row.color or "",
            "color": row.color or "",
            "size": row.size or "",
        }, by_url_spec, unique_url, by_url_all, by_sku)
        if not product or product.id == row.product_id:
            continue
        before = row.sku
        row.product_id = product.id
        row.sku = product.sku
        row.name_jp = product.name
        row.unit_per_set = _unit_per_set(product)
        if row.units and row.unit_per_set:
            row.qty = row.units // row.unit_per_set
            row.remaining_qty = (row.remaining_units or row.units) // row.unit_per_set
        changed.append({"id": row.id, "before": before, "after": product.sku,
                        "name": product.name, "units": row.units,
                        "qty": row.qty, "how": how})
    db.commit()
    return {"ok": True, "checked": len(rows), "changed": changed}


class WelfareWorkBatchUpdateSheet(BaseModel):
    old_sheet: str
    new_sheet: str


@router.post("/work-instructions/batch-update-sheet")
def batch_update_work_sheet(data: WelfareWorkBatchUpdateSheet, db: Session = Depends(get_db)):
    rows = db.query(WelfareWorkInstruction).filter(WelfareWorkInstruction.source_sheet == data.old_sheet).all()
    for r in rows:
        r.source_sheet = data.new_sheet
    db.commit()
    return {"ok": True, "updated": len(rows)}


@router.delete("/work-instructions/{instruction_id}")
def delete_work_instruction(instruction_id: int, db: Session = Depends(get_db)):
    row = db.query(WelfareWorkInstruction).filter(WelfareWorkInstruction.id == instruction_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="作業指示が見つかりません")
    db.delete(row)
    db.commit()
    return {"ok": True}


class WelfareUndoMovementsIn(BaseModel):
    movement_ids: list[int]


@router.post("/undo-movements")
def undo_movements(data: WelfareUndoMovementsIn, db: Session = Depends(get_db)):
    movements = db.query(WelfareInventoryMovement).filter(
        WelfareInventoryMovement.id.in_(data.movement_ids),
        WelfareInventoryMovement.movement_type == "import",
    ).all()
    undone = []
    for m in movements:
        if m.item_id:
            item = db.query(WelfareInventoryItem).filter(WelfareInventoryItem.id == m.item_id).first()
            if item:
                item.total_received_units = max(0, (item.total_received_units or 0) - (m.units or 0))
                item.total_received_qty = max(0, (item.total_received_qty or 0) - (m.qty or 0))
                item.remaining_qty = max(0, (item.remaining_qty or 0) - (m.qty or 0))
        undone.append(m.sku)
        db.delete(m)
    db.commit()
    return {"undone": len(undone), "skus": undone}


class WelfareBulkCreateIn(BaseModel):
    product_ids: list[int] = []
    items: list[dict] = []


@router.post("/inventory/bulk-create")
def bulk_create_inventory(data: WelfareBulkCreateIn, db: Session = Depends(get_db)):
    existing_pids = set(
        r[0] for r in db.query(WelfareInventoryItem.product_id).all() if r[0]
    )
    existing_skus = set(
        r[0] for r in db.query(WelfareInventoryItem.sku).all() if r[0]
    )
    created = []
    for pid in data.product_ids:
        if pid in existing_pids:
            continue
        product = db.query(RakutenProduct).filter(RakutenProduct.id == pid).first()
        if not product:
            continue
        item = WelfareInventoryItem(
            product_id=product.id,
            sku=product.sku,
            name_jp=product.name,
            buy_url=product.buy_url,
            supplier_spec=product.supplier_spec,
            unit_per_set=_unit_per_set(product),
            total_received_units=0,
            total_received_qty=0,
            withdrawn_qty=0,
            remaining_qty=0,
        )
        db.add(item)
        existing_pids.add(pid)
        existing_skus.add(product.sku)
        created.append(product.sku)
    for entry in data.items:
        sku = entry.get("sku", "")
        if not sku or sku in existing_skus:
            continue
        product = db.query(RakutenProduct).filter(RakutenProduct.sku == sku).first()
        item = WelfareInventoryItem(
            product_id=product.id if product else None,
            sku=sku,
            name_jp=entry.get("name_jp") or (product.name if product else ""),
            buy_url=entry.get("buy_url") or (product.buy_url if product else None),
            supplier_spec=entry.get("supplier_spec") or (product.supplier_spec if product else None),
            unit_per_set=entry.get("unit_per_set") or (_unit_per_set(product) if product else 1),
            total_received_units=0,
            total_received_qty=0,
            withdrawn_qty=0,
            remaining_qty=entry.get("remaining_qty", 0),
        )
        db.add(item)
        existing_skus.add(sku)
        if product:
            existing_pids.add(product.id)
        created.append(sku)
    db.commit()
    return {"created": len(created), "skus": created}


@router.post("/inventory/backfill")
def backfill_from_product(db: Session = Depends(get_db)):
    items = db.query(WelfareInventoryItem).filter(
        WelfareInventoryItem.product_id.isnot(None)
    ).all()
    updated = 0
    for item in items:
        product = db.query(RakutenProduct).filter(RakutenProduct.id == item.product_id).first()
        if not product:
            continue
        changed = False
        if product.buy_url and not item.buy_url:
            item.buy_url = product.buy_url
            changed = True
        if product.supplier_spec and not item.supplier_spec:
            item.supplier_spec = product.supplier_spec
            changed = True
        correct_unit = _unit_per_set(product)
        if item.unit_per_set != correct_unit:
            item.unit_per_set = correct_unit
            changed = True
        if changed:
            updated += 1
    db.commit()
    return {"updated": updated}


class WelfareMergeProductsIn(BaseModel):
    keep_sku: str    # 統合先（残す方）
    remove_sku: str  # 統合元（消す方）


@router.post("/inventory/merge-products")
def merge_duplicate_products(data: WelfareMergeProductsIn, db: Session = Depends(get_db)):
    """スペル違いなどで別商品として登録されてしまった重複マスタを統合する。

    remove_sku側の就労支援在庫（残数）をkeep_sku側へ合算し、履歴（荷受け・入出庫）も
    keep_sku側の商品IDに付け替えたうえで、remove_sku側のマスタは非表示化（is_active=False）する。
    """
    keep = db.query(RakutenProduct).filter(RakutenProduct.sku == data.keep_sku, RakutenProduct.is_active == True).first()
    remove = db.query(RakutenProduct).filter(RakutenProduct.sku == data.remove_sku, RakutenProduct.is_active == True).first()
    if not keep:
        raise HTTPException(404, f"統合先SKUが見つかりません: {data.keep_sku}")
    if not remove:
        raise HTTPException(404, f"統合元SKUが見つかりません: {data.remove_sku}")
    if keep.id == remove.id:
        raise HTTPException(400, "同じ商品は統合できません")

    keep_item = db.query(WelfareInventoryItem).filter(WelfareInventoryItem.product_id == keep.id).first()
    remove_item = db.query(WelfareInventoryItem).filter(WelfareInventoryItem.product_id == remove.id).first()

    moved_qty = 0
    if remove_item:
        moved_qty = remove_item.remaining_qty or 0
        if not keep_item:
            keep_item = WelfareInventoryItem(
                product_id=keep.id, sku=keep.sku, name_jp=keep.name,
                buy_url=keep.buy_url, supplier_spec=keep.supplier_spec,
                unit_per_set=_unit_per_set(keep),
                total_received_units=0, total_received_qty=0, withdrawn_qty=0, remaining_qty=0,
            )
            db.add(keep_item)
            db.flush()
        keep_item.total_received_units = (keep_item.total_received_units or 0) + (remove_item.total_received_units or 0)
        keep_item.total_received_qty = (keep_item.total_received_qty or 0) + (remove_item.total_received_qty or 0)
        keep_item.withdrawn_qty = (keep_item.withdrawn_qty or 0) + (remove_item.withdrawn_qty or 0)
        keep_item.remaining_qty = (keep_item.remaining_qty or 0) + (remove_item.remaining_qty or 0)
        # remove_item を消す前に、そこを参照している入出庫履歴をkeep_item側へ
        # 付け替えないと、外部キー制約違反で削除に失敗する
        db.query(WelfareInventoryMovement).filter(WelfareInventoryMovement.item_id == remove_item.id).update(
            {"item_id": keep_item.id}
        )
        db.delete(remove_item)

    # 履歴はkeep側の商品IDへ付け替えて残す（消さない）
    db.query(WelfareInventoryMovement).filter(WelfareInventoryMovement.product_id == remove.id).update(
        {"product_id": keep.id, "sku": keep.sku}
    )
    db.query(WelfareWorkInstruction).filter(WelfareWorkInstruction.product_id == remove.id).update(
        {"product_id": keep.id, "sku": keep.sku}
    )

    remove.is_active = False
    db.commit()

    return {
        "ok": True,
        "keep_sku": keep.sku,
        "removed_sku": remove.sku,
        "moved_remaining_qty": moved_qty,
        "keep_item_remaining_qty": keep_item.remaining_qty if keep_item else 0,
    }


@router.get("/movements")
def list_movements(item_id: Optional[int] = None, limit: int = 200,
                   movement_type: Optional[str] = None, db: Session = Depends(get_db)):
    limit = max(1, min(limit, 5000))
    query = db.query(WelfareInventoryMovement)
    if item_id:
        query = query.filter(WelfareInventoryMovement.item_id == item_id)
    if movement_type:
        query = query.filter(WelfareInventoryMovement.movement_type == movement_type)
    rows = query.order_by(WelfareInventoryMovement.id.desc()).limit(limit).all()
    return [{
        "id": r.id,
        "item_id": r.item_id,
        "sku": r.sku,
        "movement_type": r.movement_type,
        "source_file": r.source_file,
        "source_order_no": r.source_order_no,
        "name_cn": r.name_cn,
        "supplier_spec": r.supplier_spec,
        "buy_url": r.buy_url,
        "units": r.units,
        "qty": r.qty,
        "note": r.note,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]


# ============================================================
# 再梱包の作業依頼（就労支援さん向け）
#
# 従来はスプレッドシートを毎回複製し、作る商品にセット数を書いて渡していた。
# 金額は「セット数 × 1セットあたりの単価」で、月ごとに合計して請求する。
# ============================================================

class PackingOrderIn(BaseModel):
    order_month: Optional[str] = None    # 未指定なら order_date から作る
    order_date: Optional[str] = None
    priority: Optional[int] = None
    task_id: Optional[int] = None        # 作業マスタから作る場合
    source_batch: Optional[str] = None   # どの便の荷受けから作ったか
    sku: Optional[str] = None
    name_jp: Optional[str] = None
    set_qty: Optional[int] = None
    set_count: Optional[int] = None
    unit_price: Optional[float] = None
    packing_material: Optional[str] = None
    packing_method: Optional[str] = None
    note: Optional[str] = None
    status: Optional[str] = None
    completed_count: Optional[int] = None


def _packing_out(r: WelfarePackingOrder) -> dict:
    return {
        "id": r.id,
        "order_month": r.order_month,
        "order_date": r.order_date,
        "priority": r.priority,
        "task_id": r.task_id,
        "source_batch": r.source_batch,
        "sku": r.sku,
        "name_jp": r.name_jp,
        "image_data_url": r.image_data_url,
        "set_qty": r.set_qty,
        "set_count": r.set_count,
        "unit_price": r.unit_price,
        "amount": r.amount,
        "packing_material": r.packing_material,
        "packing_method": r.packing_method,
        "note": r.note,
        "status": r.status,
        "completed_count": r.completed_count,
        "completed_at": r.completed_at.isoformat() if r.completed_at else None,
    }


def _packing_photos(db: Session, rows) -> dict:
    """作業のコード（y47）→ 画像の場所。

    作業は商品ページ単位（y47）で、写真は荷受けの行（色違いごと）に
    base64で入っている。名前と色の内訳だけでは何を作るのか伝わらないので、
    そのページの荷受けで写真のあるものを1件選んで場所だけ返す。
    base64をそのまま一覧に載せると通信量が跳ね上がるので載せない。
    """
    codes = {(getattr(r, "sku", "") or "").strip() for r in rows}
    codes.discard("")
    if not codes:
        return {}
    # 商品SKU（y47_white）→ 商品ページのコード（y47）
    code_by_sku = {p.sku: (p.rakuten_item_url or "").strip()
                   for p in db.query(RakutenProduct.sku,
                                     RakutenProduct.rakuten_item_url).all()
                   if p.sku}
    # 部材（ケース・収納袋）の写真は本体に見えないので後回しにする
    comp = {p.sku for p in db.query(RakutenProduct.sku, RakutenProduct.is_component)
            .filter(RakutenProduct.is_component == True).all()}   # noqa: E712
    hits = (db.query(WelfareWorkInstruction.id, WelfareWorkInstruction.sku)
            .filter(WelfareWorkInstruction.image_data_url.isnot(None),
                    WelfareWorkInstruction.image_data_url != "")
            .order_by(WelfareWorkInstruction.id.desc()).all())
    out: dict[str, str] = {}
    for want_component in (False, True):
        for row_id, sku in hits:
            sku = (sku or "").strip()
            code = code_by_sku.get(sku) or sku
            if code not in codes or code in out:
                continue
            if (sku in comp) is not want_component:
                continue
            out[code] = f"/api/welfare/work-instructions/{row_id}/image"
    return out


def _month_of(date_str: str | None) -> str:
    d = (date_str or "").strip()
    if len(d) >= 7:
        return d[:7]
    return datetime.now().strftime("%Y-%m")


def _calc_amount(set_count, unit_price) -> float:
    return round((set_count or 0) * (unit_price or 0), 2)


@router.get("/packing-orders")
def list_packing_orders(
    month: Optional[str] = None,
    status: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """作業依頼を返す。month(YYYY-MM)で絞ると請求の単位になる。

    並びは 依頼日の新しい順 → その日の中で優先順位。
    日ごとにまとまっていないと、いつ頼んだ分なのか追えなくなる。
    優先順位が空の行はその日の後ろに送る（上から順に作業するため）。
    """
    q = db.query(WelfarePackingOrder)
    if month:
        q = q.filter(WelfarePackingOrder.order_month == month)
    if status:
        q = q.filter(WelfarePackingOrder.status == status)
    rows = q.all()
    # 日付は新しい順、同じ日の中は優先順位の小さい順。
    # 日付だけ逆向きにしたいので、いったん日付で並べてから優先順位で並べ直す
    # （Pythonの sort は安定なので、後の並べ替えで前の順序が保たれる）
    rows.sort(key=lambda r: (
        r.priority if r.priority is not None else 9999,
        r.id,
    ))
    rows.sort(key=lambda r: (r.order_date or ""), reverse=True)

    photos = _packing_photos(db, rows)
    items = [_packing_out(r) for r in rows]
    for it in items:
        it["photo_url"] = photos.get((it.get("sku") or "").strip(), "")
    total = round(sum(r.amount or 0 for r in rows), 2)
    total_sets = sum(r.set_count or 0 for r in rows)
    return {
        "items": items,
        "month": month,
        "total_amount": total,
        "total_sets": total_sets,
        "count": len(items),
    }


@router.get("/packing-orders/months")
def packing_order_months(db: Session = Depends(get_db)):
    """月ごとの合計。請求書を作るときの一覧に使う。"""
    rows = db.query(WelfarePackingOrder).all()
    by_month: dict[str, dict] = {}
    for r in rows:
        m = r.order_month or _month_of(r.order_date)
        e = by_month.setdefault(m, {"month": m, "count": 0, "sets": 0, "amount": 0.0})
        e["count"] += 1
        e["sets"] += r.set_count or 0
        e["amount"] += r.amount or 0
    out = sorted(by_month.values(), key=lambda x: x["month"], reverse=True)
    for e in out:
        e["amount"] = round(e["amount"], 2)
    return {"months": out}


@router.post("/packing-orders")
def create_packing_order(data: PackingOrderIn, db: Session = Depends(get_db)):
    """作業依頼を1件作る。

    梱包材・梱包方法・単価・1セットの数は、指定が無ければ作業マスタから引く。
    毎回同じ内容を入力し直さなくてよいようにするため。
    引いた値は依頼側に控える（後からマスタを直しても過去の請求額が動かないように）。
    """
    task = None
    if data.task_id:
        task = db.query(WelfarePackingTask).filter(
            WelfarePackingTask.id == data.task_id).first()
        if not task:
            raise HTTPException(404, "作業マスタが見つかりません")

    def pick(value, attr, default=None):
        if value is not None and value != "":
            return value
        if task is not None:
            v = getattr(task, attr, None)
            if v is not None and v != "":
                return v
        return default

    order_date = (data.order_date or datetime.now().strftime("%Y-%m-%d")).strip()
    set_count = data.set_count or 0
    unit_price = pick(data.unit_price, "unit_price", 0) or 0

    name = pick(data.name_jp, "name", "")
    if not name:
        raise HTTPException(400, "作業を選ぶか、作業名を入れてください")

    row = WelfarePackingOrder(
        order_month=(data.order_month or _month_of(order_date)),
        order_date=order_date,
        priority=data.priority,
        task_id=task.id if task else None,
        source_batch=(data.source_batch or ""),
        sku=pick(data.sku, "sku", ""),
        name_jp=name,
        set_qty=pick(data.set_qty, "set_qty", 0) or 0,
        set_count=set_count,
        unit_price=unit_price,
        amount=_calc_amount(set_count, unit_price),
        packing_material=pick(data.packing_material, "packing_material", ""),
        packing_method=pick(data.packing_method, "packing_method", ""),
        note=data.note or "",
        status=data.status or "open",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _packing_out(row)


@router.patch("/packing-orders/{order_id:int}")
def update_packing_order(order_id: int, data: PackingOrderIn, db: Session = Depends(get_db)):
    row = db.query(WelfarePackingOrder).filter(WelfarePackingOrder.id == order_id).first()
    if not row:
        raise HTTPException(404, "作業依頼が見つかりません")

    for field in ("order_month", "order_date", "priority", "sku", "name_jp",
                  "set_qty", "set_count", "unit_price", "packing_material",
                  "packing_method", "note", "completed_count"):
        v = getattr(data, field, None)
        if v is not None:
            setattr(row, field, v)

    if data.status is not None:
        row.status = data.status
        if data.status == "done" and row.completed_at is None:
            row.completed_at = datetime.now(timezone.utc)
            # 実績が未入力なら依頼数どおり作れたものとして扱う
            if not row.completed_count:
                row.completed_count = row.set_count
        if data.status != "done":
            row.completed_at = None

    # 金額は常に セット数 × 単価 で置き直す（手で編集させると請求がずれる）
    row.amount = _calc_amount(row.set_count, row.unit_price)
    if row.order_date and not row.order_month:
        row.order_month = _month_of(row.order_date)

    db.commit()
    db.refresh(row)
    return _packing_out(row)


@router.delete("/packing-orders/{order_id:int}")
def delete_packing_order(order_id: int, db: Session = Depends(get_db)):
    row = db.query(WelfarePackingOrder).filter(WelfarePackingOrder.id == order_id).first()
    if not row:
        raise HTTPException(404, "作業依頼が見つかりません")
    db.delete(row)
    db.commit()
    return {"deleted": order_id}


# ============================================================
# 再梱包の作業マスタ
#
# 「この商品はこう梱包する」を1件1作業として持つ。商品マスタとは分けている。
# 同じ商品でも入数違いで作業が分かれたり、逆にマスタに無い作業もあるため。
# ============================================================

class PackingTaskIn(BaseModel):
    name: Optional[str] = None
    sku: Optional[str] = None
    set_qty: Optional[int] = None
    unit_price: Optional[float] = None
    packing_material: Optional[str] = None
    packing_method: Optional[str] = None
    note: Optional[str] = None
    sort_order: Optional[int] = None
    is_active: Optional[bool] = None


def _task_out(t: WelfarePackingTask, product: RakutenProduct | None = None) -> dict:
    return {
        "id": t.id,
        "name": t.name,
        "sku": t.sku,
        "product_name": (product.name if product else None),
        "set_qty": t.set_qty,
        "unit_price": t.unit_price,
        "packing_material": t.packing_material,
        "packing_method": t.packing_method,
        "note": t.note,
        "sort_order": t.sort_order,
        "source": t.source,
        "is_active": t.is_active,
    }


@router.get("/packing-tasks")
def list_packing_tasks(
    q: Optional[str] = None,
    include_inactive: bool = False,
    db: Session = Depends(get_db),
):
    """作業マスタ一覧。sku があれば商品マスタの名前も添えて返す（確認用）。"""
    query = db.query(WelfarePackingTask)
    if not include_inactive:
        query = query.filter(WelfarePackingTask.is_active == True)
    rows = query.all()

    if q:
        kw = q.strip().lower()
        rows = [t for t in rows
                if kw in (t.name or "").lower() or kw in (t.sku or "").lower()]

    # SKUごとの商品名を1回で引く（表示の確認用なので厳密でなくてよい）
    skus = {(t.sku or "").strip() for t in rows if (t.sku or "").strip()}
    products: dict[str, RakutenProduct] = {}
    if skus:
        found = db.query(RakutenProduct).filter(
            RakutenProduct.is_active == True).all()
        for p in found:
            code = (p.rakuten_item_url or "").strip() or p.sku
            if code in skus and code not in products:
                products[code] = p

    rows.sort(key=lambda t: (t.sort_order or 0, t.name or ""))
    return {"tasks": [_task_out(t, products.get((t.sku or "").strip())) for t in rows]}


@router.post("/packing-tasks")
def create_packing_task(data: PackingTaskIn, db: Session = Depends(get_db)):
    if not (data.name or "").strip():
        raise HTTPException(400, "作業名を入れてください")
    row = WelfarePackingTask(
        name=data.name.strip(),
        sku=(data.sku or "").strip(),
        set_qty=data.set_qty,
        unit_price=data.unit_price or 0,
        packing_material=data.packing_material or "",
        packing_method=data.packing_method or "",
        note=data.note or "",
        sort_order=data.sort_order or 0,
        source="manual",
        is_active=True if data.is_active is None else data.is_active,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _task_out(row)


@router.patch("/packing-tasks/{task_id:int}")
def update_packing_task(task_id: int, data: PackingTaskIn, db: Session = Depends(get_db)):
    row = db.query(WelfarePackingTask).filter(WelfarePackingTask.id == task_id).first()
    if not row:
        raise HTTPException(404, "作業マスタが見つかりません")
    for field in ("name", "sku", "set_qty", "unit_price", "packing_material",
                  "packing_method", "note", "sort_order", "is_active"):
        v = getattr(data, field, None)
        if v is not None:
            setattr(row, field, v)
    db.commit()
    db.refresh(row)
    return _task_out(row)


@router.delete("/packing-tasks/{task_id:int}")
def delete_packing_task(task_id: int, db: Session = Depends(get_db)):
    """使わなくなった作業は無効にする。過去の依頼は残したいので削除はしない。"""
    row = db.query(WelfarePackingTask).filter(WelfarePackingTask.id == task_id).first()
    if not row:
        raise HTTPException(404, "作業マスタが見つかりません")
    row.is_active = False
    db.commit()
    return {"deactivated": task_id}


@router.post("/packing-tasks/bulk")
def bulk_upsert_packing_tasks(
    data: list[PackingTaskIn],
    deactivate_missing: bool = False,
    db: Session = Depends(get_db),
):
    """作業マスタをまとめて登録する。同じ作業名があれば上書きする。

    deactivate_missing=true のときは、送ったリストに無い作業を無効にする。
    取り込む内容を減らしたときに、前回入れた分を画面から消すために使う。
    削除ではなく無効化なのは、過去の依頼から辿れるようにしておくため。

    ただし無効にするのは取り込みで作った作業(source="seed")だけ。
    画面から手で足した作業（郵便書簡・封筒など商品でないもの）は
    取り込みリストに載らないので、一緒に消してしまわないようにする。
    """
    created = updated = 0
    sent_names = {(i.name or "").strip() for i in data if (i.name or "").strip()}
    for i, item in enumerate(data):
        name = (item.name or "").strip()
        if not name:
            continue
        row = db.query(WelfarePackingTask).filter(
            WelfarePackingTask.name == name).first()
        if row is None:
            row = WelfarePackingTask(name=name)
            db.add(row)
            created += 1
        else:
            updated += 1
        row.sku = (item.sku or "").strip()
        row.set_qty = item.set_qty
        row.unit_price = item.unit_price or 0
        row.packing_material = item.packing_material or ""
        row.packing_method = item.packing_method or ""
        row.note = item.note or ""
        row.sort_order = item.sort_order if item.sort_order is not None else i
        row.source = "seed"
        row.is_active = True

    deactivated = 0
    if deactivate_missing:
        for row in db.query(WelfarePackingTask).filter(
                WelfarePackingTask.is_active == True,
                WelfarePackingTask.source == "seed").all():
            if (row.name or "").strip() not in sent_names:
                row.is_active = False
                deactivated += 1

    db.commit()
    return {"created": created, "updated": updated, "deactivated": deactivated}


@router.get("/packing-orders/candidates")
def packing_order_candidates(
    batch: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """荷受けで「作業」指示が付いた商品から、作業依頼の候補を作って返す。

    便（荷受けを取り込んだ日）ごとに分けて返す。全期間をまとめると
    過去の未処理分まで積み上がって、どの便の話か分からなくなるため。
    batch("M/D")を渡すとその便だけを返す。

    荷受けのSKUは色・サイズ違いまで分かれている（y48_glay-s）が、
    作業マスタは商品ページ単位（y48）なので、rakuten_item_url で寄せる。
    同じ作業に当たる荷受け行は1つにまとめる（色違いをまとめて何セット作るか）。

    セット数は荷受けの「残」をそのまま使う。残は取り込み時に
    単品数 ÷ 換算（1セットの入数）で既にセット数へ直してあるので、
    ここで入数を割り直すと二重になる。
    """
    # 過去の便は別で管理済みなので候補に出さない。
    # 荷受けの記録（指示・残・入荷日）はそのまま残す。
    hide = db.query(WelfareSetting).filter(
        WelfareSetting.key == "packing_hide_before").first()
    hide_before = (hide.value or "").strip() if hide else ""

    tasks = db.query(WelfarePackingTask).filter(
        WelfarePackingTask.is_active == True).all()
    task_by_code = {}
    for t in tasks:
        code = (t.sku or "").strip()
        if code:
            task_by_code.setdefault(code, t)
    if not task_by_code:
        return {"candidates": [], "message": "作業マスタが未登録です"}

    # 商品SKU → 商品ページのコード
    code_by_sku = {}
    # セット組みの部材（耳栓のケース・介護シューズの収納袋など）。
    # セットの片割れなので、これを数えるとセット数が二重になる
    is_component_sku = set()
    # 詰め合わせ（4色セットなど）。色ごとの行の「残」を足すと
    # セット数が色数ぶん増えてしまうので、個数から数え直す
    assorted_sku: dict[str, int] = {}
    # 色違いを1つずつ詰めるセット（4色セット）。色ごとに荷受けの行が
    # 分かれていて、1行ぶんがそのままセット数になる。足すと色数ぶん
    # 増える（50×4色＝200セットと出ていたが、作れるのは50セット）
    multi_spec_sku: dict[str, int] = {}
    for p in db.query(RakutenProduct).all():
        _n = _multi_spec_count(p)
        if _n >= 2:
            multi_spec_sku[p.sku] = _n
        if not (p.supplier_spec or "").strip() and _unit_per_set(p) > 1:
            assorted_sku[p.sku] = _unit_per_set(p)
        code = (p.rakuten_item_url or "").strip()
        if code:
            code_by_sku[p.sku] = code
        if p.is_component:
            is_component_sku.add(p.sku)

    def code_of(sku: str) -> str:
        s = (sku or "").strip()
        if not s:
            return ""
        if s in code_by_sku:
            return code_by_sku[s]
        if s in task_by_code:
            return s
        base = re.split(r"[_-]", s, maxsplit=1)[0]
        return base if base in task_by_code else ""

    # 同じ便から二重に依頼を作らないよう、依頼済みの (便, 作業) を控える。
    # 便が違えば同じ作業でも候補に出す（別の便で同じ商品が来たとき、
    # 前の依頼がまだ作業中でも気づけるようにするため）。
    # 依頼した便は、依頼を作ったときの荷受け側の便ラベルを note に持たせている
    ordered_pairs = {
        (o.source_batch or "", o.task_id)
        for o in db.query(WelfarePackingOrder).all()
        if o.task_id
    }

    grouped: dict[int, dict] = {}
    no_instruction: list = []
    # 画像（base64）は使わないので読まない。全行ぶん載せるとメモリを食う
    rows = db.query(WelfareWorkInstruction).options(
        defer(WelfareWorkInstruction.image_data_url)).all()
    for r in rows:
        remaining = r.remaining_qty or 0
        if remaining <= 0:
            continue
        # 荷受け画面と同じく、取り込んだ日を便の名前にする
        ts = r.created_at or r.updated_at
        # 記録はUTC。そのまま日付にすると朝9時前の取り込みが前日の便になり、
        # 荷受けタブ（日本時間）と便の名前が食い違うので、日本時間に直す
        if ts:
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            ts = ts.astimezone(JST)
        label = f"{ts.month}/{ts.day}" if ts else "(日付なし)"
        if batch and label != batch:
            continue
        # 指定日以前の便は出さない（別で管理済みの分）
        if hide_before and ts and ts.strftime("%Y-%m-%d") <= hide_before:
            continue
        # 「作業」を含む指示だけが対象（保管だけの行は再梱包しない）
        if "作業" not in str(r.instruction or ""):
            # 指示が空のまま埋もれると、届いているのに作業依頼に出てこない。
            # 作業マスタに当たる商品なら、拾い漏れとして画面に出す
            if not str(r.instruction or "").strip() and code_of(r.sku):
                no_instruction.append({
                    "batch": label, "sku": r.sku or "",
                    "name_jp": r.name_jp or "", "qty": remaining,
                    "id": r.id,
                })
            continue
        code = code_of(r.sku)
        if not code:
            continue
        task = task_by_code.get(code)
        if task is None:
            continue
        if (label, task.id) in ordered_pairs:
            continue

        e = grouped.setdefault((label, task.id), {
            "batch": label,
            "batch_sort": ts.strftime("%Y-%m-%d") if ts else "",
            "task_id": task.id,
            "task_name": task.name,
            "sku": code,
            "set_qty": task.set_qty,
            "unit_price": task.unit_price or 0,
            "packing_material": task.packing_material,
            "packing_method": task.packing_method,
            "remaining_qty": 0,
            "sources": [],
        })
        # 部材はセット数に数えない（金額が倍になってしまう）。
        # 何が何個届いているかは分かるよう、内訳には残す
        part = r.sku in is_component_sku
        if not part:
            if r.sku in assorted_sku:
                # 詰め合わせは、あとで個数から数え直す（ここでは足さない）
                e.setdefault("assorted_units", {})
                cur = e["assorted_units"].setdefault(
                    r.sku, {"units": 0, "rem": 0, "rows": 0})
                cur["units"] += int(r.remaining_units
                                    if r.remaining_units is not None
                                    else (r.units or 0))
                cur["rem"] += remaining
                cur["rows"] += 1
            elif r.sku in multi_spec_sku:
                # 色ごとに分けて覚えておき、あとでいちばん少ない色に合わせる
                spec = (r.supplier_spec or r.color or "").strip() or f"#{r.id}"
                m = e.setdefault("multi_specs", {}).setdefault(r.sku, {})
                m[spec] = m.get(spec, 0) + remaining
            else:
                e["remaining_qty"] += remaining
        e["sources"].append({
            "sku": r.sku,
            "name_jp": r.name_jp,
            "remaining_qty": remaining,
            "order_date": r.order_date,
            "is_component": part,
            "assorted": r.sku in assorted_sku,
            # 何個で1セットか。同じ作業の中で違うことがある
            # （キッチンタオルの「4枚セット」4個で1 と「4色セット」1個で1）
            "unit_per_set": int(r.unit_per_set or 1),
        })

    by_batch: dict[str, dict] = {}
    for e in grouped.values():
        # 作業マスタは商品ページ単位（y47）なので、色違いが1件にまとまる。
        # 「キッチンタオル4枚セット」だけでは何色を作るのか分からないので、
        # 荷受けの商品名（色が入っている）ごとの内訳を添える。
        # 詰め合わせは、色ごとの行を足した個数を入数で割ってセット数にする
        for sku_, v_ in (e.get("assorted_units") or {}).items():
            unit_ = assorted_sku.get(sku_, 1) or 1
            # 色ごとに行が分かれているときだけ、個数から数え直す。
            # 1行しかないなら、手で直した「残」をそのまま信じる
            e["remaining_qty"] += (v_["units"] // unit_ if v_["rows"] > 1
                                   else v_["rem"])
        # 4色セットのセット数。残の入れ方が2通りあるので、それぞれに合わせる
        #   ・色ごとに入れてある（50/50/50/50）→ いちばん少ない色までしか作れない
        #   ・1行に合計だけ入れてある（200と0が3つ）→ 色数で割る
        # どちらも50セット。足して200にしていたのを直した
        multi_sets = {}
        for sku_, by_spec in (e.get("multi_specs") or {}).items():
            n_spec = multi_spec_sku.get(sku_, 1) or 1
            vals = list(by_spec.values())
            if not vals:
                continue
            multi_sets[sku_] = (min(vals) if len(vals) >= n_spec
                                else sum(vals) // n_spec)
        for n_ in multi_sets.values():
            e["remaining_qty"] += n_

        by_name: dict[str, dict] = {}
        for sc in e["sources"]:
            nm = (sc.get("name_jp") or sc.get("sku") or "").strip()
            cur = by_name.setdefault(nm, {"qty": 0,
                                          "is_component": sc.get("is_component"),
                                          "assorted": sc.get("assorted"),
                                          "unit": sc.get("unit_per_set") or 1})
            cur["qty"] += sc.get("remaining_qty") or 0
        # 4色セットの内訳は、色ごとの行を1つにまとめて作れるセット数で出す
        for sku_, by_spec in (e.get("multi_specs") or {}).items():
            nm_ = next((sc.get("name_jp") or sc.get("sku") or ""
                        for sc in e["sources"] if sc.get("sku") == sku_), "")
            nm_ = (nm_ or sku_).strip()
            if nm_ in by_name:
                by_name[nm_]["qty"] = multi_sets.get(sku_, 0)
                by_name[nm_]["multi"] = multi_spec_sku.get(sku_, len(by_spec))
        # 詰め合わせの内訳は、足し合わせたセット数に置き換える
        for sku_, v_ in (e.get("assorted_units") or {}).items():
            if v_["rows"] <= 1:
                continue
            unit_ = assorted_sku.get(sku_, 1) or 1
            sets_ = v_["units"] // unit_
            for k, v in by_name.items():
                if v.get("assorted"):
                    v["qty"] = sets_
        e["breakdown"] = [{"name": k, "qty": v["qty"],
                           "is_component": v["is_component"],
                           "unit_per_set": v.get("unit") or 1,
                           "multi_specs": v.get("multi") or 0}
                          for k, v in by_name.items()]
        # 作り方が混ざっている作業は、内訳に「◯個で1セット」を添える。
        # 「キッチンタオル4枚セット（4個で1）」と「4色セット（1個で1）」が
        # 1行に並ぶと、全部4枚セットで作ってしまいかねない
        _units = {(v.get("unit") or 1) for v in by_name.values()
                  if not v["is_component"]}
        _mixed = len(_units) > 1

        def _part(k, v):
            s_ = f"{k} {v['qty']}"
            if v["is_component"]:
                return s_ + "（部材）"
            if v.get("multi"):
                # 4色セットは「何個で1」では伝わらない。色をそろえて1セット
                return s_ + f"（{v['multi']}色そろえて1セット）"
            if _mixed:
                s_ += f"（{v.get('unit') or 1}個で1セット）"
            return s_
        e["breakdown_label"] = "／".join(_part(k, v) for k, v in by_name.items())
        # 荷受けの「残」はすでにセット数へ換算済み（残(単品) ÷ 換算 = 残(セット)）。
        # ここでさらに1セットの入数で割ると二重に割ることになる。
        # 例: ガーゼ 2400枚 → 残200セット。これを12で割って16になっていた
        e["suggested_set_count"] = int(e["remaining_qty"])
        e["suggested_amount"] = round(e["suggested_set_count"] * (e["unit_price"] or 0), 2)
        b = by_batch.setdefault(e["batch"], {
            "batch": e["batch"],
            "batch_sort": e["batch_sort"],
            "items": [],
        })
        b["items"].append(e)

    batches = sorted(by_batch.values(), key=lambda x: x["batch_sort"], reverse=True)
    for b in batches:
        b["items"].sort(key=lambda x: -x["suggested_amount"])
        b["count"] = len(b["items"])
        # 候補の段階でも写真を出す。名前だけでは選び間違える
        from types import SimpleNamespace as _NS
        _ph = _packing_photos(db, [_NS(sku=i.get("sku")) for i in b["items"]])
        for i in b["items"]:
            i["photo_url"] = _ph.get((i.get("sku") or "").strip(), "")
        b["total_amount"] = round(sum(x["suggested_amount"] for x in b["items"]), 2)

    return {
        "batches": batches,
        # 便を指定して呼ばれたときは、その便の中身をそのまま使えるようにする
        "candidates": batches[0]["items"] if (batch and batches) else [],
        # 指示が付いていないせいで候補に出せなかったもの。
        # 黙って落とすと、届いているのに作業依頼が出ないまま埋もれる
        "no_instruction": no_instruction,
    }


class PackingHideBeforeIn(BaseModel):
    # "YYYY-MM-DD"。この日以前に取り込んだ便は作業依頼の候補に出さない。
    # 空にすると全部出る（元に戻す）
    date: Optional[str] = None


@router.get("/packing-orders/hide-before")
def get_packing_hide_before(db: Session = Depends(get_db)):
    row = db.query(WelfareSetting).filter(
        WelfareSetting.key == "packing_hide_before").first()
    return {"date": (row.value if row else "") or ""}


@router.put("/packing-orders/hide-before")
def set_packing_hide_before(data: PackingHideBeforeIn, db: Session = Depends(get_db)):
    """作業依頼の候補をどこから出すかを決める。

    過去分をスプレッドシートで管理していて、ここに出す必要がないときに使う。
    荷受けの記録には触らないので、あとから日付を戻せば元どおり出る。
    """
    value = (data.date or "").strip()
    row = db.query(WelfareSetting).filter(
        WelfareSetting.key == "packing_hide_before").first()
    if not row:
        row = WelfareSetting(key="packing_hide_before")
        db.add(row)
    row.value = value
    db.commit()
    return {"ok": True, "date": value}
