"""出品の準備ができたら、Amazonに載る中身をLINEで見せて、リンクから出品を始める。

・見せる中身は、実際に送る形（submit の dry_run）から取り出す。別に組み立てると、
  見たものと載るものが食い違う
・リンクは知らせ1回につき1度だけ効く（合言葉 nonce）。開き直しや戻るで二重に
  出さない。知らせたあとで中身が変わっていたら、勝手に始めずに見てもらう
・画像があとから入ったときも、同じ形で知らせる（もう一度送ると画像が載る）

READY {listing_id: {nonce, sig, kind, state, at, image}}
  state … ""（まだ）/ run（送っている）/ done（送り終えた）
WAIT  {listing_id: sig}  足りないものがあって待っている。中身が変わったら見直す
"""
import hashlib
import json
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models.amazon_listing import (AmazonListing, AmazonListingChild,
                                       AmazonListingImage)

logger = logging.getLogger("ready_notice")

READY = "listing_ready"
WAIT = "listing_ready_wait"
RUN_LIMIT = 15 * 60            # 送っている途中でサーバーが入れ替わったとみなす長さ
IMAGE_SETTLE = 10 * 60         # 画像を入れている最中に知らせない
LINE_MAX = 4200                # secretary_line.MAX_CHARS より小さく（リンクが切れないように）
_lock = threading.Lock()

# 専用の欄に出すもの、内部の番号なので見せないもの
_SHOWN = {"item_name", "brand", "product_description", "bullet_point",
          "generic_keyword", "purchasable_offer", "externally_assigned_product_identifier",
          "fulfillment_availability", "parentage_level", "child_parent_sku_relationship",
          "variation_theme", "list_price", "recommended_browse_nodes", "condition_type"}


def _load(db: Session, key: str) -> dict:
    from app.services.reconcile_watch import _get
    return _get(db, key, {}) or {}


def _put(db: Session, key: str, lid, value) -> None:
    from app.services.reconcile_watch import _set
    cur = _load(db, key)
    if value is None:
        if cur.pop(str(lid), None) is None:
            return
    else:
        cur[str(lid)] = value
    _set(db, key, cur)


def _vals(attrs: dict, name: str) -> list:
    return [str(x["value"]) for x in attrs.get(name) or []
            if isinstance(x, dict) and x.get("value") not in (None, "")]


def _plain(html: str) -> str:
    s = re.sub(r"<\s*(br|/p|/li)[^>]*>", "\n", html or "", flags=re.I)
    return re.sub(r"<[^>]+>", "", s).strip()


def _flat(v) -> str:
    """寸法や素材など、入れ子の値を1行にする。"""
    if isinstance(v, list):
        return "・".join(x for x in (_flat(i) for i in v) if x)
    if isinstance(v, dict):
        v = {k: x for k, x in v.items() if k not in ("marketplace_id", "language_tag")}
        if "value" in v:
            return f"{v['value']} {v.get('unit') or ''}".strip()
        return " × ".join(x for x in (_flat(i) for i in v.values()) if x)
    return "" if v is None else str(v)


def content(db: Session, row: AmazonListing) -> dict:
    """Amazonに載る中身。画面とLINEの両方がこれを使う。"""
    from app.api.routes import amazon_listings as al
    from app.services import amazon_api
    r = al.submit(al.SubmitIn(listing_ids=[row.id], dry_run=True), db)["results"][0]
    sent = r.get("sent") or []
    kids = [x for x in sent if x["kind"] != "親"]
    first = (kids or sent)[0]["attributes"] if sent else {}
    names = {c.sku: c for c in db.query(AmazonListingChild)
             .filter(AmazonListingChild.listing_id == row.id).all()}
    hn = amazon_api.find_attr_name(row.product_type, "title_differentiation",
                                   "highlight") if row.product_type else None
    titles = (amazon_api.fetch_product_type_schema(row.product_type) or {}).get("titles") or {}

    def price(a):
        try:
            return int(a["purchasable_offer"][0]["our_price"][0]["schedule"][0]["value_with_tax"])
        except (KeyError, IndexError, TypeError, ValueError):
            return None

    imgs = [i for (i,) in db.query(AmazonListingImage.id)
            .filter(AmazonListingImage.listing_id == row.id).all()]
    other = []
    for k, v in first.items():
        if k in _SHOWN or k == hn or "image" in k:
            continue
        t = _flat(v)
        if t:
            other.append({"label": titles.get(k) or k, "value": t[:120]})
    out = {
        "id": row.id, "research_id": row.research_id, "name": row.research_title or "",
        "parent_sku": sent[0]["sku"] if sent else (row.parent_sku or ""),
        "title": (_vals(sent[0]["attributes"], "item_name") or [""])[0] if sent else "",
        "brand": (_vals(first, "brand") or [""])[0],
        "highlight": (_vals(first, hn) or [""])[0] if hn else "",
        "bullets": _vals(first, "bullet_point"),
        "description": _plain((_vals(first, "product_description") or [""])[0]),
        "keywords": (_vals(first, "generic_keyword") or [""])[0],
        "profit_rate": row.profit_rate, "images": len(imgs), "other": other,
        "kids": [{"sku": x["sku"], "jan": x.get("jan") or "",
                  "axis": " ".join(a for a in (names[x["sku"]].axis1, names[x["sku"]].axis2) if a)
                  if x["sku"] in names else "",
                  "title": (_vals(x["attributes"], "item_name") or [""])[0],
                  "price": price(x["attributes"])} for x in kids],
        "problems": r.get("problems") or [],
        "blocking": al._blocking(r.get("problems") or []),
    }
    # 画像の公開URLなどは毎回変わりうるので、人が見る中身だけで見分ける
    keep = {k: out[k] for k in ("parent_sku", "title", "brand", "highlight", "bullets",
                                "description", "keywords", "kids", "other")}
    out["sig"] = hashlib.sha1(json.dumps(keep, ensure_ascii=False, sort_keys=True)
                              .encode()).hexdigest()[:16]
    return out


def links(lid: int, nonce: str) -> tuple:
    from app.services import line_links
    base = f"listing-go?id={lid}&n={nonce}"
    return line_links.app(base + "&go=1"), line_links.app(base)


def warnings(c: dict) -> list:
    out = []
    if not c["images"]:
        out.append("⚠️ 画像なし（あとから足せます）")
    gs1 = [k["jan"] for k in c["kids"]
           if k["jan"] and any(k["jan"] in p and "GS1に未登録" in p for p in c["problems"])]
    if gs1:
        out.append("⚠️ JANがGS1に未登録の記録です（登録済みなら大丈夫）：" + "、".join(gs1))
    return out


def text(c: dict, go: str, see: str) -> str:
    prices = sorted({k["price"] for k in c["kids"] if k["price"]})
    yen = "〜".join(f"{p:,}円" for p in dict.fromkeys(prices[:1] + prices[-1:])) or "売価なし"
    rate = f"・粗利率 {c['profit_rate']}%" if c.get("profit_rate") is not None else ""
    head = ["🛒 Amazonに出品する準備ができました",
            f"{c['parent_sku']}　{c['name']}"[:80], f"売価 {yen}{rate}"] + warnings(c)
    body = ["", "【商品名】", c["title"]]
    body += ["", f"【バリエーション {len(c['kids'])}件】"]
    for k in c["kids"]:
        body.append(f"・{k['axis'] or '単品'}　{k['sku']}")
        if k["title"] and k["title"] != c["title"]:
            body.append(f"　{k['title']}")
    if c["highlight"]:
        body += ["", "【商品ハイライト】", c["highlight"]]
    body += ["", "【商品の要点】"] + ["・" + b for b in c["bullets"]]
    tail = ["", "【検索キーワード】", c["keywords"], "",
            "▼この内容で出品する（押すと始まります）", go,
            "", "▼中身を見る（出品は始まりません）", see]
    # 商品説明は要点と同じ内容なので載せない（ゆなさんの指定）。画面では開いて読める
    s = "\n".join(head + body + tail)
    if len(s) > LINE_MAX:       # 要点が長すぎるとき。リンクは必ず残す
        end = "\n".join(tail[3:])
        s = "\n".join(head + body)[:LINE_MAX - len(end) - 20] + "\n…（続きは画面で）\n" + end
    return s


def _listed(kids: list) -> bool:
    """Amazonに出ているか。ツールを通さずExcelで出した商品（a07）は、商品マスタのASINで見る。"""
    if any(c.asin or c.status in ("submitted", "live") for c in kids):
        return True
    from sqlalchemy.orm import object_session
    from app.models.product import Product
    skus = [c.sku.strip() for c in kids if (c.sku or "").strip()]
    db = object_session(kids[0]) if skus else None
    return db is not None and any(
        (a or "").strip() for (a,) in db.query(Product.asin).filter(Product.sku.in_(skus)).all())


def _kids(db: Session, lid: int) -> list:
    return (db.query(AmazonListingChild)
            .filter(AmazonListingChild.listing_id == lid).all())


def send(db: Session, row: AmazonListing, c: dict = None) -> str:
    """中身をLINEで見せる。送れたら nonce を返す。"""
    from app.services import secretary_line
    if not secretary_line.is_configured():
        return ""
    c = c or content(db, row)
    nonce = secrets.token_urlsafe(9)
    # 先に控える。送ったあとで控えに失敗すると、押しても効かないリンクが残る
    _put(db, READY, row.id, {"nonce": nonce, "sig": c["sig"], "kind": "list",
                             "state": "", "at": time.time()})
    try:
        secretary_line.push(text(c, *links(row.id, nonce)))
    except Exception as e:
        # 控えだけ残ると「もう知らせた」と扱われ、二度と送られない。次の回にやり直す
        logger.warning(f"[ready-notice] LINEに送れません（次の回にもう一度）: {e}")
        _put(db, READY, row.id, None)
        _put(db, WAIT, row.id, "retry")
        return ""
    return nonce


def _wait_sig(c: dict) -> str:
    """待っているあいだの控え。中身が同じでも、止めている理由が変われば見直す
    （画像の見比べが終わった、など中身に出ない理由があるため）。"""
    why = hashlib.sha1("\n".join(c["blocking"]).encode()).hexdigest()[:8]
    return f"{c['sig']}|{why}"


def after_check(db: Session, row: AmazonListing, checked: list, ask: list) -> str:
    """Amazonの検証のあと。合格なら知らせ、足りなければ直るのを待つ。"""
    from app.services import auto_master, line_links
    if _listed(_kids(db, row.id)):
        _put(db, WAIT, row.id, None)
        return "listed"
    c = content(db, row)
    ng = [f"{x.get('sku')}：{i.get('message') if isinstance(i, dict) else i}"[:150]
          for x in checked if not x.get("ok") for i in (x.get("issues") or ["検証に通りません"])[:2]]
    if ask or c["blocking"] or ng:
        _put(db, WAIT, row.id, _wait_sig(c))
        if not ask:             # ask は auto_attrs が聞いている
            auto_master._notify(db, row, "⚠️ Amazonに出品する前に、直すところがあります",
                                ["・" + x for x in (c["blocking"] + ng)[:8]]
                                + (["▼借りた仕様を確かめる\n" + line_links.research(row.research_id, line_links.DRAFT)]
                                   if any("借りた仕様" in x for x in c["blocking"]) else [])
                                + ["直すと、もう一度確かめてからお知らせします。"])
        return "waiting"
    _put(db, WAIT, row.id, None)
    old = _load(db, READY).get(str(row.id)) or {}
    if old.get("sig") == c["sig"]:
        return "same"
    return "sent" if send(db, row, c) else "failed"


def launch(db: Session, row: AmazonListing, nonce: str, force: bool) -> dict:
    """リンクが押された。始めてよければ state=started（送るのは呼び出し側）。"""
    with _lock:
        db.expire_all()
        e = _load(db, READY).get(str(row.id)) or {}
        if not nonce or not secrets.compare_digest(str(e.get("nonce") or ""), nonce):
            return {"state": "old", "reasons": ["古いお知らせのリンクです。新しいほうを開いてください"]}
        if e.get("state"):
            return {"state": "already", "reasons": []}
        if e.get("kind") == "list" and _listed(_kids(db, row.id)):
            return {"state": "already", "reasons": []}
        c = content(db, row)
        if c["blocking"]:
            return {"state": "stopped", "reasons": c["blocking"]}
        if c["sig"] != e.get("sig") and not force:
            return {"state": "changed", "reasons": ["お知らせのあとで中身が変わっています。見てから押してください"]}
        _put(db, READY, row.id, {**e, "sig": c["sig"], "state": "run", "at": time.time()})
        return {"state": "started", "reasons": []}


def run(listing_id: int) -> None:
    """実際に送る。画面を閉じても進むように、裏で動かす。"""
    from app.api.routes import amazon_listings as al
    from app.core.database import SessionLocal
    from app.services import auto_master
    db = SessionLocal()
    try:
        why, r = [], {}
        e = _load(db, READY).get(str(listing_id)) or {}
        if e.get("kind") == "images":
            # 出品済みなので画像だけ送る。まるごと送ると売価などが古い中身に戻る
            from app.services import auto_submit, image_intake
            row = db.get(AmazonListing, listing_id)
            try:
                why = image_intake.send_images(db, row)
            except Exception as x:
                db.rollback()
                why = [f"{type(x).__name__}: {x}"]
            _put(db, READY, listing_id, {**e, "state": "" if why else "done", "at": time.time()})
            if why:
                auto_master._notify(db, row, "⚠️ 画像をAmazonに送れませんでした",
                                    ["・" + str(x)[:150] for x in why[:8]])
            else:
                auto_submit.wait_check(db, listing_id, images=True)
            return
        try:
            r = al.submit(al.SubmitIn(listing_ids=[listing_id], dry_run=False), db)["results"][0]
        except Exception as e:
            db.rollback()
            logger.exception("[ready-notice] 出品で失敗")
            why = [f"{type(e).__name__}: {e}"]
        ok = bool(r.get("ok") or r.get("waiting_parent"))
        e = _load(db, READY).get(str(listing_id)) or {}
        # 失敗したときは、直してから同じリンクでもう一度押せるようにする
        _put(db, READY, listing_id, {**e, "state": "done" if ok else "", "at": time.time()})
        if ok:
            return
        why += [r.get("error") or ""] + [
            f"{x.get('sku')}：{(i.get('message') if isinstance(i, dict) else i)}"
            for x in r.get("sent") or [] if not x.get("ok")
            for i in (x.get("issues") or [x.get("error") or "理由が返ってきません"])[:2]]
        row = db.get(AmazonListing, listing_id)
        auto_master._notify(db, row, "⚠️ Amazonに出品できませんでした",
                            ["・" + str(x)[:150] for x in why if x][:8])
    finally:
        db.close()


def step(db: Session) -> int:
    """10分おき。足りないものが直ったか、画像があとから入ったかを見る。"""
    from app.services import auto_attrs, auto_master, line_links, secretary_line
    from app.services.reconcile_watch import _aware
    n = 0
    for k, sig in list(_load(db, WAIT).items()):
        row = db.get(AmazonListing, int(k))
        if row is None or _listed(_kids(db, int(k))):
            _put(db, WAIT, k, None)
        elif _wait_sig(content(db, row)) != sig:
            _put(db, WAIT, k, None)
            auto_attrs.queue(db, int(k))    # 次の回で検証し直す
            n += 1
    now = datetime.now(timezone.utc)
    for k, e in list(_load(db, READY).items()):
        row = db.get(AmazonListing, int(k))
        if row is None:
            _put(db, READY, k, None)
            continue
        if e.get("state") == "run":
            if time.time() - float(e.get("at") or 0) > RUN_LIMIT:
                _put(db, READY, k, {**e, "state": ""})
                auto_master._notify(db, row, "⚠️ Amazonへの出品が途中で切れました",
                                    ["出品できたか分かりません。下のリンクで確かめて、"
                                     "まだなら、もう一度出品してください。"])
            continue
        at = [_aware(c.submitted_at) for c in _kids(db, int(k))
              if c.submitted_at and c.status in ("submitted", "live")]
        if not at or not secretary_line.is_configured():
            continue
        new = [i for i in db.query(AmazonListingImage.id, AmazonListingImage.created_at)
               .filter(AmazonListingImage.listing_id == row.id).all()
               if i.created_at and _aware(i.created_at) > max(at)]
        if not new:
            continue
        top = max(i.id for i in new)
        if (e.get("image") == top
                or now - max(_aware(i.created_at) for i in new) < timedelta(seconds=IMAGE_SETTLE)):
            continue
        nonce = secrets.token_urlsafe(9)
        c = content(db, row)
        _put(db, READY, k, {"nonce": nonce, "sig": c["sig"], "kind": "images", "state": "",
                            "at": time.time(), "image": top})
        go, see = links(row.id, nonce)
        msg = (
            f"🖼 画像が入りました。Amazonに送れます\n{c['parent_sku']}　{c['name']}"[:120]
            + f"\n画像 {c['images']}枚\n\n▼画像をAmazonに送る（押すと始まります）\n{go}"
            + f"\n\n▼中身を見る（まだ送りません）\n{see}"
            + "\n\n▼画像を見る・直す\n" + line_links.research(row.research_id, line_links.REG))
        try:
            secretary_line.push(msg)
            n += 1
        except Exception as x:
            logger.warning(f"[ready-notice] 画像の知らせを送れません（次の回にもう一度）: {x}")
            _put(db, READY, k, e)
    return n
