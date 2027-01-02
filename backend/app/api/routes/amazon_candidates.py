"""クロコが探すリサーチ候補。

流れ：
  1. クロコ（クラウドの定期タスク）が、うちの商品の関連語（own）と
     ブランド分析で伸びている言葉（aba）から検索語を選ぶ
  2. 拡張で1ページ目を読み、値段・レビュー数・月の販売数・同じ形の数・
     レビューの不満で絞って、ここへ入れる（1日の上限なし）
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
from app.models.amazon_candidate import AmazonCandidate, ScoutCheck

router = APIRouter(prefix="/amazon-research", tags=["amazon-research"])

# 1日に入れてよい候補の数。2026-12-27に社長の指示で上限なしにした。
# 読む速さは amazon_serp.py の _pace（16分以上に1語）が決めるので、そちらが実際の歯止め。
# また上限を付けるときは数字を入れる（None＝上限なし）。
DAILY_LIMIT: Optional[int] = None

# 🖼見せ方で勝てる市場（source=image。2027-01-02 社長と決めた）は1日3件まで。
# 同じ形が5件を超えても残す枠なので、ここだけは数で歯止めをかける
IMAGE_DAILY_LIMIT = 3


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



def _fill_images(db: Session, cands) -> None:
    """画像が入っていない候補に、拡張が読んだ検索1ページ目から写真を入れる。

    クロコが候補を入れるとき image を付け忘れても、画面に写真が出るように。
    まず同じ検索語の1ページ目を見て、無ければ最近読んだ1ページ目から探す。
    見つかったものはDBにも書いておく（次からは探さなくてよい）。
    """
    from app.models.amazon_serp import AmazonSerp

    need = [c for c in cands if not (c.image or "").strip()]
    if not need:
        return

    def imgs_of(rows) -> dict:
        found = {}
        for r in rows:
            if not r.items:
                continue
            try:
                items = json.loads(r.items)
            except ValueError:
                continue
            for it in items or []:
                if not isinstance(it, dict):
                    continue
                a = (it.get("asin") or "").strip().upper()
                im = (it.get("image") or "").strip()
                if a and im:
                    found.setdefault(a, im)
        return found

    by_asin = {}
    for kw in {(c.keyword or "").strip() for c in need if (c.keyword or "").strip()}:
        r = (db.query(AmazonSerp)
             .filter(AmazonSerp.keyword == kw, AmazonSerp.status == "done")
             .order_by(AmazonSerp.id.desc()).first())
        if r:
            by_asin.update({k: v for k, v in imgs_of([r]).items() if k not in by_asin})

    still = [c for c in need if (c.asin or "").strip().upper() not in by_asin]
    if still:
        rows = (db.query(AmazonSerp)
                .filter(AmazonSerp.status == "done", ~AmazonSerp.keyword.startswith("dp:"))
                .order_by(AmazonSerp.id.desc()).limit(200).all())
        for k, v in imgs_of(rows).items():
            by_asin.setdefault(k, v)

    changed = False
    for c in need:
        im = by_asin.get((c.asin or "").strip().upper())
        if im:
            c.image = im
            changed = True
    if changed:
        try:
            db.commit()
        except Exception:
            db.rollback()


@router.get("/candidates")
def list_candidates(status: str = "new", limit: int = 200, db: Session = Depends(get_db)):
    """候補の一覧。status=all で全部（クロコが同じASINを出し直さないために使う）。"""
    q = db.query(AmazonCandidate)
    if status != "all":
        q = q.filter(AmazonCandidate.status == status)
    rows = q.order_by(AmazonCandidate.id.desc()).limit(max(1, min(limit, 2000))).all()
    try:
        _fill_images(db, rows)
    except Exception:
        db.rollback()      # 写真が入らなくても一覧は出す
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

    DAILY_LIMIT に数字があれば、その日（日本時間）合わせてその件数まで。None なら上限なし。
    """
    jst = timezone(timedelta(hours=9))
    start = datetime.now(jst).replace(hour=0, minute=0, second=0, microsecond=0)
    today = db.query(AmazonCandidate).filter(AmazonCandidate.created_at >= start).count()
    images = (db.query(AmazonCandidate)
              .filter(AmazonCandidate.created_at >= start, AmazonCandidate.source == "image").count())
    added, updated, over = [], [], []
    for it in body.items:
        asin = (it.asin or "").strip().upper()
        if not asin:
            continue
        c = db.query(AmazonCandidate).filter(AmazonCandidate.asin == asin).first()
        if not c:
            if DAILY_LIMIT is not None and today >= DAILY_LIMIT:
                over.append(asin)
                continue
            if it.source == "image":
                if images >= IMAGE_DAILY_LIMIT:
                    over.append(asin)
                    continue
                images += 1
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
    # セラースカウトから待っていた物は、候補に入ったので済みにする
    db.query(ScoutCheck).filter(ScoutCheck.asin.in_(added + updated), ScoutCheck.state == "wait").update(
        {ScoutCheck.state: "done"}, synchronize_session=False)
    db.commit()
    try:
        _fill_images(db, db.query(AmazonCandidate)
                     .filter(AmazonCandidate.asin.in_(added + updated)).all())
    except Exception:
        db.rollback()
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
