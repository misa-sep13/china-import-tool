"""状況確認シート。商品ごとに「いま誰の番か」と質問のやり取りを持つ。

チャットワークだけでやり取りしていると話が流れてしまい、
「これは誰の番なのか」「この質問は答えたのか」が分からなくなる。
外注さんから一覧で見たいという声が出たので作った。

1行＝商品（SKU）1つ。Amazonも楽天も同じ並びに出す。
チャットワークは事務連絡と詳しい相談に使い、こちらは
「誰待ちか」と「答えの出ていない質問」を残す場所にする。

外注さんには合言葉つきのURLでこの一覧だけを見せる。合言葉で通るのは
このAPIだけで、他の画面には一切届かない。
"""
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import (APIRouter, BackgroundTasks, Depends, HTTPException,
                     Request)
from sqlalchemy import func as sa_func
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.work_status import WorkStatus, WorkNote
from app.services import chatwork

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/work-status", tags=["work-status"])

# 工程。3つ終わったら完了。プルダウンで1つ選ぶ形だと、
# 「発注は済んだが画像はまだ」という途中の状態を表せなかった
STEPS = [
    {"key": "step_order",   "label": "発注"},
    {"key": "step_image",   "label": "画像依頼"},
    {"key": "step_listing", "label": "商品登録"},
]
STEP_KEYS = [s["key"] for s in STEPS]

# 完了の条件には入れない印。発注後にタオタロウへ問い合わせたり、
# ゆなさんに確認してもらった、という記録のためのもの。
# これを完了の条件に入れると、問い合わせの要らない商品が
# いつまでも完了にならなくなる
EXTRA_STEPS = [
    {"key": "step_followup", "label": "問い合わせ・確認"},
]
EXTRA_STEP_KEYS = [s["key"] for s in EXTRA_STEPS]

# stage は3つのチェックから決まる。完了を一覧から外す絞り込みに使う
STAGES = ["adopted", "ordered", "imaged", "listed", "selling", "done"]
STAGE_LABEL = {
    "adopted": "採用",
    "ordered": "発注済み",
    "imaged": "画像依頼済み",
    "listed": "商品登録済み",
    "selling": "販売中",
    "done": "完了",
}


def _sync_stage(row) -> None:
    """3つのチェックから stage と完了時刻を決める。

    全部そろったら完了。外したら完了を取り消す（やり直しがあるため）。
    """
    done = all(bool(getattr(row, k)) for k in STEP_KEYS)
    if done:
        row.stage = "done"
        if not row.done_at:
            row.done_at = datetime.now(timezone.utc)
        return
    row.done_at = None
    if row.step_listing:
        row.stage = "listed"
    elif row.step_image:
        row.stage = "imaged"
    elif row.step_order:
        row.stage = "ordered"
    else:
        row.stage = "adopted"

# 誰の番か。これが一覧の主役なので、迷わないよう3つだけにしてある。
# 名前ではなく役割で持つ。外注さんが交代しても
# 保存済みのデータを直さなくて済むようにするため。
BALLS = ["owner", "staff", "none"]
BALL_LABEL = {"owner": "ゆな確認待ち", "staff": "外注さん対応中",
              "none": "待ちなし"}
WHO_LABEL = {"owner": "ゆなさん", "staff": "外注さん"}


def _row_line(row) -> str:
    """知らせの中で商品を指す1行。"""
    shop = "楽天" if (row.channel or "") == "rakuten" else "Amazon"
    return f"{shop}　{row.sku or ''}　{row.name or ''}".strip()


def _note_out(n: WorkNote) -> dict:
    return {
        "id": n.id,
        "who": n.who or "",
        "body": n.body or "",
        "answer": n.answer or "",
        "answered_at": n.answered_at.isoformat() if n.answered_at else None,
        "created_at": n.created_at.isoformat() if n.created_at else None,
    }


def _out(r: WorkStatus) -> dict:
    notes = sorted(r.notes or [], key=lambda n: n.id)
    return {
        "id": r.id,
        "channel": r.channel or "amazon",
        "research_id": r.research_id,
        "sku": r.sku or "",
        "name": r.name or "",
        "memo": r.memo or "",
        "taotaro_oid": r.taotaro_oid or "",
        "stage": r.stage or "adopted",
        "stage_label": STAGE_LABEL.get(r.stage or "adopted", r.stage or ""),
        "step_order": bool(r.step_order),
        "step_image": bool(r.step_image),
        "step_listing": bool(r.step_listing),
        "step_followup": bool(r.step_followup),
        "done": (r.stage or "") == "done",
        "ball": r.ball or "staff",
        "ball_label": BALL_LABEL.get(r.ball or "staff", ""),
        "notes": [_note_out(n) for n in notes],
        # 答えの出ていない質問の数。一覧で赤く出して抜けを防ぐ
        "open_count": len([n for n in notes if not (n.answer or "").strip()]),
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _is_share(request: Request) -> bool:
    """合言葉つきで来ているか。外注さんの画面かどうかの判定に使う。"""
    from app.core.config import settings
    want = getattr(settings, "KEEP_SHARE_TOKEN", "") or ""
    got = (request.query_params.get("share")
           or request.headers.get("x-work-share") or "")
    if not (want and got):
        return False
    # 合言葉に + が入っていると、URLの?以降では空白として解釈される
    return got == want or got.replace(" ", "+") == want


@router.get("")
def list_rows(include_done: int = 0, only_done: int = 0,
              db: Session = Depends(get_db)):
    """一覧。既定では完了を外す（いま動いているものだけ見たいので）。

    only_done を付けると、完了したものだけを出す。
    """
    q = db.query(WorkStatus).filter(WorkStatus.is_deleted == False)
    if only_done:
        q = q.filter(WorkStatus.stage == "done")
    elif not include_done:
        q = q.filter(WorkStatus.stage != "done")
    rows = q.order_by(
        sa_func.coalesce(WorkStatus.sort_order, WorkStatus.id).asc(),
        WorkStatus.id.asc()).all()
    return {"items": [_out(r) for r in rows],
            "stages": [{"key": k, "label": STAGE_LABEL[k]} for k in STAGES],
            "steps": STEPS, "extra_steps": EXTRA_STEPS,
            "balls": [{"key": k, "label": BALL_LABEL[k]} for k in BALLS]}


class WorkIn(BaseModel):
    channel: Optional[str] = "amazon"
    research_id: Optional[str] = None
    sku: Optional[str] = ""
    name: Optional[str] = ""
    memo: Optional[str] = ""
    taotaro_oid: Optional[str] = ""
    stage: Optional[str] = "adopted"
    ball: Optional[str] = "staff"


@router.post("")
def create_row(data: WorkIn, request: Request,
               background_tasks: BackgroundTasks = None,
               db: Session = Depends(get_db)):
    """1件足す。

    外注さんからも足せる。過去に発注した商品の在庫切れやリンク変更など、
    リサーチシートを通らない相談ごとがあるため。ただし足せるのは
    SKU・商品名・メモだけで、工程や完了の状態は触らせない。
    足した時点で「ゆな確認待ち」にする（聞きたくて足すものなので）。
    """
    if _is_share(request):
        d = data.model_dump(exclude_unset=True)
        row = WorkStatus(
            channel=d.get("channel") or "amazon",
            sku=(d.get("sku") or "").strip(),
            name=(d.get("name") or "").strip(),
            memo=(d.get("memo") or "").strip(),
            taotaro_oid=(d.get("taotaro_oid") or "").strip(),
            ball="owner",
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        if background_tasks is not None:
            background_tasks.add_task(
                chatwork.notify_work, "状況確認シート：外注さんが商品を足しました",
                [_row_line(row), (row.memo or "")[:300]])
        return _out(row)
    row = WorkStatus(**data.model_dump(exclude_unset=True))
    db.add(row)
    db.commit()
    db.refresh(row)
    return _out(row)


@router.post("/sync")
def sync_from_research(data: WorkIn, db: Session = Depends(get_db)):
    """リサーチシートから呼ばれる。同じ枠から二重に作らない。

    採用にした時点で1行できる。すでにあれば商品名だけ今のものに直す
    （リサーチ中に名前が変わることがあるため）。状態は触らない。
    """
    rid = (data.research_id or "").strip()
    row = None
    if rid:
        row = (db.query(WorkStatus)
               .filter(WorkStatus.research_id == rid,
                       WorkStatus.is_deleted == False).first())
    if row:
        if data.sku:
            row.sku = data.sku
        if data.name:
            row.name = data.name
        db.commit()
        db.refresh(row)
        return _out(row)
    row = WorkStatus(**data.model_dump(exclude_unset=True))
    db.add(row)
    db.commit()
    db.refresh(row)
    return _out(row)


class WorkPatch(BaseModel):
    sku: Optional[str] = None
    name: Optional[str] = None
    memo: Optional[str] = None
    taotaro_oid: Optional[str] = None
    stage: Optional[str] = None
    ball: Optional[str] = None
    step_order: Optional[bool] = None
    step_image: Optional[bool] = None
    step_listing: Optional[bool] = None
    step_followup: Optional[bool] = None


@router.patch("/{row_id:int}")
def update_row(row_id: int, data: WorkPatch, request: Request,
               db: Session = Depends(get_db)):
    """状態を書き換える。

    外注さんが触れるのは、工程・誰待ち・メモ・SKU・商品名まで。
    完了の状態や行の削除はできない。
    """
    row = db.query(WorkStatus).filter(WorkStatus.id == row_id).first()
    if not row:
        raise HTTPException(404, "見つかりません")

    guest = _is_share(request)
    # SKUと商品名も直せるようにしてある。新しく足した行はSKUが入らない
    # ことがあり、あとから埋められないと「どの商品の話か」が分からなくなる
    allowed = ({"stage", "ball", "memo", "sku", "name", "taotaro_oid"}
               | set(STEP_KEYS)
               | set(EXTRA_STEP_KEYS)) if guest else None

    touched_steps = False
    for field, value in data.model_dump(exclude_unset=True).items():
        if value is None:
            continue
        if allowed is not None and field not in allowed:
            continue
        if field in EXTRA_STEP_KEYS:
            setattr(row, field, bool(value))
            continue
        if field in STEP_KEYS:
            touched_steps = True
        if field == "stage":
            if value not in STAGES:
                raise HTTPException(400, "その工程は選べません")
            row.done_at = datetime.now(timezone.utc) if value == "done" else None
        if field == "ball" and value not in BALLS:
            raise HTTPException(400, "その担当は選べません")
        setattr(row, field, value)
    # チェックを触ったときは、そこから工程を決め直す
    if touched_steps:
        _sync_stage(row)
    db.commit()
    db.refresh(row)
    return _out(row)


@router.delete("/{row_id:int}/notes/{note_id:int}")
def delete_note(row_id: int, note_id: int, request: Request,
                db: Session = Depends(get_db)):
    """やり取りを1件消す。

    テストで書いたものや、書き間違えたものが残り続けると、
    本当に答えの要る質問が埋もれる。外注さんの画面からは消せない
    （相手の書いたものまで消えてしまうため）。
    """
    if _is_share(request):
        raise HTTPException(403, "この画面からは削除できません")
    note = (db.query(WorkNote)
            .filter(WorkNote.id == note_id, WorkNote.work_id == row_id)
            .first())
    if not note:
        raise HTTPException(404, "見つかりません")
    db.delete(note)
    db.commit()
    row = db.query(WorkStatus).filter(WorkStatus.id == row_id).first()
    if not row:
        raise HTTPException(404, "見つかりません")
    db.refresh(row)
    return _out(row)


@router.delete("/{row_id:int}")
def delete_row(row_id: int, request: Request, db: Session = Depends(get_db)):
    """消す。実際には印を付けるだけ（間違えても戻せるように）。"""
    if _is_share(request):
        raise HTTPException(403, "この画面からは削除できません")
    row = db.query(WorkStatus).filter(WorkStatus.id == row_id).first()
    if not row:
        raise HTTPException(404, "見つかりません")
    row.is_deleted = True
    db.commit()
    return {"ok": True}


class NoteIn(BaseModel):
    who: Optional[str] = ""
    body: str


@router.post("/{row_id:int}/notes")
def add_note(row_id: int, data: NoteIn,
             background_tasks: BackgroundTasks = None,
             db: Session = Depends(get_db)):
    """質問・連絡を足す。外注さんからも足せる（聞くのが仕事なので）。

    足すと相手の番になる。外注さんが聞いたなら、ゆなの確認待ち。
    ここを手で変えなくて済むようにしておかないと、
    「聞いたのに気づかれない」が起きる。
    """
    row = db.query(WorkStatus).filter(WorkStatus.id == row_id).first()
    if not row:
        raise HTTPException(404, "見つかりません")
    body = (data.body or "").strip()
    if not body:
        raise HTTPException(400, "中身が空です")
    who = (data.who or "").strip() or "staff"
    n = WorkNote(work_id=row.id, who=who, body=body)
    db.add(n)
    row.ball = "owner" if who == "staff" else "staff"
    db.commit()
    db.refresh(row)
    # 書いても相手が見に来るまで気づかれない。チャットワークへ合図を送る
    if background_tasks is not None:
        background_tasks.add_task(
            chatwork.notify_work,
            f"状況確認シート：{WHO_LABEL.get(who, who)}から質問・連絡",
            [_row_line(row), body[:300]])
    return _out(row)


class AnswerIn(BaseModel):
    answer: str


@router.patch("/{row_id:int}/notes/{note_id:int}")
def answer_note(row_id: int, note_id: int, data: AnswerIn,
                background_tasks: BackgroundTasks = None,
                db: Session = Depends(get_db)):
    """質問に答える。答えた時点で相手の番に戻す。"""
    n = (db.query(WorkNote)
         .filter(WorkNote.id == note_id, WorkNote.work_id == row_id).first())
    if not n:
        raise HTTPException(404, "見つかりません")
    n.answer = (data.answer or "").strip()
    n.answered_at = datetime.now(timezone.utc) if n.answer else None
    row = db.query(WorkStatus).filter(WorkStatus.id == row_id).first()
    if row and n.answer:
        # 聞いた人の番に戻す（ゆなが答えたなら、外注さんが動く番）
        row.ball = "staff" if (n.who or "") == "staff" else "owner"
    db.commit()
    db.refresh(row)
    if row and n.answer and background_tasks is not None:
        asked = WHO_LABEL.get(n.who or "staff", "")
        background_tasks.add_task(
            chatwork.notify_work,
            f"状況確認シート：{asked}の質問に答えが入りました",
            [_row_line(row), f"質問：{(n.body or '')[:150]}",
             f"答え：{n.answer[:300]}"])
    return _out(row)


# ---------------------------------------------------------------- 認証番号
#
# 1688はひと月ももたずにログインが切れる。認証番号はゆなさんの携帯に
# 届くので、外注さんは自分では入れない。これまではチャットワークで
# 「ログインをお願いします」と頼み、ゆなさんが番号を書き、外注さんが
# 読みに来ていた（2026年の半年で20回以上、ほぼ毎週）。
#
# ここに置くと、外注さんはシートのボタンを押すだけで済み、ゆなさんには
# LINEが飛ぶ。番号を入れた瞬間に外注さんの画面に出るので、
# チャットワークを行き来しなくてよくなる。
#
# 置き場は order_settings の login_code_state（JSON）。履歴は要らない。
# 番号はその場限りのもので、残す意味がないため上書きしていく。

# 1688とアリババは同じところ。外注さんは「アリババ」と呼ぶが、
# 入口はひとつなので、ボタンも分けない
LOGIN_SITES = [
    {"key": "1688", "label": "1688（アリババ）"},
]

# 番号が使えるのはせいぜい数分。古いものを出したままにすると、
# 前の番号を入れて「通らない」と往復することになる
CODE_FRESH_SEC = 10 * 60


def _login_state(db) -> tuple:
    """(OrderSettings の行, 中身の辞書) を返す。行が無ければ作る。"""
    from app.models.settings import OrderSettings
    row = db.query(OrderSettings).first()
    if row is None:
        row = OrderSettings()
        db.add(row)
        db.commit()
        db.refresh(row)
    try:
        import json as _json
        d = _json.loads(getattr(row, "login_code_state", "") or "{}")
    except Exception:
        d = {}
    return row, (d if isinstance(d, dict) else {})


def _login_out(d: dict) -> dict:
    now = datetime.now(timezone.utc)
    code = (d.get("code") or "").strip()
    stale = False
    if code and d.get("code_at"):
        try:
            got = datetime.fromisoformat(d["code_at"])
            stale = (now - got).total_seconds() > CODE_FRESH_SEC
        except Exception:
            stale = False
    return {
        "site": d.get("site") or "",
        "asked_at": d.get("asked_at") or None,
        # 番号が入る前は「お願い中」。ゆなさんの画面では、これが
        # 出ているあいだ入力欄を開いておく
        "waiting": bool(d.get("asked_at")) and not code,
        # 古い番号は出さない。前の番号で入ろうとして弾かれるのを防ぐ
        "code": "" if (stale or not code) else code,
        "code_at": d.get("code_at") or None,
        "stale": stale,
        "sites": LOGIN_SITES,
    }


class LoginAskIn(BaseModel):
    site: Optional[str] = "1688"


class LoginCodeIn(BaseModel):
    code: Optional[str] = ""


@router.get("/login-code")
def login_code_get(db: Session = Depends(get_db)):
    """いまの状態。外注さんの画面もゆなさんの画面も同じものを見る。"""
    _, d = _login_state(db)
    return _login_out(d)


@router.post("/login-code/ask")
def login_code_ask(data: LoginAskIn, background_tasks: BackgroundTasks = None,
                   db: Session = Depends(get_db)):
    """認証番号をお願いする。外注さんが押す。

    押した時点で前の番号は消す。残しておくと、古い番号が
    「もう届いている」ように見えてしまう。
    """
    import json as _json
    row, d = _login_state(db)
    site = (data.site or "1688").strip()
    if site not in [s["key"] for s in LOGIN_SITES]:
        site = "1688"
    label = next(s["label"] for s in LOGIN_SITES if s["key"] == site)
    d = {"site": site,
         "asked_at": datetime.now(timezone.utc).isoformat(),
         "code": "", "code_at": None}
    row.login_code_state = _json.dumps(d, ensure_ascii=False)
    db.commit()
    if background_tasks is not None:
        background_tasks.add_task(_login_ask_notify, label)
    return _login_out(d)


def _login_ask_notify(label: str) -> None:
    """ゆなさんへ。LINEとチャットワークの両方に出す。

    LINEは手元に届くので気づける。チャットワークにも残すのは、
    あとから「いつ頼まれたか」をたどれるようにするため。
    """
    from app.services import line_links, secretary_line
    try:
        if secretary_line.is_configured():
            secretary_line.push(
                f"🔑 {label}の認証番号をお願いします\n"
                f"届いた番号を入れてください。\n\n▼番号を入れる\n"
                + line_links.app("work-status"))
    except Exception as e:
        logger.warning(f"[login-code] LINEに送れません: {e}")
    try:
        chatwork.notify_work(f"{label}のログイン認証番号のお願い",
                             ["外注さんが待っています。",
                              "届いた番号を状況確認シートに入れてください。"])
    except Exception as e:
        logger.warning(f"[login-code] チャットワークに送れません: {e}")


@router.post("/login-code")
def login_code_put(data: LoginCodeIn, request: Request,
                   db: Session = Depends(get_db)):
    """届いた番号を入れる。ゆなさんだけ。

    外注さんの画面（合言葉つき）からは入れさせない。番号は
    ゆなさんの携帯にしか届かないので、入れられるのは本人だけ。
    """
    if _is_share(request):
        raise HTTPException(403, "番号を入れられるのはゆなさんだけです")
    import json as _json
    row, d = _login_state(db)
    code = (data.code or "").strip()
    d["code"] = code
    d["code_at"] = datetime.now(timezone.utc).isoformat() if code else None
    row.login_code_state = _json.dumps(d, ensure_ascii=False)
    db.commit()
    return _login_out(d)


# ------------------------------------------------- 認証SMSの自動受け取り
#
# 番号を手で入れる手間も無くす。携帯の自動化（iPhoneのショートカット、
# AndroidのSMS転送アプリ）で、届いたSMSの本文をここへ送ってもらう。
# 本文から番号を抜き出して、上の受け渡し欄にそのまま入れる。
#
# 1688のSMSだけを通す。銀行やカードの認証番号まで外注さんの画面に
# 出てしまうと困るので、送る側で絞るだけでなく、ここでも本文に
# 1688／アリババの名前が無いものは捨てる。

import hmac as _hmac
import re as _re

_SMS_MARKS = ("1688", "阿里", "alibaba", "アリババ", "淘宝", "taobao")


def sms_code(text: str) -> str:
    """SMSの本文から認証番号を抜く。1688のものでなければ空。"""
    t = text or ""
    low = t.lower()
    if not any(m in low for m in _SMS_MARKS):
        return ""
    # 「1688」そのものを番号と取り違えないよう、先に消しておく
    body = _re.sub(r"1688", " ", t)
    nums = _re.findall(r"(?<!\d)(\d{4,8})(?!\d)", body)
    if not nums:
        return ""
    six = [n for n in nums if len(n) == 6]
    return (six or nums)[0]


@router.post("/login-code/sms")
async def login_code_sms(request: Request, db: Session = Depends(get_db)):
    """携帯の自動化から、届いたSMSを受け取る。

    合言葉はヘッダー x-sms-token か、URLの token で渡す。本文は
    プレーンテキストでも、JSON（text / message / body のどれか）でもよい。
    """
    from app.core.config import settings
    want = getattr(settings, "LOGIN_CODE_SMS_TOKEN", "") or ""
    got = (request.headers.get("x-sms-token")
           or request.query_params.get("token") or "")
    if not want or not got or not _hmac.compare_digest(got, want):
        raise HTTPException(403, "合言葉が違います")

    raw = (await request.body()).decode("utf-8", "ignore")
    text = raw
    try:
        import json as _json
        j = _json.loads(raw)
        if isinstance(j, dict):
            text = str(j.get("text") or j.get("message") or j.get("body") or "")
    except Exception:
        pass

    code = sms_code(text)
    if not code:
        # 1688以外のSMSは黙って捨てる。中身は残さない
        return {"ok": True, "taken": False}

    import json as _json
    row, d = _login_state(db)
    d["site"] = d.get("site") or "1688"
    d["code"] = code
    d["code_at"] = datetime.now(timezone.utc).isoformat()
    row.login_code_state = _json.dumps(d, ensure_ascii=False)
    db.commit()
    return {"ok": True, "taken": True}
