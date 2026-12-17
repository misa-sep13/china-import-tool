"""「初回発注数とVINEの確認」を聞いて、答えをシートに戻す。

これまでの流れ：
  外注さんがシートのボタンでチャットワークに質問を送る
  → ゆなさんが引用返信で数を書く
  → 外注さんがそれを読み、シートの「初回」「VINE」欄に手で入れる

最後の転記をなくす。ゆなさんは状況確認シートの欄で答え、答えはここに
置く。リサーチシートは枠を開いたときにここを見に来て、まだ入れて
いない答えがあれば自分の欄に入れて保存する。

シートの欄へサーバーから直接書かないのは、シートが全体を1つのJSONで
丸ごと上書き保存しているため。開いたままの画面の次の自動保存で消される。
"""
import json
import logging
import os
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.qty_ask import QtyAsk
from app.services import chatwork

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/qty-asks", tags=["qty-asks"])


def _site() -> str:
    return os.environ.get(
        "PUBLIC_SITE_URL",
        "https://misa-sep13.github.io/china-import-tool").rstrip("/")


def _load(s) -> dict:
    try:
        d = json.loads(s or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _out(r: QtyAsk) -> dict:
    b = _load(r.body)
    return {
        "id": r.id,
        "research_id": r.research_id or "",
        "sku": r.sku or "",
        "name": r.name or "",
        "kids": b.get("kids") or [],
        "price": b.get("price"),
        "unit": b.get("unit"),
        "asin": b.get("asin") or "",
        "answer": _load(r.answer) if r.answer else None,
        "note": r.note or "",
        "asked_at": r.asked_at.isoformat() if r.asked_at else None,
        "answered_at": r.answered_at.isoformat() if r.answered_at else None,
        "applied_at": r.applied_at.isoformat() if r.applied_at else None,
    }


def _head(r: QtyAsk) -> str:
    return ((r.sku + "　") if r.sku else "") + (r.name or "（商品名なし）")


def _kid_label(k: dict) -> str:
    lab = (k.get("label") or "").strip()
    cn = (k.get("cn") or "").strip()
    if lab and cn:
        return f"{lab}（{cn}）"
    return lab or cn or "本体"


def _is_owner(request: Request) -> bool:
    # 外注さんのログインは contractor。答えるのはゆなさんだけ
    return getattr(request.state, "actor_role", None) != "contractor"


# ---------------------------------------------------------------- 聞く

class Kid(BaseModel):
    key: Optional[str] = ""          # シートの欄の名前（色なし本体は ""）
    label: Optional[str] = ""
    cn: Optional[str] = ""


class AskIn(BaseModel):
    workspace: Optional[str] = "default"
    research_id: str
    sku: Optional[str] = ""
    name: Optional[str] = ""
    kids: list[Kid] = []
    price: Optional[float] = None    # 売価（円）
    unit: Optional[float] = None     # 1688単価（元）
    asin: Optional[str] = ""         # 起点にした競合
    room_id: Optional[str] = None    # 送り先。無ければ外注さんの部屋


@router.post("")
def ask(data: AskIn, background_tasks: BackgroundTasks,
        db: Session = Depends(get_db)):
    """聞く。外注さんがシートのボタンで押す。

    同じ枠でまだ答えの無いものがあれば、新しく作らずにそれを使う
    （押し直しで質問が二重に並ばないように）。
    """
    if not (data.research_id or "").strip():
        raise HTTPException(400, "どの枠の質問か分かりません")
    kids = [k.model_dump() for k in data.kids] or [{"key": "", "label": "", "cn": ""}]
    body = {"kids": kids, "price": data.price, "unit": data.unit,
            "asin": (data.asin or "").strip()}
    r = (db.query(QtyAsk)
         .filter(QtyAsk.workspace == (data.workspace or "default"),
                 QtyAsk.research_id == data.research_id,
                 QtyAsk.answered_at.is_(None),
                 QtyAsk.is_cancelled == 0)
         .order_by(QtyAsk.id.desc()).first())
    if r is None:
        r = QtyAsk(workspace=data.workspace or "default",
                   research_id=data.research_id)
        db.add(r)
    r.sku = (data.sku or "").strip()
    r.name = (data.name or "").strip()
    r.body = json.dumps(body, ensure_ascii=False)
    r.asked_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(r)
    background_tasks.add_task(_ask_notify, r.id, data.room_id)
    return _out(r)


def _ask_notify(ask_id: int, room_id: Optional[str]) -> None:
    """ゆなさんへ。LINE（手元に届く）とチャットワーク（あとで辿れる）。"""
    from app.core.database import SessionLocal
    db = SessionLocal()
    try:
        r = db.query(QtyAsk).filter(QtyAsk.id == ask_id).first()
        if r is None:
            return
        b = _load(r.body)
        bits = []
        if b.get("price"):
            bits.append(f"売価 {int(b['price']):,}円")
        if b.get("unit"):
            bits.append(f"1688単価 {b['unit']}元")
        kids = "\n".join("・" + _kid_label(k) for k in b.get("kids") or [])
        where = f"{_site()}/#/work-status"

        try:
            from app.services import secretary_line
            if secretary_line.is_configured():
                secretary_line.push(
                    "❓ 初回発注数とVINEの確認\n" + _head(r) + "\n"
                    + kids + ("\n" + "　".join(bits) if bits else "")
                    + "\n\n▼ここで答える\n" + where)
        except Exception as e:
            logger.warning(f"[qty-ask] LINEに送れません: {e}")

        if chatwork.is_configured():
            room = room_id or chatwork.work_room()
            if room:
                lines = ["[info][title]初回発注数とVINEの確認[/title]",
                         _head(r), kids]
                if bits:
                    lines.append("　／　".join(bits))
                if b.get("asin"):
                    lines.append(f"競合 https://www.amazon.co.jp/dp/{b['asin']}")
                lines.append("答えは状況確認シートで入れます。"
                             "入るとリサーチシートに自動で反映されます。")
                lines.append("[/info]")
                try:
                    chatwork.send_message(room, "\n".join(lines))
                except Exception as e:
                    logger.warning(f"[qty-ask] チャットワークに送れません: {e}")
    finally:
        db.close()


# ---------------------------------------------------------------- 一覧

@router.get("")
def list_asks(workspace: str = "default", research_id: Optional[str] = None,
              open_only: int = 0, unapplied: int = 0,
              db: Session = Depends(get_db)):
    """open_only=1 で答えの無いもの（ゆなさんの画面）。
    unapplied=1 で答えはあるがシートにまだ入っていないもの（シートの画面）。
    """
    q = db.query(QtyAsk).filter(QtyAsk.workspace == workspace,
                                QtyAsk.is_cancelled == 0)
    if research_id:
        q = q.filter(QtyAsk.research_id == research_id)
    if open_only:
        q = q.filter(QtyAsk.answered_at.is_(None))
    if unapplied:
        q = q.filter(QtyAsk.answered_at.isnot(None),
                     QtyAsk.applied_at.is_(None))
    rows = q.order_by(QtyAsk.id.desc()).limit(100).all()
    return {"items": [_out(r) for r in rows]}


# ---------------------------------------------------------------- 答える

class AnswerIn(BaseModel):
    # {kid key: {"qty": 50, "vine": true}}
    answers: dict = {}
    note: Optional[str] = ""


@router.post("/{ask_id:int}/answer")
def answer(ask_id: int, data: AnswerIn, request: Request,
           db: Session = Depends(get_db)):
    """答える。ゆなさんだけ。

    答えた中身はチャットワークにも流す。外注さんはこれまでどおり
    チャットワークで「答えが出た」と分かり、シートを開けば入っている。
    """
    if not _is_owner(request):
        raise HTTPException(403, "答えられるのはゆなさんだけです")
    r = db.query(QtyAsk).filter(QtyAsk.id == ask_id).first()
    if r is None:
        raise HTTPException(404, "見つかりません")
    kids = _load(r.body).get("kids") or []
    keys = [str(k.get("key") or "") for k in kids]
    ans = {}
    for k in keys:
        a = (data.answers or {}).get(k) or {}
        try:
            qty = int(a.get("qty")) if a.get("qty") not in (None, "") else None
        except (TypeError, ValueError):
            raise HTTPException(400, "初回発注数は数字で入れてください")
        if qty is not None and qty < 0:
            raise HTTPException(400, "初回発注数がマイナスです")
        ans[k] = {"qty": qty, "vine": bool(a.get("vine"))}
    if all(v["qty"] is None for v in ans.values()):
        raise HTTPException(400, "初回発注数が1つも入っていません")
    r.answer = json.dumps(ans, ensure_ascii=False)
    r.note = (data.note or "").strip()
    r.answered_at = datetime.now(timezone.utc)
    # 答え直したら、シートにもう一度入れてもらう
    r.applied_at = None
    db.commit()
    db.refresh(r)

    try:
        lines = [_head(r)]
        for k in kids:
            a = ans.get(str(k.get("key") or "")) or {}
            q = "—" if a.get("qty") is None else f"{a['qty']}個"
            lines.append(f"・{_kid_label(k)}　初回 {q} ／ VINE "
                         + ("要" if a.get("vine") else "不要"))
        if r.note:
            lines.append("※" + r.note)
        lines.append("リサーチシートでこの枠を開くと、初回・VINEの欄に入ります。")
        chatwork.notify_work("初回発注数とVINE：答えが入りました", lines)
    except Exception as e:
        logger.warning(f"[qty-ask] 答えを流せません: {e}")
    return _out(r)


@router.post("/{ask_id:int}/applied")
def applied(ask_id: int, db: Session = Depends(get_db)):
    """シートが欄に入れ終わった印。次からシートに知らせない。"""
    r = db.query(QtyAsk).filter(QtyAsk.id == ask_id).first()
    if r is None:
        raise HTTPException(404, "見つかりません")
    if r.answered_at is None:
        raise HTTPException(400, "まだ答えがありません")
    r.applied_at = datetime.now(timezone.utc)
    db.commit()
    return {"ok": True}


@router.post("/{ask_id:int}/cancel")
def cancel(ask_id: int, db: Session = Depends(get_db)):
    """取り下げ。採用をやめたときなど。"""
    r = db.query(QtyAsk).filter(QtyAsk.id == ask_id).first()
    if r is None:
        raise HTTPException(404, "見つかりません")
    r.is_cancelled = 1
    db.commit()
    return {"ok": True}
