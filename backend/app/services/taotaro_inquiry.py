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

from app.services import permit_mail, taotaro_video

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


def read_mails(days: int = 7, known=None, cap: int = 40) -> list:
    """問い合わせの知らせを新しい順に返す。known にある Message-ID は飛ばす。"""
    known = set(known or ())
    sender = taotaro_video.sender_address()
    out = []
    im = permit_mail._connect()
    try:
        for box in permit_mail._targets(im, permit_mail.ALL):
            try:
                permit_mail._open(im, box)
            except permit_mail.PermitMailError:
                continue
            for num in permit_mail._search_from(im, days, [sender], cap):
                typ, d = im.fetch(num, "(BODY.PEEK[HEADER.FIELDS "
                                       "(FROM SUBJECT DATE MESSAGE-ID)])")
                head = next((x[1] for x in (d or []) if isinstance(x, tuple)), b"")
                hm = permit_mail.email.message_from_bytes(head)
                h = permit_mail._headers(hm)
                m = SUBJECT.search(h["subject"] or "")
                if not m or sender not in (h["from"] or "").lower():
                    continue
                mid = h["message_id"] or f"{h['subject']}|{hm.get('Date')}"
                if mid in known:
                    continue
                known.add(mid)
                msg = permit_mail._fetch_message(im, num, prefilter=False)
                out.append({"message_id": mid, "oid": m.group(1),
                            "subject": h["subject"], "date": hm.get("Date") or "",
                            "text": _plain(msg) if msg is not None else ""})
    finally:
        try:
            im.logout()
        except Exception:
            pass
    return out
