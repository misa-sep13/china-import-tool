"""「Amazonへ出品する」を1回押したあとの続きを、自動で進める。

親がAmazonのカタログにできるまで数分〜数時間かかることがあり、これまでは
人がもう一度ボタンを押しに来ないと子（色）が出なかった。出品のあとの
確かめも、押さないと走らなかった。

  parent … 親ができるのを待っている。できたら子を送る
  check  … 送り終わった。Amazonから読み戻して、結果をLINEで知らせる

人が出品を押したものだけが対象で、押していないものを出すことはない。
"""
import logging
import time

from sqlalchemy.orm import Session

from app.models.amazon_listing import AmazonListing

logger = logging.getLogger("auto_submit")

KEY = "auto_submit_waiting"         # {listing_id: {"state", "sku", "since"}}
PARENT_LIMIT = 24 * 3600            # 親がこれだけ待ってもできなければ知らせる
CHECK_LIMIT = 2 * 3600              # ASINや画像が出そろうのを待つ長さ
IMAGE_CHECK_LIMIT = 15 * 60         # 画像は入ったが、Amazonの指摘が残っているときに待つ長さ


def _load(db: Session) -> dict:
    from app.services.reconcile_watch import _get
    return _get(db, KEY, {}) or {}


def _put(db: Session, listing_id, value) -> None:
    from app.services.reconcile_watch import _set
    cur = _load(db)
    if value is None:
        if cur.pop(str(listing_id), None) is None:
            return
    else:
        cur[str(listing_id)] = value
    _set(db, KEY, cur)


def wait_parent(db: Session, listing_id: int, sku: str) -> None:
    old = _load(db).get(str(listing_id)) or {}
    same = old.get("state") == "parent" and old.get("sku") == sku
    _put(db, listing_id, {"state": "parent", "sku": sku,
                          "since": old["since"] if same else time.time()})


def wait_check(db: Session, listing_id: int, images: bool = False) -> None:
    """images=True は、出品済みの商品に画像だけを送ったとき（知らせの言い方が変わる）。"""
    _put(db, listing_id, {"state": "check", "since": time.time(), "images": images})


def clear(db: Session, listing_id: int) -> None:
    _put(db, listing_id, None)


def state(db: Session, listing_id: int) -> str:
    return (_load(db).get(str(listing_id)) or {}).get("state") or ""


def _soft(note: str) -> bool:
    """「書いておくとよい項目が空いている」という案内か。Amazonも表示は止めないと書いている。"""
    return note.startswith("Amazonからの指摘") and "欠落していても" in note


def _one(db: Session, k: str, w: dict) -> bool:
    from app.api.routes import amazon_listings as al
    from app.services import amazon_api, image_intake
    from app.services.auto_master import _notify
    row = db.get(AmazonListing, int(k))
    if row is None:
        _put(db, k, None)
        return False
    age = time.time() - float(w.get("since") or 0)

    if w.get("state") == "parent":
        if not amazon_api.fetch_listing(w["sku"]).get("asin"):
            if age > PARENT_LIMIT:
                _put(db, k, None)
                _notify(db, row, "🔧 この商品の出品が途中です（やり直しが必要）",
                        [f"親 {w['sku']} が1日たってもAmazonにできません。色ごとの出品はまだ送っていません。",
                         "下のリンクから、もう一度出品してください。"])
            return False
        r = al.submit(al.SubmitIn(listing_ids=[row.id], dry_run=False), db)["results"][0]
        if not r.get("ok") and state(db, row.id) != "parent":
            clear(db, row.id)
            why = [r.get("error") or ""] + [
                f"{x.get('sku')}：{(i.get('message') if isinstance(i, dict) else i)}"
                for x in r.get("sent") or [] if not x.get("ok")
                for i in (x.get("issues") or [x.get("error") or "理由が返ってきません"])[:2]]
            _notify(db, row, "⚠️ Amazonの出品で、弾かれた色があります",
                    ["・" + str(x)[:150] for x in why if x][:8])
        return True

    v = al.verify_listing(row.id, db)
    items = v.get("items") or []
    # 表示に影響しない案内だけなら、⚠️ にせず下に小さく添える
    soft = any(_soft(n) for x in items for n in x.get("notes") or [])
    for x in items:
        x["notes"] = [n for n in x.get("notes") or [] if not _soft(n)]
    notes = [n for x in items for n in x["notes"]]
    ok = bool(items) and not notes
    tail = (["", "（Amazonから「書いておくとよい項目が空いている」という案内があります。"
             "商品の表示には影響しません）"] if soft else [])
    # 画像は入っていて、残りがAmazonの指摘だけなら、待っても消えないことが多い。
    # 2時間だまっていたため、検索に出ない状態になったことに気づけなかった
    # （2026-12-24 a025。メイン画像の文字を指摘されていた）
    limit = (IMAGE_CHECK_LIMIT if w.get("images") and all(
        n.startswith("Amazonからの指摘") for n in notes) else CHECK_LIMIT)
    if not ok and age < limit:
        return False                    # 反映の途中かもしれないので、もう少し待つ
    _put(db, k, None)
    if ok:
        _notify(db, row, "✅ 画像がAmazonに入りました" if w.get("images")
                else "✅ Amazonに出品できました",
                [f"{x['sku']}　{x.get('url') or ''}" for x in items if x.get("kind") != "親"] + tail)
    elif w.get("images") and any(image_intake.main_ng(n) for n in notes):
        _notify(db, row, "⚠️ 画像は入りましたが、メイン画像がAmazonに認められていません",
                ["メイン画像に文字やロゴがあるという指摘です。このままだと検索に出ないことがあります。"]
                + image_intake.fix_lines(db, row))
    else:
        _notify(db, row, ("⚠️ 画像を送りましたが" if w.get("images") else "⚠️ 出品しましたが")
                + "、確かめてほしいところがあります",
                [f"・{x['sku']}：{n}"[:150] for x in items for n in x.get("notes") or []][:8] + tail)
    return True


def step(db: Session) -> int:
    """待ちを1件ずつ見る。進んだ件数を返す。"""
    n = 0
    for k, w in list(_load(db).items()):
        try:
            n += bool(_one(db, k, w))
        except Exception as e:
            db.rollback()
            logger.warning(f"[auto-submit] {k} の続きで失敗: {e}")
    return n
