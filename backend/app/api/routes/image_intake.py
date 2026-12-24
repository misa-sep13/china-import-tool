"""チャットワークに届いた商品画像の、確認と送信。"""
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.image_delivery import ImageDelivery, ImageDeliveryFile
from app.services import image_intake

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


@router.get("/{did:int}/amazon")
def amazon(did: int, db: Session = Depends(get_db)):
    """送ったあとの、Amazonでの状態。"""
    return image_intake.amazon_state(db, _one(db, did))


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
