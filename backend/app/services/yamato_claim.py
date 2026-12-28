"""ヤマトの破損・紛失で送る請求書（PDF）とメール文。

様式は、これまでExcelで作っていた請求書に合わせている。
単価は税抜として扱い、消費税10%を足す（これまでの請求書と同じ計算）。
"""
import io
import threading
import unicodedata
from pathlib import Path

KINDS = {"damage": "破損", "lost": "紛失"}
MAX_LINES = 20

# 自社の情報の項目。値はデータベースにだけ置く（リポジトリは公開のため）
FIELDS = ("company", "representative", "zip", "address", "tel", "reg_no",
          "bank", "mail_to", "office", "signature")

_FONT = "YamatoInvoice"
_FONT_FILE = Path(__file__).resolve().parents[3] / "assets" / "fonts" / "NotoSansJP.ttf"
_lock = threading.Lock()


def normalize_tracking(v) -> str:
    """全角・ハイフン・空白を落として数字だけにする。"""
    s = unicodedata.normalize("NFKC", str(v or ""))
    return "".join(c for c in s if c.isdigit())


def amounts(lines) -> tuple:
    """(税抜, 消費税, 請求額)。消費税の端数は切り捨て。"""
    sub = sum(int(x["qty"]) * int(x["unit_price"]) for x in lines)
    tax = sub * 10 // 100
    return sub, tax, sub + tax


def subject(kind: str) -> str:
    return f"商品{KINDS[kind]}の件"


def body(kind: str, tracking: str, s: dict) -> str:
    what = "写真" if kind == "damage" else "請求書"
    return (f"{s.get('office') or ''}　ご担当者様\n\n\n"
            "お世話になっております。\n"
            f"{KINDS[kind]}があったのでお知らせします。\n\n"
            f"伝票番号：{tracking}\n"
            f"{what}をお送りいたします。\n\n"
            "本日代品手配させていただきます。\n\n"
            "何卒よろしくお願い申し上げます。\n\n"
            f"{s.get('signature') or ''}\n")


def file_name(kind: str, d, nth: int = 1) -> str:
    tail = f"-{nth}" if nth > 1 else ""
    return f"ヤマト{KINDS[kind]}分{d.year}.{d.month}.{d.day}{tail}.pdf"


def build_pdf(kind: str, tracking: str, lines: list, d, s: dict, stamp=None) -> bytes:
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas

    # フォントは23MBほど使う。サーバーのメモリが小さいので、使い終わったら外す
    with _lock:
        pdfmetrics.registerFont(TTFont(_FONT, str(_FONT_FILE)))
        try:
            return _draw(canvas, pdfmetrics, ImageReader, kind, tracking, lines, d, s, stamp)
        finally:
            pdfmetrics._fonts.pop(_FONT, None)


def _draw(canvas, pdfmetrics, ImageReader, kind, tracking, lines, d, s, stamp) -> bytes:
    PW, PH = 595.28, 841.89
    K = PW / 920.0                       # 元の請求書を幅920で見たときの座標で書く
    X = lambda v: v * K
    Y = lambda v: PH - v * K

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(PW, PH))
    c.setTitle(f"請求書（ヤマト{KINDS[kind]}分）")

    def text(x, y, t, size=11, align="l", bold=False, maxw=None):
        t = str(t)
        if maxw:
            w = pdfmetrics.stringWidth(t, _FONT, size)
            if w > maxw * K:
                size = size * maxw * K / w
        c.setFont(_FONT, size)
        w = pdfmetrics.stringWidth(t, _FONT, size)
        px = X(x) - (w if align == "r" else w / 2 if align == "c" else 0)
        o = c.beginText(px, Y(y))
        o.setFont(_FONT, size)
        # 書体は細い1種類だけなので、縁取りで普通の太さと太字を作り分ける
        c.setLineWidth(size * (0.055 if bold else 0.022))
        o.setTextRenderMode(2)
        o.textOut(t)
        o.setTextRenderMode(0)
        c.drawText(o)

    def line(x1, y1, x2, y2, w=0.9):
        c.setLineWidth(w)
        c.line(X(x1), Y(y1), X(x2), Y(y2))

    sub, tax, total = amounts(lines)

    # 見出し
    c.setFillGray(0.93)
    c.rect(X(56), Y(121), X(811), 33 * K, stroke=0, fill=1)
    c.setFillGray(0)
    text(461, 114, "請　求　書", 18, "c", True)
    text(862, 137, f"令和{d.year - 2018}年{d.month}月{d.day}日", 10, "r")

    # 宛先
    text(113, 190, "ヤマト運輸株式会社", 12)
    text(340, 190, "御中", 12)
    line(56, 193, 395, 193); line(56, 196, 395, 196)
    text(60, 230, "毎度お引立にあずかり、ありがとうございます。", 9.3)
    text(60, 249, "下記のとおり御請求申し上げます。", 9.3)

    # 金額
    for x in (56, 190, 320, 469):
        line(x, 267, x, 346, 1.4 if x >= 320 else 0.9)
    for y in (267, 286, 346):
        line(56, y, 469, y)
    for x, t in ((123, "税抜御買上額"), (255, "消費税額"), (395, "御請求額")):
        text(x, 282, t, 10, "c", x == 395)
    text(123, 322, f"{sub:,}", 12, "c", True)
    text(255, 322, f"{tax:,}", 12, "c", True)
    text(395, 322, f"¥{total:,}-", 14, "c", True)

    # 自社
    text(574, 162, s.get("company", ""), 11.5, bold=True)
    text(862, 187, s.get("representative", ""), 10.5, "r", True)
    text(574, 210, f"〒{s.get('zip', '')}", 10.5, bold=True)
    text(574, 232, s.get("address", ""), 10.5, bold=True, maxw=292)
    text(574, 254, s.get("tel", ""), 10, bold=True, maxw=292)
    text(574, 275, f"適格事業者登録番号：{s.get('reg_no', '')}", 9)
    for i, t in enumerate(str(s.get("bank", "")).splitlines()[:3]):
        text(574 if i == 0 else 610, 310 + i * 18.5, t, 10, maxw=292 if i == 0 else 256)
    text(866, 368, "※恐れ入りますが振込手数料は", 9, "r")
    text(866, 387, "お客様のご負担でお願いいたします", 9, "r")
    if stamp:
        c.drawImage(ImageReader(io.BytesIO(stamp)), X(794), Y(239), 70 * K, 70 * K, mask="auto")

    # 明細
    top, head, row, n = 397, 419, 27.35, 29
    bottom = head + row * n
    cols = (56, 85, 113, 468, 508, 550, 630, 723, 866)
    for y in [top, head] + [head + row * i for i in range(1, n + 1)]:
        line(56, y, 866, y)
    line(56, bottom + 3, 866, bottom + 3)
    end = bottom + 29
    line(56, end, 866, end, 1.4)
    for i, x in enumerate(cols):
        y0 = head if i in (1, 4) else top
        y1 = bottom if i in (1, 2) else end
        line(x, y0, x, y1)
    for x, t in ((85, "日付"), (290, "品名"), (509, "数量"), (590, "単価"), (676, "金額"), (795, "備考")):
        text(x, 413, t, 10, "c")

    base = lambda i: head + row * i + 20
    text(116, base(0), f"{KINDS[kind]}分", 10.5, bold=True)
    for i, x in enumerate(lines, 1):
        y = base(i)
        q, u = int(x["qty"]), int(x["unit_price"])
        text(116, y, x["name"], 10, maxw=346)
        text(504, y, q, 10, "r")
        text(529, y, "式", 10, "c")
        text(627, y, f"{u:,}", 10, "r")
        text(720, y, f"{q * u:,}", 10, "r")
        if i == 1:
            text(858, y, tracking, 10, "r")
    text(262, bottom + 22, "合　計（税抜）", 10.5, "c")
    text(720, bottom + 22, f"{sub:,}", 10.5, "r")

    c.showPage()
    c.save()
    return buf.getvalue()
