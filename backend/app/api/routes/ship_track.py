"""配送依頼が今どこにあるかを見る画面の口。読むだけで、何も変えない。"""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.services import ship_track

router = APIRouter(prefix="/ship-track", tags=["ship-track"])


@router.get("")
def get_(db: Session = Depends(get_db)):
    return ship_track.view(db)


@router.post("/refresh")
def refresh():
    ship_track.start()
    return {"ok": True}
