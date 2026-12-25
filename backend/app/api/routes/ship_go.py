"""FBA宛の便を、LINEのリンクからAmazonへ送る画面の口。"""
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.services import ship_go

router = APIRouter(prefix="/ship-go", tags=["ship-go"])


@router.get("/{sid:int}")
def get_(sid: int, db: Session = Depends(get_db)):
    try:
        return ship_go.view(db, sid)
    except ValueError as e:
        raise HTTPException(400, str(e))


class BoxIn(BaseModel):
    box_of: dict = {}          # 画面で直した {SKU: {箱番号: 個数}}
    sn: str = ""


@router.post("/{sid:int}/check")
def check(sid: int, body: BoxIn, db: Session = Depends(get_db)):
    """箱ごとの数を直して、中身を確かめ直す（Amazonには何もしない）。"""
    try:
        return ship_go.view(db, sid, body.box_of)
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))


@router.post("/{sid:int}")
def start(sid: int, body: BoxIn, tasks: BackgroundTasks, db: Session = Depends(get_db)):
    try:
        jid = ship_go.start(db, sid, body.box_of)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if jid:
        tasks.add_task(ship_go.run, jid, sid, body.sn)
    return {"ok": True}
