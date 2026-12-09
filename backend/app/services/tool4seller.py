"""Tool4Seller APIからグローバル評価・プロモーション売上を取得するサービス"""
import urllib.request
import json
import time
from typing import Dict, Optional, Tuple
from datetime import datetime, timedelta

from app.core.config import settings

AQUALIORA_SHOP_ID = "127648"
# 旧アカウント ThreeSky+（出品者ID A29K12KTHSASJ0）の店舗。読まない・書かない
OLD_SHOP_IDS = {"122869"}

_token_cache = {"token": None, "shop_id": None, "expires_at": 0}
_CACHE_TTL = 3600  # JWT 1時間

# キャッシュキー: "t4s_{days}_{YYYY-MM-DD}" → 日付が変わるまで再利用
_data_cache: Dict[str, dict] = {}


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _login() -> Tuple[str, str]:
    if _token_cache["token"] and time.time() < _token_cache["expires_at"]:
        return _token_cache["token"], _token_cache["shop_id"]

    if not settings.TOOL4SELLER_EMAIL or not settings.TOOL4SELLER_PASSWORD:
        raise Exception("TOOL4SELLER_EMAIL / TOOL4SELLER_PASSWORD が未設定です")

    body = json.dumps({
        "userName": settings.TOOL4SELLER_EMAIL,
        "password": settings.TOOL4SELLER_PASSWORD,
    }).encode()

    req = urllib.request.Request(
        "https://das-server.tool4seller.com/user/login",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://data.tool4seller.com",
            "Referer": "https://data.tool4seller.com/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }
    )
    with urllib.request.urlopen(req, timeout=15) as res:
        data = json.loads(res.read())

    if data.get("status") != 1:
        raise Exception(f"Tool4Seller ログイン失敗: {data}")

    content = data.get("content", {})
    token = content.get("token") or content.get("tokenInfo", {}).get("token")
    if not token:
        raise Exception(f"Tool4Seller: tokenが取得できません: {content}")

    # 店舗を指定しないと、どの店舗に書き込むか分からない。
    # 127648 は Aqualiora（Japan）。旧店舗 ThreeSky+ には絶対に向けない
    shop_id = (getattr(settings, "TOOL4SELLER_SHOP_ID", None) or "").strip() or AQUALIORA_SHOP_ID
    if shop_id in OLD_SHOP_IDS:
        # Renderの環境変数が旧店舗のまま残っていた（2026-12-08に発覚）。
        # 旧店舗を読む・書くことは無いので、新店舗に差し替える
        shop_id = AQUALIORA_SHOP_ID
    _token_cache["token"] = token
    _token_cache["shop_id"] = shop_id
    _token_cache["expires_at"] = time.time() + _CACHE_TTL
    return token, shop_id


def _call_t4s(path: str, body=None, method: str = "POST") -> dict:
    token, shop_id = _login()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"https://das-server.tool4seller.com{path}",
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "Authorization": f"Bearer {token}",
            "Das-Current-Shop": shop_id,
            "Das-Current-Shops": shop_id,
            "Displaylanguage": "ja_jp",
            "Origin": "https://data.tool4seller.com",
            "Referer": "https://data.tool4seller.com/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }
    )
    with urllib.request.urlopen(req, timeout=20) as res:
        return json.loads(res.read())


def fetch_product_data(asin_list: list, days: int = 30) -> Dict[str, dict]:
    """parentASIN→{rating, promotion, orders}のマップを返す。
    キャッシュは日付単位（日付が変わるまで再利用）。
    """
    today = _today()
    cache_key = f"t4s_{days}_{today}"

    # 古い日付のキャッシュを削除
    stale = [k for k in _data_cache if not k.endswith(today)]
    for k in stale:
        del _data_cache[k]

    if cache_key in _data_cache:
        return _data_cache[cache_key]

    end_date = datetime.now()
    start_date = end_date - timedelta(days=days)

    result = {}
    current_page = 1
    page_size = 100

    while True:
        resp = _call_t4s("/profitInfo/multi/list", {
            "pageSize": page_size,
            "currentPage": current_page,
            "type": "asin",
            "topSort": True,
            "startDate": start_date.strftime("%Y-%m-%d"),
            "endDate": end_date.strftime("%Y-%m-%d"),
            "sortColumn": "totalQuantity",
            "sortType": "desc",
        })

        if resp.get("status") != 1:
            break

        content = resp.get("content", {})
        items = content.get("result", [])

        for item in items:
            asin = item.get("asin") or item.get("parentAsin")
            if asin:
                result[asin] = {
                    "rating":    item.get("rating"),
                    "promotion": item.get("promotion") or 0,
                    "orders":    item.get("orders") or 0,
                }

        total_page = content.get("totalPage", 1)
        if current_page >= total_page:
            break
        current_page += 1

    _data_cache[cache_key] = result
    return result


def fetch_ratings(asin_list: list) -> Dict[str, Optional[float]]:
    """後方互換: fetch_product_dataのratingのみ返す"""
    data = fetch_product_data(asin_list, days=30)
    return {asin: v["rating"] for asin, v in data.items()}


def asin_keywords(asin: str, limit: int = 30, wait_sec: int = 90) -> dict:
    """tool4seller の「ASINキーワードリサーチ」と同じものを取る。

    画面と同じく、検索を頼む（/c で受付番号）→ 結果を読む（/s）の2段。
    クラウドのクロコ精査はブラウザが無く、tool4seller の拡張を開けないので、
    サーバーから取って渡す。返す形は精査欄のキーワード表と同じ
    （kw, volume, cvr, ppc, competitors, rank）。volume は tool4seller の
    週間検索ボリューム。
    """
    import urllib.parse
    asin = (asin or "").strip().upper()
    q = urllib.parse.urlencode({"marketplaceId": "A1VC38T7YXB528", "asin": asin})
    r = _call_t4s(f"/asin/search-terms/natural/c?{q}", {})
    if r.get("status") != 1:
        raise Exception(f"キーワードリサーチを頼めません：{r.get('message') or r}")
    c = r.get("content") or {}
    ticket = c.get("ticket")
    title = (c.get("variation") or {}).get("title") or ""
    if not ticket:
        raise Exception(f"キーワードリサーチの受付番号が返りません：{c}")
    q2 = urllib.parse.urlencode({"marketplaceId": "A1VC38T7YXB528", "asin": asin, "ticket": ticket})
    deadline = time.time() + wait_sec
    terms = None
    while time.time() < deadline:
        s = _call_t4s(f"/asin/search-terms/natural/s?{q2}", method="GET")
        sc = s.get("content") or {}
        if s.get("status") == 1 and sc.get("searchTerms") is not None and sc.get("status") == "ENABLE":
            terms = sc.get("searchTerms") or []
            break
        time.sleep(3)
    if terms is None:
        raise Exception("キーワードリサーチの結果が時間内に返りませんでした")

    def num(v, suffix=""):
        if v is None:
            return "-"
        if isinstance(v, float) and not v.is_integer():
            return f"{v:,.2f}{suffix}"
        return f"{int(v):,}{suffix}"

    terms.sort(key=lambda t: -(t.get("searchVolume") or 0))
    rows = [{
        "kw": t.get("searchTerm") or "",
        "volume": num(t.get("searchVolume")),
        "cvr": "-" if t.get("totalConversionShare") is None else f"{t['totalConversionShare']}%",
        "ppc": "-" if not t.get("bidding") else f"¥{int(round(t['bidding']))}",
        "competitors": num(t.get("listingQuantity")),
        "rank": "-" if not t.get("naturalIdx") else f"{t['naturalIdx']}位",
    } for t in terms[:limit]]
    return {"asin": asin, "title": title, "total": len(terms), "keywords": rows,
            "note": "volume は tool4seller の週間検索ボリューム"}


def aba_terms(keywords: str = "", page: int = 1, size: int = 50,
              sort: str = "searchFrequencyRank", order: str = "asc") -> dict:
    """tool4seller の「Amazonブランド分析キーワードレポート」と同じものを取る。

    画面（data.tool4seller.com/keywordToolk）が読んでいる /aba/search-terms を
    そのまま呼ぶ。keywords に言葉を入れると、それを含む検索語だけに絞れる。
    毎週水曜に更新される週ごとの数字。クロコが「伸びている言葉」から
    リサーチ候補を探すために使う。
    """
    import urllib.parse
    q = urllib.parse.urlencode({
        "pageSize": max(1, min(int(size), 100)), "currentPage": max(1, int(page)),
        "marketplaceId": "A1VC38T7YXB528", "keywords": keywords or "",
        "sortColumn": sort or "searchFrequencyRank", "sortType": order or "asc",
    })
    r = _call_t4s(f"/aba/search-terms?{q}", method="GET")
    if r.get("status") != 1:
        raise Exception(f"ブランド分析を読めません：{r.get('message') or r}")
    return r.get("content") or {}
