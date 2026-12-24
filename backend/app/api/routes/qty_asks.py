"""「初回発注数とVINEの確認」を聞いて、答えた数でそのまま初回発注する。

これまでの流れ：
  外注さんがシートのボタンでチャットワークに質問を送る
  → ゆなさんが引用返信で数を書く
  → 外注さんがそれを読み、発注画面に手で打って発注する

ゆなさんは状況確認シートの欄で答え、答えた数でサーバーがそのまま
タオタロウへ初回発注する（services/qty_order.py）。商品マスタ登録が
まだなら待って、揃ったら発注する。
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
        "order_state": r.order_state or "",
        "order_note": r.order_note or "",
        "ordered_at": r.ordered_at.isoformat() if r.ordered_at else None,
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
        # 何個から頼めるか・何個から安いか。読めなくても質問は送る
        try:
            from app.services import qty_shop
            shop = qty_shop.lines(qty_shop.shop_of(
                db, r.research_id or "", b.get("kids") or []))
        except Exception as e:
            logger.warning(f"[qty-ask] 1688の条件を読めません: {e}")
            shop = []

        try:
            from app.services import secretary_line
            if secretary_line.is_configured():
                secretary_line.push(
                    "❓ 初回発注数とVINEの確認\n" + _head(r) + "\n"
                    + kids + ("\n" + "　".join(bits) if bits else "")
                    + ("\n" + "\n".join(shop) if shop else "")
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
                lines.extend(shop)
                if b.get("asin"):
                    lines.append(f"競合 https://www.amazon.co.jp/dp/{b['asin']}")
                lines.append("答えは状況確認シートで入れます。"
                             "答えた数でそのまま初回発注されます。")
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
              open_only: int = 0, problems: int = 0,
              db: Session = Depends(get_db)):
    """open_only=1 で答えの無いもの。
    problems=1 で、答えたが発注まで行っていないもの（登録待ち・止まった）。
    """
    q = db.query(QtyAsk).filter(QtyAsk.workspace == workspace,
                                QtyAsk.is_cancelled == 0)
    if research_id:
        q = q.filter(QtyAsk.research_id == research_id)
    if open_only:
        q = q.filter(QtyAsk.answered_at.is_(None))
    if problems:
        q = q.filter(QtyAsk.answered_at.isnot(None),
                     QtyAsk.order_state.in_(["waiting_master", "stopped"]))
    rows = q.order_by(QtyAsk.id.desc()).limit(100).all()
    from app.services import qty_manual
    out = []
    for r in rows:
        x = _out(r)
        # もう頼んである色。答え待ちのものだけ、画面で入れられないようにする
        x["done"] = qty_manual.done_of(db, r) if r.answered_at is None else {}
        out.append(x)
    return {"items": out}


@router.get("/{ask_id:int}/shop")
def shop(ask_id: int, db: Session = Depends(get_db)):
    """答える前に見る、1688の今の最低ロット・段階価格・在庫。"""
    from app.services import qty_shop
    r = db.query(QtyAsk).filter(QtyAsk.id == ask_id).first()
    if r is None:
        raise HTTPException(404, "見つかりません")
    return qty_shop.shop_of(db, r.research_id or "",
                            _load(r.body).get("kids") or [])


# ---------------------------------------------------------------- 答える

class AnswerIn(BaseModel):
    # {kid key: {"qty": 50, "vine": true}}
    answers: dict = {}
    note: Optional[str] = ""
    # 初回だけのオプション。video は動画撮影をする色（"-" は頼まない、
    # 無しならいちばん多く頼む色）。open_check は VINEの色の全量開封検品
    video: Optional[str] = None
    open_check: bool = True


@router.post("/{ask_id:int}/answer")
def answer(ask_id: int, data: AnswerIn, request: Request,
           background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """答える＝その数で初回発注する。ゆなさんだけ。

    発注の結果（発注した／登録待ち／止まった）はチャットワークに流れる。
    止まったあとに答え直すと、もう一度発注を試す。
    """
    if not _is_owner(request):
        raise HTTPException(403, "答えられるのはゆなさんだけです")
    r = db.query(QtyAsk).filter(QtyAsk.id == ask_id).first()
    if r is None:
        raise HTTPException(404, "見つかりません")
    if (r.order_state or "") in ("ordering", "ordered", "manual"):
        raise HTTPException(400, "もう発注しています。数を変えるなら発注画面から")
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
    if not any(v["qty"] for v in ans.values()):
        raise HTTPException(400, "初回発注数が1つも入っていません")
    from app.services import qty_manual, qty_order
    main = qty_order.main_key(ans) if data.video is None else data.video
    for k, v in ans.items():
        v["video"] = bool(v["qty"]) and k == main
        v["open"] = v["vine"] and data.open_check
    # もう手で頼んである色は受け付けない。ここで断れば、残りの色だけ答え直せる
    orders = None
    try:
        orders = qty_manual.taotaro_orders(qty_manual.since_of(r))
    except Exception as e:           # 読めなくても、発注の直前にもう一度確かめる
        logger.warning(f"[qty-ask] タオタロウの注文を読めません: {e}")
    done = qty_manual.done_of(db, r, orders)
    dup = {k: x for k, x in done.items() if (ans.get(k) or {}).get("qty")}
    if dup:
        raise HTTPException(400, "もう発注してある色があります：" + qty_manual.words(dup)
                            + "。二重になるので、その色を0にしてください"
                              "（追加で頼むときは発注画面から）")
    r.answer = json.dumps(ans, ensure_ascii=False)
    r.note = (data.note or "").strip()
    r.answered_at = datetime.now(timezone.utc)
    r.order_state = ""
    r.order_note = ""
    db.commit()
    db.refresh(r)
    background_tasks.add_task(_order_now, r.id)
    return _out(r)


def _order_now(ask_id: int) -> None:
    from app.core.database import SessionLocal
    from app.services import qty_order
    db = SessionLocal()
    try:
        qty_order.try_order(db, ask_id, from_states=("",))
    except Exception as e:
        logger.warning(f"[qty-ask] 発注に進めません {ask_id}: {e}")
    finally:
        db.close()


@router.post("/{ask_id:int}/cancel")
def cancel(ask_id: int, db: Session = Depends(get_db)):
    """取り下げ。採用をやめたときなど。"""
    r = db.query(QtyAsk).filter(QtyAsk.id == ask_id).first()
    if r is None:
        raise HTTPException(404, "見つかりません")
    r.is_cancelled = 1
    db.commit()
    return {"ok": True}
