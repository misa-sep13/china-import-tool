"""輸入許可書を、卸発注で使っているメールから拾ってくる。

通関業者からの許可書は毎回メールに埋もれてしまい、税理士へ渡すときに
探し直すことになっていた。受信箱を見て、輸入許可書のPDFだけを
ツールへ入れる。

差出人や件名では絞らない。通関業者が変わったり件名が変わったりすると
その時点で拾えなくなるため。添付PDFの中身を見て「輸入許可通知書」の
体裁かどうかで判断する。請求書などを誤って取り込まない代わりに、
どの業者から来ても拾える。
"""
import base64
import email
import email.utils
import imaplib
import io
import os
import quopri
import re
import ssl
import time
from datetime import datetime, timedelta
from email.header import decode_header, make_header

from app.services import mailer

# 既定の見に行き先。画面から選べるので、ふだんはこのままでよい
FOLDER = os.environ.get("IMAP_PERMIT_FOLDER", "INBOX")
# 1フォルダで見るメールの上限。多すぎると取り込みに時間がかかりRenderが切る
MAX_MESSAGES = 400
# 「すべてのフォルダ」を指定したときの1フォルダあたりの上限。
# 受信トレイが数千通あるので、全部見に行くと終わらない
MAX_MESSAGES_ALL = 150
ALL = "*"

# 許可書が入っているはずのないフォルダ。全部見るときに飛ばす
_SKIP_ATTRS = ("\\noselect", "\\trash", "\\junk", "\\drafts", "\\sent", "\\all")
_SKIP_WORDS = ("ごみ箱", "迷惑", "下書き", "送信済", "アーカイブ",
               "trash", "junk", "spam", "draft", "sent", "archive")


class PermitMailError(Exception):
    """画面にそのまま出せる日本語のエラー。"""


def _decode(value) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _pdf_text(content: bytes) -> str:
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            return "\n".join(page.extract_text() or "" for page in pdf.pages)
    except Exception:
        # 画像だけのPDFや壊れたPDFはここに来る。取り込み自体は続ける
        return ""


# 輸入許可書かどうかの判定。様式は通関業者・税関システムで文言が違う。
# 実物（NACCSの輸入申告控）は「輸入許可通知書」とも「許可年月日」とも
# 書いておらず、「輸入許可日」「税関通知欄」「納税額合計」で出てくる。
# 手元の1通に合わせすぎると次の様式で落ちるので、どの言い方も見る。
_MARKERS = ("輸入許可通知書", "輸入申告事項登録", "許可年月日",
            "納税額合計", "輸入許可日", "税関通知欄", "輸入を許可します")


def looks_like_permit(text: str) -> bool:
    if not text:
        return False
    # 1つだけだと、請求書に「許可年月日」と書いてあるだけで拾ってしまう
    return sum(1 for m in _MARKERS if m in text) >= 2


def _find(pattern, text, cast=str, default=None):
    m = re.search(pattern, text)
    if not m:
        return default
    try:
        return cast(m.group(1).replace(",", "").strip())
    except Exception:
        return default


# 許可の日付は様式によって呼び名が違う（「輸入許可日」「許可年月日」）
_DATE_LABELS = r"(?:輸入許可日|許可年月日|許可日)"


def _permit_date(text: str) -> str:
    """許可の日付。様式ごとの呼び名と、西暦・和暦の両方を拾う。"""
    m = re.search(_DATE_LABELS + r"\s*[:：]?\s*(\d{4})[/\-年\.](\d{1,2})[/\-月\.](\d{1,2})", text)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.search(_DATE_LABELS + r"\s*[:：]?\s*令和\s*(\d{1,2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})", text)
    if m:
        return f"{2018 + int(m.group(1))}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


def _declaration_no(text: str) -> str:
    """申告番号。

    様式によっては見出しの行と値の行が分かれていて、
      代表税番 申告種別 … 申告年月日 申告番号
      6404 S IC [ 1 ] 1 AMAGASAKI 01 2026/09/07 315 2444 7130
    のように、値は次の行の末尾に3桁+4桁+4桁で入る。ラベルの直後を読む
    書き方だと、先頭の代表税番（6404）を拾ってしまう。
    """
    for line, nxt in zip(text.split("\n"), text.split("\n")[1:]):
        if "申告番号" not in line:
            continue
        n = re.search(r"(\d{3})\s*(\d{4})\s*(\d{4})\s*$", nxt)
        if n:
            return "".join(n.groups())
    # 同じ行に続けて書かれている様式
    m = re.search(r"申告番号\s*[:：]?\s*(\d{3}\s*\d{4}\s*\d{4})", text)
    return re.sub(r"\s", "", m.group(1)) if m else ""


def parse_permit_pdf(content: bytes) -> dict:
    """許可書PDFから金額などを読み取る。読めない項目は0や空で返す。"""
    return parse_permit_text(_pdf_text(content))


def parse_permit_text(text: str) -> dict:
    """文字起こし済みの許可書から金額などを読み取る。

    仕入管理の取り込みと同じ読み方に揃えてある。ここで読めた値は
    一覧に出して見分けるためのもので、原価の按分はこれまでどおり
    仕入管理側の解析結果を使う（二重に持って食い違わせない）。

    文字起こしはPDF1つにつき1回で済ませたいので、本文を受け取る形に
    分けてある（取り込み時は判定と読み取りの両方で使う）。
    """
    total = _find(r"納税額合計\s*[\\¥￥]?\s*([\d,]+)", text,
                  lambda x: int(x.replace(",", "")), 0)
    duty = _find(r"関税\s*[\\¥￥]\s*([\d,]+)", text,
                 lambda x: int(x.replace(",", "")), 0)
    ctax = _find(r"消費税\s*[\\¥￥]\s*([\d,]+)", text,
                 lambda x: int(x.replace(",", "")), 0)
    ltax = _find(r"地方消費税\s*[\\¥￥]\s*([\d,]+)", text,
                 lambda x: int(x.replace(",", "")), 0)
    return {
        "is_permit": looks_like_permit(text),
        "permit_no": _declaration_no(text),
        **parse_permit_cargo(text),
        "permit_date": _permit_date(text),
        "permit_cny": _find(
            r"仕入書価格\s+[A-Z]\s+-\s+CIF\s+-\s+CNY\s+-\s+([\d,\.]+)",
            text, float, 0.0) or 0.0,
        "exchange_rate": _find(r"通貨レート\s+CNY\s*-\s*([\d,\.]+)",
                               text, float, 0.0) or 0.0,
        "total_tax": total or (duty + ctax + ltax),
        "customs_duty": duty,
        "consumption_tax": ctax,
        "local_consumption_tax": ltax,
    }


def parse_permit_cargo(text: str) -> dict:
    """許可書から荷物そのものの情報を読む。

    金額とは別に、貨物重量・個数・入港年月日・船便か航空便かが載っている。
    どの便の許可書かを突き合わせるのと、タオタロウの請求重量と照らすのに使う。
    読めなければ0や空で返す（原本は残るので、あとから目で見られる）。
    """
    weight = _find(r"貨物重量\s*([\d,]+\.?\d*)\s*KGM", text,
                   lambda x: float(x.replace(",", "")), 0.0) or 0.0
    packages = _find(r"貨物個数\s*([\d,]+)\s*[A-Z]{2}", text,
                     lambda x: int(x.replace(",", "")), 0) or 0
    arrival = _find(r"入港年月日\s*(\d{4}/\d{1,2}/\d{1,2})", text, str, "") or ""
    # 1枚目の左上に <SEA/IMP> か <AIR/IMP> が入る。通関料（船便のみ）の判定に使える
    transport = ""
    if re.search(r"<\s*SEA\s*/", text):
        transport = "sea"
    elif re.search(r"<\s*AIR\s*/", text):
        transport = "air"
    return {"cargo_weight": weight, "package_count": packages,
            "arrival_date": arrival.replace("/", "-") if arrival else "",
            "transport": transport}


def _connect():
    c = mailer.config()
    if not c["imap_host"] or not c["user"] or not c["password"]:
        raise PermitMailError(
            "メールの設定がありません（IMAP_HOST / SMTP_USER / SMTP_PASSWORD）")
    try:
        im = imaplib.IMAP4_SSL(c["imap_host"], c["imap_port"],
                               ssl_context=ssl.create_default_context(),
                               timeout=60)
    except Exception as e:
        raise PermitMailError(
            f"メールサーバーに繋がりませんでした（{type(e).__name__}）")

    # メールソフト側が「暗号化されたパスワード認証」になっているサーバーだと、
    # 通常のログインを拒むことがある。その場合はCRAM-MD5で入り直す。
    # どちらもSSLの中なので、通信そのものは暗号化されている
    try:
        im.login(c["user"], c["password"])
    except Exception as first:
        try:
            im.login_cram_md5(c["user"], c["password"])
        except Exception:
            raise PermitMailError(
                f"メールにログインできませんでした（{first}）。"
                "IMAP_HOST とユーザー名・パスワードをご確認ください")
    return im


def _utf7_decode(name: str) -> str:
    """IMAPのフォルダ名を日本語に戻す。

    IMAPは「変形UTF-7」という古い方式で日本語のフォルダ名を持つ。
    そのまま画面に出すと &ZgSMTA- のような文字列になって選べない。
    """
    out, i = [], 0
    while i < len(name):
        if name[i] != "&":
            out.append(name[i])
            i += 1
            continue
        j = name.find("-", i)
        if j < 0:
            out.append(name[i])
            i += 1
            continue
        chunk = name[i + 1:j]
        if not chunk:
            out.append("&")                     # &- は & そのもの
        else:
            try:
                out.append(("+" + chunk.replace(",", "/") + "-")
                           .encode("ascii").decode("utf-7"))
            except Exception:
                out.append(name[i:j + 1])       # 読めなければそのまま出す
        i = j + 1
    return "".join(out)


def list_folders():
    """メールのフォルダ一覧。画面で選んでもらうため。

    選択に使う名前（raw）は、サーバーが返したものをそのまま持つ。
    こちらで組み立て直すと、変形UTF-7の変換で取りこぼす。
    """
    im = _connect()
    try:
        typ, boxes = im.list()
        if typ != "OK":
            raise PermitMailError("フォルダの一覧を取得できませんでした")
        out = []
        for b in boxes or []:
            line = b.decode(errors="replace") if isinstance(b, bytes) else str(b)
            raw = mailer._list_name(line)
            if not raw:
                continue
            label = _utf7_decode(raw)
            attrs = line[:line.find(")") + 1].lower()
            skip = (any(a in attrs for a in _SKIP_ATTRS)
                    or any(w in label.lower() for w in _SKIP_WORDS))
            out.append({"raw": raw, "label": label, "skip": skip})
        return out
    finally:
        try:
            im.logout()
        except Exception:
            pass


def _targets(im, folder):
    """見に行くフォルダを決める。"""
    if folder and folder != ALL:
        return [folder]
    if folder != ALL:
        return [FOLDER]
    typ, boxes = im.list()
    out = []
    for b in boxes or []:
        line = b.decode(errors="replace") if isinstance(b, bytes) else str(b)
        raw = mailer._list_name(line)
        if not raw:
            continue
        label = _utf7_decode(raw).lower()
        attrs = line[:line.find(")") + 1].lower()
        if any(a in attrs for a in _SKIP_ATTRS) or any(w in label for w in _SKIP_WORDS):
            continue
        out.append(raw)
    return out or [FOLDER]


def _permit_targets(im, folder):
    """許可書を探すフォルダ。指定が無ければ、受信トレイと「輸入許可書」フォルダ。

    メールソフトの振り分けで許可書が専用フォルダへ移ると、受信トレイだけでは
    拾えない（2026-12-28のTL2603972）。フォルダ名は変形UTF-7なので日本語に戻して探す。
    """
    out = _targets(im, folder)
    if folder:
        return out
    try:
        typ, boxes = im.list()
    except Exception:
        return out
    for b in boxes or []:
        line = b.decode(errors="replace") if isinstance(b, bytes) else str(b)
        raw = mailer._list_name(line)
        if raw and raw not in out and "輸入許可" in _utf7_decode(raw):
            out.append(raw)
    return out


def _open(im, folder, readonly=True):
    if im.select(f'"{folder}"', readonly=readonly)[0] != "OK":
        raise PermitMailError(
            f"フォルダを開けませんでした（{_utf7_decode(folder)}）")


def _recent_nums(im, days: int, cap: int = MAX_MESSAGES):
    since = (datetime.now() - timedelta(days=max(1, days))).strftime("%d-%b-%Y")
    typ, data = im.search(None, "SINCE", since)
    if typ != "OK":
        raise PermitMailError("メールの検索に失敗しました")
    # 新しいものから見る。古いぶんは日数を伸ばして取り直せる
    return (data[0] or b"").split()[-cap:][::-1]


def _pdf_attachments(msg):
    """PDFの添付だけを取り出す。

    拡張子だけで見ると、業者によって application/octet-stream で
    送られてきたものを落としてしまう。中身の先頭が %PDF- かどうかも見る。
    """
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        name = _decode(part.get_filename())
        ctype = (part.get_content_type() or "").lower()
        if not name and ctype != "application/pdf":
            continue
        try:
            data = part.get_payload(decode=True) or b""
        except Exception:
            continue
        if not data:
            continue
        if not (name.lower().endswith(".pdf") or ctype == "application/pdf"
                or data[:5] == b"%PDF-"):
            continue
        yield (name or "permit.pdf"), data


def _headers(msg):
    mail_date = ""
    try:
        dt = email.utils.parsedate_to_datetime(msg.get("Date"))
        mail_date = dt.strftime("%Y-%m-%d") if dt else ""
    except Exception:
        pass
    return {
        "subject": _decode(msg.get("Subject")),
        "from": _decode(msg.get("From")),
        "message_id": (msg.get("Message-ID") or "").strip(),
        "date": mail_date,
    }


def _fetch_message(im, num, prefilter=True):
    """1通ぶんを取る。添付が無さそうなものは構造だけ見て飛ばす。

    全文を落とすと通信量が無駄なので、先に BODYSTRUCTURE を見る。
    """
    try:
        if prefilter:
            typ, st = im.fetch(num, "(BODYSTRUCTURE)")
            if typ != "OK":
                return None
            # 添付名に日本語があると、サーバーは BODYSTRUCTURE を何個かの塊
            # （文字列と、literal を含むタプル）に分けて返す。バイト列だけを
            # つなぐとタプル側の "application" "pdf" を見落とし、TWのメール
            # （2026-10-28〜）の許可書を「添付なし」として飛ばしていた。全部つなぐ
            parts = []
            for x in st or []:
                if isinstance(x, bytes):
                    parts.append(x)
                elif isinstance(x, tuple):
                    parts.extend(y for y in x if isinstance(y, bytes))
            blob = b" ".join(parts).lower()
            # 何かしら添付らしいもの（pdf・application/・attachment・ファイル名）があれば読む
            if not any(k in blob for k in (b"pdf", b"octet-stream", b'"application"',
                                            b'"attachment"', b'"filename"', b'"name"')):
                return None
        typ, raw = im.fetch(num, "(RFC822)")
        if typ != "OK" or not raw or not isinstance(raw[0], tuple):
            return None
        return email.message_from_bytes(raw[0][1])
    except Exception:
        return None


def debug_folder(folder: str, last: int = 15, try_num: str = "") -> dict:
    """フォルダの中身を件名と日付だけで返す（本文・添付は読まない）。調べ用。"""
    im = _connect()
    try:
        _open(im, folder)
        typ, all_ = im.search(None, "ALL")
        nums = (all_[0] or b"").split()
        since = (datetime.now() - timedelta(days=45)).strftime("%d-%b-%Y")
        typ2, s = im.search(None, "SINCE", since)
        out = []
        for num in nums[-last:]:
            typ3, d = im.fetch(num, "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT DATE FROM)])")
            head = b""
            meta = b""
            for x in d or []:
                if isinstance(x, tuple):
                    meta, head = x[0], x[1]
            msg = email.message_from_bytes(head or b"")
            out.append({"num": num.decode(), "internaldate": re.search(rb'INTERNALDATE "([^"]+)"', meta or b"").group(1).decode()
                        if re.search(rb'INTERNALDATE "([^"]+)"', meta or b"") else "",
                        "date": _decode(msg.get("Date")), "subject": _decode(msg.get("Subject"))[:60]})
        res = {"all": len(nums), "since45": len((s[0] or b"").split()), "since_arg": since, "last": out}
        if try_num:
            # 1通を取り込みと同じ手順で読んでみる。どこで止まるかを返す
            t = {"num": try_num}
            try:
                typ, st = im.fetch(try_num, "(BODYSTRUCTURE)")
                t["bodystructure"] = (b" ".join(x for x in st if isinstance(x, bytes))[:600]).decode("utf-8", "replace")
                typ, raw = im.fetch(try_num, "(RFC822)")
                t["rfc822_typ"] = typ
                t["raw_shapes"] = [type(x).__name__ + (f"[{len(x)}]" if isinstance(x, tuple) else "") for x in (raw or [])]
                body = next((x[1] for x in raw or [] if isinstance(x, tuple)), b"")
                t["raw_len"] = len(body)
                msg = email.message_from_bytes(body)
                t["pdfs"] = [(n, len(d)) for n, d in _pdf_attachments(msg)]
                t["parts"] = [(p.get_content_type(), _decode(p.get_filename())) for p in msg.walk()
                              if p.get_content_maintype() != "multipart"][:8]
            except Exception as e:
                t["error"] = f"{type(e).__name__}: {e}"[:300]
            res["try"] = t
        return res
    finally:
        try:
            im.logout()
        except Exception:
            pass


# 許可書のメールは1MBも無い。動画や商品画像の付いた重いメールまで毎回丸ごと
# 落としていて、取り込みが終わらなくなった（2026-12-30・31に在庫同期まで止まった）
PERMIT_MAIL_BYTES = 10 * 1024 * 1024
PERMIT_SCAN_SEC = 5 * 60


def _mail_size(im, num) -> int:
    try:
        typ, d = im.fetch(num, "(RFC822.SIZE)")
        blob = b" ".join(x[0] if isinstance(x, tuple) else x for x in (d or []) if x)
        m = re.search(rb"RFC822\.SIZE\s+(\d+)", blob)
        return int(m.group(1)) if m else 0
    except Exception:
        return 0


def _walk(im, folder, days, cap, handle, max_bytes=0, deadline=0, stats=None):
    """1フォルダぶんを見る。開けないフォルダは飛ばす。

    権限の無いフォルダや、一覧には出るが実体の無いものがある。
    そこで止めると他のフォルダまで見られなくなるので、黙って次へ進む。
    """
    try:
        _open(im, folder)
    except PermitMailError:
        return 0
    seen = 0
    for num in _recent_nums(im, days, cap):
        if deadline and time.monotonic() > deadline:
            # 新しいものから見ているので、残るのは古いメールだけ
            if stats is not None:
                stats["timeout"] = True
            break
        if max_bytes and _mail_size(im, num) > max_bytes:
            if stats is not None:
                stats["too_big"] = stats.get("too_big", 0) + 1
            continue
        msg = _fetch_message(im, num)
        if msg is None:
            continue
        seen += 1
        handle(msg, folder)
    return seen


def scan(days: int = 60, folder: str = None, stats: dict = None):
    """メールを見て、輸入許可書らしいPDFを返す。保存はしない。

    戻り値は取り込み側がそのままDBへ入れられる形にしてある。
    folder に ALL("*") を渡すと、ごみ箱などを除く全フォルダを見る。

    stats に辞書を渡すと、どこまで進んだかを入れて返す。0件だったときに
    「フォルダが違う」のか「添付が読めない」のか「許可書と判定できない」のか
    が分からないと直しようがないため。
    """
    im = _connect()
    found = []
    stats = stats if stats is not None else {}
    stats.update({"folders": [], "messages": 0, "pdfs": 0, "unreadable": 0})
    try:
        targets = _permit_targets(im, folder)
        cap = MAX_MESSAGES_ALL if folder == ALL else MAX_MESSAGES
        stats["folders"] = [_utf7_decode(t) for t in targets]

        def handle(msg, box):
            h = _headers(msg)
            for name, data_bytes in _pdf_attachments(msg):
                stats["pdfs"] += 1
                text = _pdf_text(data_bytes)
                if not text.strip():
                    # 画像だけのPDF。文字が入っていないので中身で判定できない
                    stats["unreadable"] += 1
                parsed = parse_permit_text(text)
                if not parsed.pop("is_permit"):
                    continue
                # TWの預り金残高明細書は、関税・消費税の行があるので許可書と見分けが
                # つかない（2026-11-23 に5件入った）。申告番号が読めないものは、
                # 名前に「許可」が無ければ許可書ではないとみなす。請求書・明細書は除く
                if any(w in name for w in ("残高明細", "請求書", "明細書")) and "許可" not in name:
                    continue
                if not parsed.get("permit_no") and "許可" not in name:
                    continue
                found.append({
                    **parsed,
                    "filename": name,
                    "size_bytes": len(data_bytes),
                    "pdf": data_bytes,
                    "source": "mail",
                    # Message-IDを出さないサーバーがあるので、無ければ
                    # 差出人と件名と日付で代える（同じ組は同じメール）
                    "mail_message_id": (h["message_id"]
                                        or f"{h['from']}|{h['subject']}|{h['date']}"),
                    "mail_subject": h["subject"],
                    "mail_from": h["from"],
                    "mail_date": h["date"],
                })

        for box in targets:
            stats["messages"] += _walk(im, box, days, cap, handle,
                                       max_bytes=PERMIT_MAIL_BYTES,
                                       deadline=time.monotonic() + PERMIT_SCAN_SEC,
                                       stats=stats)
    finally:
        try:
            im.logout()
        except Exception:
            pass
    return found


def scan_candidates(days: int = 60, folder: str = None):
    """PDFの添付を、許可書かどうかに関わらず並べる（調査用）。

    自動で拾えなかったときに、何を見て何を落としたのかが分からないと
    直しようがない。件名と添付名だけを返し、本体は持たない。
    """
    im = _connect()
    out = []
    try:
        targets = _targets(im, folder)
        cap = MAX_MESSAGES_ALL if len(targets) > 1 else MAX_MESSAGES

        def handle(msg, box):
            h = _headers(msg)
            for name, data_bytes in _pdf_attachments(msg):
                text = _pdf_text(data_bytes)
                out.append({
                    "folder": _utf7_decode(box),
                    "subject": h["subject"],
                    "from": h["from"],
                    "date": h["date"],
                    "filename": name,
                    "size_bytes": len(data_bytes),
                    "is_permit": looks_like_permit(text),
                    # 拾えなかったときに、何のPDFだったのかが分かる程度に
                    "text_head": (text or "")[:120].replace("\n", " "),
                })

        for box in targets:
            _walk(im, box, days, cap, handle)
    finally:
        try:
            im.logout()
        except Exception:
            pass
    return out


def scan_by_sender(addresses, days: int = 45, folder: str = None,
                   stats: dict = None):
    """差出人で絞って、添付PDFを集める。中身では判定しない。

    許可書の取り込み（scan）は「誰から来ても拾う」ために中身で見分けるが、
    請求書は相手ごとに様式も支払条件も違うので、差出人で分けるほうが確実。
    addresses は小文字のメールアドレス（部分一致）のリスト。
    """
    wanted = [str(a).strip().lower() for a in (addresses or []) if str(a).strip()]
    if not wanted:
        return []

    im = _connect()
    found = []
    stats = stats if stats is not None else {}
    stats.update({"folders": [], "messages": 0, "matched": 0, "pdfs": 0})
    try:
        targets = _targets(im, folder)
        cap = MAX_MESSAGES_ALL if len(targets) > 1 else MAX_MESSAGES
        stats["folders"] = [_utf7_decode(t) for t in targets]

        def handle(msg, box):
            h = _headers(msg)
            sender = (h["from"] or "").lower()
            hit = next((a for a in wanted if a in sender), None)
            if not hit:
                return
            stats["matched"] += 1
            for name, data_bytes in _pdf_attachments(msg):
                stats["pdfs"] += 1
                found.append({
                    "matched": hit,
                    "filename": name,
                    "size_bytes": len(data_bytes),
                    "pdf": data_bytes,
                    "text": _pdf_text(data_bytes),
                    # Message-IDを出さないサーバーがあるので、無ければ
                    # 差出人と件名と日付で代える（同じ組は同じメール）
                    "mail_message_id": (h["message_id"]
                                        or f"{h['from']}|{h['subject']}|{h['date']}"),
                    "mail_subject": h["subject"],
                    "mail_from": h["from"],
                    "mail_date": h["date"],
                })

        for box in targets:
            stats["messages"] += _walk(im, box, days, cap, handle)
    finally:
        try:
            im.logout()
        except Exception:
            pass
    return found


# 動画の添付。タオタロウから届く動作確認の動画を拾うのに使う
VIDEO_EXTS = ("mp4", "mov", "m4v", "avi", "wmv", "mkv", "webm")


def _attachments(msg, exts):
    """指定した拡張子の添付を取り出す。exts が空なら添付を全部。"""
    want = tuple(e.lower().lstrip(".") for e in (exts or ()))
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        name = _decode(part.get_filename())
        if not name:
            continue
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if want and ext not in want:
            continue
        try:
            data = part.get_payload(decode=True) or b""
        except Exception:
            continue
        if data:
            yield name, data


def _part_attachments(im, num, exts, max_part_bytes: int = 25 * 1024 * 1024):
    """添付を1つずつ取り出す。メールを丸ごと読まないので、大きくても開ける。

    タオタロウの動画は1通に3本入ることがあり、メール全体で30MBを超える。
    丸ごと読むと、生のバイト列・解析したメール・取り出した添付で
    100MB近く使い、512MBのRenderでは落ちる。

    IMAPは部分ごとに取り出せる。まず見出し（1.MIME・2.MIME…）だけを
    読んで、ほしい添付の中身（BODY[2] など）だけを取りに行く。
    見出しは数百バイトなので、何個あっても負担にならない。

    BODYSTRUCTURE を解析しないのは、添付名に日本語が入ると、サーバーが
    文字列とリテラルに分けて返してきて読み違えるため（過去に許可書で
    同じ問題が起きている）。番号を順に当たるほうが確かめやすい。
    """
    want = tuple(e.lower().lstrip(".") for e in (exts or ()))

    def _fetch_one(section):
        try:
            typ, d = im.fetch(num, f"(BODY.PEEK[{section}])")
        except Exception:
            return None
        if typ != "OK":
            return None
        return next((x[1] for x in (d or []) if isinstance(x, tuple)), None)

    def walk(prefix: str, depth: int = 0):
        if depth > 4:          # 入れ子のmultipartは深くても数段
            return
        for i in range(1, 51):  # 添付50個で打ち切り
            sec = f"{prefix}.{i}" if prefix else str(i)
            head = _fetch_one(f"{sec}.MIME")
            if not head:
                return          # その階層にもう部分は無い
            ph = email.message_from_bytes(head)
            ctype = (ph.get_content_type() or "").lower()
            if ctype.startswith("multipart/"):
                yield from walk(sec, depth + 1)
                continue
            name = _decode(ph.get_filename())
            if not name:
                continue
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if want and ext not in want:
                continue
            raw = _fetch_one(sec)
            if not raw:
                continue
            enc = (ph.get("Content-Transfer-Encoding") or "").strip().lower()
            try:
                if enc == "base64":
                    data = base64.b64decode(raw)
                elif enc in ("quoted-printable", "quoted_printable"):
                    data = quopri.decodestring(raw)
                else:
                    data = raw
            except Exception:
                continue
            del raw
            if not data:
                continue
            if len(data) > max_part_bytes:
                # 1本で大きすぎるもの。ここで持ち続けると落ちる
                del data
                continue
            yield name, data

    yield from walk("")


def _search_from(im, days: int, senders, cap: int):
    """差出人と日付で、サーバー側に探してもらう。

    全フォルダの見出しを順に読むと、通数が多いフォルダで時間が足りなくなる
    （実際、受信トレイ以外も見るようにしたら画面が待ちきれなくなった）。
    IMAPのSEARCHに差出人を渡せば、サーバーが該当するものだけ返す。
    FROMを受け付けないサーバーもあるので、その場合は日付だけで絞る。
    """
    since = (datetime.now() - timedelta(days=max(1, days))).strftime("%d-%b-%Y")
    nums = []
    for a in senders:
        try:
            typ, data = im.search(None, "SINCE", since, "FROM", f'"{a}"')
        except Exception:
            typ, data = "NO", None
        if typ != "OK":
            typ, data = im.search(None, "SINCE", since)
            if typ != "OK":
                raise PermitMailError("メールの検索に失敗しました")
            nums = (data[0] or b"").split()
            break
        nums.extend((data[0] or b"").split())
    # 同じメールが複数の差出人で引っかかることはないが、念のため重複を外す
    seen, uniq = set(), []
    for n in nums:
        if n not in seen:
            seen.add(n)
            uniq.append(n)
    return uniq[-cap:][::-1]


# 1通で落としてよい上限。これを超えるメールは中身を取りに行かない。
# Renderは512MBしかなく、大きいメールを丸ごと読むと落ちる
MAX_MAIL_BYTES = 30 * 1024 * 1024


def scan_new_from(addresses, known_ids, exts, days: int = 14,
                  folder: str = None, cap: int = 60, stats: dict = None,
                  headers_only: bool = False,
                  max_bytes: int = MAX_MAIL_BYTES):
    """差出人で絞り、まだ見ていないメールだけ中身を落として添付を返す。

    動画は1通で数MBある。取り込み済みかどうかを落としてから調べると、
    同じ動画を何度も落とすことになる。先に見出し（Message-ID）だけを見て、
    知らないメールの本文だけを取りに行く。

    1通ずつ返す（まとめて返さない）。動画は1通で数MBあるので、
    全部ためてから返すと、まとめたぶんだけメモリを使う。
    添付が無くても返すので、呼び出し側が「見た」と記録しておけば
    次から落とさずに済む。
    """
    wanted = [str(a).strip().lower() for a in (addresses or []) if str(a).strip()]
    if not wanted:
        return
    known = set(known_ids or ())

    im = _connect()
    stats = stats if stats is not None else {}
    stats.update({"folders": [], "messages": 0, "matched": 0,
                  "already": 0, "fetched": 0})
    try:
        targets = _targets(im, folder)
        stats["folders"] = [_utf7_decode(t) for t in targets]
        for box in targets:
            try:
                _open(im, box)
            except PermitMailError:
                continue
            for num in _search_from(im, days, wanted, cap):
                stats["messages"] += 1
                # まず見出しだけ。ここで落とすのは数百バイト
                try:
                    typ, d = im.fetch(
                        num, "(RFC822.SIZE BODY.PEEK[HEADER.FIELDS "
                             "(FROM SUBJECT DATE MESSAGE-ID)])")
                except Exception:
                    continue
                head = next((x[1] for x in (d or []) if isinstance(x, tuple)), b"")
                if not head:
                    continue
                # 中身を取りに行く前に、そのメールの大きさを見ておく
                meta = b" ".join(x[0] if isinstance(x, tuple) else x
                                 for x in (d or []) if x)
                m_size = re.search(rb"RFC822\.SIZE\s+(\d+)", meta or b"")
                mail_bytes = int(m_size.group(1)) if m_size else 0
                h = _headers(email.message_from_bytes(head))
                sender = (h["from"] or "").lower()
                hit = next((a for a in wanted if a in sender), None)
                if not hit:
                    continue
                stats["matched"] += 1
                key = (h["message_id"]
                       or f"{h['from']}|{h['subject']}|{h['date']}")
                if key in known:
                    stats["already"] += 1
                    continue
                known.add(key)

                base = {"matched": hit, "mail_message_id": key,
                        "mail_subject": h["subject"], "mail_from": h["from"],
                        "mail_date": h["date"], "mail_bytes": mail_bytes}
                if headers_only:
                    # 大きさと件名だけ見たいとき。中身は落とさない
                    yield {**base, "files": []}
                    continue
                if mail_bytes and mail_bytes > max_bytes:
                    # 丸ごと読むとサーバーが落ちる大きさ。添付だけ
                    # 1つずつ取りに行く（動画3本で30MB超になることがある）
                    files = [{"filename": n, "size_bytes": len(b), "content": b}
                             for n, b in _part_attachments(im, num, exts)]
                    if files:
                        stats["fetched"] += 1
                        yield {**base, "files": files}
                        del files
                        continue
                    # 取り出せなかったときは、これまでどおり知らせるだけ
                    yield {**base, "files": [], "oversize": mail_bytes}
                    continue

                msg = _fetch_message(im, num, prefilter=False)
                if msg is None:
                    continue
                stats["fetched"] += 1
                files = [{"filename": n, "size_bytes": len(b), "content": b}
                         for n, b in _attachments(msg, exts)]
                yield {**base, "files": files}
                # 次の1通に進む前に手放す。持ったままだと、見た通数ぶん
                # メモリに積み上がる
                del msg, files
    finally:
        try:
            im.logout()
        except Exception:
            pass
