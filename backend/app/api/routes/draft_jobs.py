"""出品原稿のSTEP1〜3をクロコに書いてもらう（models/draft_job.py）。

シートの「🐊 クロコに書かせる」で、シートが組み立てたプロンプトを置く（waiting）。
クラウドの定期クロコが GET /queue で一覧を取り、GET /job/{id} でプロンプトを読み、
PUT /job/{id}/result で答えを返す。答えはサーバーが欄に振り分け（services/draft_apply.py）、
シートが置いていった型から次のSTEPのプロンプトを作って頼む。シートを開いていなくても進む。
"""
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.draft_job import DraftJob
from app.services import borrowed_specs, draft_apply

router = APIRouter(prefix="/draft-jobs", tags=["draft-jobs"])

KINDS = {
    "step1": "STEP1：分析＋検索キーワード・必須キーワード・商品タイトル",
    "step2": "STEP2：商品説明5行＋商品のハイライト＋ターゲット顧客＋色合い",
    "step3": "STEP3：デザイナーへ渡す画像作成指示書",
}
MAX_PROMPT = 400_000
MAX_ANSWER = 200_000

# クロコが答えを書くときの決まり。シートは■見出しで欄に振り分けるので、
# 見出しの形を崩すと欄に入らない
RULES = """\
- プロンプトは、シートが人向けにChatGPTなどへ貼る前提で組み立てたもの。チャットのAIとして、その指示どおりに答える。
- 答えの形（■見出しの名前・順番・📋⚠📎の付け方）はプロンプトの指定を一字も変えない。シートは■見出しで欄に振り分けるので、見出しが違うと入らない。
- 前置き（「承知しました」など）や、答えの後ろの感想・補足は書かない。答えの本文だけを返す。
- 事実はプロンプトに書かれていることだけ。書かれていない改良・仕様・数値を作らない。
- プロンプトが「URLを開いて見る」と言っていて開けないとき（Amazonはたいてい開けない）は、プロンプトの決まりどおり「未確認」と書いて進める。
- プロンプトが「迷ったら質問だけ返す」と言っている場面では、質問だけ返してよい（人がシートで読む）。
- 書けないとき（プロンプトが壊れている・材料が空など）は答えを作らず、error に理由を1行で返す。"""


def _out(j: DraftJob, with_answer: bool = True) -> dict:
    d = {"id": j.id, "research_id": j.research_id, "kind": j.kind,
         "status": j.status, "title": j.title or "", "error": j.error or "",
         "prompt_len": len(j.prompt or ""),
         "created_at": j.created_at.isoformat() if j.created_at else None,
         "answered_at": j.answered_at.isoformat() if j.answered_at else None,
         "applied_at": j.applied_at.isoformat() if j.applied_at else None,
         "note": j.note or ""}
    if with_answer:
        d["answer"] = j.answer or ""
    return d


def _latest(db: Session, research_id: str, kind: str):
    return (db.query(DraftJob)
            .filter(DraftJob.workspace == "default",
                    DraftJob.research_id == str(research_id),
                    DraftJob.kind == kind)
            .order_by(DraftJob.id.desc()).first())


def _kind(kind: str) -> str:
    if kind not in KINDS:
        raise HTTPException(400, "kind は step1 / step2 / step3 のどれかです")
    return kind


@router.get("")
def list_latest(db: Session = Depends(get_db)):
    """枠×STEPごとの最新の頼み。鍵は「枠ID:step1」の形。"""
    rows = (db.query(DraftJob).filter(DraftJob.workspace == "default")
            .order_by(DraftJob.id.desc()).limit(300).all())
    out = {}
    for j in rows:
        k = f"{j.research_id}:{j.kind}"
        if k not in out:
            out[k] = _out(j)
    return out


@router.get("/specs/{research_id}")
def get_specs(research_id: str, db: Session = Depends(get_db)):
    """原稿がライバルから借りた仕様と、実物で確かめたか。"""
    return {"items": borrowed_specs.items(db, research_id)}


class SpecIn(BaseModel):
    key: str
    ok: bool


@router.put("/specs/{research_id}")
def put_spec(research_id: str, body: SpecIn, db: Session = Depends(get_db)):
    if body.key not in {x["key"] for x in borrowed_specs.items(db, research_id)}:
        raise HTTPException(409, "原稿が書き直されています。開き直してください")
    borrowed_specs.confirm(db, research_id, body.key, body.ok)
    return {"items": borrowed_specs.items(db, research_id)}


@router.get("/queue")
def queue(db: Session = Depends(get_db)):
    """クロコが書く待ちの頼みの一覧。プロンプトは長いので、ここには載せない。"""
    rows = (db.query(DraftJob)
            .filter(DraftJob.workspace == "default", DraftJob.status == "waiting")
            .order_by(DraftJob.id).limit(20).all())
    return {"rules": RULES,
            "items": [{"id": j.id, "kind": j.kind, "what": KINDS.get(j.kind, ""),
                       "research_id": j.research_id, "title": j.title or "",
                       "prompt_len": len(j.prompt or "")} for j in rows]}


@router.get("/job/{job_id}")
def get_job(job_id: int, db: Session = Depends(get_db)):
    """プロンプト付きで1件。クロコはこれを読んで答える。"""
    j = db.query(DraftJob).filter(DraftJob.id == job_id).first()
    if not j:
        raise HTTPException(404, "頼みが見つかりません")
    return {**_out(j), "what": KINDS.get(j.kind, ""), "rules": RULES,
            "prompt": j.prompt or ""}


@router.get("/for/{research_id}/{kind}")
def get_latest(research_id: str, kind: str, db: Session = Depends(get_db)):
    j = _latest(db, research_id, _kind(kind))
    return _out(j) if j else None


class RequestIn(BaseModel):
    research_id: str
    kind: str
    prompt: str
    title: str = ""
    # 次のSTEPのプロンプトの型 {"step2": …, "step3": …}。⟦…⟧ はサーバーが埋める
    chain: dict | None = None   # {"replace": true} が入ると、書いてある欄も置き換える


@router.post("")
def request(body: RequestIn, db: Session = Depends(get_db)):
    """シートが組み立てたプロンプトを置く。書くのは次にクロコが回ったとき。"""
    kind = _kind(body.kind)
    prompt = (body.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "プロンプトが空です")
    if len(prompt) > MAX_PROMPT:
        raise HTTPException(400, f"プロンプトが長すぎます（{len(prompt):,}文字）")
    if kind == "step1":
        from app.api.routes.product_plans import _sheet
        from app.services import plan_builder, stock_gate
        research = plan_builder.research_of(_sheet(db), body.research_id)
        stop = stock_gate.check(db, research) if research else ""
        if stop:
            raise HTTPException(409, stop)
    chain = None
    if body.chain:
        c = {k: v for k, v in body.chain.items() if k in ("step2", "step3") and isinstance(v, str) and v.strip()}
        if body.chain.get("replace") is True:
            c["replace"] = True      # 「全部書き直させる」：書いてある欄も置き換える（次のSTEPへも引き継ぐ）
        chain = json.dumps(c, ensure_ascii=False) if c else None
    cur = _latest(db, body.research_id, kind)
    if cur and cur.status == "waiting":
        # 待ちのあいだに欄を直して押し直したら、新しいプロンプトで書く
        cur.prompt, cur.title, cur.chain = prompt, body.title[:200], chain
        db.commit()
        return _out(cur)
    j = DraftJob(workspace="default", research_id=str(body.research_id), kind=kind,
                 status="waiting", title=body.title[:200], prompt=prompt, chain=chain)
    db.add(j)
    db.commit()
    db.refresh(j)
    return _out(j)


@router.delete("/job/{job_id}")
def cancel(job_id: int, db: Session = Depends(get_db)):
    """待ちの頼みを取り下げる（クロコが書く前だけ）。"""
    j = db.query(DraftJob).filter(DraftJob.id == job_id).first()
    if not j:
        raise HTTPException(404, "頼みが見つかりません")
    if j.status != "waiting":
        raise HTTPException(400, "もう待ちではありません")
    j.status, j.error = "failed", "取り下げました"
    db.commit()
    return _out(j)


class ResultIn(BaseModel):
    answer: str = ""
    error: str = ""


@router.put("/job/{job_id}/result")
def put_result(job_id: int, body: ResultIn, db: Session = Depends(get_db)):
    j = db.query(DraftJob).filter(DraftJob.id == job_id).first()
    if not j:
        raise HTTPException(404, "頼みが見つかりません")
    if j.status == "applied":
        raise HTTPException(400, "もう欄に入れた答えです。書き直すときはシートから頼み直してください")
    ans = (body.answer or "").strip()
    if not ans:
        if not body.error.strip():
            raise HTTPException(400, "answer か error のどちらかを入れてください")
        j.status, j.error, j.answer = "failed", body.error.strip()[:500], None
        db.commit()
        return _out(j)
    if len(ans) > MAX_ANSWER:
        raise HTTPException(400, "答えが長すぎます")
    j.status, j.error, j.answer = "ready", "", ans
    j.answered_at = datetime.now(timezone.utc)
    j.note = None
    db.commit()
    # 見出しが1つも無い答えは、シートで欄に振り分けられない。クロコが気づけるよう返す
    if "■" not in ans:
        return {**_out(j, with_answer=False), "warnings": ["■見出しがありません。シートの欄に振り分けられません"]}
    applied_msg, next_job = _apply_and_chain(db, j)
    return {**_out(j, with_answer=False), "warnings": [], "applied": applied_msg,
            "next": _out(next_job, with_answer=False) if next_job else None}


def _apply_and_chain(db: Session, j: DraftJob):
    """届いた答えをシートの欄に入れ、型があれば次のSTEPを頼む。

    入れられないとき（手で書いた欄がある・鍵・見出しが読めない）は ready のまま残し、
    理由を note に書く（人が画面の「欄に入れる」で入れる）。"""
    got = draft_apply.parse_answer(j.answer or "")
    if not got:
        j.note = "答えから欄に入れる見出しが見つかりませんでした"
        db.commit()
        return None, None
    chain = {}
    try:
        chain = json.loads(j.chain) if j.chain else {}
    except ValueError:
        chain = {}
    box = {}

    def edit(r):
        why = draft_apply.can_auto(j.kind, r, bool(chain.get("replace")))
        if why:
            box["why"] = why
            return None
        box["msgs"] = draft_apply.apply_to_research(r, got)
        # 次のSTEPのプロンプトを、入れたあとの値で作る
        rep = {"replace": True} if chain.get("replace") else {}
        if j.kind == "step1" and chain.get("step2") and draft_apply.has_title(r):
            nc = dict(rep)
            if chain.get("step3"):
                nc["step3"] = draft_apply.fill_titles(chain["step3"], r)
            box["next"] = ("step2", draft_apply.fill_step2(chain["step2"], r), nc or None)
        elif j.kind == "step2" and chain.get("step3") and (r.get("listingBullets") or "").strip():
            box["next"] = ("step3", draft_apply.fill_step3(chain["step3"], r), rep or None)
        return True

    ok, err = draft_apply.update_research(db, j.research_id, edit)
    if not ok:
        j.note = box.get("why") or err or "欄に入れられませんでした"
        db.commit()
        return None, None
    j.status, j.applied_at = "applied", datetime.now(timezone.utc)
    j.note = "サーバーが入れました：" + "・".join(box.get("msgs") or [])
    # STEP1の答えは「STEP1の答えをここに貼る」欄にも残す（画面と同じ）
    if j.kind == "step1":
        try:
            from app.api.routes.amazon_research import _upsert_page
            _upsert_page(db, "default", j.research_id, {"analysis": j.answer})
        except Exception:
            pass
    nxt = None
    if box.get("next"):
        kind, prompt, ch = box["next"]
        cur = _latest(db, j.research_id, kind)
        if cur and cur.status == "waiting":
            cur.prompt, cur.chain = prompt, json.dumps(ch, ensure_ascii=False) if ch else None
            nxt = cur
        else:
            nxt = DraftJob(workspace="default", research_id=j.research_id, kind=kind,
                           status="waiting", title=j.title, prompt=prompt,
                           chain=json.dumps(ch, ensure_ascii=False) if ch else None)
            db.add(nxt)
    db.commit()
    if nxt is not None:
        db.refresh(nxt)
    if j.kind == "step3":
        _notify_ready(db, j)
    return j.note, nxt


def _notify_ready(db: Session, j: DraftJob) -> None:
    """STEP3まで入ったら、読んで「進める」を押してもらう合図をLINEに送る。
    送れなくても止めない（シートの表示でも分かる）。"""
    try:
        from app.services import croco_notice, line_links, secretary_line
        if not secretary_line.is_configured():
            return
        n = sum(1 for x in borrowed_specs.items(db, j.research_id) if not x["ok"])
        croco_notice.push(
            db, "📝 出品原稿がそろいました\n" + croco_notice.label_of(db, j.research_id, j.title or "")
            + "\n\n読んで、よければ「🐊 読んだので進める」を押してください"
            "（SKU・商品マスタ→画像外注へ指示書→初回発注数の確認まで進みます）"
            + (f"\n\n⚠️ ライバルから借りた仕様が{n}件あります。出品までに実物で確かめてください" if n else "")
            + "\n\n▼読んで進める\n" + line_links.research(j.research_id, line_links.DRAFT))
    except Exception:
        pass


@router.post("/job/{job_id}/applied")
def applied(job_id: int, claim: bool = False, db: Session = Depends(get_db)):
    """シートの画面が欄に入れたあとに呼ぶ。

    claim=1 は自動で入れる前の「この画面が入れます」の宣言。開いている画面が
    複数あっても、入れるのは最初に宣言した1つだけにする（2つが同時に入れて
    保存し合うと取り合いになる）。
    """
    if claim:
        hit = (db.query(DraftJob)
               .filter(DraftJob.id == job_id, DraftJob.status == "ready")
               .update({"status": "applied",
                        "applied_at": datetime.now(timezone.utc)},
                       synchronize_session=False))
        db.commit()
        if not hit:
            raise HTTPException(409, "もうほかの画面が入れたか、入れられる答えではありません")
        j = db.query(DraftJob).filter(DraftJob.id == job_id).first()
        return _out(j, with_answer=False)
    j = db.query(DraftJob).filter(DraftJob.id == job_id).first()
    if not j:
        raise HTTPException(404, "頼みが見つかりません")
    if j.status not in ("ready", "applied"):
        raise HTTPException(400, "まだ入れられる答えではありません")
    j.status = "applied"
    j.applied_at = datetime.now(timezone.utc)
    db.commit()
    return _out(j, with_answer=False)
