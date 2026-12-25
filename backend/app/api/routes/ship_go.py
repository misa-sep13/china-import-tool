"""FBA宛の便を、LINEのリンクからAmazonへ送る画面の口。"""
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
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


@router.post("/{sid:int}")
def start(sid: int, tasks: BackgroundTasks, sn: str = "", db: Session = Depends(get_db)):
    try:
        jid = ship_go.start(db, sid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if jid:
        tasks.add_task(ship_go.run, jid, sid, sn)
    return {"ok": True}
