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


def build_issue_xml(name: str, caption: str, start: datetime, end: datetime,
                    rate: int, items: list) -> str:
    """クーポンAPIに送るXML（RMSの仕様書 coupon.issue のとおり）。

    タグの並びは仕様で決まっていて、入れ替えると弾かれる。
    使わない条件も「必須」なので省略できず、「指定なし」を入れる：
      genderCond は空ではなく NONE（空だと弾かれる）
      ageRangeCond は下限・上限とも 0
      multiPrefectureCond は prefectureCond に NONE
    ここが抜けていると、どこが悪いかを言わずに
    「Request data is wrong format」だけが返ってくる。
    """
    its = "".join(f"<item><itemUrl>{escape(str(i))}</itemUrl></item>" for i in items)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<request><couponIssueRequest><coupon>"
        f"<couponName>{escape(name)}</couponName>"
        f"<couponCaption>{escape(caption)}</couponCaption>"
        f"<couponStartDate>{_dt(start)}</couponStartDate>"
        f"<couponEndDate>{_dt(end)}</couponEndDate>"
        f"<issueCount>{ISSUE_COUNT}</issueCount>"
        # 1商品だけのときは「単一商品」。複数商品のまま出すと
        # 「商品数上限エラー（items.max_out_count）」で弾かれる
        f"<itemType>{1 if len(items) == 1 else 3}</itemType>"
        "<discountType>2</discountType>"    # 定率値引き
        f"<discountFactor>{int(rate)}</discountFactor>"
        "<memberAvailMaxCount>1</memberAvailMaxCount>"   # 1人1回
        "<purchaseHistoryCond><type>0</type></purchaseHistoryCond>"  # 購入履歴の条件なし
        "<multiRankCond><rankCond>0</rankCond></multiRankCond>"  # 会員ランク条件なし
        "<genderCond>NONE</genderCond>"     # 性別の指定なし
        "<ageRangeCond><lowerBound>0</lowerBound>"
        "<upperBound>0</upperBound></ageRangeCond>"      # 年齢の指定なし
        "<birthmonthCond>0</birthmonthCond>"             # 誕生月の指定なし
        "<multiPrefectureCond><prefectureCond>NONE</prefectureCond>"
        "</multiPrefectureCond>"                         # 居住地の指定なし
        "<combineFlag>0</combineFlag>"      # 他のクーポンと併用しない
        "<displayFlag>1</displayFlag>"      # 商品ページに出す
        f"<items>{its}</items>"
        "</coupon></couponIssueRequest></request>"
    )


def issue(secret: str, key: str, name: str, caption: str, start: datetime,
          end: datetime, rate: int, items: list) -> dict:
    if not items:
        raise CouponError("対象商品がありません")
    if len(items) > 3000:
        raise CouponError("1枚に入れられるのは3000商品までです")
    body = build_issue_xml(name, caption, start, end, rate, items)
    r = httpx.post(f"{BASE}/issue", headers=_headers(secret, key),
                   content=body.encode("utf-8"), timeout=60)
    text = r.text or ""
    if r.status_code == 401:
        raise CouponError("クーポンAPIの権限がありません（RMS → WEB APIサービス → "
                          "利用設定で「クーポンAPI」をオンにしてください）")
    errs = _errors(text)
    code = re.search(r"<couponCode>([^<]+)</couponCode>", text)
    if r.status_code >= 400 or (errs and not code):
        raise CouponError(f"HTTP {r.status_code}：{'／'.join(errs) or text[:300]}")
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
