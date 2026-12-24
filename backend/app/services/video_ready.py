"""届いた動画を商品にひも付け、Amazonに載せる用意ができたことをLINEで知らせる。

動画の名前はタオタロウの注文番号（5957918.mp4）なので、注文の管理番号から
SKUが分かる。Amazonの商品動画は外のツールから登録する口が見つからないので、
載せるのだけは人がする。動画・ASIN・登録画面へのリンクを1つの画面にまとめる。
"""
import logging
import re
import secrets

from sqlalchemy.orm import Session

from app.models.secretary import SecretaryVideo

log = logging.getLogger("video_ready")

UPLOAD_URL = "https://sellercentral.amazon.co.jp/home"
KEEP_WAIT_DAYS = 60         # 載せるのを待つ間は、いつもより長く残す


def order_ids(name: str) -> list:
    """5911173-5911174.mp4 のように2つ入っていることもある。"""
    return list(dict.fromkeys(re.findall(r"(?<!\d)\d{7,8}(?!\d)", name or "")))


def _skus(db: Session, oids: list) -> list:
    from app.models.order_history import OrderHistory
    from app.services import taotaro_inquiry
    if not oids:
        return []
    live = taotaro_inquiry._orders(set(oids))
    out = []
    for oid in oids:
        sku = str((live.get(oid) or {}).get("out_id") or "").strip()
        if not sku:
            h = (db.query(OrderHistory.sku)
                 .filter(OrderHistory.taotaro_order_id == oid).first())
            sku = (h[0] or "").strip() if h else ""
        if sku and sku not in out:
            out.append(sku)
    return out


def products(db: Session, skus: str) -> list:
    """[{sku, name, asin}]。ASINは開くたびに読む（あとから付くことがある）。"""
    from app.models.product import Product
    want = [s for s in (skus or "").split(",") if s]
    got = {p.sku: p for p in db.query(Product).filter(Product.sku.in_(want)).all()} if want else {}
    return [{"sku": s, "name": (got[s].name or "") if s in got else "",
             "asin": ((got[s].asin or "").strip()) if s in got else ""} for s in want]


def handle(db: Session, forward, f: dict) -> bool:
    """届いた動画1本。知らせたら True。転送の流れは止めない。"""
    from app.services import chatwork, line_links, secretary_line
    try:
        skus = _skus(db, order_ids(f["filename"]) or order_ids(forward.mail_subject))
        items = products(db, ",".join(skus))
        # 楽天だけの商品には、Amazonに載せる知らせは要らない
        if skus and not any(p["asin"] or p["sku"].lower().startswith("a") for p in items):
            return False
        v = db.query(SecretaryVideo).filter(SecretaryVideo.forward_id == forward.id).first()
        if v is None:
            v = SecretaryVideo(token=secrets.token_urlsafe(24), filename=f["filename"],
                               content_type=chatwork.content_type_of(f["filename"]),
                               size_bytes=f["size_bytes"], content=f["content"],
                               forward_id=forward.id)
            db.add(v)
        v.skus, v.state = ",".join(skus), "wait"
        db.commit()
        if not secretary_line.is_configured():
            return False
        t = ["🎬 商品の動画が届きました"]
        t += [f"{p['name'][:40]}（{p['sku']}）" + ("" if p["asin"] else "　※ASINはまだです")
              for p in items] or [f"どの商品か分かりませんでした（{f['filename']}）"]
        t += ["", "▼動画を見て、Amazonに載せる", line_links.app(f"video-in?id={v.id}")]
        secretary_line.push("\n".join(t))
        return True
    except Exception as e:
        db.rollback()
        log.warning("動画を商品にひも付けられませんでした: %s", e)
        return False
