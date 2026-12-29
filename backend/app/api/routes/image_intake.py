"""チャットワークに届いた商品画像の、確認と送信。"""
import zipfile

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.amazon_listing import AmazonListing
from app.models.image_delivery import ImageDelivery, ImageDeliveryFile
from app.services import box_image, chatwork, image_intake

router = APIRouter(prefix="/image-intake", tags=["image-intake"])


def _one(db: Session, did: int) -> ImageDelivery:
    d = db.get(ImageDelivery, did)
    if not d:
        raise HTTPException(404, "ありません")
    return d


@router.get("")
def list_(db: Session = Depends(get_db)):
    rows = db.query(ImageDelivery).order_by(ImageDelivery.id.desc()).limit(50).all()
    return [{"id": d.id, "sku": d.sku, "file_name": d.file_name, "kind": d.kind,
             "status": d.status, "error": d.error} for d in rows]


@router.post("/pull/{sku}")
def pull(sku: str, db: Session = Depends(get_db)):
    """自動の取り込みから漏れたzipを取り込み、LINEで知らせる。Amazonへは送らない。"""
    try:
        d = image_intake.pull(db, sku)
    except chatwork.ChatworkError as e:
        db.rollback()
        raise HTTPException(502, f"チャットワークを読めませんでした：{e.message}")
    except (ValueError, zipfile.BadZipFile) as e:
        db.rollback()
        raise HTTPException(400, str(e))
    return {"id": d.id, "sku": d.sku, "status": d.status}


@router.get("/{did:int}")
def get_(did: int, db: Session = Depends(get_db)):
    return image_intake.view(db, _one(db, did))


class ApplyIn(BaseModel):
    common: list = []
    main: dict = {}
    variation: dict = {}


@router.post("/{did:int}/apply")
def apply_(did: int, body: ApplyIn, tasks: BackgroundTasks, db: Session = Depends(get_db)):
    d = _one(db, did)
    try:
        r = image_intake.apply(db, d, body.model_dump())
    except ValueError as e:
        db.rollback()
        raise HTTPException(400, str(e))
    if r["send"]:
        tasks.add_task(image_intake.run, did)
    return r


@router.post("/{did:int}/reopen")
def reopen(did: int, body: ApplyIn, db: Session = Depends(get_db)):
    try:
        image_intake.reopen(db, _one(db, did), body.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


class LiveIn(BaseModel):
    slots: dict[str, list[int]]


@router.post("/{did:int}/send-live")
def send_live(did: int, body: LiveIn, db: Session = Depends(get_db)):
    """ツールに出品の記録が無い商品の、出品中の画像を差し替える。"""
    try:
        return image_intake.send_live(db, _one(db, did), body.slots)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/{did:int}/amazon")
def amazon(did: int, db: Session = Depends(get_db)):
    """送ったあとの、Amazonでの状態。"""
    d = _one(db, did)
    return image_intake.amazon_state(
        db, db.get(AmazonListing, d.listing_id) if d.listing_id else None)


def _row(db: Session, lid: int) -> AmazonListing:
    row = db.get(AmazonListing, lid)
    if not row:
        raise HTTPException(404, "ありません")
    return row


@router.get("/box/{lid:int}")
def box(lid: int, db: Session = Depends(get_db)):
    row = _row(db, lid)
    return {"sku": row.parent_sku or "", "name": row.research_title or "",
            "box": box_image.state(db, row.parent_sku), **image_intake.amazon_state(db, row)}


@router.post("/box/{lid:int}")
def box_ask(lid: int, db: Session = Depends(get_db)):
    """箱型を頼む。もう届いていれば、頼まずに取り込む。"""
    try:
        return box_image.ask(db, _row(db, lid))
    except chatwork.ChatworkError as e:
        raise HTTPException(502, f"チャットワークに送れませんでした：{e.message}")
    except ValueError as e:
        db.rollback()
        raise HTTPException(400, str(e))


@router.post("/{did:int}/white-main")
def white_main(did: int, tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """白抜きをメインにして、Amazonへ送り直す。"""
    d = _one(db, did)
    try:
        image_intake.white_main(db, d)
    except ValueError as e:
        db.rollback()
        raise HTTPException(400, str(e))
    tasks.add_task(image_intake.run, did)
    return {"ok": True}


@router.post("/{did:int}/skip")
def skip(did: int, db: Session = Depends(get_db)):
    """使わない。預かった画像も消す（チャットワークには残っている）。"""
    d = _one(db, did)
    if d.status not in ("proposed", "nolisting"):
        raise HTTPException(400, "もう済んでいます")
    d.status = "skipped"
    db.query(ImageDeliveryFile).filter(ImageDeliveryFile.delivery_id == did).delete()
    db.commit()
    return {"ok": True}
