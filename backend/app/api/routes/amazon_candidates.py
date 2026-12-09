"""クロコが探すリサーチ候補。

流れ：
  1. クロコ（クラウドの定期タスク）が、うちの商品の関連語（own）と
     ブランド分析で伸びている言葉（aba）から検索語を選ぶ
  2. 拡張で1ページ目を読み、値段・レビュー数・月の販売数・同じ形の数・
     レビューの不満で絞って、ここへ入れる（1日10件まで）
  3. 外注さんがシートの「🤖クロコの候補」から選んでシートに入れ、1688を探す
  4. 単価が入ったら、いつものクロコ精査が走る
"""
import json
from datetime import datetime, timezone, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.amazon_candidate import AmazonCandidate

router = APIRouter(prefix="/amazon-research", tags=["amazon-research"])

DAILY_LIMIT = 10


def _out(c: AmazonCandidate) -> dict:
    try:
        notes = json.loads(c.notes) if c.notes else []
    except Exception:
        notes = []
    return {
        "id": c.id, "asin": c.asin, "keyword": c.keyword, "source": c.source, "seed": c.seed,
        "title": c.title, "image": c.image, "price": c.price, "rating": c.rating,
        "reviews": c.reviews, "bought": c.bought, "volume": c.volume,
        "same_count": c.same_count, "verdict": c.verdict, "summary": c.summary,
        "notes": notes, "status": c.status, "status_note": c.status_note,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


@router.get("/candidates")
def list_candidates(status: str = "new", limit: int = 200, db: Session = Depends(get_db)):
    """候補の一覧。status=all で全部（クロコが同じASINを出し直さないために使う）。"""
    q = db.query(AmazonCandidate)
    if status != "all":
        q = q.filter(AmazonCandidate.status == status)
    rows = q.order_by(AmazonCandidate.id.desc()).limit(max(1, min(limit, 2000))).all()
    return {"items": [_out(c) for c in rows],
            "new_count": db.query(AmazonCandidate).filter(AmazonCandidate.status == "new").count()}


class CandIn(BaseModel):
    asin: str
    keyword: Optional[str] = None
    source: Optional[str] = None
    seed: Optional[str] = None
    title: Optional[str] = None
    image: Optional[str] = None
    price: Optional[float] = None
    rating: Optional[float] = None
    reviews: Optional[int] = None
    bought: Optional[int] = None
    volume: Optional[int] = None
    same_count: Optional[int] = None
    verdict: Optional[str] = None
    summary: Optional[str] = None
    notes: Optional[List[str]] = None


class CandsIn(BaseModel):
    items: List[CandIn]


@router.post("/candidates")
def add_candidates(body: CandsIn, db: Session = Depends(get_db)):
    """クロコが候補を入れる。同じASINは中身だけ更新（状態は変えない）。

    新しく入れるのは、その日（日本時間）合わせて10件まで。
    """
    jst = timezone(timedelta(hours=9))
    start = datetime.now(jst).replace(hour=0, minute=0, second=0, microsecond=0)
    today = db.query(AmazonCandidate).filter(AmazonCandidate.created_at >= start).count()
    added, updated, over = [], [], []
    for it in body.items:
        asin = (it.asin or "").strip().upper()
        if not asin:
            continue
        c = db.query(AmazonCandidate).filter(AmazonCandidate.asin == asin).first()
        if not c:
            if today >= DAILY_LIMIT:
                over.append(asin)
                continue
            c = AmazonCandidate(asin=asin, status="new")
            db.add(c)
            today += 1
            added.append(asin)
        else:
            updated.append(asin)
        for k, v in it.dict(exclude={"asin", "notes"}).items():
            if v is not None:
                setattr(c, k, v)
        if it.notes is not None:
            c.notes = json.dumps(it.notes, ensure_ascii=False)
    db.commit()
    return {"added": added, "updated": updated, "over_limit": over}


class StatusIn(BaseModel):
    status: str                    # taken / skip / new
    note: Optional[str] = None


@router.post("/candidates/{cid}/status")
def set_status(cid: int, body: StatusIn, db: Session = Depends(get_db)):
    if body.status not in ("taken", "skip", "new"):
        raise HTTPException(400, "status は taken / skip / new のどれか")
    c = db.query(AmazonCandidate).get(cid)
    if not c:
        raise HTTPException(404, "候補がありません")
    c.status = body.status
    if body.note is not None:
        c.status_note = body.note
    db.commit()
    return _out(c)


@router.get("/aba-terms")
def aba_terms(keywords: str = "", page: int = 1, size: int = 50,
              sort: str = "searchFrequencyRank", order: str = "asc"):
    """tool4seller のブランド分析（週ごとの検索語）。クロコが伸びている言葉を探す用。"""
    from app.services import tool4seller
    try:
        return tool4seller.aba_terms(keywords, page, size, sort, order)
    except Exception as e:
        raise HTTPException(502, f"ブランド分析を取れません：{e}")
