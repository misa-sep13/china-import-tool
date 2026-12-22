"""タオタロウの「未読の問い合わせがあります」メールを読む。

タオタロウは検品で色違いなどを見つけると問い合わせを出す。APIには
問い合わせを読む口が無いが、2時間ほど未読のままだと
「商品ID 6015625 未読の問い合わせがあります」というメールが届く。
商品IDはタオタロウの注文番号なので、APIの注文と突き合わせれば
どのSKUの話かが分かる。

メールは読むだけ（フォルダは読み取り専用で開く。既読にもしない）。
"""
import html
import logging
import re

from app.services import permit_mail

log = logging.getLogger("taotaro_inquiry")

SUBJECT = re.compile(r"商品ID\s*[:：]?\s*(\d{5,})\D*問い合わせ")
MAX_TEXT = 3000


def _plain(msg) -> str:
    """本文を文字だけにする。text/plain が無ければHTMLから起こす。"""
    plain, rich = "", ""
    for part in msg.walk():
        kind = part.get_content_type()
        if kind not in ("text/plain", "text/html") or part.get_filename():
            continue
        raw = part.get_payload(decode=True) or b""
        try:
            text = raw.decode(part.get_content_charset() or "utf-8", "replace")
        except LookupError:
            text = raw.decode("utf-8", "replace")
        if kind == "text/plain":
            plain += text
        else:
            rich += text
    if not plain.strip() and rich:
        t = re.sub(r"(?is)<(style|script|head).*?</\1>", "", rich)
        t = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)>", "\n", t)
        plain = html.unescape(re.sub(r"<[^>]+>", " ", t))
    lines = [re.sub(r"[ \t\u3000\xa0]+", " ", x).strip() for x in plain.splitlines()]
    return "\n".join(x for x in lines if x)[:MAX_TEXT]


def read_mails(days: int = 7, known=None, cap: int = 300) -> list:
    """問い合わせの知らせを新しい順に返す。known にある Message-ID は飛ばす。

    動画のメールとは差出人が違うので、差出人ではなく件名で見分ける。
    """
    known = set(known or ())
    out = []
    im = permit_mail._connect()
    try:
        for box in permit_mail._targets(im, permit_mail.ALL):
            try:
                permit_mail._open(im, box)
            except permit_mail.PermitMailError:
                continue
            for num in permit_mail._recent_nums(im, days, cap):
                typ, d = im.fetch(num, "(BODY.PEEK[HEADER.FIELDS "
                                       "(FROM SUBJECT DATE MESSAGE-ID)])")
                head = next((x[1] for x in (d or []) if isinstance(x, tuple)), b"")
                hm = permit_mail.email.message_from_bytes(head)
                h = permit_mail._headers(hm)
                m = SUBJECT.search(h["subject"] or "")
                if not m:
                    continue
                mid = h["message_id"] or f"{h['subject']}|{hm.get('Date')}"
                if mid in known:
                    continue
                known.add(mid)
                msg = permit_mail._fetch_message(im, num, prefilter=False)
                out.append({"message_id": mid, "oid": m.group(1),
                            "subject": h["subject"], "date": hm.get("Date") or "",
                            "from": h["from"],
                            "text": _plain(msg) if msg is not None else ""})
    finally:
        try:
            im.logout()
        except Exception:
            pass
    return out


SEEN_KEY = "taotaro_inquiry_seen"
REPLY_URL = "https://www.yiwutaro.com/member/order-list"
_ASKS = re.compile(r"[？?]|でしょうか|ますか|ください|下さい|お願い|ご指示|ご希望")


def parse(text: str) -> dict:
    """本文から、問い合わせの中身と時刻だけを抜く。形が変わっていたら本文ごと返す。"""
    m = re.search(r"【お問い合わせ内容】\s*(.*?)\s*【お問い合わせを確認する】", text or "", re.S)
    body = (m.group(1) if m else (text or "")).strip()
    at = re.search(r"\[(\d{4}/\d{1,2}/\d{1,2} \d{1,2}:\d{2})\]", text or "")
    # 「承知致しました」のような連絡だけのものと分ける。読めないときは返事が要る側に倒す
    return {"body": body[:600], "at": at.group(1) if at else "",
            "needs_reply": not m or not body or bool(_ASKS.search(body))}


def _orders(oids: set) -> dict:
    """注文番号から注文を引く。引けなくても知らせは出す。"""
    from app.services import taotaro
    found = {}
    try:
        for page in range(1, 6):
            d = taotaro.list_orders(page=page, limit=100)
            for o in d["items"]:
                if str(o.get("oid")) in oids:
                    found[str(o["oid"])] = o
            if len(found) == len(oids) or not d["has_more_pages"]:
                break
    except Exception as e:
        log.warning("問い合わせの注文を引けませんでした: %s", e)
    return found


def _text(mails: list, orders: dict, names: dict) -> str:
    lines = ["📩 タオタロウから問い合わせ"]
    for x in sorted(mails, key=lambda x: not x["needs_reply"]):
        o = orders.get(x["oid"]) or {}
        sku = str(o.get("out_id") or "").strip()
        lines += ["", "❗返事が要ります" if x["needs_reply"] else "・連絡のみ（返事は不要そうです）"]
        if sku:
            name = (names.get(sku) or o.get("title_trans") or "")[:24]
            lines.append(f"{name}（{sku}）{o.get('quantity') or '?'}個・{o.get('state_label') or ''}")
        lines.append(f"商品ID {x['oid']}　{x['at']}")
        lines.append(x["body"] or "（中身を読めませんでした。サイトで見てください）")
    lines += ["", "返事と写真はこちら", REPLY_URL]
    return "\n".join(lines)


def tick(db) -> dict:
    """新しい問い合わせをLINEで1通にまとめて知らせる。同じメールは二度知らせない。"""
    from app.models.product import Product
    from app.services import secretary_line
    from app.services.reconcile_watch import _get, _set

    seen = _get(db, SEEN_KEY)
    mails = read_mails(days=3, known=seen or [])
    if not mails:
        return {"new": 0}
    ids = [x["message_id"] for x in mails]
    if seen is None:
        # 初回は、注文ごとにいちばん新しい1通だけ（済んだやり取りまで流さない）
        latest = {}
        for x in mails:
            latest.setdefault(x["oid"], x)
        mails = list(latest.values())
    for x in mails:
        x.update(parse(x["text"]))
    orders = _orders({x["oid"] for x in mails})
    skus = [str(o.get("out_id") or "").strip() for o in orders.values()]
    names = {p.sku: p.name or "" for p in
             db.query(Product).filter(Product.sku.in_(skus)).all()} if skus else {}
    secretary_line.push(_text(mails, orders, names))
    # 送れてから控える。送れなかったら次の回でもう一度送る
    _set(db, SEEN_KEY, ((seen or []) + ids)[-500:])
    return {"new": len(mails), "need": sum(1 for x in mails if x["needs_reply"])}
