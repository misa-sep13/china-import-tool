"""クロコに商品構成を組ませる（services/plan_builder.py）。

シートの「🐊 構成を組ませる」で頼みを置き（waiting）、クラウドの定期クロコが
GET /queue で材料を取り、PUT /{id}/result で案を返す。サーバーは中国語名が
1688の選択肢に当たるかを確かめて置くだけ。案はここに置くだけで、
シートの欄へ入れるのはシートの画面が行う（シートは丸ごと上書き保存なので、
サーバーが書くと開いている画面の次の保存で消える）。
"""
import json
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.amazon_research import AmazonResearchSheet
from app.models.product_plan import ProductPlan
from app.services import amazon_listing_sync as sync, stock_gate
from app.services import plan_builder

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/product-plans", tags=["product-plans"])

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


class KidIn(BaseModel):
    label: str = ""
    url: str = ""                # この子だけ別のページのとき
    set_size: int = 0
    sheet_qty: float = 0         # 競合の表の入数
    extras: bool = False         # 付属品の欄に、この子へ付ける物があるか


class ContentsIn(BaseModel):
    research_id: str
    main_url: str = ""
    kids: list[KidIn] = []       # 中身を自動で決めたい子
    urls: list[str] = []         # 選択肢だけ要る店
    cn_names: dict = {}          # もう決まっているほかの子の中国語名


@router.post("/contents")
def contents(body: ContentsIn, db: Session = Depends(get_db)):
    """子ごとの中身（どの店のどれを何個）の案と、店ごとの選択肢。書き込まない。

    {kids: {子: {rows, done, why}}, pages: {url: [選択肢] か null（読めない）}}
    """
    from concurrent.futures import ThreadPoolExecutor
    from app.services import qty_shop, set_mix, taotaro
    plan = qty_shop._plan(db, body.research_id) if body.kids else {}
    main = body.main_url.strip()
    want = [main] + [k.url for k in body.kids] + body.urls
    for k in body.kids:
        v = set_mix.variant_of(plan, k.label)
        want += [v.get("url")] + [m.get("url") for m in v.get("contents") or []]
    want = [u for u in dict.fromkeys(str(x or "").strip() for x in want)
            if u.startswith("http")][:12]

    def read(u):
        try:
            return taotaro.goods_detail(u).get("skus") or []
        except Exception as e:
            logger.warning(f"[contents] 1688を読めません {u}: {e}")
            return None
    with ThreadPoolExecutor(4) as ex:
        pages = dict(zip(want, ex.map(read, want)))
    out = {}
    for k in body.kids:
        home = k.url.strip() or main
        if pages.get(home) is None:
            continue
        out[k.label] = set_mix.fill(k.label, set_mix.size_for(k.label, k.set_size, k.sheet_qty), set_mix.variant_of(plan, k.label),
                                    pages[home], lambda u: pages.get(u) or [], k.extras,
                                    set_mix.same_color(plan, body.cn_names))
    return {"kids": out, "pages": {u: None if s is None else set_mix.options(s)[:150]
                                   for u, s in pages.items()}}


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


@router.get("/queue")
def queue(limit: int = 5, db: Session = Depends(get_db)):
    """クロコが組む待ちの頼み。材料（コメント・今の欄・競合・1688の選択肢）付き。

    1688のページはここで取りに行く（クラウドのクロコはタオタロウに直接つなげない）。
    """
    rows = (db.query(ProductPlan)
            .filter(ProductPlan.workspace == "default", ProductPlan.status == "waiting")
            .order_by(ProductPlan.id).limit(max(1, min(limit, 10))).all())
    sheet = _sheet(db) if rows else {}
    out = []
    for p in rows:
        research = plan_builder.research_of(sheet, p.research_id)
        if not research:
            p.status, p.error = "failed", "枠がシートに見つかりませんでした"
            db.commit()
            continue
        if not plan_builder.urls_of(research):
            p.status, p.error = "failed", "1688のURLが入っていません"
            db.commit()
            continue
        ctx, _pages = plan_builder.material(research)
        out.append({"id": p.id, "research_id": p.research_id,
                    "title": research.get("title") or "",
                    "material": ctx})
    return {"rules": plan_builder.RULES, "schema": plan_builder.SCHEMA, "items": out}


@router.get("/{research_id}")
def get_latest(research_id: str, db: Session = Depends(get_db)):
    p = _latest(db, research_id)
    return _out(p) if p else None


@router.post("/{research_id}/build")
def build(research_id: str, db: Session = Depends(get_db)):
    """クロコに組んでもらう頼みを置く。組むのは次にクロコが回ったとき（毎時45分ごろ）。"""
    research = plan_builder.research_of(_sheet(db), research_id)
    if not research:
        raise HTTPException(404, "その枠がシートに見つかりません。保存されてから押してください")
    # コメントが空でもよい（採用時の自動の頼み）。そのときは競合と1688から初回の構成を提案させる
    if not plan_builder.urls_of(research):
        raise HTTPException(400, "1688のURLが入っていません")
    stop = stock_gate.check(db, research)
    if stop:
        raise HTTPException(409, stop)
    cur = _latest(db, research_id)
    if cur and cur.status == "waiting":
        cur.comment = research.get("comment") or ""   # 待ちのあいだに直したコメントで組む
        db.commit()
        return _out(cur)
    p = ProductPlan(workspace="default", research_id=str(research_id),
                    status="waiting", comment=research.get("comment") or "",
                    model=plan_builder.MAKER)
    db.add(p)
    db.commit()
    db.refresh(p)
    return _out(p)


class ResultIn(BaseModel):
    plan: dict | None = None
    error: str = ""                 # 組めなかったときの理由


@router.put("/{plan_id}/result")
def put_result(plan_id: int, body: ResultIn, db: Session = Depends(get_db)):
    """クロコが組んだ案を受け取る。中国語名が1688の選択肢に当たるかをここで確かめる。

    返す warnings に当たらなかったものが出るので、クロコは直して送り直してよい
    （欄に入れる前までは何度でも上書きできる）。
    """
    p = db.query(ProductPlan).filter(ProductPlan.id == plan_id).first()
    if not p:
        raise HTTPException(404, "頼みが見つかりません")
    if p.status == "applied":
        raise HTTPException(400, "もう欄に入れた案です。組み直すときはシートから頼み直してください")
    if body.error.strip() and not body.plan:
        p.status, p.error, p.plan = "failed", body.error.strip()[:500], None
        db.commit()
        return _out(p)
    miss = plan_builder.missing_keys(body.plan)
    if miss:
        raise HTTPException(400, "案に足りない項目があります: " + "、".join(miss))
    research = plan_builder.research_of(_sheet(db), p.research_id)
    if not research:
        raise HTTPException(404, "その枠がシートに見つかりません")
    _ctx, pages = plan_builder.material(research)
    plan = plan_builder.check(dict(body.plan), pages)
    # 出品原稿に渡す、自社で売る商品の事実。送り直しのときは同じ商品なら読み直さない
    try:
        old = json.loads(p.plan or "{}") or {}
    except ValueError:
        old = {}
    if (old.get("facts") or {}).get("text") and old.get("main_url") == plan.get("main_url"):
        plan["facts"] = old["facts"]
    else:
        plan["facts"] = plan_builder.facts_of(plan, pages)
    # クロコが読んだのは今のコメント。古い案かどうかの目印もそれに合わせる
    p.comment = research.get("comment") or ""
    plan["note_seen"] = research.get("imgNote") or ""
    p.status, p.error = "ready", ""
    p.plan = json.dumps(plan, ensure_ascii=False)
    db.commit()
    return {**_out(p), "warnings": plan.get("warnings") or []}


@router.post("/{plan_id}/facts")
def refresh_facts(plan_id: int, db: Session = Depends(get_db)):
    """1688の画像から、素材・寸法などを読み直して案に入れる（構成は変えない）。"""
    p = db.query(ProductPlan).filter(ProductPlan.id == plan_id).first()
    if not p or not p.plan:
        raise HTTPException(404, "案が見つかりません")
    plan = json.loads(p.plan)
    pages = plan_builder.fetch_pages([plan.get("main_url") or ""])
    plan["facts"] = plan_builder.facts_of(plan, pages)
    plan["no_stock_urls"] = [x["url"] for x in pages if x.get("no_stock")]
    p.plan = json.dumps(plan, ensure_ascii=False)
    db.commit()
    return plan["facts"]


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
