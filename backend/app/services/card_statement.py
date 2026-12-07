"""UPSIDERカードの利用明細CSVを読んで、費目に振り分ける。

CSVは cp932。列は「取引日,利用先,決済ID,URL,出金金額,入金金額,通貨,外貨の金額,
為替レート,カード名,グループ名,カード保有者名,…,メモ,備考,…」。
月ごとのZIPに、カードの枚数ぶんCSVが入っている。

費目は利用先の文字で決める。決まらないものは「未分類」にして画面で選ぶ。
"""
import csv
import io
import re
import unicodedata
import zipfile

# 損益表のどこに載るか
#   cogs     … 仕入・外注（原価の欄）
#   variable … 変動費
#   fixed    … 固定費
#   skip     … 損益に入れない（支払いの記録だけ・対象外）
CATEGORIES = {
    "outsourcing": ("外注費（ランサーズ・クラウドワークス）", "cogs"),
    "consulting":  ("ECコンサル", "cogs"),
    "software":    ("システム・ツール利用料", "fixed"),
    "postage":     ("郵便・クリックポスト", "variable"),
    "printing":    ("チラシ・印刷（プリントパック）", "variable"),
    "supplies":    ("消耗品・資材", "variable"),
    "membership":  ("研修・会費", "fixed"),
    # 昔のAmazonアカウント（旧店舗）でのカード払い
    "amazon_old":  ("Amazon（旧アカウント）", "variable"),
    "misc":        ("雑費", "variable"),
    # ヤマトはツールが請求書から送料を計上している。カードの引き落としは
    # その支払いなので、ここで費用にすると二重になる
    "yamato_paid": ("ヤマト請求の支払い（請求書で計上済み）", "skip"),
    "balance":     ("カード残高の利用（支払い手段）", "skip"),
    # カードのポイント値引き。マイナスで入るので、費用に混ぜると変動費が
    # その額だけ減ってしまう（2026-12-01の-7,264円が未分類で入っていた）。
    # 支払い手段の調整なので、カード残高の利用と同じ扱いにする
    "card_point":  ("カードのポイント値引き（支払い手段）", "skip"),
    "excluded":    ("対象外（工事部門・個人など）", "skip"),
    "unknown":     ("未分類", "variable"),
}

# 上から順に見て、最初に当たったもの。文字は全角カナ・英大文字に揃えてから比べる
RULES = [
    (("ヤマトウンユ", "YAMATOUNYU", "YAMATO"), "yamato_paid"),
    (("カード残高利用",), "balance"),
    (("ポイントニヨルワリビキ", "ポイントによる割引"), "card_point"),
    (("LANCERS", "ランサーズ", "CROWDWORKS", "クラウドワークス"), "outsourcing"),
    (("MODEGI", "モデギ"), "consulting"),
    (("AMAZONPAY", "AMZ*CLICKPOST"), "postage"),   # クリックポストのAmazon Pay払い
    (("AMAZON.CO.JP",), "amazon_old"),
    (("TAPCASH",), "software"),                      # tool4seller の利用料
    (("ADOBE", "OPENAI", "ANTHROPIC", "RENDER.COM", "CHATGPT", "CLAUDE"), "software"),
    (("POST OFFICE", "ユウビンキヨク", "CLICKPOST", "KURITSUKUPOSU", "クリツクポスト"), "postage"),
    (("PRINTPAC", "プリントパツク"), "printing"),
    (("LIBECITY", "リベシテイ"), "membership"),
    (("BIC CAMERA", "ビツクカメラ", "MERCARI", "メルカリ"), "supplies"),
]


def _norm(s: str) -> str:
    # 半角カナを全角に、英字を大文字に。小書き文字も揃える（ﾋﾞｯｸ と ﾋﾞｸ の違いを吸収）
    t = unicodedata.normalize("NFKC", s or "").upper()
    return t.translate(str.maketrans("ァィゥェォッャュョヮ", "アイウエオツヤユヨワ"))


def classify(merchant: str) -> str:
    m = _norm(merchant)
    for words, cat in RULES:
        if any(_norm(w) in m for w in words):
            return cat
    return "unknown"


def _num(v):
    v = (v or "").replace(",", "").strip()
    try:
        return float(v) if v else None
    except ValueError:
        return None


def parse_csv(data: bytes) -> list:
    """1枚のCSVを行の一覧にする。"""
    for enc in ("cp932", "utf-8-sig"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("文字コードが読めません")
    rows = list(csv.reader(io.StringIO(text)))
    if not rows or "取引日" not in rows[0][0]:
        raise ValueError("UPSIDERの利用明細CSVではないようです（1列目が「取引日」ではありません）")
    head = rows[0]
    col = {h: i for i, h in enumerate(head)}

    def g(r, name):
        i = col.get(name)
        return r[i] if i is not None and i < len(r) else ""

    out = []
    for r in rows[1:]:
        if not r or not g(r, "取引日").strip():
            continue
        day = g(r, "取引日").strip().replace("/", "-")
        if not re.match(r"\d{4}-\d{2}-\d{2}$", day):
            continue
        pay = _num(g(r, "出金金額"))
        back = _num(g(r, "入金金額"))
        amount = (pay or 0) - (back or 0)
        merchant = unicodedata.normalize("NFKC", g(r, "利用先")).strip()
        note = unicodedata.normalize("NFKC", g(r, "備考")).strip()
        key = f"{g(r, '決済ID').strip()}|{day}|{amount:g}|{note}"
        out.append({
            "key": key,
            "used_on": day,
            "ym": day[:7],
            "merchant": merchant,
            "amount": amount,
            "currency": g(r, "通貨").strip() or "JPY",
            "fx_amount": _num(g(r, "外貨の金額")),
            "card_name": unicodedata.normalize("NFKC", g(r, "カード名")).strip(),
            "holder": g(r, "カード保有者名").strip(),
            "note": note,
            "memo": g(r, "メモ").strip(),
            "detail_url": g(r, "URL").strip(),
            "category": classify(merchant),
        })
    return out


def parse_upload(filename: str, data: bytes) -> list:
    """CSVでもZIP（月ごとにまとめて落とせる形）でも読む。"""
    if (filename or "").lower().endswith(".zip") or data[:2] == b"PK":
        rows = []
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in z.namelist():
                if name.lower().endswith(".csv"):
                    rows += parse_csv(z.read(name))
        if not rows:
            raise ValueError("ZIPの中にCSVがありません")
        return rows
    return parse_csv(data)
