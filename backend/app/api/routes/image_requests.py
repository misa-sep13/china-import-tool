"""画像作成の依頼一覧。

リサーチシートから指示書をチャットワークへ送ると1件できる。送ったあとは
「誰に何を頼んでいて、いまどうなっているか」を追える場所が無く、
チャットの履歴をさかのぼるしかなかった。

外注さんには合言葉つきのURLでこの一覧だけを見せる。進み具合は本人に
変えてもらう（毎回こちらへ連絡してもらわなくて済む）。合言葉で通るのは
このAPIだけで、他の画面には一切届かない。
"""
import json
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func as sa_func
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.image_request import ImageRequest
from app.services import image_facts

router = APIRouter(prefix="/image-requests", tags=["image-requests"])

# 依頼を出してから手を離れるまで。done になったら作業中の一覧から消える。
# 画像ができてから商品登録が済むまでに間が空くので、その間を
# 「画像制作完了」→「商品登録待ち」の2段で持つ。
# 納品データが消えるのは done のときだけ（商品登録で使うため）
STATUSES = ["requested", "working", "review", "image_done", "listing_wait", "done"]
STATUS_LABEL = {
    "requested": "依頼済",
    "working": "作業中",
    "review": "確認待ち",
    "image_done": "画像制作完了",
    "listing_wait": "商品登録待ち",
    "done": "完了",
}


# ここより先は「画像ができた」扱い。入るには見比べが要る
_BEFORE_DONE = {"requested", "working", "review"}


def _out(r: ImageRequest) -> dict:
    facts = image_facts.loads(r.facts)
    return {
        "facts": facts or None,
        "facts_missing": image_facts.missing(facts),
        "checks": image_facts.loads(r.checks),
        "id": r.id,
        "source": r.source or "amazon",
        "research_id": r.research_id,
        "sku": r.sku or "",
        "name": r.name or "",
        "doc_name": r.doc_name or "",
        "detail": r.detail or "",
        "ref_url": r.ref_url or "",
        "main_url": r.main_url or "",
        "room_name": r.room_name or "",
        "sent_at": r.sent_at.isoformat() if r.sent_at else None,
        "sort_order": r.sort_order if r.sort_order is not None else r.id,
        "status": r.status or "requested",
        "status_label": STATUS_LABEL.get(r.status or "requested", ""),
        "assignee": r.assignee or "",
        "due_date": r.due_date or "",
        "reply": r.reply or "",
        "deliverable_url": r.deliverable_url or "",
        "done_at": r.done_at.isoformat() if r.done_at else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _is_share(request: Request) -> bool:
    """合言葉つきで来ているか。外注さんの画面かどうかの判定に使う。"""
    from app.core.config import settings
    want = getattr(settings, "KEEP_SHARE_TOKEN", "") or ""
    got = (request.query_params.get("share")
           or request.headers.get("x-image-share") or "")
    if not (want and got):
        return False
    # 合言葉に + が入っていると、URLの?以降では空白として解釈される
    return got == want or got.replace(" ", "+") == want


@router.get("")
def list_requests(include_done: int = 0, db: Session = Depends(get_db)):
    """依頼の一覧。既定では完了を外す（作業中だけを見たいので）。"""
    q = db.query(ImageRequest).filter(ImageRequest.is_deleted == False)
    if not include_done:
        q = q.filter(ImageRequest.status != "done")
    # 新しく足したものが上に来るように、新しい順。上下に動かした並びが
    # あればそちらを優先する（sort_order を入れていないものは作った順）
    rows = q.order_by(
        sa_func.coalesce(ImageRequest.sort_order, ImageRequest.id).desc(),
        ImageRequest.id.desc(),
    ).all()
    done = (db.query(ImageRequest)
            .filter(ImageRequest.is_deleted == False,
                    ImageRequest.status == "done").count())
    # 参考画像のidだけ添える。中身は <img> が別で読みに来る
    from app.models.image_request import ImageRequestPhoto as _Photo
    photos = {}
    ids = [r.id for r in rows]
    if ids:
        for pid, rid in (db.query(_Photo.id, _Photo.request_id)
                         .filter(_Photo.request_id.in_(ids))
                         .order_by(_Photo.sort_order, _Photo.id).all()):
            photos.setdefault(rid, []).append(pid)

    # 納品データ（置いてあるファイル）。中身は重いので件数と大きさだけ
    from app.models.image_request import ImageRequestFile as _File
    files: dict = {}
    if ids:
        for fid, rid, fname, fsize in (
                db.query(_File.id, _File.request_id, _File.name, _File.size)
                .filter(_File.request_id.in_(ids))
                .order_by(_File.id).all()):
            files.setdefault(rid, []).append(
                {"id": fid, "name": fname or "", "size": fsize or 0})

    items = []
    for r in rows:
        d = _out(r)
        d["photos"] = photos.get(r.id, [])
        d["files"] = files.get(r.id, [])
        # ライバルの画像があるか。URLは画面側が組み立てる
        d["has_cover"] = bool(_cover_image(db, r))
        items.append(d)
    return {"items": items, "done_count": done,
            "checks": [{"key": k, "label": v} for k, v in image_facts.CHECKS],
            "statuses": [{"value": v, "label": STATUS_LABEL[v]} for v in STATUSES]}


class ImageRequestIn(BaseModel):
    source: str = "manual"
    research_id: Optional[str] = None
    sku: str = ""
    name: str = ""
    doc_name: str = ""
    detail: str = ""
    ref_url: str = ""
    main_url: str = ""
    room_id: Optional[str] = None
    room_name: str = ""
    assignee: str = ""
    due_date: str = ""
    # チャットワークへ送った直後に作る場合は True。送信時刻が入る
    sent: bool = False
    facts: Optional[dict] = None      # この実物で作ってください


@router.post("")
def create_request(data: ImageRequestIn, db: Session = Depends(get_db)):
    """1件足す。シートからの自動登録と、手で足す場合の両方で使う。"""
    if not (data.sku or "").strip() and not (data.name or "").strip():
        raise HTTPException(400, "SKUか商品名のどちらかは入れてください")
    row = ImageRequest(
        source=data.source or "manual",
        research_id=data.research_id,
        sku=(data.sku or "").strip(),
        name=(data.name or "").strip(),
        doc_name=(data.doc_name or "").strip(),
        detail=data.detail or "",
        ref_url=(data.ref_url or "").strip(),
        main_url=(data.main_url or "").strip(),
        room_id=data.room_id,
        room_name=(data.room_name or "").strip(),
        assignee=(data.assignee or "").strip(),
        due_date=(data.due_date or "").strip(),
        status="requested",
        facts=(json.dumps(image_facts.clean(data.facts), ensure_ascii=False)
               if data.facts else None),
        sent_at=datetime.now(timezone.utc) if data.sent else None,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _out(row)


class ImageRequestPatch(BaseModel):
    status: Optional[str] = None
    assignee: Optional[str] = None
    due_date: Optional[str] = None
    reply: Optional[str] = None
    deliverable_url: Optional[str] = None
    sku: Optional[str] = None
    name: Optional[str] = None
    detail: Optional[str] = None
    ref_url: Optional[str] = None
    main_url: Optional[str] = None
    # 依頼日。一覧を作る前に出した依頼を、実際に出した日に直せるように
    sent_at: Optional[str] = None


@router.patch("/{req_id:int}")
def update_request(req_id: int, data: ImageRequestPatch, request: Request,
                   db: Session = Depends(get_db)):
    """進み具合や連絡を書き換える。

    合言葉で入っている外注さんは、進み具合・納品先・連絡だけを触れる。
    依頼の中身（SKU・商品名・依頼内容）はこちらでしか変えられない。
    """
    row = db.query(ImageRequest).filter(ImageRequest.id == req_id).first()
    if not row:
        raise HTTPException(404, "見つかりません")

    guest = _is_share(request)
    allowed = {"status", "reply", "deliverable_url"} if guest else None
    dropped = 0          # 完了にしたときに消した納品データの数
    dropped_photos = 0   # 同じく消した参考画像の数

    for field, value in data.model_dump(exclude_unset=True).items():
        if value is None:
            continue
        if allowed is not None and field not in allowed:
            continue
        if field == "sent_at":
            # 画面からは YYYY-MM-DD で来る。日付だけ分かれば足りる
            try:
                row.sent_at = datetime.fromisoformat(str(value)[:10]).replace(
                    tzinfo=timezone.utc)
            except ValueError:
                raise HTTPException(400, "日付の形が違います（2026-09-11 の形で）")
            continue
        if field == "status":
            if value not in STATUSES:
                raise HTTPException(400, "その進み具合は選べません")
            # 実物と見比べずに完成にすると、実物に無いものが写った画像が
            # そのまま出品される（a07の天窓）。ここで必ず止める
            if (row.status or "requested") in _BEFORE_DONE and value not in _BEFORE_DONE:
                if guest:
                    raise HTTPException(400, "画像ができたら「確認待ち」にしてください。"
                                             "こちらで実物と見比べてから完了にします")
                lack = image_facts.missing(image_facts.loads(row.facts))
                if lack:
                    raise HTTPException(400, "実物の情報が足りないので完成にできません。"
                                             "「実物」の欄から入れてください（" + "・".join(lack[:6]) + "）")
                left = image_facts.unchecked(image_facts.loads(row.checks))
                if left:
                    raise HTTPException(400, "実物との見比べが終わっていません。"
                                             "「見比べる」から確認してください（残り" + str(len(left)) + "項目）")
            # 完了にした時刻を残す。戻したら消す（やり直しがあるため）
            row.done_at = datetime.now(timezone.utc) if value == "done" else None
            # 完了＝商品登録まで終わったということ。納品データも参考画像も
            # もう要らないので、ここで消して容量を空ける
            if value == "done":
                dropped = _drop_files(db, row.id)
                dropped_photos = _drop_photos(db, row.id)
        setattr(row, field, value)
    db.commit()
    db.refresh(row)
    out = _out(row)
    if dropped:
        out["dropped_files"] = dropped
    if dropped_photos:
        out["dropped_photos"] = dropped_photos
    return out


@router.post("/{req_id:int}/move")
def move_request(req_id: int, direction: str, request: Request,
                 db: Session = Depends(get_db)):
    """並びをひとつ上／下へ動かす。

    順番は sort_order で持つ。入れていない行は作った順（id）を使うので、
    動かすときに関係する2行ぶんだけ値を確定させて入れ替える。
    """
    if _is_share(request):
        raise HTTPException(403, "この画面からは並べ替えられません")
    if direction not in ("up", "down"):
        raise HTTPException(400, "up か down を指定してください")

    # 一覧と同じ並び（新しいものが上）で数える。ここが逆だと
    # ▲を押したのに下へ動いて見える
    rows = (db.query(ImageRequest)
            .filter(ImageRequest.is_deleted == False)
            .order_by(sa_func.coalesce(ImageRequest.sort_order,
                                       ImageRequest.id).desc(),
                      ImageRequest.id.desc())
            .all())
    idx = next((i for i, r in enumerate(rows) if r.id == req_id), None)
    if idx is None:
        raise HTTPException(404, "見つかりません")
    other = idx - 1 if direction == "up" else idx + 1
    if other < 0 or other >= len(rows):
        return {"ok": True, "moved": False}   # 端なので動かさない

    a, b = rows[idx], rows[other]
    a_key = a.sort_order if a.sort_order is not None else a.id
    b_key = b.sort_order if b.sort_order is not None else b.id
    a.sort_order, b.sort_order = b_key, a_key
    db.commit()
    return {"ok": True, "moved": True}


@router.delete("/{req_id:int}")
def delete_request(req_id: int, request: Request, db: Session = Depends(get_db)):
    """消す。外注さんの画面からは消せない。"""
    if _is_share(request):
        raise HTTPException(403, "この画面からは消せません")
    row = db.query(ImageRequest).filter(ImageRequest.id == req_id).first()
    if not row:
        raise HTTPException(404, "見つかりません")
    row.is_deleted = True
    db.commit()
    return {"ok": True}


# ============================================================
# 参考画像
# ============================================================
# 「この色で」を言葉で説明するより、現物を1枚見せたほうが早い。
# 外注さんは共有URLでこの一覧を見るので、そこから見えるところに置く。
#
# 画像は <img src="..."> で読まれる。ヘッダーを付けられないので、
# 合言葉はURLの ?share= に付ける（main.py の middleware がそれを見る）。

import io as _io

from fastapi import File, Response, UploadFile
from PIL import Image

from app.models.image_request import ImageRequestPhoto

_VIEW_MAX = 1400   # 開いて見るときの長辺
_THUMB_MAX = 240   # 一覧に並べるときの長辺
_MAX_UPLOAD = 20 * 1024 * 1024


def _shrink(raw: bytes, longest: int) -> bytes:
    """長辺を揃えてJPEGにする。元のままだと通信量がすぐ膨らむ。"""
    im = Image.open(_io.BytesIO(raw))
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    w, h = im.size
    if max(w, h) > longest:
        if w >= h:
            im = im.resize((longest, max(1, round(h * longest / w))))
        else:
            im = im.resize((max(1, round(w * longest / h)), longest))
    buf = _io.BytesIO()
    im.save(buf, format="JPEG", quality=85, optimize=True)
    return buf.getvalue()


def _photo_out(p: ImageRequestPhoto) -> dict:
    return {"id": p.id, "name": p.name or "",
            "created_at": p.created_at.isoformat() if p.created_at else None}


@router.get("/{req_id:int}/photos")
def list_photos(req_id: int, db: Session = Depends(get_db)):
    """その依頼に付いている参考画像の一覧（中身は入れない）。"""
    rows = (db.query(ImageRequestPhoto)
            .filter(ImageRequestPhoto.request_id == req_id)
            .order_by(ImageRequestPhoto.sort_order, ImageRequestPhoto.id).all())
    return {"items": [_photo_out(p) for p in rows]}


@router.post("/{req_id:int}/photos")
async def add_photos(req_id: int, request: Request,
                     files: list[UploadFile] = File(...),
                     db: Session = Depends(get_db)):
    """参考画像を足す。外注さんの画面からは足せない。"""
    if _is_share(request):
        raise HTTPException(403, "この画面からは画像を足せません")
    req = db.query(ImageRequest).filter(ImageRequest.id == req_id).first()
    if not req:
        raise HTTPException(404, "依頼が見つかりません")

    last = (db.query(sa_func.max(ImageRequestPhoto.sort_order))
            .filter(ImageRequestPhoto.request_id == req_id).scalar() or 0)
    saved = []
    for f in files:
        raw = await f.read()
        if not raw:
            continue
        if len(raw) > _MAX_UPLOAD:
            raise HTTPException(400, f"{f.filename} が大きすぎます（20MBまで）")
        try:
            view = _shrink(raw, _VIEW_MAX)
            thumb = _shrink(raw, _THUMB_MAX)
        except Exception:
            raise HTTPException(400, f"{f.filename} は画像として読めませんでした")
        last += 1
        p = ImageRequestPhoto(request_id=req_id, name=(f.filename or "")[:200],
                              content_type="image/jpeg", data=view,
                              thumb=thumb, sort_order=last)
        db.add(p)
        db.flush()
        saved.append(_photo_out(p))
    db.commit()
    return {"items": saved}


@router.get("/photo/{photo_id:int}")
def get_photo(photo_id: int, thumb: int = 0, db: Session = Depends(get_db)):
    """画像そのもの。<img src> から読まれる。

    中身は入れ替わらないので、ブラウザに長く持たせて読み直しを減らす。
    """
    p = (db.query(ImageRequestPhoto)
         .filter(ImageRequestPhoto.id == photo_id).first())
    if not p:
        raise HTTPException(404, "画像が見つかりません")
    body = (p.thumb if thumb else p.data) or p.data
    if not body:
        raise HTTPException(404, "画像が空です")
    return Response(content=body, media_type=p.content_type or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=604800"})


@router.delete("/photo/{photo_id:int}")
def delete_photo(photo_id: int, request: Request,
                 db: Session = Depends(get_db)):
    """参考画像を消す。外注さんの画面からは消せない。"""
    if _is_share(request):
        raise HTTPException(403, "この画面からは画像を消せません")
    p = (db.query(ImageRequestPhoto)
         .filter(ImageRequestPhoto.id == photo_id).first())
    if not p:
        raise HTTPException(404, "画像が見つかりません")
    db.delete(p)
    db.commit()
    return {"ok": True}


# ============================================================
# 商品の見た目（ライバルの画像）
# ============================================================
# 一覧に文字だけ並んでいても何の商品か分からない。リサーチシートに
# 貼ってあるライバルの画像をそのまま小さく出す。
#
# 画像はリサーチシートの中にある。シートはJSONの塊で1行に入っていて
# （amazon_research_sheet）、行ごとの image に貼り付けた画像が入る。
# data URL のことも、Amazonの画像URLのこともある。

from urllib.parse import quote

import base64 as _base64
import binascii as _binascii
import json as _json
import re as _re

from starlette.responses import RedirectResponse

from app.models.amazon_research import AmazonResearchSheet


def _first_asin(ref_url: str) -> str:
    m = _re.search(r"/dp/([A-Z0-9]{10})", str(ref_url or ""))
    return m.group(1) if m else ""


# リサーチシートはJSONの塊で1行に入っている（amazon_research_sheet）。
# 毎回ほどくと重いので、保存された時刻が変わるまで覚えておく
_SHEET = {"key": None, "by_asin": {}, "by_research": {}}


def _sheet_index(db: Session) -> dict:
    """シートの中身から「ASIN→画像」「リサーチID→画像」を作る。"""
    row = (db.query(AmazonResearchSheet)
           .filter(AmazonResearchSheet.workspace == "default").first())
    if not row or not row.data:
        return {"by_asin": {}, "by_research": {}}
    key = (row.updated_at.isoformat() if row.updated_at else "",
           row.size_bytes or 0)
    if _SHEET["key"] == key:
        return _SHEET
    try:
        data = _json.loads(row.data)
    except (ValueError, TypeError):
        return {"by_asin": {}, "by_research": {}}

    by_asin, by_research = {}, {}
    for res in (data or {}).get("researches", []) or []:
        rid = str((res or {}).get("id") or "")
        for r in (res or {}).get("rows", []) or []:
            img = str((r or {}).get("image") or "").strip()
            if not img:
                continue
            asin = str((r or {}).get("asin") or "").strip().upper()
            if asin and asin not in by_asin:
                by_asin[asin] = img
            if rid and rid not in by_research:
                by_research[rid] = img
    _SHEET.update({"key": key, "by_asin": by_asin, "by_research": by_research})
    return _SHEET


def _cover_image(db: Session, r: ImageRequest) -> str:
    """その依頼の「顔」になる画像。無ければ空。"""
    idx = _sheet_index(db)
    asin = _first_asin(r.ref_url).upper()
    if asin and asin in idx["by_asin"]:
        return idx["by_asin"][asin]
    rid = str(r.research_id or "").strip()
    if rid and rid in idx["by_research"]:
        return idx["by_research"][rid]
    return ""


@router.get("/{req_id:int}/cover")
def get_cover(req_id: int, db: Session = Depends(get_db)):
    """ライバルの画像を返す。<img src> から読まれる。

    画像の持ち方が2通りある。
      ・data URL（シートに貼り付けたもの。120px程度）→ そのまま返す
      ・Amazonの画像URL → そちらへ送る（うちの通信量を使わない）
    """
    r = db.query(ImageRequest).filter(ImageRequest.id == req_id).first()
    if not r:
        raise HTTPException(404, "依頼が見つかりません")
    url = _cover_image(db, r)
    if not url:
        raise HTTPException(404, "画像がありません")
    if url.startswith("data:"):
        head, _, body = url.partition(",")
        try:
            raw = _base64.b64decode(body)
        except (ValueError, _binascii.Error):
            raise HTTPException(404, "画像を読めませんでした")
        ctype = head[5:].split(";")[0] or "image/jpeg"
        return Response(content=raw, media_type=ctype,
                        headers={"Cache-Control": "public, max-age=86400"})
    if url.startswith("http"):
        return RedirectResponse(url, status_code=302)
    raise HTTPException(404, "画像がありません")


# ============================================================
# 納品データの一時置き場
# ============================================================
# 外注さんから届く画像（ZIP）を、依頼の行に置いておく。商品登録に
# 使ったら要らないので、進み具合を「完了」にした時点で中身を消す。
# ずっと置くとすぐ容量を食う（10MBのZIPが依頼のぶんだけ増える）。

from app.models.image_request import ImageRequestFile

_MAX_FILE = 60 * 1024 * 1024     # 1ファイル60MBまで
_MAX_TOTAL = 200 * 1024 * 1024   # 1依頼あたり合計200MBまで


def _file_out(f: ImageRequestFile) -> dict:
    return {"id": f.id, "name": f.name or "", "size": f.size or 0,
            "created_at": f.created_at.isoformat() if f.created_at else None}


def _drop_files(db: Session, req_id: int) -> int:
    """その依頼の納品データを消す。完了にしたときに呼ぶ。"""
    n = (db.query(ImageRequestFile)
         .filter(ImageRequestFile.request_id == req_id)
         .delete(synchronize_session=False))
    return n or 0


def _drop_photos(db: Session, req_id: int) -> int:
    """その依頼の参考画像を消す。完了にしたときに呼ぶ。

    参考画像は依頼を出すときの説明用で、商品登録まで終われば用が済む。
    1枚ずつは小さくても依頼の数だけ積もるので、納品データと一緒に消す。
    戻すことはできないので、消すのは完了にしたときだけにする。
    """
    from app.models.image_request import ImageRequestPhoto
    n = (db.query(ImageRequestPhoto)
         .filter(ImageRequestPhoto.request_id == req_id)
         .delete(synchronize_session=False))
    return n or 0


@router.post("/{req_id:int}/files")
async def add_files(req_id: int, request: Request,
                    files: list[UploadFile] = File(...),
                    db: Session = Depends(get_db)):
    """納品データを置く。外注さんの画面からも置ける。"""
    req = db.query(ImageRequest).filter(ImageRequest.id == req_id).first()
    if not req:
        raise HTTPException(404, "依頼が見つかりません")
    have = sum(int(f.size or 0) for f in db.query(ImageRequestFile)
               .filter(ImageRequestFile.request_id == req_id).all())

    saved = []
    for f in files:
        raw = await f.read()
        if not raw:
            continue
        if len(raw) > _MAX_FILE:
            raise HTTPException(400, f"{f.filename} が大きすぎます（60MBまで）")
        have += len(raw)
        if have > _MAX_TOTAL:
            raise HTTPException(
                400, "この依頼に置ける合計を超えました（200MBまで）。"
                     "要らないものを消してから入れてください")
        row = ImageRequestFile(
            request_id=req_id, name=(f.filename or "file")[:200],
            content_type=f.content_type or "application/octet-stream",
            size=len(raw), data=raw)
        db.add(row)
        db.flush()
        saved.append(_file_out(row))
    # 画像が差し替わったら、前に付けた印は当てにならない。見比べ直してもらう
    if saved:
        req.checks = None
    db.commit()
    return {"items": saved}


@router.get("/{req_id:int}/files")
def list_files(req_id: int, db: Session = Depends(get_db)):
    rows = (db.query(ImageRequestFile)
            .filter(ImageRequestFile.request_id == req_id)
            .order_by(ImageRequestFile.id).all())
    return {"items": [_file_out(f) for f in rows]}


@router.get("/file/{file_id:int}")
def get_file(file_id: int, db: Session = Depends(get_db)):
    """納品データを落とす。<a href> から開くので合言葉はURLに付ける。"""
    f = (db.query(ImageRequestFile)
         .filter(ImageRequestFile.id == file_id).first())
    if not f or not f.data:
        raise HTTPException(404, "ファイルが見つかりません")
    name = quote(f.name or "file")
    return Response(
        content=f.data,
        media_type=f.content_type or "application/octet-stream",
        headers={"Content-Disposition":
                 f"attachment; filename*=UTF-8''{name}"})


@router.delete("/file/{file_id:int}")
def delete_file(file_id: int, request: Request, db: Session = Depends(get_db)):
    """納品データを消す。置いた本人が間違えたときに使う。"""
    f = (db.query(ImageRequestFile)
         .filter(ImageRequestFile.id == file_id).first())
    if not f:
        raise HTTPException(404, "ファイルが見つかりません")
    db.delete(f)
    db.commit()
    return {"ok": True}


# ============================================================
# 実物の情報と、届いた画像の見比べ
# ============================================================

class FactsDraftIn(BaseModel):
    # [{color, sku, cn, url}]。cn は仕入先のページでの型の名前
    items: list[dict] = []


@router.post("/facts-draft")
def facts_draft(body: FactsDraftIn, request: Request):
    """仕入先のページから、色ごとの型の写真と名前を引く。読むだけ。

    1つに決まらないときは空で返す。近いものを当てずっぽうで入れると、
    別の型の写真を「実物」として渡してしまう。
    """
    if _is_share(request):
        raise HTTPException(403, "この画面からは使えません")
    from app.services import taotaro
    pages, out = {}, []
    for x in (body.items or [])[:40]:
        url = str(x.get("url") or "").strip()
        cn = str(x.get("cn") or "").strip()
        it = {k: str(x.get(k) or "").strip() for k in ("color", "sku", "cn", "url")}
        it.update({"image": "", "size": "", "matched": False})
        if url and url not in pages:
            try:
                pages[url] = {"skus": taotaro.goods_detail(url).get("skus") or []}
            except Exception as e:
                pages[url] = {"skus": [], "error": str(e)[:200]}
        skus = (pages.get(url) or {}).get("skus") or []
        hit = taotaro.match_sku(skus, "", "", cn) if (skus and cn) else None
        if not hit and len(skus) == 1:
            hit = skus[0]
        if hit:
            it["matched"] = True
            it["image"] = hit.get("image") or ""
            it["cn"] = image_facts.sku_label(hit) or cn
        it["size"] = image_facts.size_hint(it["cn"])
        out.append(it)
    cands = {}
    for url, pg in pages.items():
        seen, lst = set(), []
        for s in pg["skus"]:
            lab = image_facts.sku_label(s)
            if lab in seen:
                continue
            seen.add(lab)
            lst.append({"cn": lab, "image": s.get("image") or "",
                        "size": image_facts.size_hint(lab)})
        cands[url] = {"items": lst[:200], "error": pg.get("error") or ""}
    return {"items": out, "candidates": cands}


class FactsWordsIn(BaseModel):
    images: list[str] = []      # 仕入先の写真のURL、または貼り付けた写真（data:）
    names: list[str] = []
    note: str = ""


@router.post("/facts-words")
def facts_words(body: FactsWordsIn, request: Request):
    """実物の写真から「あるもの」「ないもの」の下書きを作る。何も保存しない。"""
    if _is_share(request):
        raise HTTPException(403, "この画面からは使えません")
    import base64
    pics = []
    for u in list(dict.fromkeys(body.images))[:4]:
        try:
            if u.startswith("data:image/"):
                if len(u) <= _MAX_UPLOAD:
                    pics.append(_shrink(base64.b64decode(u.split(",", 1)[1]), 800))
            else:
                pics.append(_supplier_pic(u, 800))
        except Exception:
            continue
    return image_facts.draft_words(pics, body.names[:20], body.note)


def _supplier_pic(url: str, longest: int) -> bytes:
    """仕入先の写真を取って小さくする。決まった置き場所のほかは読まない。"""
    from urllib.parse import urlparse
    import httpx
    u = urlparse(url)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host.endswith((".alicdn.com", ".media-amazon.com")):
        raise HTTPException(400, "仕入先の写真ではありません")
    try:
        r = httpx.get(url, timeout=30, follow_redirects=False)
        r.raise_for_status()
        if len(r.content) > _MAX_UPLOAD:
            raise ValueError("大きすぎます")
        return _shrink(r.content, longest)
    except Exception:
        raise HTTPException(502, "写真を読めませんでした")


@router.get("/facts-image")
def facts_image(url: str, request: Request):
    """仕入先の写真をJPEGで返す。Wordの指示書に貼るために使う。"""
    if _is_share(request):
        raise HTTPException(403, "この画面からは使えません")
    body = _supplier_pic(url, 700)
    return Response(content=body, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400"})


class FactsIn(BaseModel):
    facts: dict


@router.put("/{req_id:int}/facts")
def save_facts(req_id: int, body: FactsIn, request: Request,
               db: Session = Depends(get_db)):
    if _is_share(request):
        raise HTTPException(403, "この画面からは変えられません")
    row = db.query(ImageRequest).filter(ImageRequest.id == req_id).first()
    if not row:
        raise HTTPException(404, "見つかりません")
    raw = json.dumps(image_facts.clean(body.facts), ensure_ascii=False)
    if len(raw) > image_facts.MAX_JSON:
        raise HTTPException(400, "写真が大きすぎます")
    if raw != (row.facts or ""):
        row.checks = None       # 実物の情報が変われば、見比べもやり直し
    row.facts = raw
    db.commit()
    db.refresh(row)
    return _out(row)


class ChecksIn(BaseModel):
    checks: dict


@router.put("/{req_id:int}/checks")
def save_checks(req_id: int, body: ChecksIn, request: Request,
                db: Session = Depends(get_db)):
    """見比べた印。外注さんの画面からは付けられない（作った人とは別の目で見る）。"""
    if _is_share(request):
        raise HTTPException(403, "この画面からは付けられません")
    row = db.query(ImageRequest).filter(ImageRequest.id == req_id).first()
    if not row:
        raise HTTPException(404, "見つかりません")
    row.checks = json.dumps({k: bool(body.checks.get(k)) for k in image_facts.CHECK_KEYS})
    db.commit()
    db.refresh(row)
    return _out(row)


_PIC = (".jpg", ".jpeg", ".png", ".webp")


@router.get("/{req_id:int}/delivered")
def delivered(req_id: int, request: Request, db: Session = Depends(get_db)):
    """届いた画像を、ZIPの中身もほどいて縮小で返す（見比べる画面用）。

    1枚ずつ別の呼び出しにすると、同じZIPを何度もメモリに載せて
    サーバーが落ちるので、1回でまとめて返す。
    """
    if _is_share(request):
        raise HTTPException(403, "この画面からは使えません")
    import zipfile
    items, skipped = [], 0

    def add(name, raw):
        nonlocal skipped
        if len(items) >= 60:
            skipped += 1
            return
        try:
            b = _shrink(raw, 1000)
        except Exception:
            skipped += 1
            return
        items.append({"name": name, "data": "data:image/jpeg;base64,"
                      + _base64.b64encode(b).decode()})

    ids = [i for (i,) in db.query(ImageRequestFile.id)
           .filter(ImageRequestFile.request_id == req_id)
           .order_by(ImageRequestFile.id).all()]
    for fid in ids:
        name, raw = (db.query(ImageRequestFile.name, ImageRequestFile.data)
                     .filter(ImageRequestFile.id == fid).first())
        low = (name or "").lower()
        if low.endswith(_PIC):
            add(name, raw or b"")
        elif low.endswith(".zip"):
            try:
                with zipfile.ZipFile(_io.BytesIO(raw or b"")) as z:
                    infos = sorted((i for i in z.infolist()
                                    if i.filename.lower().endswith(_PIC)
                                    and "__MACOSX" not in i.filename),
                                   key=lambda i: i.filename)
                    for i in infos:
                        if i.file_size > 40 * 1024 * 1024 or i.flag_bits & 1:
                            skipped += 1
                            continue
                        add(i.filename, z.read(i))
            except zipfile.BadZipFile:
                skipped += 1
        else:
            continue
        raw = None
    return {"items": items, "skipped": skipped}
