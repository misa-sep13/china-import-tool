"""LINEで話しかける口。webhook はLINEから、ほかはクロコから呼ばれる。"""
import json
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.services import line_talk as svc

router = APIRouter(prefix="/line-talk", tags=["line-talk"])


@router.post("/webhook")
async def webhook(request: Request, tasks: BackgroundTasks):
    """LINEから届く。ログインの代わりに署名を確かめ、合わなければ何もしない。"""
    if not settings.LINE_CHANNEL_SECRET:
        raise HTTPException(503, "LINE_CHANNEL_SECRET が未設定です")
    body = await request.body()
    if not svc.signature_ok(body, request.headers.get("x-line-signature") or ""):
        raise HTTPException(401, "署名が合いません")
    for ev in json.loads(body).get("events") or []:
        if svc.accepts(ev):
            tasks.add_task(svc.handle, ev)
    return {"ok": True}


@router.get("/state")
def state():
    """設定が入っているか。値は返さない。"""
    return {"secret": bool(settings.LINE_CHANNEL_SECRET), "croco": svc.croco_ready()}


@router.get("/webhook-check")
def webhook_check():
    """どのアカウントにWebhookが入っていて、届くか。知らせは送らない。"""
    return {"items": svc.check_webhook()}


@router.post("/take")
def take(db: Session = Depends(get_db)):
    return svc.take(db)


class PriceAsk(BaseModel):
    sku: str
    yen: int


class AnswerIn(BaseModel):
    text: str
    price: Optional[PriceAsk] = None


@router.post("/{talk_id}/answer")
def answer(talk_id: int, body: AnswerIn, db: Session = Depends(get_db)):
    if not body.text.strip():
        raise HTTPException(400, "返事が空です")
    out = svc.finish(db, talk_id, body.text, body.price.model_dump() if body.price else None)
    if not out["ok"]:
        raise HTTPException(409, out["error"])
    return out
