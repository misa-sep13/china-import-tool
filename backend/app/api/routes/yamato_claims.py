"""ヤマトの破損・紛失で、代品の代金を請求する画面の口。

楽天の注文番号 → 請求書PDF → ヤマトへメール、までを1つの画面で行う。
送ったメールは取り消せないので、送信は社長が画面のボタンを押したときだけ。
"""
import base64
import json
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.yamato_claim import YamatoClaim, YamatoClaimSetting
from app.services import mailer
from app.services import rakuten_inquiry as rinq
from app.services import yamato_claim as svc

router = APIRouter(prefix="/yamato-claims", tags=["yamato-claims"])

JST = timezone(timedelta(hours=9))
MAX_PHOTOS = 6
MAX_PHOTO_BYTES = 10 * 1024 * 1024      # 合計。これを超えると相手のサーバーに断られやすい


def _setting(db) -> tuple:
    row = db.query(YamatoClaimSetting).first()
    data = json.loads(row.data) if row and row.data else {}
    return row, {k: data.get(k) or "" for k in svc.FIELDS}


def _missing(row, s) -> list:
    out = [k for k in svc.FIELDS if not s[k]]
    if not row or not row.stamp:
        out.append("stamp")
    return out


def _dict(c: YamatoClaim) -> dict:
    return {
        "id": c.id, "kind": c.kind, "kind_label": svc.KINDS.get(c.kind, c.kind),
        "order_number": c.order_number, "tracking": c.tracking,
        "lines": json.loads(c.lines or "[]"),
        "invoice_date": c.invoice_date.isoformat(), "total": c.total,
        "file_name": c.file_name, "mail_to": c.mail_to, "photos": c.photos or 0,
        "status": c.status, "error": c.error, "note": c.note,
        "sent_at": c.sent_at.isoformat() if c.sent_at else None,
        "paid_at": c.paid_at.isoformat() if c.paid_at else None,
    }


@router.get("")
def list_(db: Session = Depends(get_db)):
    row, s = _setting(db)
    rows = db.query(YamatoClaim).order_by(YamatoClaim.id.desc()).limit(200).all()
    return {
        "items": [_dict(c) for c in rows],
        "mail_to": s["mail_to"],
        "missing": _missing(row, s),
        "mail_configured": mailer.is_configured(),
        "today": datetime.now(JST).date().isoformat(),
    }


class SettingIn(BaseModel):
    data: dict
    stamp_base64: Optional[str] = None


@router.put("/settings")
def put_settings(body: SettingIn, db: Session = Depends(get_db)):
    row, s = _setting(db)
    if not row:
        row = YamatoClaimSetting()
        db.add(row)
    s.update({k: str(v).strip("\n") for k, v in body.data.items() if k in svc.FIELDS})
    row.data = json.dumps(s, ensure_ascii=False)
    if body.stamp_base64:
        raw = base64.b64decode(body.stamp_base64)
        if not raw.startswith(b"\x89PNG"):
            raise HTTPException(400, "角印はPNG画像にしてください")
        row.stamp = raw
    db.commit()
    return {"ok": True, "missing": _missing(row, s)}


def _last_names(db) -> dict:
    """前に同じ商品を請求したときの品名。毎回打ち直さずに済むように。"""
    out = {}
    for c in db.query(YamatoClaim).filter(YamatoClaim.status == "sent").order_by(YamatoClaim.id):
        for x in json.loads(c.lines or "[]"):
            if x.get("manage_number"):
                out[x["manage_number"]] = x["name"]
    return out


@router.get("/order")
async def order(number: str, db: Session = Depends(get_db)):
    """楽天の注文を読む（読むだけ）。伝票番号・商品・売価を画面に入れるため。"""
    from app.api.routes.rakuten import _get_or_create_settings
    from app.models.rakuten_product import RakutenProduct
    from app.services import rakuten_rms

    number = number.strip()
    st = _get_or_create_settings(db)
    if not st.rms_service_secret or not st.rms_license_key:
        raise HTTPException(400, "楽天のAPIキーが設定されていません")
    try:
        res = await rakuten_rms._post_rms(
            "/2.0/order/getOrder", {"orderNumberList": [number], "version": 10},
            rakuten_rms._auth_header(st.rms_service_secret, st.rms_license_key), timeout=30)
    except Exception as e:
        raise HTTPException(502, f"楽天につながりませんでした（{type(e).__name__}）")
    if not res.is_success:
        raise HTTPException(502, f"楽天から注文を読めませんでした（{res.status_code}）")
    orders = res.json().get("OrderModelList") or []
    if not orders:
        raise HTTPException(404, "この注文番号は見つかりませんでした")
    o = orders[0]

    # マスタの rakuten_item_url は商品管理番号、sku はSKU管理番号
    names, prices, by_item = {}, {}, {}
    for url, sku, name, price in db.query(
            RakutenProduct.rakuten_item_url, RakutenProduct.sku,
            RakutenProduct.name, RakutenProduct.selling_price):
        if not url:
            continue
        if name:
            names.setdefault(url, name)
        if price:
            prices[(url, str(sku or ""))] = int(price)
            by_item.setdefault(url, set()).add(int(price))
    last = _last_names(db)
    items, ships = [], []
    for pkg in o.get("PackageModelList") or []:
        for it in pkg.get("ItemModelList") or []:
            manage = str(it.get("manageNumber") or it.get("itemNumber") or "")
            skus = it.get("SkuModelList") or []
            variant = str((skus[0].get("variantId") if skus else "") or "")
            # 単価の初期値はマスタの税込価格。型で価格が違い、どの型か
            # 決められないときは、注文の売価を使う
            master = prices.get((manage, variant))
            if master is None and len(by_item.get(manage, ())) == 1:
                master = next(iter(by_item[manage]))
            items.append({
                "manage_number": manage,
                "title": it.get("itemName") or "",
                "name": last.get(manage) or names.get(manage) or (it.get("itemName") or "")[:20],
                "units": it.get("units") or 1,
                "price": master or int(it.get("price") or 0),
                "from_master": bool(master),
                # 0:税抜 1:税込
                "tax_included": bool(master) or it.get("includeTaxFlag") == 1,
                "tax_rate": it.get("taxRate"),
            })
    for sh in rakuten_rms._shipping_rows(o):
        t = svc.normalize_tracking(sh["shipping_number"])
        if t and t not in [x["tracking"] for x in ships]:
            ships.append({"tracking": t, "date": sh["shipping_date"]})
    return {"order_number": number, "order_date": str(o.get("orderDatetime") or "")[:10],
            "items": items, "shipments": ships}


def _keys(db) -> tuple:
    from app.api.routes.rakuten import _get_or_create_settings
    st = _get_or_create_settings(db)
    if not st.rms_service_secret or not st.rms_license_key:
        raise HTTPException(400, "楽天のAPIキーが設定されていません")
    return st.rms_service_secret, st.rms_license_key


@router.get("/inquiries")
async def inquiries(days: int = 30, db: Session = Depends(get_db)):
    """楽天の問い合わせ。レビュープレゼントの応募は除く。"""
    try:
        raw = await rinq.fetch_list(*_keys(db), days=max(1, min(days, 90)))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"楽天の問い合わせを読めませんでした（{type(e).__name__}）")
    claimed = {c[0] for c in db.query(YamatoClaim.order_number).filter(
        YamatoClaim.status == "sent", YamatoClaim.order_number.isnot(None))}
    out = []
    for x in raw:
        r = rinq.summarize(x)
        if r["review"] and not r["guess"]:
            continue
        out.append({k: r[k] for k in ("number", "order_number", "user_name", "category",
                                      "date", "completed", "message", "guess")}
                   | {"photos": len(r["photos"]), "claimed": r["order_number"] in claimed})
    out.sort(key=lambda r: r["date"], reverse=True)
    return {"items": out}


@router.get("/inquiries/{number}")
async def inquiry(number: str, db: Session = Depends(get_db)):
    try:
        d = await rinq.fetch_one(*_keys(db), number=number)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"楽天の問い合わせを読めませんでした（{type(e).__name__}）")
    if not d:
        raise HTTPException(404, "この問い合わせは見つかりませんでした")
    return rinq.summarize(d)


@router.get("/inquiry-photo")
async def inquiry_photo(path: str, db: Session = Depends(get_db)):
    try:
        raw = await rinq.fetch_photo(*_keys(db), path=path)
    except rinq.PhotoNotAllowed:
        raise HTTPException(409, "楽天の写真を読む許可がまだありません")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"写真を読めませんでした（{type(e).__name__}）")
    kind = ("image/jpeg" if raw.startswith(b"\xff\xd8") else
            "image/png" if raw.startswith(b"\x89PNG") else "application/octet-stream")
    return Response(raw, media_type=kind, headers={"X-Content-Type-Options": "nosniff"})


@router.get("/debug-mail")
def debug_mail(days: int = 60):
    """調べ用：お客様からのメールが受信箱にあるか。件数だけ返す。あとで消す。"""
    from collections import Counter
    from app.services import permit_mail
    c = Counter()
    for m in permit_mail.scan_new_from(["rakuten"], [], [], days=days, cap=300, headers_only=True):
        a = m["mail_from"].rsplit("@", 1)[-1].strip("> ")
        c[a] += 1
    return dict(c)


class LineIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    qty: int = Field(ge=1, le=999)
    unit_price: int = Field(ge=1, le=1_000_000)
    manage_number: Optional[str] = None


class ClaimIn(BaseModel):
    kind: str
    tracking: str
    order_number: Optional[str] = None
    invoice_date: Optional[date] = None
    lines: List[LineIn] = Field(min_length=1, max_length=svc.MAX_LINES)
    # 送信のときだけ使う
    mail_to: Optional[str] = None
    subject: Optional[str] = None
    body: Optional[str] = None
    again: bool = False


def _prepare(db, data: ClaimIn) -> dict:
    if data.kind not in svc.KINDS:
        raise HTTPException(400, "破損か紛失かを選んでください")
    tracking = svc.normalize_tracking(data.tracking)
    if len(tracking) != 12:
        raise HTTPException(400, "伝票番号は12桁で入れてください")
    lines = [x.model_dump() for x in data.lines]
    for x in lines:
        x["name"] = x["name"].strip()
        if not x["name"]:
            raise HTTPException(400, "品名を入れてください")
    row, s = _setting(db)
    miss = _missing(row, s)
    if miss:
        raise HTTPException(400, "請求書の自社情報が足りません：" + "、".join(miss))
    d = data.invoice_date or datetime.now(JST).date()
    same_day = db.query(YamatoClaim).filter(
        YamatoClaim.kind == data.kind, YamatoClaim.invoice_date == d,
        YamatoClaim.status != "failed").count()
    return {"kind": data.kind, "tracking": tracking, "lines": lines, "date": d,
            "setting": s, "stamp": row.stamp,
            "file_name": svc.file_name(data.kind, d, same_day + 1)}


def _already(db, tracking):
    return db.query(YamatoClaim).filter(
        YamatoClaim.tracking == tracking,
        YamatoClaim.status.in_(("sent", "sending"))).order_by(YamatoClaim.id.desc()).first()


@router.post("/preview")
def preview(data: ClaimIn, db: Session = Depends(get_db)):
    p = _prepare(db, data)
    pdf = svc.build_pdf(p["kind"], p["tracking"], p["lines"], p["date"], p["setting"], p["stamp"])
    sub, tax, total = svc.amounts(p["lines"])
    old = _already(db, p["tracking"])
    return {
        "tracking": p["tracking"], "file_name": p["file_name"],
        "pdf_base64": base64.b64encode(pdf).decode(),
        "subtotal": sub, "tax": tax, "total": total,
        "mail_to": p["setting"]["mail_to"], "subject": svc.subject(p["kind"]),
        "body": svc.body(p["kind"], p["tracking"], p["setting"]),
        "already": _dict(old) if old else None,
    }


@router.post("/send")
def send(payload: str = Form(...), photos: List[UploadFile] = File(default=[]),
         db: Session = Depends(get_db)):
    try:
        data = ClaimIn.model_validate_json(payload)
    except ValidationError:
        raise HTTPException(400, "入力の内容が正しくありません")
    p = _prepare(db, data)

    files, size = [], 0
    if p["kind"] == "damage":
        if not photos:
            raise HTTPException(400, "破損のときは写真を付けてください")
        if len(photos) > MAX_PHOTOS:
            raise HTTPException(400, f"写真は{MAX_PHOTOS}枚までです")
        for i, f in enumerate(photos, 1):
            raw = f.file.read(MAX_PHOTO_BYTES + 1)
            size += len(raw)
            if size > MAX_PHOTO_BYTES:
                raise HTTPException(400, "写真の合計が10MBを超えています")
            if raw.startswith(b"\xff\xd8"):
                files.append((f"写真{i}.jpg", raw, "image/jpeg"))
            elif raw.startswith(b"\x89PNG"):
                files.append((f"写真{i}.png", raw, "image/png"))
            else:
                raise HTTPException(400, f"{i}枚目の写真を読めません。JPEGかPNGにしてください")
    elif photos:
        raise HTTPException(400, "紛失のときは写真を付けません")

    if _already(db, p["tracking"]) and not data.again:
        raise HTTPException(409, "この伝票番号はすでに送っています")
    if not mailer.is_configured():
        raise HTTPException(400, "メールの送信設定が入っていません")

    pdf = svc.build_pdf(p["kind"], p["tracking"], p["lines"], p["date"], p["setting"], p["stamp"])
    c = YamatoClaim(
        kind=p["kind"], order_number=(data.order_number or "").strip() or None,
        tracking=p["tracking"], lines=json.dumps(p["lines"], ensure_ascii=False),
        invoice_date=p["date"], total=svc.amounts(p["lines"])[2], file_name=p["file_name"],
        mail_to=(data.mail_to or p["setting"]["mail_to"]).strip(),
        subject=(data.subject or svc.subject(p["kind"])).strip(),
        body=data.body or svc.body(p["kind"], p["tracking"], p["setting"]),
        photos=len(files), status="sending")
    # 先に記録してから送る。途中で落ちても、送ったかもしれない1件が残る
    db.add(c)
    db.commit()
    try:
        r = mailer.send(c.mail_to, c.subject, c.body,
                        attachments=[(c.file_name, pdf, "application/pdf")] + files)
    except Exception as e:
        c.status = "failed"
        c.error = f"{type(e).__name__}: {e}"[:500]
        db.commit()
        raise HTTPException(502, "メールを送れませんでした。もう一度お試しください")
    c.status = "sent"
    c.sent_at = datetime.now(timezone.utc)
    copy = r.get("sent_copy") or {}
    if not copy.get("saved"):
        c.note = "送信済みトレイに控えを残せませんでした"
    db.commit()
    return _dict(c)


def _get(db, cid) -> YamatoClaim:
    c = db.get(YamatoClaim, cid)
    if not c:
        raise HTTPException(404, "見つかりません")
    return c


@router.get("/{cid:int}/pdf")
def pdf(cid: int, db: Session = Depends(get_db)):
    c = _get(db, cid)
    row, s = _setting(db)
    out = svc.build_pdf(c.kind, c.tracking, json.loads(c.lines), c.invoice_date, s,
                        row.stamp if row else None)
    return Response(out, media_type="application/pdf")


class PaidIn(BaseModel):
    paid: bool


@router.post("/{cid:int}/paid")
def paid(cid: int, data: PaidIn, db: Session = Depends(get_db)):
    c = _get(db, cid)
    c.paid_at = datetime.now(JST).date() if data.paid else None
    db.commit()
    return _dict(c)

