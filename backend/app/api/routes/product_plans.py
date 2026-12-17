"""クロコに商品構成を組ませる（services/plan_builder.py）。

シートの「🐊 構成を組ませる」から呼ぶ。案はここに置くだけで、
シートの欄へ入れるのはシートの画面が行う（シートは丸ごと上書き保存なので、
サーバーが書くと開いている画面の次の保存で消える）。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.amazon_research import AmazonResearchSheet
from app.models.product_plan import ProductPlan
from app.services import amazon_listing_sync as sync
from app.services import plan_builder

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/product-plans", tags=["product-plans"])

# 組んでいる最中のまま止まったもの（サーバーの再起動など）を、作り直せるようにする
BUILD_TIMEOUT = timedelta(minutes=10)


def _sheet(db: Session) -> dict:
    row = (db.query(AmazonResearchSheet)
           .filter(AmazonResearchSheet.workspace == "default").first())
    return sync.load_sheet(row.data if row else None)


def _out(p: ProductPlan) -> dict:
    try:
        plan = json.loads(p.plan) if p.plan else None
    except ValueError:
        plan = None
    return {"id": p.id, "research_id": p.research_id, "status": p.status,
            "comment": p.comment or "", "plan": plan, "error": p.error or "",
            "model": p.model or "",
            "created_at": p.created_at.isoformat() if p.created_at else None,
            "applied_at": p.applied_at.isoformat() if p.applied_at else None}


def _latest(db: Session, research_id: str):
    return (db.query(ProductPlan)
            .filter(ProductPlan.workspace == "default",
                    ProductPlan.research_id == str(research_id))
            .order_by(ProductPlan.id.desc()).first())


@router.get("")
def list_latest(db: Session = Depends(get_db)):
    """枠ごとの最新の案。シートを開いたときに1回だけ読む。"""
    rows = (db.query(ProductPlan).filter(ProductPlan.workspace == "default")
            .order_by(ProductPlan.id.desc()).limit(300).all())
    out = {}
    for p in rows:
        if p.research_id not in out:
            out[p.research_id] = _out(p)
    return out


@router.get("/{research_id}")
def get_latest(research_id: str, db: Session = Depends(get_db)):
    p = _latest(db, research_id)
    return _out(p) if p else None


@router.post("/{research_id}/build")
def build(research_id: str, background_tasks: BackgroundTasks,
          db: Session = Depends(get_db)):
    if not plan_builder.is_enabled():
        raise HTTPException(400, "クロコのAPIキー（ANTHROPIC_API_KEY）がサーバーに入っていません")
    research = plan_builder.research_of(_sheet(db), research_id)
    if not research:
        raise HTTPException(404, "その枠がシートに見つかりません。保存されてから押してください")
    if not (research.get("comment") or "").strip():
        raise HTTPException(400, "管理者からのコメントが空です")
    cur = _latest(db, research_id)
    now = datetime.now(timezone.utc)
    if (cur and cur.status == "building" and cur.created_at
            and now - cur.created_at.replace(tzinfo=cur.created_at.tzinfo or timezone.utc)
            < BUILD_TIMEOUT):
        return _out(cur)            # 二度押し。組んでいる最中のものを返す
    p = ProductPlan(workspace="default", research_id=str(research_id),
                    status="building", comment=research.get("comment") or "",
                    model=plan_builder.model())
    db.add(p)
    db.commit()
    db.refresh(p)
    background_tasks.add_task(_run, p.id, research)
    return _out(p)


async def _run(plan_id: int, research: dict):
    from app.core.database import SessionLocal
    try:
        plan = await plan_builder.build(research)
        status, error, body = "ready", "", json.dumps(plan, ensure_ascii=False)
    except Exception as e:
        logger.exception("商品構成を組めませんでした")
        status, error, body = "failed", str(e)[:500], None
    db = SessionLocal()
    try:
        p = db.query(ProductPlan).filter(ProductPlan.id == plan_id).first()
        if p:
            p.status, p.error, p.plan = status, error, body
            db.commit()
    finally:
        db.close()


@router.post("/{plan_id}/applied")
def applied(plan_id: int, db: Session = Depends(get_db)):
    """シートの画面が欄に入れたあとに呼ぶ。"""
    p = db.query(ProductPlan).filter(ProductPlan.id == plan_id).first()
    if not p:
        raise HTTPException(404, "案が見つかりません")
    if p.status not in ("ready", "applied"):
        raise HTTPException(400, "まだ入れられる案ではありません")
    p.status = "applied"
    p.applied_at = datetime.now(timezone.utc)
    db.commit()
    return _out(p)
