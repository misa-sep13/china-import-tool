"""メイン画像の文字をAmazonに断られたときの「箱型」。

文字を商品の箱に描いた形にすると通ることが多く、画像外注さんに作り直しを頼んでいる。
・頼む前に、もう届いていないかを部屋の添付で確かめる（a026 は届いていたのに
  気づかず、もう一度頼むところだった 2026-12-24）
・箱型でも断られたら（a026）、文字の無い白抜きを頼む
・ここから頼んだものが届いたら、確認を待たずにメインへ差し替えてAmazonへ送る
"""
import logging
import time

from sqlalchemy.orm import Session

from app.models.amazon_listing import AmazonListing, AmazonListingImage
from app.models.image_delivery import ImageDelivery, ImageDeliveryFile

logger = logging.getLogger("box_image")

KEY = "box_requests"            # {SKU: {"state", "at"}}
#   asked 箱型を頼んだ / used 箱型を使った / white_asked 白抜きを頼んだ / white_used 使った
ASKED = {"asked": "used", "white_asked": "white_used"}      # 頼んだ → 使った


def _load(db: Session) -> dict:
    from app.services.reconcile_watch import _get
    return _get(db, KEY, {}) or {}


def _put(db: Session, sku: str, state: str) -> None:
    from app.services.reconcile_watch import _set
    _set(db, KEY, {**_load(db), sku.lower(): {"state": state, "at": time.time()}})


def state(db: Session, sku: str) -> str:
    return (_load(db).get((sku or "").lower()) or {}).get("state") or ""


def _room() -> str:
    from app.services import chatwork, image_intake
    for r in chatwork.list_rooms():
        if image_intake.ROOM_NAME in str(r.get("name") or ""):
            return str(r["room_id"])
    raise ValueError("チャットワークの「画像制作依頼」の部屋が見つかりません")


def arrived(db: Session, room: str, sku: str) -> list:
    """もう届いていて、ツールがまだ取り込んでいない箱型（a026_a-2.jpg など）。"""
    from app.services import image_intake as ii
    known = set()
    for (x,) in db.query(ImageDelivery.file_ids).all():
        known.update((x or "").split(","))
    last = {}
    for f in ii._get(f"/rooms/{room}/files") or []:
        n = f.get("filename") or ""
        if ii._is_fix(n) and ii.mark_of(n).isalpha() and ii.norm(n) == ii.norm(sku):
            k = ii.base_of(n)
            if k not in last or f["upload_time"] > last[k]["upload_time"]:
                last[k] = f
    return [f for f in last.values() if str(f["file_id"]) not in known]


def ask(db: Session, row: AmazonListing) -> dict:
    """箱型を頼む。もう届いていれば頼まずに取り込む。"""
    from app.services import chatwork, image_intake as ii
    sku = (row.parent_sku or "").strip()
    if not sku:
        raise ValueError("SKUがありません")
    with ii._lock:
        db.expire_all()
        now = state(db, sku)
        if now in ASKED:
            return {"state": now}
        room = _room()
        got = arrived(db, room, sku)
        if got:
            files = [(f["filename"], ii._download(room, f["file_id"])) for f in got]
            d = ii.take(db, sku, "、".join(n for n, _ in files),
                        [f["file_id"] for f in got], files, "fix")
            _put(db, sku, "white_used" if now else "used")
            ii._notify(d, len(files), ii._title(db, row, ""), [])
            return {"state": "arrived", "id": d.id}
        if now == "white_used":
            raise ValueError("箱型も白抜きも使っています。直してほしい所を"
                             "チャットワークで伝えてください")
        # 先に控える。送ったあとで控えに失敗すると、二度頼んでしまう
        new, what = (("white_asked", "メイン画像の白抜き（文字なし）") if now == "used"
                     else ("asked", "箱型"))
        _put(db, sku, new)
        try:
            chatwork.send_message(room, f"{sku}の{what}作成お願いします。")
        except Exception:
            _put(db, sku, now)
            raise
        return {"state": new}


def _mains(db: Session, row: AmazonListing) -> dict:
    """{画像の名前（直しの番号なし）: 画像}。メインに使っている（使っていた）もの。"""
    from app.services import image_intake as ii
    imgs = (db.query(AmazonListingImage).filter(AmazonListingImage.listing_id == row.id)
            .order_by(AmazonListingImage.sort_order).all())
    if len(ii._kids(db, row.id)) > 1:
        use = [i for i in imgs if i.role == "main"]
    else:
        # 1色の商品は a がメイン。白抜きに替えたあとは後ろに回っている
        use = [i for i in imgs if ii.mark_of(i.file_name or "") == "a"]
    return {ii.base_of(i.file_name or ""): i for i in use}


def is_reply(db: Session, f: dict) -> bool:
    """箱型や白抜きを頼んだあとに届いた、1枚だけの画像か。

    直しの番号が付かない新しい名前（a025_c.jpg）で届くことがある（2026-12-25）。
    """
    from app.services import image_intake as ii
    n = f.get("filename") or ""
    if not ii.mark_of(n).isalpha():
        return False
    for sku, v in _load(db).items():
        if ii.norm(sku) == ii.norm(n):
            return int(f.get("upload_time") or 0) >= float(v.get("at") or 0)
    return False


def as_main(db: Session, sku: str, files: list) -> list:
    """1色の商品に新しい名前で届いた1枚は、メイン画像の直し版として扱う。

    色が複数あると、どの色のものか名前では決められないので触らない。
    """
    from app.services import image_intake as ii
    row = ii.find_listing(db, sku)
    if (row is None or len(files) != 1 or not state(db, row.parent_sku)
            or not ii.mark_of(files[0][0]).isalpha() or len(ii._kids(db, row.id)) != 1):
        return files
    name, blob = files[0]
    have = {ii.base_of(x or "") for (x,) in db.query(AmazonListingImage.file_name)
            .filter(AmazonListingImage.listing_id == row.id).all()}
    mains = _mains(db, row)
    if ii.base_of(name) in have or len(mains) != 1:
        return files
    stem = (row.parent_sku or sku).lower()
    mark = ii.mark_of(next(iter(mains.values())).file_name or "")
    return [(f"{stem}_{mark}-2.{name.rsplit('.', 1)[-1]}", blob)]


def auto(db: Session, d: ImageDelivery) -> bool:
    """頼んでいた箱型なら、差し替えて送る。迷うものは送らず False（人が見る）。"""
    from app.services import image_intake as ii, secretary_line
    if d.kind != "fix" or not d.listing_id or state(db, d.sku) not in ASKED:
        return False
    was = state(db, d.sku)
    row = db.get(AmazonListing, d.listing_id)
    mains = _mains(db, row)
    names = [ii.base_of(n) for (n,) in db.query(ImageDeliveryFile.name)
             .filter(ImageDeliveryFile.delivery_id == d.id).all()]
    # 全部の色のぶんがそろっているときだけ
    if not names or set(names) != set(mains):
        return False
    r = ii.apply(db, d, {})
    if len(ii._kids(db, row.id)) == 1:
        first = (db.query(AmazonListingImage).filter(AmazonListingImage.listing_id == row.id)
                 .order_by(AmazonListingImage.sort_order).first())
        box = mains[names[0]]
        if first.id != box.id:
            first.sort_order, box.sort_order = box.sort_order, first.sort_order
            db.commit()
    _put(db, d.sku, ASKED[was])
    if r["send"]:
        ii.run(d.id)
    if secretary_line.is_configured() and not (db.get(ImageDelivery, d.id).error or ""):
        secretary_line.push(
            f"📦 {'箱型' if was == 'asked' else '白抜き'}が届いたので、メイン画像を差し替えました\n{d.sku}　{ii._title(db, row, '')}\n"
            + ("Amazonに送りました。結果はあとでお知らせします。" if r["send"]
               else "Amazonへは、出品のときに一緒に送ります。"))
    return True
