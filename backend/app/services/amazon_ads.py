"""Amazon広告API（日本＝極東リージョン）とのやり取り。

つなぎ込みは「広告をつなぐ」ボタン → Amazonの許可画面 → /api/ads/callback
で戻ってきて、リフレッシュトークンを ads_connection に保存する。
Client ID / Secret だけは Render の環境変数（ADS_API_CLIENT_ID / SECRET）。

書き込みは create_auto_campaign だけ。いきなり配信しないよう、
一時停止で作る → 中身を読み直して確かめる → 有効にする、の順で進め、
途中で失敗したら作りかけのキャンペーンをアーカイブして戻す。
"""
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

# 日本のアカウントは極東（FE）リージョン
API_BASE = "https://advertising-api-fe.amazon.com"
AUTH_URL = "https://apac.account.amazon.com/ap/oa"
TOKEN_URL = "https://api.amazon.co.jp/auth/o2/token"
SCOPE = "advertising::campaign_management"
REDIRECT_URI = "https://china-import-tool.onrender.com/api/ads/callback"

_token = {"value": None, "expires_at": 0.0, "for": None}


class AdsError(Exception):
    pass


def has_client() -> bool:
    return bool(settings.ADS_API_CLIENT_ID and settings.ADS_API_CLIENT_SECRET)


def auth_url(state: str) -> str:
    q = urllib.parse.urlencode({
        "client_id": settings.ADS_API_CLIENT_ID,
        "scope": SCOPE,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "state": state,
    })
    return f"{AUTH_URL}?{q}"


def _post_form(url: str, data: dict) -> dict:
    req = urllib.request.Request(
        url, data=urllib.parse.urlencode(data).encode(), method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            return json.loads(res.read())
    except urllib.error.HTTPError as e:
        raise AdsError(f"{e.code} {e.read().decode('utf-8', 'ignore')[:300]}")


def exchange_code(code: str) -> str:
    """許可画面から戻ってきた code をリフレッシュトークンに替える。"""
    out = _post_form(TOKEN_URL, {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": settings.ADS_API_CLIENT_ID,
        "client_secret": settings.ADS_API_CLIENT_SECRET,
    })
    if not out.get("refresh_token"):
        raise AdsError(f"リフレッシュトークンが返ってきません: {out}")
    return out["refresh_token"]


def access_token(refresh_token: str) -> str:
    if (_token["value"] and _token["for"] == refresh_token
            and time.time() < _token["expires_at"]):
        return _token["value"]
    out = _post_form(TOKEN_URL, {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": settings.ADS_API_CLIENT_ID,
        "client_secret": settings.ADS_API_CLIENT_SECRET,
    })
    _token["value"] = out["access_token"]
    _token["for"] = refresh_token
    _token["expires_at"] = time.time() + int(out.get("expires_in", 3600)) - 60
    return _token["value"]


def _call(refresh_token: str, method: str, path: str, body=None,
          profile_id: Optional[str] = None, media: Optional[str] = None):
    headers = {
        "Authorization": f"Bearer {access_token(refresh_token)}",
        "Amazon-Advertising-API-ClientId": settings.ADS_API_CLIENT_ID,
    }
    if profile_id:
        headers["Amazon-Advertising-API-Scope"] = str(profile_id)
    if media:
        headers["Content-Type"] = media
        headers["Accept"] = media
    else:
        headers["Content-Type"] = "application/json"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API_BASE + path, data=data, method=method,
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            raw = res.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise AdsError(f"{method} {path}: {e.code} "
                       f"{e.read().decode('utf-8', 'ignore')[:400]}")


def jp_profile(refresh_token: str) -> dict:
    """日本の出品者の広告アカウント（profile）を1つ選ぶ。"""
    profiles = _call(refresh_token, "GET", "/v2/profiles") or []
    jp = [p for p in profiles if p.get("countryCode") == "JP"]
    seller = [p for p in jp
              if (p.get("accountInfo") or {}).get("type") == "seller"]
    pick = (seller or jp or [None])[0]
    if not pick:
        raise AdsError("日本の広告アカウントが見つかりません")
    return {"profile_id": str(pick["profileId"]),
            "name": (pick.get("accountInfo") or {}).get("name") or ""}


# ---- スポンサープロダクト（v3）
M_CAMPAIGN = "application/vnd.spCampaign.v3+json"
M_ADGROUP = "application/vnd.spAdGroup.v3+json"
M_PRODUCTAD = "application/vnd.spProductAd.v3+json"


def _list_all(rt, pid, path, media, key, body):
    out, token = [], None
    for _ in range(50):
        b = dict(body, maxResults=1000)
        if token:
            b["nextToken"] = token
        res = _call(rt, "POST", path, b, pid, media)
        out += res.get(key) or []
        token = res.get("nextToken")
        if not token:
            break
    return out


def existing_ads(rt: str, pid: str, sku: str, asin: str) -> list:
    """その商品の広告（有効・一時停止）がもうあるか。手で作ったものも含む。"""
    ads = _list_all(rt, pid, "/sp/productAds/list", M_PRODUCTAD, "productAds",
                    {"stateFilter": {"include": ["ENABLED", "PAUSED"]}})
    return [a for a in ads
            if (sku and a.get("sku") == sku) or (asin and a.get("asin") == asin)]


def plan_auto_campaign(sku: str, asin: str, budget: int, bid: int,
                       skus: list = None, label: str = None) -> dict:
    """送る中身。送らない試し（ドライラン）でもこのまま見せる。

    skus を渡すと、色・サイズ違いを1つのキャンペーン（1つの広告グループ）にまとめる。
    別々に作ると同じ商品どうしで入札がぶつかり、予算も本数ぶん膨らむため。
    """
    skus = skus or [sku]
    label = label or sku
    return {
        "campaign": {
            "name": f"A_オート_{label}",
            "targetingType": "AUTO",
            "state": "PAUSED",            # まず止めた状態で作る
            "startDate": datetime.now(timezone(timedelta(hours=9))).date().isoformat(),  # Renderは世界時なので日本の日付で
            "budget": {"budgetType": "DAILY", "budget": budget},
            # LEGACY_FOR_SALES ＝「動的な入札 - ダウンのみ」。掲載枠の上乗せ0%
            "dynamicBidding": {"strategy": "LEGACY_FOR_SALES",
                               "placementBidding": []},
        },
        "ad_group": {"name": f"A_{label}", "state": "ENABLED", "defaultBid": bid},
        "product_ads": [{"sku": s, "state": "ENABLED"} for s in skus],
        "asin": asin,
    }


# Amazonの断りの理由を日本語にする（LINEや画面にそのまま英語を出さない）
_REASONS = {
    "START_DATE_EARLIER_THAN_TODAY": "開始日が過去の日付になっています",
    "DUPLICATE_VALUE": "同じ名前のキャンペーンがもうあります",
    "NAME_NOT_UNIQUE": "同じ名前のキャンペーンがもうあります",
    "BUDGET_TOO_LOW": "1日の予算が少なすぎます",
    "BUDGET_TOO_HIGH": "1日の予算が多すぎます",
    "BID_TOO_LOW": "入札が低すぎます",
    "BID_TOO_HIGH": "入札が高すぎます",
    "AD_INELIGIBLE": "広告を出せない商品です（在庫切れ・出品停止・セット品など）",
    "INELIGIBLE_PRODUCT": "広告を出せない商品です（在庫切れ・出品停止など）",
    "PRODUCT_INELIGIBLE": "広告を出せない商品です（在庫切れ・出品停止など）",
    "SKU_NOT_FOUND": "SKUがAmazonに見つかりません",
    "ENTITY_NOT_FOUND": "相手が見つかりません",
    "UNAUTHORIZED": "広告APIの許可が切れています（つなぎ直しが要ります）",
    "THROTTLED": "Amazonが混んでいます（あとでやり直します）",
}
_WHAT = {"campaigns": "キャンペーン", "adGroups": "広告グループ", "productAds": "商品広告"}


def explain(errors) -> str:
    """Amazonのエラーの中身から、理由を日本語で1行にする。"""
    found = []

    def walk(x):
        if isinstance(x, dict):
            r = x.get("reason") or x.get("code")
            if isinstance(r, str) and r:
                found.append((r, x.get("message") or ""))
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(errors)
    out = []
    for r, m in found:
        t = _REASONS.get(r.upper(), f"Amazonに断られました（{r}）")
        if t not in out:
            out.append(t)
    return "・".join(out) or "Amazonに断られました（理由が返ってきません）"


def _first_success(res: dict, key: str, id_key: str) -> str:
    part = res.get(key) or {}
    ok = part.get("success") or []
    if ok and ok[0].get(id_key):
        return str(ok[0][id_key])
    raise AdsError(f"{_WHAT.get(key, key)}を作れません：{explain(part.get('error'))}")


def add_product_ads(rt: str, pid: str, campaign_id: str, ad_group_id: str,
                    skus: list) -> dict:
    """もうある広告グループに、色・サイズ違いのSKUを足す。

    同じ商品で、あとから出せるようになったSKU（検索対象外が直った等）を
    別のキャンペーンにせず、同じ1本に入れるため。
    """
    ads = [{"sku": s, "state": "ENABLED", "campaignId": campaign_id,
            "adGroupId": ad_group_id} for s in skus]
    res = _call(rt, "POST", "/sp/productAds", {"productAds": ads}, pid, M_PRODUCTAD)
    part = res.get("productAds") or {}
    done = [ads[x["index"]]["sku"] for x in part.get("success") or []
            if isinstance(x.get("index"), int)]
    skipped = []
    for err in part.get("error") or []:
        i = err.get("index")
        if isinstance(i, int) and 0 <= i < len(ads):
            skipped.append({"sku": ads[i]["sku"], "why": explain(err)})
    return {"added": done, "skipped": skipped}


def _archive_campaign(rt, pid, campaign_id):
    try:
        _call(rt, "POST", "/sp/campaigns/delete",
              {"campaignIdFilter": {"include": [campaign_id]}}, pid, M_CAMPAIGN)
    except Exception as e:
        logger.warning(f"[ads] 作りかけのキャンペーンを戻せません {campaign_id}: {e}")


def create_auto_campaign(rt: str, pid: str, plan: dict) -> dict:
    """オートのキャンペーン → 広告グループ → 商品広告 を作って有効にする。"""
    res = _call(rt, "POST", "/sp/campaigns",
                {"campaigns": [plan["campaign"]]}, pid, M_CAMPAIGN)
    campaign_id = _first_success(res, "campaigns", "campaignId")
    try:
        res = _call(rt, "POST", "/sp/adGroups",
                    {"adGroups": [dict(plan["ad_group"], campaignId=campaign_id)]},
                    pid, M_ADGROUP)
        ad_group_id = _first_success(res, "adGroups", "adGroupId")
        ads = plan.get("product_ads") or [plan["product_ad"]]
        res = _call(rt, "POST", "/sp/productAds",
                    {"productAds": [dict(a, campaignId=campaign_id,
                                         adGroupId=ad_group_id) for a in ads]},
                    pid, M_PRODUCTAD)
        # 色・サイズ違いのうち、広告を出せないSKU（在庫切れ等）があっても、
        # 出せるSKUが1つでもあればそのまま始める。出せなかったSKUは返して知らせる
        _first_success(res, "productAds", "adId")
        part = res.get("productAds") or {}
        skipped = []
        for err in part.get("error") or []:
            i = err.get("index")
            if isinstance(i, int) and 0 <= i < len(ads):
                skipped.append({"sku": ads[i]["sku"], "why": explain(err)})

        # 読み直して、予算・入札戦略が思ったとおりか確かめてから配信する
        got = _call(rt, "POST", "/sp/campaigns/list",
                    {"campaignIdFilter": {"include": [campaign_id]}},
                    pid, M_CAMPAIGN).get("campaigns") or []
        c = got[0] if got else {}
        want = plan["campaign"]
        problems = []
        if float((c.get("budget") or {}).get("budget") or 0) != float(want["budget"]["budget"]):
            problems.append(f"予算が{(c.get('budget') or {}).get('budget')}")
        if (c.get("dynamicBidding") or {}).get("strategy") != "LEGACY_FOR_SALES":
            problems.append(f"入札戦略が{(c.get('dynamicBidding') or {}).get('strategy')}")
        if c.get("targetingType") != "AUTO":
            problems.append(f"ターゲティングが{c.get('targetingType')}")
        if problems:
            raise AdsError("作った中身が違います：" + "・".join(problems))

        _call(rt, "PUT", "/sp/campaigns",
              {"campaigns": [{"campaignId": campaign_id, "state": "ENABLED"}]},
              pid, M_CAMPAIGN)
    except Exception:
        _archive_campaign(rt, pid, campaign_id)
        raise
    return {"campaign_id": campaign_id, "ad_group_id": ad_group_id,
            "skipped": skipped}
