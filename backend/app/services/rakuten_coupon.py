"""楽天RMSのクーポンAPI（coupon.issue / delete / search）。

受注や商品のAPIと違い、クーポンAPIは1.0のままでXMLでやり取りする。
鍵は受注と同じ（ESA serviceSecret:licenseKey）。RMSの「WEB APIサービス」で
クーポンAPIの利用がオンになっていないと 401 で弾かれる。

作るのは「複数商品・定率値引き・1人1回」のクーポンだけ。
対象商品は商品管理番号（itemUrl）で指定する（1枚3000商品まで）。
"""
import base64
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from xml.sax.saxutils import escape

import httpx

logger = logging.getLogger(__name__)
BASE = "https://api.rms.rakuten.co.jp/es/1.0/coupon"


class CouponError(Exception):
    pass


def _headers(secret: str, key: str) -> dict:
    tok = base64.b64encode(f"{secret}:{key}".encode()).decode()
    return {"Authorization": f"ESA {tok}",
            "Content-Type": "application/xml; charset=utf-8"}


def _dt(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%S+09:00")


def _errors(text: str) -> list:
    """応答の中のエラーを拾う。形が仕様と違っていても code と message を探す。"""
    out = []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return [text[:300]] if text else []
    for el in root.iter():
        tag = el.tag.split("}")[-1].lower()
        if tag in ("error", "errors") and len(el):
            code = msg = ""
            for c in el:
                t = c.tag.split("}")[-1].lower()
                if "code" in t:
                    code = (c.text or "").strip()
                elif "message" in t:
                    msg = (c.text or "").strip()
            if code or msg:
                out.append(f"{code} {msg}".strip())
    # 成功でも <code>N000</code> のような返事が入ることがあるので、
    # エラー扱いは「E」で始まるか、メッセージがあるものだけ
    return [e for e in out if not re.match(r"^N\d+", e)]


# 1枚で出せる枚数。1人1回なので、これが実質の上限人数になる。
# 前回SSの販売数は全商品で1000個ほどなので、10000枚あれば足りる
ISSUE_COUNT = 10000


# 送り方の違い。本番で「Request data is wrong format」と言われたときに、
# どこが違うのかを1つずつ変えて確かめられるようにしている。
# 確かめ終わったら DEFAULT_STYLE に残す
DEFAULT_STYLE = {
    "date": "iso_tz",     # iso_tz / space / iso / slash
    "issue_count": True,
    "purchase_cond": True,
    "gender": True,
    "birthmonth": True,
    # 1=単一商品 / 3=複数商品。複数商品は「利用個数」条件が要る
    "item_type": 3,
    # その他条件。("RS004", "1") で「1個以上の購入で使える」
    "other_cond": ("RS004", "1"),
    "wrap": True,          # <request> で包むか
    "decl": "plain",       # plain / nl / none
    "ct": "application/xml; charset=utf-8",
    "discount_type": 2,    # 1=定額 2=定率 4=送料無料
    "member_max": True,
    "rank_cond": 0,        # None なら multiRankCond を入れない
}


def _dt_as(d: datetime, how: str) -> str:
    if how == "dateonly":
        return d.strftime("%Y-%m-%d")
    if how == "minute":
        return d.strftime("%Y-%m-%d %H:%M")
    if how == "space":
        return d.strftime("%Y-%m-%d %H:%M:%S")
    if how == "iso":
        return d.strftime("%Y-%m-%dT%H:%M:%S")
    if how == "slash":
        return d.strftime("%Y/%m/%d %H:%M:%S")
    return d.strftime("%Y-%m-%dT%H:%M:%S+09:00")


def build_issue_xml(name: str, caption: str, start: datetime, end: datetime,
                    rate: int, items: list, style: dict = None) -> str:
    """クーポンAPIに送るXML。

    タグの並びは仕様で決まっていて、入れ替えると中身が正しくても
    「Request data is wrong format」で弾かれる。条件を使わない項目
    （購入履歴・性別・誕生月）も省略できないので、「指定なし」を入れる。
    """
    st = {**DEFAULT_STYLE, **(style or {})}
    its = "".join(f"<item><itemUrl>{escape(str(i))}</itemUrl></item>" for i in items)
    decl = {"none": "", "nl": '<?xml version="1.0" encoding="UTF-8"?>\n'}.get(
        st.get("decl"), '<?xml version="1.0" encoding="UTF-8"?>')
    head = "<couponIssueRequest><coupon>"
    if st.get("wrap", True):
        head = "<request>" + head
    parts = [
        decl,
        head,
        f"<couponName>{escape(name)}</couponName>",
        f"<couponCaption>{escape(caption)}</couponCaption>",
        f"<couponStartDate>{_dt_as(start, st['date'])}</couponStartDate>",
        f"<couponEndDate>{_dt_as(end, st['date'])}</couponEndDate>",
    ]
    if st["issue_count"]:
        parts.append(f"<issueCount>{ISSUE_COUNT}</issueCount>")
    parts += [
        f"<itemType>{int(st['item_type'])}</itemType>",   # 1=単一 3=複数
        f"<discountType>{int(st['discount_type'])}</discountType>",
        f"<discountFactor>{int(rate)}</discountFactor>",
    ]
    if st["member_max"]:
        parts.append("<memberAvailMaxCount>1</memberAvailMaxCount>")  # 1人1回
    if st["purchase_cond"]:
        parts.append("<purchaseHistoryCond><type>0</type></purchaseHistoryCond>")
    if st["rank_cond"] is not None:
        parts.append("<multiRankCond><rankCond>"
                     f"{int(st['rank_cond'])}</rankCond></multiRankCond>")
    if st["gender"]:
        parts.append("<genderCond></genderCond>")
    if st["birthmonth"]:
        parts.append("<birthmonthCond>0</birthmonthCond>")
    parts += [
        "<combineFlag>0</combineFlag>",
        "<displayFlag>1</displayFlag>",      # 商品ページに出す
        f"<items>{its}</items>",
    ]
    if st.get("other_cond"):
        # 複数商品（itemType=3）は、39ショップで「利用個数」条件を
        # 付けたときだけ使える。付けないと形が違うと言われて弾かれる
        code, val = st["other_cond"]
        parts.append(
            "<otherConditions><otherCondition>"
            f"<conditionTypeCode>{escape(str(code))}</conditionTypeCode>"
            f"<startValue>{escape(str(val))}</startValue>"
            "</otherCondition></otherConditions>")
    tail = "</coupon></couponIssueRequest>"
    if st.get("wrap", True):
        tail += "</request>"
    parts.append(tail)
    return "".join(parts)


def issue(secret: str, key: str, name: str, caption: str, start: datetime,
          end: datetime, rate: int, items: list, style: dict = None) -> dict:
    if not items:
        raise CouponError("対象商品がありません")
    if len(items) > 3000:
        raise CouponError("1枚に入れられるのは3000商品までです")
    body = build_issue_xml(name, caption, start, end, rate, items, style)
    hd = _headers(secret, key)
    ct = {**DEFAULT_STYLE, **(style or {})}.get("ct")
    if ct:
        hd["Content-Type"] = ct
    r = httpx.post(f"{BASE}/issue", headers=hd,
                   content=body.encode("utf-8"), timeout=60)
    text = r.text or ""
    if r.status_code == 401:
        raise CouponError("クーポンAPIの権限がありません（RMS → WEB APIサービス → "
                          "利用設定で「クーポンAPI」をオンにしてください）")
    errs = _errors(text)
    code = re.search(r"<couponCode>([^<]+)</couponCode>", text)
    if r.status_code >= 400 or (errs and not code):
        e = CouponError(f"HTTP {r.status_code}：{'／'.join(errs) or text[:300]}")
        e.raw = text[:600]          # 原因を探すとき、返事をそのまま見たい
        e.sent = body[:900]
        raise e
    if not code:
        raise CouponError(f"コードが返ってきませんでした：{text[:300]}")
    url = re.search(r"<pcGetUrl>([^<]+)</pcGetUrl>", text)
    return {"coupon_code": code.group(1).strip(),
            "get_url": url.group(1).strip() if url else ""}


def delete(secret: str, key: str, code: str) -> None:
    body = ('<?xml version="1.0" encoding="UTF-8"?>'
            "<request><couponDeleteRequest><coupon>"
            f"<couponCode>{escape(code)}</couponCode>"
            "</coupon></couponDeleteRequest></request>")
    r = httpx.post(f"{BASE}/delete", headers=_headers(secret, key),
                   content=body.encode("utf-8"), timeout=60)
    errs = _errors(r.text or "")
    if r.status_code >= 400 or errs:
        raise CouponError(f"HTTP {r.status_code}：{'／'.join(errs) or (r.text or '')[:300]}")


def check(secret: str, key: str) -> dict:
    """クーポンAPIが使えるかだけを見る（検索なので何も変わらない）。"""
    try:
        r = httpx.get(f"{BASE}/search", headers=_headers(secret, key),
                      params={"couponName": "SS", "hits": 1}, timeout=30)
    except Exception as e:
        return {"ok": False, "status": 0, "body": type(e).__name__}
    text = (r.text or "")[:400]
    denied = r.status_code == 401 or "Un-Authorised" in text or "AuthError" in text
    return {"ok": not denied and r.status_code < 500, "status": r.status_code, "body": text}


# 試す順。上から当てて、通ったものを DEFAULT_STYLE にする。
# 送り方（Content-Type・宣言・ラッパー）を変えても全部同じエラーだった
# ので、こんどは中身の値を変えて試す
PROBE_STYLES = [
    ("日付を日付だけ", {"date": "dateonly"}),
    ("日付を分まで", {"date": "minute"}),
    ("定額100円引き", {"discount_type": 1}),
    ("会員ランク条件を外す", {"rank_cond": None}),
    ("会員ランクをレギュラー", {"rank_cond": 1}),
    ("1人1回の指定を外す", {"member_max": False}),
    ("単一商品＋日付だけ", {"item_type": 1, "other_cond": None,
                            "date": "dateonly"}),
    ("単一商品＋定額100円", {"item_type": 1, "other_cond": None,
                             "discount_type": 1}),
]


def probe(secret: str, key: str, item: str, start: datetime, end: datetime) -> dict:
    """送り方を1つずつ試して、どれなら通るかを調べる。

    本番のAPIを叩くので、通ってしまったらその場で消す。消せなかった
    ときはコードを返すので、RMSの画面から消してもらう。
    5%・1商品・先の日付で作るため、当たっても売上には影響しない。
    """
    tried = []
    for label, style in PROBE_STYLES:
        name = "設定確認用（自動で消します）"
        caption = "動作確認のために作ったクーポンです。"
        try:
            res = issue(secret, key, name, caption, start, end, 5, [item], style)
        except CouponError as e:
            msg = str(e)
            m = re.search(r"<message>([^<]+)</message>", msg)
            tried.append({"label": label, "style": str(style),
                          "error": (m.group(1) if m else msg)[:160],
                          "raw": getattr(e, "raw", "")[:300],
                          "sent": getattr(e, "sent", "")[:900]})
            continue
        code = res["coupon_code"]
        removed, err = True, None
        try:
            delete(secret, key, code)
        except CouponError as e:
            removed, err = False, str(e)[:200]
        return {"ok": True, "label": label, "style": str(style),
                "coupon_code": code, "removed": removed, "delete_error": err,
                "tried": tried}
    return {"ok": False, "tried": tried}
