"""Amazonの検索1ページ目を、社長のChromeの拡張機能に読んでもらう。

  1. 精査する側（クロコ）が POST /amazon-serp/request でキーワードを頼む
  2. 拡張機能が数分おきに GET /amazon-serp/queue を見て、あれば裏で
     Amazonの検索ページを読み、POST /amazon-serp/result で送る
  3. 精査する側が GET /amazon-serp?keyword=... で受け取る
"""
import json
from datetime import datetime, timezone, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.amazon_serp import AmazonSerp

router = APIRouter(prefix="/amazon-serp", tags=["amazon-serp"])

STALE_HOURS = 24      # これより新しい結果があれば頼み直さない


def _out(r: AmazonSerp) -> dict:
    return {
        "id": r.id, "keyword": r.keyword, "status": r.status,
        "items": json.loads(r.items) if r.items else None,
        "total": r.total, "error": r.error,
        "debug": json.loads(r.debug) if r.debug else None,
        "requested_at": r.requested_at.isoformat() if r.requested_at else None,
        "fetched_at": r.fetched_at.isoformat() if r.fetched_at else None,
    }


class RequestIn(BaseModel):
    keywords: list[str]
    force: bool = False


@router.post("/request")
def request_serp(req: RequestIn, db: Session = Depends(get_db)):
    """キーワードの1ページ目を頼む。24時間以内に読めたものは頼み直さない。"""
    now = datetime.now(timezone.utc)
    added, fresh = [], []
    for kw in [k.strip() for k in req.keywords if k and k.strip()]:
        last = (db.query(AmazonSerp).filter(AmazonSerp.keyword == kw)
                .order_by(AmazonSerp.id.desc()).first())
        if last and not req.force:
            if last.status == "pending":
                continue
            if (last.status == "done" and last.fetched_at
                    and now - last.fetched_at.replace(tzinfo=last.fetched_at.tzinfo or timezone.utc)
                    < timedelta(hours=STALE_HOURS)):
                fresh.append(kw)
                continue
        db.add(AmazonSerp(keyword=kw, status="pending"))
        added.append(kw)
    db.commit()
    return {"added": added, "already_fresh": fresh}


@router.get("/queue")
def queue(db: Session = Depends(get_db)):
    """拡張機能が見る。まだ読んでいないキーワード。"""
    rows = (db.query(AmazonSerp).filter(AmazonSerp.status == "pending")
            .order_by(AmazonSerp.id).limit(30).all())
    return {"keywords": [r.keyword for r in rows]}


class ResultIn(BaseModel):
    keyword: str
    items: list = []
    total: Optional[str] = None
    error: Optional[str] = None
    debug: Optional[list] = None


@router.post("/result")
def result(req: ResultIn, db: Session = Depends(get_db)):
    """拡張機能が読んだ1ページ目を受け取る。"""
    r = (db.query(AmazonSerp).filter(AmazonSerp.keyword == req.keyword,
                                     AmazonSerp.status == "pending")
         .order_by(AmazonSerp.id.desc()).first())
    if not r:
        r = AmazonSerp(keyword=req.keyword)
        db.add(r)
    r.status = "error" if req.error else "done"
    r.items = json.dumps(req.items, ensure_ascii=False)
    r.total = req.total
    r.error = req.error
    r.debug = json.dumps(req.debug, ensure_ascii=False) if req.debug else None
    r.fetched_at = datetime.now(timezone.utc)
    db.commit()
    return {"ok": True, "count": len(req.items)}


@router.get("")
def get_serp(keyword: str, db: Session = Depends(get_db)):
    """いちばん新しい結果。"""
    r = (db.query(AmazonSerp).filter(AmazonSerp.keyword == keyword.strip())
         .order_by(AmazonSerp.id.desc()).first())
    if not r:
        raise HTTPException(404, "まだ頼んでいません")
    return _out(r)
