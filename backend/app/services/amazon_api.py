from typing import Dict, List, Optional
import urllib.parse
import urllib.request
import json
from datetime import date
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from app.core.config import settings

_token_cache = {"token": None, "expires_at": 0}

# サーバー側キャッシュ
_cache: Dict[str, dict] = {}
# 売上データ: 4時間。ウォームアップcronは毎時50分の設定だが、GitHub Actionsの
# スケジュール実行は混雑時に遅延・スキップされる（実測で最大3時間43分の空白があり、
# TTL70分では日中でもキャッシュ切れ→画面を開くと7分待ちになっていた）。
# 日販は数時間で大きく動かないため、発注判断への影響よりも待ち時間の解消を優先する。
_CACHE_TTL = 14400
_CACHE_TTL_LONG = 86400 # 画像など: 1日
# 在庫: 5分。売れたり納品されたりで刻々と変わるうえ、取得は1リクエスト数秒で済む。
# 売上（220リクエスト・約7分）と同じTTLにすると、在庫まで数時間古いままになる。
_CACHE_TTL_INVENTORY = 300

def _cache_get(key: str):
    entry = _cache.get(key)
    if entry and time.time() < entry["expires_at"]:
        return entry["value"]
    return None

def _cache_set(key: str, value):
    _cache[key] = {"value": value, "expires_at": time.time() + _CACHE_TTL}

def _get_access_token() -> str:
    if _token_cache["token"] and time.time() < _token_cache["expires_at"]:
        return _token_cache["token"]

    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": settings.SP_API_REFRESH_TOKEN,
        "client_id": settings.SP_API_LWA_APP_ID,
        "client_secret": settings.SP_API_LWA_CLIENT_SECRET,
    }).encode()

    req = urllib.request.Request(
        "https://api.amazon.com/auth/o2/token",
        data=data,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    # 時間切れを付けないと、返事が来ないときに定時の処理ごと止まる
    with urllib.request.urlopen(req, timeout=30) as res:
        result = json.loads(res.read())

    _token_cache["token"] = result["access_token"]
    _token_cache["expires_at"] = time.time() + result["expires_in"] - 60
    return _token_cache["token"]

def _call_sp_api(path: str) -> dict:
    token = _get_access_token()
    base_url = "https://sellingpartnerapi-fe.amazon.com"
    req = urllib.request.Request(
        base_url + path,
        method="GET",
        headers={
            "x-amz-access-token": token,
            "Content-Type": "application/json",
        }
    )
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=15) as res:
                return json.loads(res.read())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                # レート制限: 指数バックオフ(2,4,8,16,32秒)で粘る
                time.sleep(2 ** (attempt + 1))
                continue
            body = e.read().decode()
            raise Exception(f"HTTP {e.code}: {body}")
    raise Exception("SP-API rate limited after retries: " + path)

def fetch_inventory() -> Dict[str, dict]:
    cached = _cache_get("inventory")
    if cached is not None:
        return cached

    mp = "A1VC38T7YXB528"
    result = {}
    next_token = None

    while True:
        params = urllib.parse.urlencode({
            "granularityType": "Marketplace",
            "granularityId": mp,
            "marketplaceIds": mp,
            # details=true を付けないと inventoryDetails（販売可能数・納品中・作業中の内訳）が
            # 返らず、totalQuantity しか取れない（納品中が常に0になる原因だった）
            "details": "true",
            **({"nextToken": next_token} if next_token else {}),
        })
        data = _call_sp_api(f"/fba/inventory/v1/summaries?{params}")

        for item in data.get("payload", {}).get("inventorySummaries", []):
            fnsku = item.get("fnSku", "")
            asin = item.get("asin", "")
            details = item.get("inventoryDetails") or {}
            # fulfillableQuantity=0（売り切れ）は正しい0として扱う（or判定だと総数に化ける）
            fulfillable = details.get("fulfillableQuantity")
            # 「納品中」は3つに分かれていて、意味がまるで違う。
            #   working   : 納品プランを作っただけ。まだ出していない
            #   shipped   : 発送済み。これが本当に輸送中
            #   receiving : FCに着いて受領処理の途中。もう着いている
            # 合計だけ見ていると、まだ出していない分を輸送中と読み違える
            in_working = details.get("inboundWorkingQuantity") or 0
            in_shipped = details.get("inboundShippedQuantity") or 0
            in_receiving = details.get("inboundReceivingQuantity") or 0
            inbound = in_working + in_shipped + in_receiving
            # reservedQuantityは中身で意味が違うので分けて扱う。
            #   pendingCustomerOrder : 注文が入り出荷準備中（≒売れた分）
            #   pendingTransshipment : FC間を移動中。すでにFBAにある在庫
            #   fcProcessing         : 倉庫内で作業中（セラーセントラルの「入出荷作業中」）
            # 合計を processing として扱うと、移動中の在庫まで「まだ売れない」扱いになり
            # 実際には在庫があるのに発注推奨が出てしまう。
            rq = details.get("reservedQuantity") or {}
            pending_order = rq.get("pendingCustomerOrderQuantity") or 0
            transshipment = rq.get("pendingTransshipmentQuantity") or 0
            fc_processing = rq.get("fcProcessingQuantity") or 0
            result[fnsku] = {
                "fnsku": fnsku,
                "asin": asin,
                "sku": item.get("sellerSku", ""),
                "name": item.get("productName", ""),
                "available": fulfillable if fulfillable is not None else item.get("totalQuantity", 0),
                "inbound": inbound,
                "inbound_working": in_working,
                "inbound_shipped": in_shipped,
                "inbound_receiving": in_receiving,
                # FC間移動中は在庫としてすぐ戻るので、販売可能の側に含める
                "transshipment": transshipment,
                "processing": fc_processing,
                "pending_order": pending_order,
            }

        next_token = data.get("pagination", {}).get("nextToken")
        if not next_token:
            break

    # 在庫は短命。売上と同じ4時間だと、納品や販売が反映されず画面がずれる
    _cache["inventory"] = {"value": result, "expires_at": time.time() + _CACHE_TTL_INVENTORY}
    return result

def fetch_item_name(asin: str) -> str:
    mp = "A1VC38T7YXB528"
    try:
        params = urllib.parse.urlencode({"marketplaceIds": mp})
        data = _call_sp_api(f"/catalog/2022-04-01/items/{asin}?{params}")
        summaries = data.get("summaries", [])
        if summaries:
            return summaries[0].get("itemName", "")
    except Exception:
        pass
    return ""


def fetch_catalog_one(asin: str) -> dict:
    """1商品ぶんの画像・商品名。キープ登録のように、その場で1件だけ
    知りたいときに使う。取れなければ空で返す（登録は止めない）。"""
    mp = "A1VC38T7YXB528"
    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": mp,
            "includedData": "images,summaries",
        })
        data = _call_sp_api(f"/catalog/2022-04-01/items/{asin}?{params}")
    except Exception:
        return {}

    image_url = None
    for img_set in data.get("images", []):
        for img in img_set.get("images", []):
            if img.get("variant") == "MAIN":
                image_url = img.get("link")
                break
        if image_url:
            break

    title = None
    parent_asin = None
    for summary in data.get("summaries", []):
        if summary.get("marketplaceId") == mp:
            title = summary.get("itemName")
            parent_asin = summary.get("parentAsin")
            break
    return {"image_url": image_url, "title": title, "parent_asin": parent_asin}


# ブラウズノードは商品ごとに変わらないので、1回引いたら覚えておく。
# 親と子で同じASINを何度も引くことになるため
_BROWSE_CACHE = {}


def fetch_browse_nodes(asin: str) -> list:
    """そのASINが置かれているブラウズノードの番号。

    出品時の「推奨されるブラウズノード」に入れる。空のままだと、
    Amazonの中でどのカテゴリにも並ばず、客から見つけてもらえない。
    何番を入れればよいかは普通の人には分からないので、同じ商品を
    売っているライバルと同じところに置く。

    取れなければ空で返す（出品は止めない）。
    """
    a = (asin or "").strip().upper()
    if not a:
        return []
    if a in _BROWSE_CACHE:
        return _BROWSE_CACHE[a]
    nodes = []
    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": _RESEARCH_MP,
            "includedData": "classifications",
        })
        data = _call_sp_api(f"/catalog/2022-04-01/items/{a}?{params}")
        for block in data.get("classifications") or []:
            if block.get("marketplaceId") != _RESEARCH_MP:
                continue
            for c in block.get("classifications") or []:
                cid = str(c.get("classificationId") or "").strip()
                if cid and cid not in nodes:
                    nodes.append(cid)
    except Exception:
        nodes = []
    _BROWSE_CACHE[a] = nodes
    return nodes


def fetch_catalog_info(asin_list: List[str]) -> Dict[str, dict]:
    """商品画像（1枚目）とレビュー評価をASINごとに取得"""
    cache_key = "catalog_info"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    mp = "A1VC38T7YXB528"

    def _fetch_one(asin: str) -> tuple:
        try:
            params = urllib.parse.urlencode({
                "marketplaceIds": mp,
                "includedData": "images,summaries",
            })
            data = _call_sp_api(f"/catalog/2022-04-01/items/{asin}?{params}")
            # 画像（1枚目のMAIN画像）
            image_url = None
            for img_set in data.get("images", []):
                for img in img_set.get("images", []):
                    if img.get("variant") == "MAIN":
                        image_url = img.get("link")
                        break
                if image_url:
                    break
            # summariesからparentAsinも取得
            rating = None
            rating_count = None
            parent_asin = None
            for summary in data.get("summaries", []):
                if summary.get("marketplaceId") == mp:
                    rating = summary.get("averageCustomerReview")
                    rating_count = summary.get("numberOfCustomerReviews")
                    parent_asin = summary.get("parentAsin")
                    break
            return asin, {"image_url": image_url, "rating": rating, "rating_count": rating_count, "parent_asin": parent_asin}
        except Exception:
            return asin, {"image_url": None, "rating": None, "rating_count": None}

    result = {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        futures = {ex.submit(_fetch_one, asin): asin for asin in asin_list}
        for f in as_completed(futures):
            asin, val = f.result()
            result[asin] = val

    _cache[cache_key] = {"value": result, "expires_at": time.time() + _CACHE_TTL_LONG}
    return result

def _fetch_sales_periods(asin: str, periods: list, end_dt, order_qty_cap: int = 0):
    """1ASINの日別販売数を90日ぶん1回で取り、7/15/30/60/90日の日販をまとめて出す。

    以前は期間ごとに1回ずつ（1ASINで5回）聞いていて、全在庫一覧を開くと
    200回以上呼んで数分待たされていた。日別を1回取れば手元で全部出せる。
    日の区切りは日本時間。今日はまだ途中なので入れず、昨日までの d 日で割る
    （途中の今日を入れると日販が低く出る）。
    失敗したら None（呼び出し側が従来のやり方で取り直す）。
    """
    from datetime import timedelta
    mp = "A1VC38T7YXB528"
    today = (end_dt + timedelta(hours=9)).date()
    first = today - timedelta(days=max(periods))
    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": mp,
            "interval": (f"{first.isoformat()}T00:00:00+09:00--"
                         f"{today.isoformat()}T00:00:00+09:00"),
            "granularity": "Day",
            "granularityTimeZone": "Asia/Tokyo",
            "asin": asin,
        })
        data = _call_sp_api(f"/sales/v1/orderMetrics?{params}")
    except Exception:
        return None
    by_day = {}
    for m in (data.get("payload") or []):
        iv = str(m.get("interval") or "")
        try:
            day = date.fromisoformat(iv[:10])
        except ValueError:
            continue
        by_day[day] = by_day.get(day, 0) + int(m.get("unitCount") or 0)
    out = {}
    for d in periods:
        units = [by_day.get(today - timedelta(days=i), 0) for i in range(1, d + 1)]
        if order_qty_cap and order_qty_cap > 0 and len(units) > 2:
            srt = sorted(units)
            cap = max(order_qty_cap, srt[len(srt) // 2] * 3, 1)
            units = [min(u, cap) for u in units]
        out[d] = round(sum(units) / d, 4)
    return out


def _fetch_sales_one(asin: str, days: int, end_dt, order_qty_cap: int = 0) -> tuple:
    """1ASIN×1期間の日販を取得。失敗時はNoneを返す（0.0を返すと「売れていない」と
    区別できず、レート制限失敗が日販の過小評価→発注推奨から漏れる事故になるため）
    order_qty_cap>0の場合、日別データを取得して異常値（中央値×3以上）をキャップする。"""
    from datetime import timedelta
    mp = "A1VC38T7YXB528"
    start = end_dt - timedelta(days=days)
    granularity = "Day" if order_qty_cap and order_qty_cap > 0 else "Total"
    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": mp,
            "interval": f"{start.strftime('%Y-%m-%dT%H:%M:%SZ')}--{end_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}",
            "granularity": granularity,
            "asin": asin,
        })
        data = _call_sp_api(f"/sales/v1/orderMetrics?{params}")
        daily_units = [m.get("unitCount", 0) for m in data.get("payload", [])]
        if granularity == "Day" and len(daily_units) > 2:
            sorted_units = sorted(daily_units)
            median = sorted_units[len(sorted_units) // 2]
            cap = max(order_qty_cap, median * 3, 1)
            daily_units = [min(u, cap) for u in daily_units]
        units = sum(daily_units)
        return asin, round(units / days, 4)
    except Exception:
        return asin, None


def probe_order_metrics(asin: str, start, end, tz: bool = True) -> dict:
    """売上APIの生の返りを見る。日別が0件で戻るときの切り分け用。"""
    from datetime import timedelta
    mp = "A1VC38T7YXB528"
    if tz:
        iv = (f"{start.isoformat()}T00:00:00+09:00--"
              f"{(end + timedelta(days=1)).isoformat()}T00:00:00+09:00")
        q = {"marketplaceIds": mp, "interval": iv, "granularity": "Day",
             "granularityTimeZone": "Asia/Tokyo", "asin": asin}
    else:
        iv = (f"{start.isoformat()}T00:00:00Z--"
              f"{(end + timedelta(days=1)).isoformat()}T00:00:00Z")
        q = {"marketplaceIds": mp, "interval": iv, "granularity": "Day",
             "granularityTimeZone": "Asia/Tokyo", "asin": asin}
    try:
        data = _call_sp_api(f"/sales/v1/orderMetrics?{urllib.parse.urlencode(q)}")
        return {"query": q, "payload": (data.get("payload") or [])[:5],
                "count": len(data.get("payload") or [])}
    except Exception as e:
        return {"query": q, "error": str(e)[:500]}


def fetch_order_metrics_daily(asin: str, start, end) -> list[tuple]:
    """1ASINの「日ごとの販売数・売上」を返す。

    レポートAPI（全注文・在庫元帳）はこのアカウントだと空で戻る。
    画面が日販を出すのに使っているこの売上APIは動くので、過去を
    遡るときもこちらを使う。

    日の区切りは日本時間。UTCで区切ると、夜に売れたぶんが
    前日に寄って曜日ごとの傾向がずれる。

    戻り: [(date, units, revenue), ...]
    """
    from datetime import timedelta
    mp = "A1VC38T7YXB528"
    out = []
    # 長すぎる期間を一気に聞くと落ちるので区切る
    chunk = timedelta(days=60)
    cur = start
    while cur <= end:
        stop = min(cur + chunk, end)
        params = urllib.parse.urlencode({
            "marketplaceIds": mp,
            "interval": (f"{cur.isoformat()}T00:00:00+09:00--"
                         f"{(stop + timedelta(days=1)).isoformat()}T00:00:00+09:00"),
            "granularity": "Day",
            "granularityTimeZone": "Asia/Tokyo",
            "asin": asin,
        })
        data = _call_sp_api(f"/sales/v1/orderMetrics?{params}")
        for m in (data.get("payload") or []):
            iv = str(m.get("interval") or "")
            try:
                day = date.fromisoformat(iv[:10])
            except ValueError:
                continue
            units = int(m.get("unitCount") or 0)
            amount = ((m.get("totalSales") or {}).get("amount")) or 0
            out.append((day, units, float(amount)))
        cur = stop + timedelta(days=1)
    return out


def fetch_all_sales(asin_list: List[str], order_qty_cap: int = 0) -> tuple:
    """7/15/30/60/90日の売上を取得する。now()を1回固定して集計期間のブレをなくす。

    キャッシュはASINと期間の組ごとに持つ。以前は「期間ごとに全ASINの辞書」で
    持っていたので、一部のASINだけ欲しいときでも全件取り直しになり、
    そのうえ少ない件数で上書きすると他の画面が0件に見えていた。
    """
    from datetime import datetime, timezone
    periods = [7, 15, 30, 60, 90]
    suffix = f"_cap{order_qty_cap}" if order_qty_cap else ""

    results = {d: {} for d in periods}
    todo = []
    for a in asin_list:
        for d in periods:
            v = _cache_get(f"sale1_{a}_{d}{suffix}")
            if v is None:
                todo.append((a, d))
            else:
                results[d][a] = v

    if todo:
        # now()を1回だけ取得して全タスクで共有（期間のブレをなくす）
        end_dt = datetime.now(timezone.utc)
        got = {}
        # 1ASINにつき日別を1回だけ取り、5期間を手元で出す（以前は期間ごとに5回）
        need = {}
        for a, d in todo:
            need.setdefault(a, []).append(d)
        with ThreadPoolExecutor(max_workers=4) as ex:
            futures = {ex.submit(_fetch_sales_periods, a, periods, end_dt, order_qty_cap): a
                       for a in need}
            for f in as_completed(futures):
                a = futures[f]
                r = f.result()
                for d in need[a]:
                    # 取れなかったASINは None のまま。下で従来どおり期間ごとに取り直す
                    got[(a, d)] = r.get(d) if r else None

        # 失敗(None)分は間隔を空けて順次リトライ。それでも失敗したものだけ0にする
        import logging
        for a, d in [k for k, v in got.items() if v is None]:
            time.sleep(1)
            _, v = _fetch_sales_one(a, d, end_dt, order_qty_cap)
            if v is None:
                logging.getLogger("amazon").warning(
                    f"売上取得失敗(0扱い): asin={a} period={d}d")
                v = 0.0
            got[(a, d)] = v

        for (a, d), v in got.items():
            _cache_set(f"sale1_{a}_{d}{suffix}", v)
            results[d][a] = v

    return (results[7], results[15], results[30], results[60], results[90])


def fetch_sales_detail(asin_list: List[str], days: int = 30) -> Dict[str, dict]:
    """販売数・売上金額を取得（商品分析用）。戻り値: {asin: {units, revenue, avg_price}}"""
    from datetime import datetime, timedelta, timezone
    cache_key = f"sales_detail_{days}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    end_dt = datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(days=days)
    mp = "A1VC38T7YXB528"

    def _fetch_one(asin: str) -> tuple:
        try:
            params = urllib.parse.urlencode({
                "marketplaceIds": mp,
                "interval": f"{start_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}--{end_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}",
                "granularity": "Total",
                "asin": asin,
            })
            data = _call_sp_api(f"/sales/v1/orderMetrics?{params}")
            payload = data.get("payload", [])
            units = sum(m.get("unitCount", 0) for m in payload)
            revenue = sum(m.get("totalSales", m.get("orderedProductSales", {})).get("amount", 0) for m in payload)
            avg_price = round(revenue / units, 0) if units > 0 else 0
            return asin, {"units": units, "revenue": round(revenue, 0), "avg_price": avg_price}
        except Exception:
            return asin, {"units": 0, "revenue": 0, "avg_price": 0}

    result = {}
    # orderMetricsのレート制限は約0.5回/秒。並列を増やしても429→バックオフ待ちが
    # 増えるだけなので抑える（fetch_all_salesと同時実行時の奪い合いも減る）
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(_fetch_one, asin): asin for asin in asin_list}
        for f in as_completed(futures):
            asin, val = f.result()
            result[asin] = val

    _cache_set(cache_key, result)
    return result


def fetch_new_product_info(asin_list: List[str]) -> Dict[str, dict]:
    """新商品判定用: ASINごとに初回売上日・経過日数・累計販売数を返す。
    戻り値: {asin: {first_sale_date, elapsed_days, total_units}}
    経過日数が90日以上または売上なしの場合はelapsed_days=None。
    キャッシュTTL=1時間。
    """
    from datetime import datetime, timedelta, timezone
    cache_key = "new_product_info"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    mp = "A1VC38T7YXB528"
    now = datetime.now(timezone.utc)
    # 月次で365日分取得して初回売上月を特定
    start_365 = now - timedelta(days=365)

    def _fetch_one(asin: str) -> tuple:
        try:
            params = urllib.parse.urlencode({
                "marketplaceIds": mp,
                "interval": f"{start_365.strftime('%Y-%m-%dT%H:%M:%SZ')}--{now.strftime('%Y-%m-%dT%H:%M:%SZ')}",
                "granularity": "Month",
                "asin": asin,
            })
            data = _call_sp_api(f"/sales/v1/orderMetrics?{params}")
            payload = data.get("payload", [])

            # 売上がある最初の月を探す
            first_month_start = None
            for m in payload:
                if (m.get("unitCount") or 0) > 0:
                    first_month_start = m.get("interval", "").split("--")[0]
                    break

            if not first_month_start:
                return asin, {"first_sale_date": None, "elapsed_days": None, "total_units": 0}

            first_dt = datetime.fromisoformat(first_month_start.replace("Z", "+00:00"))
            elapsed_days = (now - first_dt).days

            if elapsed_days >= 90:
                return asin, {"first_sale_date": first_month_start, "elapsed_days": None, "total_units": 0}

            # 90日未満 → 初回売上日から今日までの累計販売数を取得
            params2 = urllib.parse.urlencode({
                "marketplaceIds": mp,
                "interval": f"{first_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}--{now.strftime('%Y-%m-%dT%H:%M:%SZ')}",
                "granularity": "Total",
                "asin": asin,
            })
            data2 = _call_sp_api(f"/sales/v1/orderMetrics?{params2}")
            total_units = sum(m.get("unitCount", 0) for m in data2.get("payload", []))

            return asin, {
                "first_sale_date": first_month_start,
                "elapsed_days": max(elapsed_days, 1),
                "total_units": total_units,
            }
        except Exception:
            return asin, {"first_sale_date": None, "elapsed_days": None, "total_units": 0}

    result = {}
    with ThreadPoolExecutor(max_workers=3) as ex:
        futures = {ex.submit(_fetch_one, asin): asin for asin in asin_list}
        for f in as_completed(futures):
            asin, val = f.result()
            result[asin] = val

    # 初回売上日は日単位でしか変わらないためTTL=24時間。
    # orderMetricsのレート制限枠(0.5回/秒)を売上取得と奪い合う頻度を減らす
    _cache[cache_key] = {"value": result, "expires_at": time.time() + _CACHE_TTL_LONG}
    return result


def _positive_float(value) -> Optional[float]:
    try:
        if value is None:
            return None
        num = float(value)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _extract_listing_price(pricing_item: dict) -> Optional[float]:
    offers = pricing_item.get("Product", {}).get("Offers", []) or []
    for offer in offers:
        price = (
            offer.get("BuyingPrice", {})
            .get("ListingPrice", {})
            .get("Amount")
        )
        parsed = _positive_float(price)
        if parsed is not None:
            return parsed
    return None


def _fetch_price_from_pricing_api(mp: str, item_type: str, value: str) -> Optional[float]:
    if not value:
        return None
    key = "Skus" if item_type == "Sku" else "Asins"
    params = urllib.parse.urlencode({"MarketplaceId": mp, key: value})
    data = _call_sp_api(f"/products/pricing/v0/price?ItemType={item_type}&{params}")
    for item in data.get("payload", []) or []:
        if item.get("status") == "Success":
            price = _extract_listing_price(item)
            if price is not None:
                return price
    return None


# 手数料の内訳で、FBA配送代行として数える名前。カテゴリや時期で
# 名前が変わることがあるので、拾えるものを並べておく
_FBA_FEE_TYPES = ("FBAFees", "FBAPerUnitFulfillmentFee", "FulfillmentFee",
                  "FBAWeightBasedFee", "FBAPerOrderFulfillmentFee")


def _fee_num(d, key) -> Optional[float]:
    """手数料の金額。0円（全額割引）も意味のある値なので、0を捨てない。"""
    try:
        v = ((d or {}).get(key) or {}).get("Amount")
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _extract_fee_parts(fee_data: dict) -> dict:
    """手数料の見積もりを、合計と内訳（販売手数料・FBA配送代行）に分けて返す。

    これまでは合計（TotalFeesEstimate）だけ読んでいたので、販売手数料率が
    分からず 10% の仮置きを使っていた。同じ応答の FeeDetailList に
    ReferralFee（販売手数料）が単独で入っているので、そこから出す。

    割引前と割引後の2つを返す。
      FeeAmount … 割引前。新商品特典が切れたら払う額。商品の「実力」はこちら
      FinalFee  … 割引後。いま実際に引かれている額
    新商品特典の最中は販売手数料が大きく引かれていて（a015_silver は
    1,399円に対し 割引後75円＝5.4%）、これを率として持つと、特典が
    切れたときに利益が急に落ちる。率は割引前で持つ。
    内訳が無いカテゴリもあるので、取れなければ None（これまでどおり）。
    """
    est = (fee_data.get("payload", {})
           .get("FeesEstimateResult", {})
           .get("FeesEstimate", {}) or {})
    out = {"total": _positive_float(est.get("TotalFeesEstimate", {}).get("Amount")),
           "referral": None, "referral_final": None,
           "fba": None, "fba_final": None, "detail": []}
    for d in est.get("FeeDetailList") or []:
        kind = str(d.get("FeeType") or "")
        pre, fin = _fee_num(d, "FeeAmount"), _fee_num(d, "FinalFee")
        out["detail"].append({"type": kind, "before": pre, "after": fin})
        if pre is None and fin is None:
            continue
        if pre is None:
            pre = fin
        if fin is None:
            fin = pre
        if kind == "ReferralFee":
            out["referral"] = (out["referral"] or 0) + pre
            out["referral_final"] = (out["referral_final"] or 0) + fin
        elif kind in _FBA_FEE_TYPES:
            out["fba"] = (out["fba"] or 0) + pre
            out["fba_final"] = (out["fba_final"] or 0) + fin
    return out


def _extract_total_fee(fee_data: dict) -> Optional[float]:
    return _extract_fee_parts(fee_data)["total"]


def _fetch_fba_fee(mp: str, identifier: str, selling_price: float,
                   identifier_type: str) -> Optional[float]:
    """手数料の合計だけ（これまでの呼び出し向け）。"""
    return _fetch_fee_parts(mp, identifier, selling_price, identifier_type)["total"]


def _fetch_fee_parts(mp: str, identifier: str, selling_price: float,
                     identifier_type: str) -> dict:
    """手数料の見積もりを、合計と内訳で取る。"""
    if not identifier:
        return {"total": None, "referral": None, "referral_final": None,
                "fba": None, "fba_final": None, "detail": []}
    if identifier_type == "asin":
        path = f"/products/fees/v0/items/{urllib.parse.quote(identifier, safe='')}/feesEstimate"
    else:
        path = f"/products/fees/v0/listings/{urllib.parse.quote(identifier, safe='')}/feesEstimate"

    body = json.dumps({
        "FeesEstimateRequest": {
            "MarketplaceId": mp,
            "IsAmazonFulfilled": True,
            "PriceToEstimateFees": {
                "ListingPrice": {"CurrencyCode": "JPY", "Amount": selling_price},
                "Shipping": {"CurrencyCode": "JPY", "Amount": 0},
            },
            "Identifier": identifier,
        }
    }).encode()
    token = _get_access_token()
    req = urllib.request.Request(
        f"https://sellingpartnerapi-fe.amazon.com{path}",
        data=body,
        method="POST",
        headers={
            "x-amz-access-token": token,
            "Content-Type": "application/json",
        }
    )
    with urllib.request.urlopen(req, timeout=15) as res:
        return _extract_fee_parts(json.loads(res.read()))


def _fetch_price_and_fee_one(sku: str, asin: str = "", fallback_price: Optional[float] = None) -> tuple:
    """1SKUの出品価格とFBA手数料を取得。

    戻り値: (sku, selling_price, fba_fee, price_source, fee_source, parts)
    parts は手数料の内訳 {"total", "referral", "fba"}。
    referral（販売手数料）が取れれば、商品ごとの本当の手数料率が出せる。
    """
    mp = "A1VC38T7YXB528"
    selling_price = None
    fba_fee = None
    parts = {"total": None, "referral": None, "referral_final": None,
             "fba": None, "fba_final": None, "detail": []}
    price_source = None
    fee_source = None

    # 出品価格取得。SKU価格が取れない場合はASIN価格、最後にDB保存済み価格を使う。
    try:
        selling_price = _fetch_price_from_pricing_api(mp, "Sku", sku)
        if selling_price is not None:
            price_source = "sku"
    except Exception:
        pass

    if selling_price is None and asin:
        try:
            selling_price = _fetch_price_from_pricing_api(mp, "Asin", asin)
            if selling_price is not None:
                price_source = "asin"
        except Exception:
            pass

    if selling_price is None:
        selling_price = _positive_float(fallback_price)
        if selling_price is not None:
            price_source = "db"

    # FBA手数料取得（出品価格が取れた場合のみ）
    if selling_price is not None:
        try:
            parts = _fetch_fee_parts(mp, sku, selling_price, "sku")
            fba_fee = parts["total"]
            if fba_fee is not None:
                fee_source = "sku"
        except Exception:
            pass

    if selling_price is not None and fba_fee is None and asin:
        try:
            parts = _fetch_fee_parts(mp, asin, selling_price, "asin")
            fba_fee = parts["total"]
            if fba_fee is not None:
                fee_source = "asin"
        except Exception:
            pass

    return sku, selling_price, fba_fee, price_source, fee_source, parts


# ---------- FBA納品（Fulfillment Inbound API） ----------

# 納品(shipment)のステータス。v0の getShipments は ShipmentStatusList を
# 複数まとめて渡すと1件しか返さないため、1つずつ問い合わせて結合する。
_SHIPMENT_STATUSES = [
    "WORKING", "READY_TO_SHIP", "SHIPPED", "IN_TRANSIT", "DELIVERED",
    "CHECKED_IN", "RECEIVING", "CLOSED",
]


def fetch_inbound_shipments(days: int = 180) -> Dict[str, dict]:
    """FBAへ実際に発送した数量をSKU単位で返す。発注済みの消し込みに使う。

    戻り値: {sku: {"shipped": 出荷数, "received": 受領数, "shipments": [...]}}

    納品プラン(2024-03-20 inboundPlans)は作り直しても古いものがACTIVEのまま残り、
    実際の発送数と一致しない（同じ70個のプランが3日連続で作られていた）。
    こちらは実際に発送された数なので、消し込みの根拠として確実。

    キャンセル・削除された納品は_SHIPMENT_STATUSESに含めていないので数えない。
    """
    cache_key = f"inbound_shipments_{days}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    from datetime import datetime, timedelta, timezone
    mp = "A1VC38T7YXB528"
    now = datetime.now(timezone.utc)
    base = {
        "MarketplaceId": mp,
        "QueryType": "DATE_RANGE",
        "LastUpdatedAfter": (now - timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%SZ'),
        "LastUpdatedBefore": now.strftime('%Y-%m-%dT%H:%M:%SZ'),
    }

    def _list_by_status(status: str) -> Dict[str, dict]:
        found: Dict[str, dict] = {}
        q = urllib.parse.urlencode(base) + f"&ShipmentStatusList={status}"
        try:
            data = _call_sp_api(f"/fba/inbound/v0/shipments?{q}")
        except Exception:
            return found
        while True:
            payload = data.get("payload") or {}
            for s in (payload.get("ShipmentData") or []):
                sid = s.get("ShipmentId")
                if sid:
                    found[sid] = s
            token = payload.get("NextToken")
            if not token:
                break
            try:
                data = _call_sp_api(
                    f"/fba/inbound/v0/shipments?"
                    + urllib.parse.urlencode({"MarketplaceId": mp, "QueryType": "NEXT_TOKEN", "NextToken": token})
                )
            except Exception:
                break
        return found

    shipments: Dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for found in ex.map(_list_by_status, _SHIPMENT_STATUSES):
            shipments.update(found)

    def _items(sid: str) -> List[tuple]:
        try:
            data = _call_sp_api(
                f"/fba/inbound/v0/shipments/{sid}/items?"
                + urllib.parse.urlencode({"MarketplaceId": mp})
            )
        except Exception:
            return []
        rows = []
        for it in ((data.get("payload") or {}).get("ItemData") or []):
            sku = it.get("SellerSKU") or ""
            if sku:
                rows.append((sku, it.get("QuantityShipped") or 0, it.get("QuantityReceived") or 0, sid))
        return rows

    result: Dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for rows in ex.map(_items, list(shipments)):
            for sku, shipped, received, sid in rows:
                rec = result.setdefault(sku, {"shipped": 0, "received": 0, "shipments": []})
                rec["shipped"] += shipped
                rec["received"] += received
                s = shipments.get(sid) or {}
                name = s.get("ShipmentName") or ""
                rec["shipments"].append({
                    "shipment_id": sid,
                    "name": name,
                    "status": s.get("ShipmentStatus") or "",
                    "shipped": shipped,
                    "received": received,
                    "shipped_at": _shipment_date(name),
                })

    _cache_set(cache_key, result)
    return result


def _shipment_date(shipment_name: str) -> str:
    """納品名から作成日を取り出す。'FBA STA (2026/07/02 05:35)-XJE2' -> '2026-07-02'

    v0のShipmentDataには日付フィールドが無く、名前に埋まっているものしか手がかりが
    ない。取れない場合は空文字を返し、呼び出し側で日付不明として扱う。
    """
    import re
    m = re.search(r"(\d{4})/(\d{2})/(\d{2})", shipment_name or "")
    if not m:
        return ""
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"


def _post_sp_api(path: str, body: dict) -> dict:
    """SP-APIへのPOST。_call_sp_apiはGET専用なので書き込み用に用意する。"""
    token = _get_access_token()
    req = urllib.request.Request(
        "https://sellingpartnerapi-fe.amazon.com" + path,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"x-amz-access-token": token, "Content-Type": "application/json"},
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                return json.loads(res.read())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2 ** (attempt + 1))
                continue
            raise Exception(f"HTTP {e.code}: {e.read().decode()[:4000]}")
    raise Exception("SP-API rate limited after retries: " + path)


def fetch_default_source_address() -> Optional[dict]:
    """納品プランの発送元住所を、直近のプランから引き継ぐ。

    住所をコードや設定に持たせるとセラーセントラル側で変更したときにずれるため、
    実際に使われた住所をそのまま再利用する。
    """
    # 新しい順に何件か見る。1件だけだと、それがたまたま住所を持たない
    # 書きかけのプランだったときに取れない
    last_err = ""
    for params in ({"pageSize": 10, "sortBy": "LAST_UPDATED_TIME",
                    "sortOrder": "DESC"},
                   {"pageSize": 10}):
        try:
            data = _call_sp_api(
                "/inbound/fba/2024-03-20/inboundPlans?"
                + urllib.parse.urlencode(params)
            )
        except Exception as e:
            last_err = str(e)
            continue
        for plan in data.get("inboundPlans") or []:
            addr = plan.get("sourceAddress")
            if addr:
                return addr
        last_err = ""
        break
    if last_err:
        # 黙って None を返すと画面に「セラーセントラルで作って」としか
        # 出ず、本当の原因（権限・引数）が分からなくなる
        raise Exception(last_err)
    return None


def fetch_prep_owners(mskus: List[str], marketplace: str,
                      errors: Optional[list] = None) -> dict:
    """SKUごとに、準備作業とラベルの担当を誰にできるかを調べる。

    商品によっては「準備は要らない（NONE）」と決まっていて、そこへ
    SELLER を入れると納品プランの作成がまるごと弾かれる。
    逆に準備が要る商品に NONE を入れても弾かれるので、SKUごとに
    Amazonの言うとおりに合わせる。

    戻り値: {msku: {"prep": "SELLER"|"NONE"|..., "label": ...}}
    """
    want = {"NONE_ONLY": "NONE", "SELLER_ONLY": "SELLER",
            "AMAZON_ONLY": "AMAZON"}
    out: dict = {}
    uniq = [m for m in dict.fromkeys(mskus) if m]
    for i in range(0, len(uniq), 50):          # 1回に問い合わせられる数に合わせる
        chunk = uniq[i:i + 50]
        try:
            data = _call_sp_api(
                "/inbound/fba/2024-03-20/items/prepDetails?"
                + urllib.parse.urlencode({"marketplaceId": marketplace,
                                          "mskus": ",".join(chunk)})
            )
        except Exception as e:
            # 調べられなければ既定（SELLER）のまま。ただし理由は
            # 覚えておいて、作成が失敗したときに一緒に出す
            if errors is not None:
                errors.append(str(e))
            continue
        for d in data.get("mskuPrepDetails") or []:
            msku = d.get("msku") or ""
            if not msku:
                continue
            c = d.get("allOwnersConstraint") or {}
            out[msku] = {
                "prep": want.get(c.get("prepOwnerConstraint") or "", ""),
                "label": want.get(c.get("labelOwnerConstraint") or "", ""),
                # 未設定は UNKNOWN か空で返る。そのままだと
                # 納品プランが読み取り専用になる
                "category": (d.get("prepCategory") or "").upper(),
            }
    return out


_OWNER_RE = re.compile(
    r"ERROR:\s*(\S+?)\s+(?:does not require|requires)\s+"
    r"(prepOwner|labelOwner)[^.]*\.\s*Accepted values:\s*\[([^\]]*)\]"
)


def _owner_fixes(text: str) -> dict:
    """SP-APIのエラー本文から、SKUごとの正しい担当を読み取る。

    「a05_black does not require prepOwner but SELLER was assigned.
      Accepted values: [NONE]」のような文が並ぶので、そのまま使う。
    調べ方（prepDetails）が合っていなくても、これで追いつける。
    """
    out: dict = {}
    for msku, field, accepted in _OWNER_RE.findall(text or ""):
        vals = [v.strip() for v in accepted.split(",") if v.strip()]
        if not vals:
            continue
        # SELLERが選べるならこちらで引き受ける。選べなければ言われたもの
        value = "SELLER" if "SELLER" in vals else vals[0]
        out.setdefault(msku, {})[field] = value
    return out


def create_inbound_plan(items: List[dict], source_address: dict, name: str = "") -> dict:
    """FBA納品プランを作成する。

    items: [{"sku": SKU, "qty": 個数}, ...]（個数はピース単位）
    戻り値: {"inbound_plan_id": ..., "operation_id": ...}

    梱包や配送業者の指定はしない。箱詰めはタオタロウが行うため、
    こちらで確定できるのはSKUと数量までになる。
    """
    mp = "A1VC38T7YXB528"
    rows = [it for it in items
            if it.get("sku") and int(it.get("qty") or 0) > 0]
    # 商品ラベルの貼付・準備はこちら（出品者）で行うが、
    # 準備が要らないと決まっている商品は NONE しか受け付けない
    prep_errors: list = []
    owners = fetch_prep_owners([it["sku"] for it in rows], mp, prep_errors)
    payload_items = []
    for it in rows:
        o = owners.get(it["sku"]) or {}
        payload_items.append({
            "msku": it["sku"],
            "quantity": int(it["qty"]),
            "labelOwner": o.get("label") or "SELLER",
            "prepOwner": o.get("prep") or "SELLER",
        })
    if not payload_items:
        raise ValueError("納品数が1以上の商品がありません")

    body = {
        "destinationMarketplaces": [mp],
        "sourceAddress": source_address,
        "items": payload_items,
    }
    if name:
        body["name"] = name

    # 準備作業・ラベルの担当は、調べても外れることがある。
    # 外れたときはAmazonが「このSKUはこの値」と教えてくるので、
    # それを読んで入れ直してもう一度出す
    data = None
    last = ""
    for _ in range(5):
        try:
            data = _post_sp_api("/inbound/fba/2024-03-20/inboundPlans", body)
            break
        except Exception as e:
            last = str(e)
            fixes = _owner_fixes(last)
            changed = False
            for it in payload_items:
                for field, value in (fixes.get(it["msku"]) or {}).items():
                    if it.get(field) != value:
                        it[field] = value
                        changed = True
            if not changed:
                break
    if data is None:
        if prep_errors:
            last += (" ｜ 準備作業の確認ができませんでした: "
                     + prep_errors[0][:300])
        raise Exception(last)
    return {
        "inbound_plan_id": data.get("inboundPlanId") or "",
        "operation_id": data.get("operationId") or "",
    }


def get_inbound_operation_status(operation_id: str) -> dict:
    """createInboundPlanは非同期。operationIdで完了したかを確認する。"""
    return _call_sp_api(f"/inbound/fba/2024-03-20/operations/{operation_id}")


def fetch_inbound_plans() -> List[dict]:
    """FBA納品プランをSKU単位で返す（作成済みだが未発送のものを含む）。

    実際に発送された数は fetch_inbound_shipments() を使うこと。こちらは
    作り直した残骸もACTIVEのまま残るため、単純合計は実態と一致しない。

    戻り値: [{plan_id, created_at, status, sku, qty}, ...]（作成日の新しい順）
    """
    cached = _cache_get("inbound_plans")
    if cached is not None:
        return cached

    plans: List[dict] = []
    token = None
    while True:
        params = {"pageSize": 30}
        if token:
            params["paginationToken"] = token
        data = _call_sp_api(f"/inbound/fba/2024-03-20/inboundPlans?{urllib.parse.urlencode(params)}")
        plans.extend(data.get("inboundPlans") or [])
        token = (data.get("pagination") or {}).get("nextToken")
        if not token:
            break

    def _fetch_items(plan: dict) -> List[dict]:
        pid = plan.get("inboundPlanId")
        if not pid:
            return []

        # listInboundPlans の status は作り直しやキャンセル後も ACTIVE のままなので、
        # 個別GETで shipments の実ステータスを見る。出荷が1件も無いプラン
        # （＝画面上の「キャンセル済み」や配置未確定）は納品として数えない。
        shipment_status = ""
        try:
            detail = _call_sp_api(f"/inbound/fba/2024-03-20/inboundPlans/{pid}")
            shipments = detail.get("shipments") or []
            if not shipments:
                return []
            shipment_status = shipments[0].get("status") or ""
            if shipment_status in ("CANCELLED", "DELETED", "VOID"):
                return []
        except Exception:
            # 取得できない場合は判断材料が無いので、数えない側に倒す
            return []

        rows = []
        item_token = None
        while True:
            params = {"pageSize": 100}
            if item_token:
                params["paginationToken"] = item_token
            try:
                data = _call_sp_api(
                    f"/inbound/fba/2024-03-20/inboundPlans/{pid}/items?{urllib.parse.urlencode(params)}"
                )
            except Exception:
                return rows
            for it in (data.get("items") or []):
                msku = it.get("msku") or ""
                qty = it.get("quantity") or 0
                if msku and qty:
                    rows.append({
                        "plan_id": pid,
                        "created_at": plan.get("createdAt") or "",
                        "status": plan.get("status") or "",
                        "shipment_status": shipment_status,
                        "sku": msku,
                        "qty": qty,
                    })
            item_token = (data.get("pagination") or {}).get("nextToken")
            if not item_token:
                break
        return rows

    result: List[dict] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        for rows in ex.map(_fetch_items, plans):
            result.extend(rows)

    result.sort(key=lambda r: r["created_at"], reverse=True)
    _cache[("inbound_plans")] = {"value": result, "expires_at": time.time() + _CACHE_TTL_LONG}
    return result


def fetch_sales_period(days: int, offset_days: int, asin_list: List[str]) -> Dict[str, float]:
    """offset_days前〜(offset_days+days)前の期間の日販を取得"""
    from datetime import datetime, timedelta, timezone
    mp = "A1VC38T7YXB528"

    def _fetch_one(asin: str) -> tuple:
        end = datetime.now(timezone.utc) - timedelta(days=offset_days)
        start = end - timedelta(days=days)
        try:
            params = urllib.parse.urlencode({
                "marketplaceIds": mp,
                "interval": f"{start.strftime('%Y-%m-%dT%H:%M:%SZ')}--{end.strftime('%Y-%m-%dT%H:%M:%SZ')}",
                "granularity": "Total",
                "asin": asin,
            })
            data = _call_sp_api(f"/sales/v1/orderMetrics?{params}")
            units = sum(m.get("unitCount", 0) for m in data.get("payload", []))
            return asin, round(units / days, 4)
        except Exception:
            return asin, 0.0

    result = {asin: 0.0 for asin in asin_list}
    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = {ex.submit(_fetch_one, asin): asin for asin in asin_list}
        for f in as_completed(futures):
            asin, val = f.result()
            result[asin] = val
    return result


def update_listing_price(sku: str, price: float) -> tuple:
    """Feeds APIで出品価格を更新。戻り値: (success: bool, error_msg: str)

    MerchantIdentifier は以前アカウントIDを直書きしていた。アカウントを
    切り替えたときに直し忘れて価格更新が失敗するので、環境変数から取る。
    """
    mp = "A1VC38T7YXB528"
    token = _get_access_token()

    xml_body = f'''<?xml version="1.0" encoding="utf-8"?>
<AmazonEnvelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="amznenvelope.xsd">
  <Header><DocumentVersion>1.01</DocumentVersion><MerchantIdentifier>{_seller_id()}</MerchantIdentifier></Header>
  <MessageType>Price</MessageType>
  <Message><MessageID>1</MessageID>
    <Price><SKU>{sku}</SKU><StandardPrice currency="JPY">{round(price)}</StandardPrice></Price>
  </Message>
</AmazonEnvelope>'''.encode("utf-8")

    headers = {"x-amz-access-token": token, "Content-Type": "application/json"}

    try:
        # Step1: フィードドキュメント作成
        req1 = urllib.request.Request(
            "https://sellingpartnerapi-fe.amazon.com/feeds/2021-06-30/documents",
            data=json.dumps({"contentType": "text/xml; charset=UTF-8"}).encode(),
            method="POST", headers=headers,
        )
        with urllib.request.urlopen(req1, timeout=15) as res:
            doc = json.loads(res.read())
        doc_id = doc["feedDocumentId"]
        upload_url = doc["url"]

        # Step2: XMLをS3にアップロード
        upload_req = urllib.request.Request(
            upload_url, data=xml_body, method="PUT",
            headers={"Content-Type": "text/xml; charset=UTF-8"},
        )
        with urllib.request.urlopen(upload_req, timeout=15):
            pass

        # Step3: フィード送信
        req3 = urllib.request.Request(
            "https://sellingpartnerapi-fe.amazon.com/feeds/2021-06-30/feeds",
            data=json.dumps({
                "feedType": "POST_PRODUCT_PRICING_DATA",
                "marketplaceIds": [mp],
                "inputFeedDocumentId": doc_id,
            }).encode(),
            method="POST", headers=headers,
        )
        with urllib.request.urlopen(req3, timeout=15) as res:
            result = json.loads(res.read())

        if result.get("feedId"):
            return True, ""
        return False, str(result)

    except urllib.error.HTTPError as e:
        err = e.read().decode()
        return False, f"HTTP {e.code}: {err}"
    except Exception as ex:
        return False, str(ex)


def fetch_prices_and_fees(
    sku_list: List[str],
    asin_map: Optional[Dict[str, str]] = None,
    fallback_prices: Optional[Dict[str, float]] = None,
) -> Dict[str, dict]:
    """全SKUの出品価格・FBA手数料を並列取得。戻り値: {sku: {selling_price, fba_fee}}"""
    result = {}
    asin_map = asin_map or {}
    fallback_prices = fallback_prices or {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        futures = {
            ex.submit(
                _fetch_price_and_fee_one,
                sku,
                asin_map.get(sku, ""),
                fallback_prices.get(sku),
            ): sku
            for sku in sku_list
        }
        for f in as_completed(futures):
            sku, selling_price, fba_fee, price_source, fee_source, parts = f.result()
            # 販売手数料が単独で取れたら、出品価格に対する率を出す。
            # これが商品ごとの本当の手数料率（10%の仮置きの代わり）。
            # 新商品特典で引かれる前の額で出す（特典が切れても動かない率）
            rate = None
            if parts.get("referral") is not None and (selling_price or 0) > 0:
                rate = round(parts["referral"] / selling_price, 4)
            result[sku] = {
                "selling_price": selling_price,
                "fba_fee": fba_fee,
                "price_source": price_source,
                "fee_source": fee_source,
                "referral_fee": parts.get("referral"),
                "fba_ship_fee": parts.get("fba"),
                "fee_rate": rate,
            }
    return result


# ---------- Amazon Ads API ----------

_ads_token_cache = {"token": None, "expires_at": 0}


def _get_ads_access_token() -> str:
    if _ads_token_cache["token"] and time.time() < _ads_token_cache["expires_at"]:
        return _ads_token_cache["token"]

    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": settings.ADS_API_REFRESH_TOKEN,
        "client_id": settings.ADS_API_CLIENT_ID,
        "client_secret": settings.ADS_API_CLIENT_SECRET,
    }).encode()

    req = urllib.request.Request(
        "https://api.amazon.com/auth/o2/token",
        data=data,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=15) as res:
        result = json.loads(res.read())

    _ads_token_cache["token"] = result["access_token"]
    _ads_token_cache["expires_at"] = time.time() + result["expires_in"] - 60
    return _ads_token_cache["token"]


def _get_ads_profile_id() -> str:
    """日本マーケットプレイス（countryCode=JP）のprofileIdを取得"""
    cached = _cache_get("ads_profile_id")
    if cached:
        return cached

    token = _get_ads_access_token()
    req = urllib.request.Request(
        "https://advertising-api-fe.amazon.com/v2/profiles",
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Amazon-Advertising-API-ClientId": settings.ADS_API_CLIENT_ID,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as res:
        profiles = json.loads(res.read())

    profile_id = None
    for p in profiles:
        if p.get("countryCode") == "JP":
            profile_id = str(p["profileId"])
            break
    if not profile_id and profiles:
        profile_id = str(profiles[0]["profileId"])

    if profile_id:
        _cache[("ads_profile_id")] = {"value": profile_id, "expires_at": time.time() + _CACHE_TTL_LONG}
    return profile_id


def fetch_ads_data(asin_list: List[str], days: int) -> Dict[str, dict]:
    """ASIN単位の広告データを取得（Ads API v3）。戻り値: {asin: {ad_spend, impressions, clicks, ad_orders, ad_revenue}}"""
    if not settings.ADS_API_REFRESH_TOKEN:
        return {}

    cached = _cache_get(f"ads_data_{days}")
    if cached is not None:
        return cached

    from datetime import datetime, timedelta
    import gzip
    end_date = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d")
    start_date = (datetime.utcnow() - timedelta(days=days)).strftime("%Y-%m-%d")

    try:
        token = _get_ads_access_token()
        profile_id = _get_ads_profile_id()
        if not profile_id:
            return {}

        headers = {
            "Authorization": f"Bearer {token}",
            "Amazon-Advertising-API-ClientId": settings.ADS_API_CLIENT_ID,
            "Amazon-Advertising-API-Scope": profile_id,
            "Content-Type": "application/json",
        }

        body = json.dumps({
            "name": f"sp_asin_{days}d",
            "startDate": start_date,
            "endDate": end_date,
            "configuration": {
                "adProduct": "SPONSORED_PRODUCTS",
                "groupBy": ["advertiser"],
                "columns": ["impressions", "clicks", "cost", "purchases30d", "sales30d", "advertisedAsin"],
                "reportTypeId": "spAdvertisedProduct",
                "timeUnit": "SUMMARY",
                "format": "GZIP_JSON",
            },
        }).encode()

        req = urllib.request.Request(
            "https://advertising-api-fe.amazon.com/reporting/reports",
            data=body, method="POST", headers=headers,
        )
        with urllib.request.urlopen(req, timeout=30) as res:
            report_resp = json.loads(res.read())

        report_id = report_resp.get("reportId")
        if not report_id:
            return {}

        # レポート完成まで最大90秒ポーリング
        report_url = None
        for _ in range(30):
            time.sleep(3)
            status_req = urllib.request.Request(
                f"https://advertising-api-fe.amazon.com/reporting/reports/{report_id}",
                method="GET", headers=headers,
            )
            with urllib.request.urlopen(status_req, timeout=15) as res:
                status_data = json.loads(res.read())
            if status_data.get("status") == "COMPLETED":
                report_url = status_data.get("url")
                break
            elif status_data.get("status") == "FAILURE":
                return {}

        if not report_url:
            return {}

        dl_req = urllib.request.Request(report_url, method="GET")
        with urllib.request.urlopen(dl_req, timeout=30) as res:
            raw = res.read()
        try:
            rows = json.loads(gzip.decompress(raw))
        except Exception:
            rows = json.loads(raw)

        # ASIN単位に集計
        result: Dict[str, dict] = {}
        for row in rows:
            asin = row.get("advertisedAsin")
            if not asin:
                continue
            if asin not in result:
                result[asin] = {"ad_spend": 0, "impressions": 0, "clicks": 0, "ad_orders": 0, "ad_revenue": 0}
            result[asin]["ad_spend"]    += float(row.get("cost") or 0)
            result[asin]["impressions"] += int(row.get("impressions") or 0)
            result[asin]["clicks"]      += int(row.get("clicks") or 0)
            result[asin]["ad_orders"]   += int(row.get("purchases30d") or 0)
            result[asin]["ad_revenue"]  += float(row.get("sales30d") or 0)

        _cache_set(f"ads_data_{days}", result)
        return result

    except Exception:
        return {}


# ---------- Ads API v3: エンティティ取得 + レポート ----------

import logging as _logging

_ads_logger = _logging.getLogger("ads_api")

ADS_BASE = "https://advertising-api-fe.amazon.com"

_ADS_RETRY_MAX = 4
_ADS_RETRY_BASE_WAIT = 2


class AdsApiError(Exception):
    pass


def _ads_oauth():
    """画面でつないだ広告アカウント（リフレッシュトークンとプロフィールID）。

    取り込みは環境変数のアカウントを見ていて、画面の「広告をつなぐ」で
    つないだアカウントとは別の口だった。どちらを見ているのか分からず、
    しかも環境変数の側は /v2/profiles が 400 で落ちて1件も取り込めて
    いなかった（＝広告の数字が全部空）。つないだ方を優先する。
    """
    try:
        from app.core.database import SessionLocal
        from app.models.ads_auto import AdsConnection
    except Exception:
        return None
    db = SessionLocal()
    try:
        row = db.query(AdsConnection).first()
        if row and row.refresh_token and row.profile_id:
            return str(row.refresh_token), str(row.profile_id)
    except Exception:
        return None
    finally:
        db.close()
    return None


def _ads_api_headers(content_type: str = "application/json", accept: str = "application/json") -> dict:
    oauth = _ads_oauth()
    if oauth:
        from app.services import amazon_ads
        token = amazon_ads.access_token(oauth[0])
        profile_id = oauth[1]
    else:
        token = _get_ads_access_token()
        profile_id = _get_ads_profile_id()
    return {
        "Authorization": f"Bearer {token}",
        "Amazon-Advertising-API-ClientId": settings.ADS_API_CLIENT_ID,
        "Amazon-Advertising-API-Scope": profile_id,
        "Content-Type": content_type,
        "Accept": accept,
    }


def _ads_request_with_retry(req, *, timeout=30) -> dict:
    """429/5xxのリトライ + exponential backoff付きHTTPリクエスト"""
    last_err = None
    for attempt in range(_ADS_RETRY_MAX):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                return json.loads(res.read())
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429 or e.code >= 500:
                wait = _ADS_RETRY_BASE_WAIT * (2 ** attempt)
                _ads_logger.warning("Ads API %s %s -> HTTP %d, retry in %ds", req.get_method(), req.full_url, e.code, wait)
                time.sleep(wait)
                continue
            body = e.read().decode()[:500]
            raise AdsApiError(f"Ads API HTTP {e.code}: {body}") from e
        except Exception as e:
            last_err = e
            if attempt < _ADS_RETRY_MAX - 1:
                wait = _ADS_RETRY_BASE_WAIT * (2 ** attempt)
                _ads_logger.warning("Ads API request error: %s, retry in %ds", e, wait)
                time.sleep(wait)
                continue
            raise
    raise AdsApiError(f"Ads API rate limited after {_ADS_RETRY_MAX} retries: {last_err}")


def _ads_download_with_retry(url, *, timeout=30) -> bytes:
    """レポートダウンロード用（バイナリ返却、429/5xxリトライ付き）"""
    last_err = None
    for attempt in range(_ADS_RETRY_MAX):
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as res:
                return res.read()
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429 or e.code >= 500:
                wait = _ADS_RETRY_BASE_WAIT * (2 ** attempt)
                _ads_logger.warning("Report download HTTP %d, retry in %ds", e.code, wait)
                time.sleep(wait)
                continue
            raise AdsApiError(f"Report download HTTP {e.code}") from e
        except Exception as e:
            last_err = e
            if attempt < _ADS_RETRY_MAX - 1:
                wait = _ADS_RETRY_BASE_WAIT * (2 ** attempt)
                time.sleep(wait)
                continue
            raise
    raise AdsApiError(f"Report download failed after {_ADS_RETRY_MAX} retries: {last_err}")


def _ads_post_list(
    endpoint: str,
    media_type: str,
    body_key: str,
    filters: dict | None = None,
    max_results: int = 10000,
) -> list:
    """SP API v3 の POST /list 形式で全件取得（ページネーション対応）
    Content-TypeとAcceptの両方にvendor media typeを使用"""
    headers = _ads_api_headers(content_type=media_type, accept=media_type)
    all_items = []
    next_token = None

    while True:
        # 1ページの上限は500。1000を送ると 400 Bad Request で全部落ちる
        body: dict = {"maxResults": min(max_results - len(all_items), 500)}
        if filters:
            body["stateFilter"] = filters.get("stateFilter", {})
        if next_token:
            body["nextToken"] = next_token

        data = json.dumps(body).encode()
        req = urllib.request.Request(
            f"{ADS_BASE}{endpoint}", data=data, method="POST", headers=headers,
        )
        result = _ads_request_with_retry(req)

        items = result.get(body_key, [])
        all_items.extend(items)

        next_token = result.get("nextToken")
        if not next_token or len(all_items) >= max_results:
            break

    return all_items


def fetch_sp_campaigns() -> list:
    return _ads_post_list(
        "/sp/campaigns/list",
        "application/vnd.spCampaign.v3+json",
        "campaigns",
    )


def fetch_sp_ad_groups() -> list:
    return _ads_post_list(
        "/sp/adGroups/list",
        "application/vnd.spAdGroup.v3+json",
        "adGroups",
    )


def fetch_sp_keywords() -> list:
    return _ads_post_list(
        "/sp/keywords/list",
        "application/vnd.spKeyword.v3+json",
        "keywords",
    )


def fetch_sp_targets() -> list:
    return _ads_post_list(
        "/sp/targets/list",
        "application/vnd.spTargetingClause.v3+json",
        "targetingClauses",
    )


def _fetch_ads_report(
    report_type_id: str,
    group_by: list,
    columns: list,
    days: int = 30,
    start_date: str = None,
    end_date: str = None,
) -> list:
    """Ads Reporting API v3 でレポート取得。失敗時はAdsApiErrorを送出。"""
    import gzip
    from datetime import datetime, timedelta

    if not start_date or not end_date:
        end_date = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d")
        start_date = (datetime.utcnow() - timedelta(days=days)).strftime("%Y-%m-%d")

    headers = _ads_api_headers()
    body = json.dumps({
        "name": f"{report_type_id}_{start_date}_{end_date}",
        "startDate": start_date,
        "endDate": end_date,
        "configuration": {
            "adProduct": "SPONSORED_PRODUCTS",
            "groupBy": group_by,
            "columns": columns,
            "reportTypeId": report_type_id,
            "timeUnit": "SUMMARY",
            "format": "GZIP_JSON",
        },
    }).encode()

    req = urllib.request.Request(
        f"{ADS_BASE}/reporting/reports",
        data=body, method="POST", headers=headers,
    )
    report_resp = _ads_request_with_retry(req)

    report_id = report_resp.get("reportId")
    if not report_id:
        raise AdsApiError(f"Report {report_type_id}: reportId missing in response")

    for _ in range(40):
        time.sleep(3)
        status_req = urllib.request.Request(
            f"{ADS_BASE}/reporting/reports/{report_id}",
            method="GET", headers=headers,
        )
        status_data = _ads_request_with_retry(status_req, timeout=15)
        status = status_data.get("status")
        if status == "COMPLETED":
            report_url = status_data.get("url")
            if not report_url:
                raise AdsApiError(f"Report {report_type_id}: COMPLETED but no download URL")
            raw = _ads_download_with_retry(report_url)
            try:
                return json.loads(gzip.decompress(raw))
            except Exception:
                return json.loads(raw)
        elif status in ("FAILURE", "FAILED"):
            raise AdsApiError(f"Report {report_type_id}: status={status}")

    raise AdsApiError(f"Report {report_type_id}: polling timeout (120s)")


def fetch_campaign_report(
    days: int = 30,
    start_date: str = None,
    end_date: str = None,
    attribution_days: int = 30,
) -> list:
    purchases_col = f"purchases{attribution_days}d"
    sales_col = f"sales{attribution_days}d"
    return _fetch_ads_report(
        "spCampaigns", ["campaign"],
        ["campaignId", "campaignName", "impressions", "clicks", "cost",
         purchases_col, sales_col],
        days, start_date, end_date,
    )


def fetch_targeting_report(
    days: int = 30,
    start_date: str = None,
    end_date: str = None,
    attribution_days: int = 30,
) -> list:
    purchases_col = f"purchases{attribution_days}d"
    sales_col = f"sales{attribution_days}d"
    return _fetch_ads_report(
        "spTargeting", ["targeting"],
        ["campaignId", "adGroupId", "targeting", "keyword", "keywordType",
         "impressions", "clicks", "cost", purchases_col, sales_col],
        days, start_date, end_date,
    )


def fetch_search_term_report(
    days: int = 30,
    start_date: str = None,
    end_date: str = None,
    attribution_days: int = 30,
) -> list:
    purchases_col = f"purchases{attribution_days}d"
    sales_col = f"sales{attribution_days}d"
    return _fetch_ads_report(
        "spSearchTerm", ["searchTerm"],
        ["campaignId", "adGroupId", "searchTerm", "matchType", "keyword",
         "impressions", "clicks", "cost", purchases_col, sales_col],
        days, start_date, end_date,
    )


def parse_campaign_name(name: str) -> tuple:
    for prefix in ("A_", "P_", "G_", "E_"):
        if name.startswith(prefix):
            rest = name[len(prefix):]
            asin = rest.split("_")[0].split(" ")[0] if rest else None
            if asin and len(asin) >= 10:
                return (prefix, asin)
            return (prefix, None)
    return ("other", None)


# ---------- 競合リサーチシート用（1ASINぶんをまとめて取る） ----------
#
# リサーチシートは配布版のころ、手元の中継サーバー(127.0.0.1:8765)を経由して
# SP-APIを叩いていた。中継を入れた人しか使えず、実際には誰も動かしていなかった
# ため、寸法・重量・手数料が空のままになっていた。
# SP-APIは正規のAPIでサーバーから叩けるので、ここに寄せる。

_RESEARCH_MP = "A1VC38T7YXB528"

# 仕様欄に出す属性。多すぎると読めないので、判断に使うものだけ拾う
_SPEC_KEYS = [
    ("brand", "ブランド"), ("material", "素材"), ("color", "カラー"),
    ("size", "サイズ"), ("style", "スタイル"), ("model_number", "型番"),
    ("item_type_name", "種類"), ("number_of_items", "入数"),
]


def _cm(value, unit) -> Optional[float]:
    """SP-APIの寸法をcmに直す。単位はinches/centimeters等で返ってくる。"""
    v = _positive_float(value)
    if v is None:
        return None
    u = (unit or "").lower()
    if u.startswith("inch"):
        return round(v * 2.54, 1)
    if u.startswith("milli"):
        return round(v / 10, 1)
    if u.startswith("meter"):
        return round(v * 100, 1)
    return round(v, 1)


def _kg(value, unit) -> Optional[float]:
    v = _positive_float(value)
    if v is None:
        return None
    u = (unit or "").lower()
    if u.startswith("pound") or u == "lb":
        return round(v * 0.4536, 3)
    if u.startswith("ounce") or u == "oz":
        return round(v * 0.02835, 3)
    if u.startswith("gram") and not u.startswith("kilo"):
        return round(v / 1000, 3)
    return round(v, 3)


def fetch_package_dims(asin: str) -> dict:
    """ASINの梱包後の重さ・サイズ（1販売単位）をカタログから取る。

    仕入管理で送料を重さで配るのに使う。package（梱包後）を優先し、
    無ければ item（商品そのもの）。取れなかった項目は None。
    """
    asin = (asin or "").strip().upper()
    if not asin:
        return {"ok": False, "error": "ASINがありません"}
    params = urllib.parse.urlencode({"marketplaceIds": _RESEARCH_MP,
                                     "includedData": "dimensions"})
    data = _call_sp_api(f"/catalog/2022-04-01/items/{asin}?{params}")
    for dim in data.get("dimensions", []):
        if dim.get("marketplaceId") != _RESEARCH_MP:
            continue
        for which in ("package", "item"):
            box = dim.get(which) or {}
            if not box:
                continue
            sides = [_cm((box.get(k) or {}).get("value"), (box.get(k) or {}).get("unit"))
                     for k in ("length", "width", "height")]
            w = _kg((box.get("weight") or {}).get("value"), (box.get("weight") or {}).get("unit"))
            if w or all(sides):
                s = sorted([x for x in sides if x], reverse=True)
                return {"ok": True, "source": which, "weight_kg": w,
                        "l": s[0] if len(s) > 0 else None,
                        "w": s[1] if len(s) > 1 else None,
                        "h": s[2] if len(s) > 2 else None}
    return {"ok": False, "error": "重さ・サイズがAmazonに登録されていません"}


def _image_data_url(url: str) -> Optional[str]:
    """画像を取ってきてdata URLにする。

    URLをそのまま返すと、シート側が縮小のためcanvasに描いた時点で
    別サイトの画像として扱われ、取り出せなくなることがある。
    こちらで取ってしまえばその問題が起きない。
    """
    if not url:
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as res:
            raw = res.read()
            mime = res.headers.get("Content-Type", "image/jpeg").split(";")[0]
        import base64
        return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")
    except Exception:
        return None


def fetch_research_asin(asin: str, price: Optional[float] = None) -> dict:
    """リサーチシートの1行ぶん。商品名・寸法・重量・手数料・画像・仕様。

    どれか取れなくても他は返す（1項目のために全部が空になるのを避ける）。
    取れなかったものは notes に理由を入れて画面に出す。
    """
    asin = (asin or "").strip().upper()
    if not asin:
        return {"ok": False, "error": "ASINがありません"}

    fields: Dict[str, object] = {}
    notes: List[str] = []
    image_url = None
    spec_lines: List[str] = []
    rank = None

    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": _RESEARCH_MP,
            "includedData": "attributes,dimensions,images,summaries,salesRanks",
        })
        data = _call_sp_api(f"/catalog/2022-04-01/items/{asin}?{params}")
    except Exception as e:
        return {"ok": False, "error": f"商品情報を取得できませんでした（{type(e).__name__}）"}

    for s in data.get("summaries", []):
        if s.get("marketplaceId") != _RESEARCH_MP:
            continue
        if s.get("itemName"):
            fields["competitor"] = s["itemName"]
        break

    for img_set in data.get("images", []):
        for img in img_set.get("images", []):
            if img.get("variant") == "MAIN":
                image_url = img.get("link")
                break
        if image_url:
            break

    # 寸法。package（梱包後）を優先する。送料も手数料も箱の大きさで決まるため
    for dim in data.get("dimensions", []):
        if dim.get("marketplaceId") != _RESEARCH_MP:
            continue
        box = dim.get("package") or dim.get("item") or {}
        sides = []
        for key in ("length", "width", "height"):
            v = _cm((box.get(key) or {}).get("value"), (box.get(key) or {}).get("unit"))
            if v:
                sides.append(v)
        if len(sides) == 3:
            sides.sort(reverse=True)          # 長辺・中辺・短辺の順
            fields["lenA"], fields["lenB"], fields["lenC"] = sides
        w = _kg((box.get("weight") or {}).get("value"), (box.get("weight") or {}).get("unit"))
        if w:
            fields["weight"] = w
        break
    if "lenA" not in fields:
        notes.append("寸法はAmazonに登録がありませんでした")
    if "weight" not in fields:
        notes.append("重量はAmazonに登録がありませんでした")

    for ranks in data.get("salesRanks", []):
        for r in (ranks.get("displayGroupRanks") or []) + (ranks.get("classificationRanks") or []):
            if r.get("rank"):
                rank = r["rank"]
                break
        if rank:
            break

    attrs = data.get("attributes") or {}
    for key, label in _SPEC_KEYS:
        vals = attrs.get(key)
        if not isinstance(vals, list) or not vals:
            continue
        v = vals[0]
        text = v.get("value") if isinstance(v, dict) else v
        if text not in (None, ""):
            spec_lines.append(f"{label}: {text}")
    for bullet in (attrs.get("bullet_point") or [])[:5]:
        text = bullet.get("value") if isinstance(bullet, dict) else bullet
        if text:
            spec_lines.append(f"・{text}")

    # 手数料は売価が決まっていないと出せない（金額に対して計算されるため）
    if price:
        try:
            fee = _fetch_fba_fee(_RESEARCH_MP, asin, float(price), "asin")
            if fee is not None:
                fields["fee"] = round(fee)
                fields["fulfill"] = "FBA"
        except Exception:
            notes.append("手数料を取得できませんでした")
    else:
        notes.append("売価を入れると手数料も取り込みます")

    return {
        "ok": True,
        "fields": fields,
        "image": _image_data_url(image_url),
        "spec": "\n".join(spec_lines) or None,
        "rank": rank,
        "notes": notes,
    }


# ---------- 出品カテゴリ（商品タイプ） ----------
#
# Amazonは商品タイプごとに必須項目が違い、数百種類ある。決め打ちはできないので
# Amazonから定義を取ってきて画面に出す。競合ASINが分かっていれば、その商品タイプを
# そのまま使うのが確実（同じ棚に並べたいのだから、競合と同じ型でよい）。


def _seller_id() -> str:
    sid = getattr(settings, "SP_API_SELLER_ID", None)
    if not sid:
        raise RuntimeError("SP_API_SELLER_ID が未設定です。Renderの環境変数に設定してください")
    return sid


def fetch_product_type(asin: str) -> dict:
    """競合ASINの商品タイプを調べる。"""
    asin = (asin or "").strip().upper()
    if not asin:
        return {"ok": False, "error": "ASINがありません"}
    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": _RESEARCH_MP,
            "includedData": "productTypes,summaries",
        })
        data = _call_sp_api(f"/catalog/2022-04-01/items/{asin}?{params}")
    except urllib.error.HTTPError as e:
        # 何が起きたか分からないと直せない。応答の中身も返す
        body = ""
        try:
            body = e.read().decode()[:400]
        except Exception:
            pass
        hint = ""
        if e.code == 403:
            hint = "アプリのロールに Product Listing が入っているか確認してください"
        elif e.code == 404:
            hint = "そのASINが日本のカタログに無いようです"
        return {"ok": False, "error": f"HTTP {e.code}: {body}", "ヒント": hint}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}

    ptype = None
    for p in data.get("productTypes", []):
        if p.get("marketplaceId") == _RESEARCH_MP and p.get("productType"):
            ptype = p["productType"]
            break
    name = None
    for s in data.get("summaries", []):
        if s.get("marketplaceId") == _RESEARCH_MP:
            name = s.get("itemName")
            break
    if not ptype:
        return {"ok": False, "error": "この商品には商品タイプが登録されていません"}
    return {"ok": True, "product_type": ptype, "asin": asin, "item_name": name}


# 出品原稿から自動で埋まる項目。画面で聞き直さないよう、ここで持っておく
_FILLED_BY_TOOL = {
    "item_name", "brand", "bullet_point", "product_description", "title_differentiation",
    "externally_assigned_product_identifier", "merchant_suggested_asin",
    "list_price", "purchasable_offer", "fulfillment_availability",
    "condition_type", "main_product_image_locator", "other_product_image_locator",
    "item_package_dimensions", "item_package_weight", "supplier_declared_dg_hz_regulation",
}


def fetch_raw_property(product_type: str, name: str) -> dict:
    """1つの項目の定義を、Amazonが返したまま返す。

    unit_count のように value だけでなく type（単位）も要る項目があり、
    どんな形で送ればよいかは定義を見ないと分からない。
    画面で「足りない」と言われたときに、中身を確かめるために使う。
    """
    pt = (product_type or "").strip().upper()
    if not pt:
        return {"ok": False, "error": "商品タイプがありません"}
    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": _RESEARCH_MP,
            "sellerId": _seller_id(),
            "productType": pt,
            "requirements": "LISTING",
            "locale": "ja_JP",
        })
        meta = _call_sp_api(f"/definitions/2020-09-01/productTypes/{pt}?{params}")
        url = (meta.get("schema") or {}).get("link", {}).get("resource")
        if not url:
            return {"ok": False, "error": "定義の場所が返ってきませんでした"}
        with urllib.request.urlopen(urllib.request.Request(url), timeout=30) as res:
            schema = json.loads(res.read())
    except Exception as e:
        return {"ok": False, "error": f"定義を読めませんでした（{type(e).__name__}: {e}）"[:300]}

    props = schema.get("properties") or {}
    if name:
        p = props.get(name)
        if p is None:
            near = [k for k in props if name.lower() in k.lower()][:20]
            return {"ok": False, "error": f"{name} は定義にありません",
                    "near": near}
        return {"ok": True, "product_type": pt, "name": name, "schema": p}
    return {"ok": True, "product_type": pt, "names": sorted(props.keys())}


# 商品タイプごとの項目名。定義は重いので1回引いたら覚えておく
_PT_NAMES_CACHE = {}


def find_attr_name(product_type: str, *keywords) -> str:
    """商品タイプの定義から、名前にその語を含む項目を1つ探す。

    同じ欄でも商品タイプによって項目名が違うことがあるので、
    名前を決め打ちにすると送ったつもりで入らない。定義から探す。

    語は複数渡せる。前のものから順に探し、最初に見つかったものを返す。
    「商品のハイライト」は BABY_PRODUCT では title_differentiation という
    名前で、highlight という語をどこにも含まない。1語だけで探していたため
    何も見つからず、ハイライトを黙って送っていなかった。
    見つからなければ空を返す。
    """
    pt = (product_type or "").strip().upper()
    if not pt:
        return ""
    if pt not in _PT_NAMES_CACHE:
        got = fetch_raw_property(pt, "")
        _PT_NAMES_CACHE[pt] = got.get("names") or [] if got.get("ok") else []
    names = _PT_NAMES_CACHE[pt]
    for kw in keywords:
        k = (kw or "").strip().lower()
        if not k:
            continue
        hit = [n for n in names if k in n.lower()]
        if hit:
            # 短いほうが素直な名前（product_highlight < product_highlight_type）
            return sorted(hit, key=len)[0]
    return ""


# 型が合わず送れない値の印。送ると400で全件返されるので落とす
class _Drop:
    def __repr__(self):
        return "DROP"


DROP = _Drop()


# 商品タイプごとの生の定義。入れ子の項目の形を知るのに要る
_PT_SCHEMA_CACHE = {}


def _raw_schema(product_type: str) -> dict:
    pt = (product_type or "").strip().upper()
    if not pt:
        return {}
    if pt in _PT_SCHEMA_CACHE:
        return _PT_SCHEMA_CACHE[pt]
    out = {}
    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": _RESEARCH_MP, "sellerId": _seller_id(),
            "productType": pt, "requirements": "LISTING", "locale": "ja_JP",
        })
        meta = _call_sp_api(f"/definitions/2020-09-01/productTypes/{pt}?{params}")
        url = (meta.get("schema") or {}).get("link", {}).get("resource")
        if url:
            with urllib.request.urlopen(urllib.request.Request(url), timeout=30) as r:
                out = json.loads(r.read())
    except Exception:
        out = {}
    _PT_SCHEMA_CACHE[pt] = out
    return out


def attr_sub_shape(product_type: str, parent: str) -> dict:
    """入れ子の項目の、枝ごとの形。{枝名: その枝の定義}。

    shaft や footwear_size は枝を持ち、枝の中がさらに
    {value, unit} だったり数値だったりする。文字列で送ると
    検証にも進まず 400（payload invalid）で返される。
    """
    props = (_raw_schema(product_type).get("properties") or {}).get(parent) or {}
    return ((props.get("items") or {}).get("properties") or {})


def shape_sub_value(spec: dict, v):
    """枝1つぶんの値を、定義に合わせた形にする。"""
    if not isinstance(spec, dict):
        return v
    t = spec.get("type")
    if t in ("number", "integer"):
        try:
            f = float(re.sub(r"\s*(cm|センチ)$", "", str(v).replace(",", "").strip(), flags=re.I))
            return int(f) if t == "integer" or f == int(f) else f
        except (TypeError, ValueError):
            # 数値の項目に「フリー」のような文字を入れると、検証にも
            # 進まず 400（payload invalid）で全件返される。理由が
            # 分からず詰まるので、送らずに落とす。すると
            # 「必須なのに入っていません」という読めるエラーになる
            return DROP
    if t == "object":
        inner = spec.get("properties") or {}
        if "value" in inner:
            iv = shape_sub_value(inner.get("value") or {}, v)
            if iv is DROP:
                return DROP
            one = {"value": iv}
            # 単位が必須なら、選べる値の先頭を入れておく
            need = [k for k in (spec.get("required") or []) if k != "value"]
            for k in need:
                en = (inner.get(k) or {}).get("enum") or []
                if en:
                    # 長さはどの画面でもcmで入れている。先頭がcmとは限らない
                    one[k] = "centimeters" if "centimeters" in en else en[0]
            if "language_tag" in inner:
                one["language_tag"] = "ja_JP"
            return one
    return v


def attr_value_spec(product_type: str, name: str) -> dict:
    """ふつうの項目の value の定義。数値かどうかを見るのに使う。"""
    props = (_raw_schema(product_type).get("properties") or {}).get(name) or {}
    return ((props.get("items") or {}).get("properties") or {}).get("value") or {}


def shape_top_value(product_type: str, name: str, v):
    """value に入れる値を、定義の型に合わせる。

    数値の項目へ文字列の "1" を送ると、検証にも進まず
    400（The provided payload is invalid）で返される。
    画面の入力は全部文字列なので、ここで直す。
    """
    if not product_type or isinstance(v, bool):
        return v
    return shape_sub_value(attr_value_spec(product_type, name), v)


def search_product_types(keywords: str) -> dict:
    """言葉から商品タイプを探す。

    競合ASINから引いた商品タイプが実態と合わないことがある
    （シューズカバーが PHONE_ACCESSORY になっていた）。
    そのとき正しい名前を調べる手立てが無く、直しようがなかった。
    """
    kw = (keywords or "").strip()
    try:
        q = {"marketplaceIds": _RESEARCH_MP, "locale": "ja_JP"}
        # 言葉を入れなければ全部返す。言葉での検索は取りこぼすことがあり
        # （「シューズカバー」で靴しか出ない）、一覧から選べる道も要る
        if kw:
            q["keywords"] = kw
        params = urllib.parse.urlencode(q)
        d = _call_sp_api(f"/definitions/2020-09-01/productTypes?{params}")
    except Exception as e:
        return {"ok": False,
                "error": f"探せませんでした（{type(e).__name__}: {str(e)[:200]}）"}
    items = []
    for p in d.get("productTypes") or []:
        name = (p.get("name") or "").strip()
        if not name:
            continue
        items.append({"name": name,
                      "label": (p.get("displayName") or "").strip()})
    items.sort(key=lambda x: x["name"])
    return {"ok": True, "keywords": kw, "count": len(items), "items": items}


# 商品タイプの日本語名。英語の名前（SKIN_CLEANING_WIPE など）だけでは
# 何のことか分からないので、画面に添える
_PT_LABEL_CACHE = {}


def product_type_label(product_type: str) -> str:
    pt = (product_type or "").strip().upper()
    if not pt:
        return ""
    if pt in _PT_LABEL_CACHE:
        return _PT_LABEL_CACHE[pt]
    label = ""
    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": _RESEARCH_MP, "sellerId": _seller_id(),
            "productType": pt, "requirements": "LISTING", "locale": "ja_JP",
        })
        meta = _call_sp_api(f"/definitions/2020-09-01/productTypes/{pt}?{params}")
        label = (meta.get("displayName") or "").strip()
    except Exception:
        label = ""
    _PT_LABEL_CACHE[pt] = label
    return label


def suggest_product_types(item_name: str) -> dict:
    """商品名から、合いそうな商品タイプをAmazonに推薦してもらう。

    競合ASINの商品タイプは、競合がAmazon上で違う分類に入っていると
    そのままずれる（おしりふきウォーマーが SKIN_CLEANING_WIPE、
    シューズカバーが PHONE_ACCESSORY など）。自分の商品名から出した
    候補と並べて、選べるようにする。並びはAmazonが返した順（合いそうな順）。
    """
    name = (item_name or "").strip()
    if not name:
        return {"ok": False, "error": "商品名がありません", "items": []}
    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": _RESEARCH_MP,
            "itemName": name[:200],
            "locale": "ja_JP",
            "searchLocale": "ja_JP",
        })
        d = _call_sp_api(f"/definitions/2020-09-01/productTypes?{params}")
    except Exception as e:
        return {"ok": False, "items": [],
                "error": f"候補を出せませんでした（{type(e).__name__}: {str(e)[:200]}）"}
    items = []
    for p in d.get("productTypes") or []:
        n = (p.get("name") or "").strip()
        if n and n not in [x["name"] for x in items]:
            items.append({"name": n, "label": (p.get("displayName") or "").strip()})
    return {"ok": True, "items": items}


def fetch_product_type_schema(product_type: str) -> dict:
    """その商品タイプの必須項目を、画面に出せる形にして返す。

    Amazonが返す定義はJSON Schemaそのもので、そのままでは読めない。
    必須のものだけを拾い、日本語の表示名と入力の種類を添える。
    """
    pt = (product_type or "").strip().upper()
    if not pt:
        return {"ok": False, "error": "商品タイプがありません"}
    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": _RESEARCH_MP,
            "sellerId": _seller_id(),
            "productType": pt,
            "requirements": "LISTING",
            "locale": "ja_JP",
        })
        meta = _call_sp_api(f"/definitions/2020-09-01/productTypes/{pt}?{params}")
    except Exception as e:
        return {"ok": False, "error": f"商品タイプの定義を取得できませんでした（{type(e).__name__}）"}

    url = (meta.get("schema") or {}).get("link", {}).get("resource")
    if not url:
        return {"ok": False, "error": "定義の場所が返ってきませんでした"}
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=30) as res:
            schema = json.loads(res.read())
    except Exception as e:
        return {"ok": False, "error": f"定義を読めませんでした（{type(e).__name__}）"}

    props = schema.get("properties") or {}
    # 最上位の required はごく少ない。実際に必須になるものは、
    # 条件付き（allOf/anyOf/oneOf の中の required）に散らばっている。
    # セラーセントラルの入力欄と揃えるため、そこまで拾う。
    required = list(schema.get("required") or [])

    def dig(node):
        if isinstance(node, dict):
            for k in ("required",):
                v = node.get(k)
                if isinstance(v, list):
                    for x in v:
                        if isinstance(x, str) and x not in required:
                            required.append(x)
            for k in ("allOf", "anyOf", "oneOf", "then", "else", "if"):
                v = node.get(k)
                if isinstance(v, list):
                    for x in v:
                        dig(x)
                elif isinstance(v, dict):
                    dig(v)
        elif isinstance(node, list):
            for x in node:
                dig(x)

    dig(schema)
    # 定義に無い名前は出しても入れられないので落とす
    required = [k for k in required if k in props]
    fields = []
    for key in required:
        if key in _FILLED_BY_TOOL:
            continue
        p = props.get(key) or {}
        items = (p.get("items") or {})
        inner = (items.get("properties") or {}).get("value") or {}
        # 選択肢は value.enum に直接あることも、value.anyOf の中の
        # 「enum を持つほう」に入っていることもある（自由入力も許す項目）。
        # 後者を見ていなかったため、素材や対象のお客様が
        # 「プルダウンから選択」と書いてあるのに欄がただの入力になっていた。
        def pick_enum(node):
            if not isinstance(node, dict):
                return None, []
            if node.get("enum"):
                return node["enum"], node.get("enumNames") or []
            for br in (node.get("anyOf") or node.get("oneOf") or []):
                if isinstance(br, dict) and br.get("enum"):
                    return br["enum"], br.get("enumNames") or []
            return None, []

        def mk(name, title, desc, node):
            e, nm = pick_enum(node)
            ch = []
            for i, v in enumerate((e or [])[:200]):
                ch.append({"value": v,
                           "label": (nm[i] if i < len(nm) else None) or str(v)})
            return {"name": name, "label": title or name,
                    "description": desc or "",
                    "type": "select" if e else "text", "choices": ch}

        # 入れ子の項目（shaft・closure・footwear_size など）は
        # items.properties.value を持たず、height・type・size_system
        # といった枝を持つ。これを1つの箱として出していたので、
        # {"value": …} の形で送ってしまい「商品タイプに属さない」と
        # 無視され、枝のほうは「必須なのに入っていない」と言われていた。
        # 枝ごとに欄を出し、attr.sub という名前で持つ
        sub = {k: v for k, v in (items.get("properties") or {}).items()
               if k not in ("marketplace_id", "language_tag")}
        # 枝が1つだけの項目（closure の type など）も入れ子なので展開する。
        # 2つ以上に限っていたため closure が1つの箱のままで、
        # 「留め具の種類が必須」と言われ続けていた
        if not inner and sub:
            need = [k for k in (items.get("required") or []) if k in sub] or list(sub)
            for sk in need:
                sp = sub.get(sk) or {}
                fields.append(mk(
                    f"{key}.{sk}",
                    f"{p.get('title') or key}：{sp.get('title') or sk}",
                    sp.get("description") or "", sp))
            continue
        enum, names = pick_enum(inner)
        if not enum:
            enum, names = pick_enum(items)
        if not enum:
            enum, names = pick_enum(p)
        choices = []
        for i, v in enumerate((enum or [])[:200]):
            label = names[i] if i < len(names) else None
            choices.append({"value": v, "label": label or str(v)})
        fields.append({
            "name": key,
            "label": p.get("title") or key,
            "description": p.get("description") or "",
            "type": "select" if enum else "text",
            "choices": choices,
        })
    # 呼び出し側が fields で読んでいるので、同じものを両方の名前で返す
    return {"ok": True, "product_type": pt,
            "display_name": meta.get("displayName") or pt,
            "fields": fields,
            "required_fields": fields,
            "auto_filled": sorted(set(k for k in required if k in _FILLED_BY_TOOL)),
            "all_names": sorted(props.keys()),
            # 日本語の表示名 → 項目名。Amazonの指摘が
            # 「'商品の入数' は必須ですが…」と表示名だけで来ることがあり、
            # 属性名が付いていないと何を聞かれたのか分からなくなる
            "titles": {(p.get("title") or k): k
                       for k, p in props.items() if isinstance(p, dict)},
            "all_count": len(props)}


# ---------- 出品（Listings Items API） ----------

def build_listing_attributes(draft: dict, product_type: str,
                             extra: dict = None) -> dict:
    """出品に送る attributes を組み立てる。

    Amazonは項目ごとに [{"value": ..., "marketplace_id": ...}] の形を取る。
    素の値を渡すと400になるので、ここで包む。

    ドラフトから埋まるもの（商品名・説明・ブランド・JAN・価格・画像）と、
    商品タイプごとの必須項目（原産国など extra）を混ぜる。
    """
    mp = _RESEARCH_MP

    def one(value, **kw):
        return [{"value": value, "marketplace_id": mp, **kw}]

    a = {}
    a["item_name"] = one(draft.get("rakuten_title") or "")
    if draft.get("brand_name"):
        a["brand"] = one(draft["brand_name"])
    if draft.get("description_pc"):
        # Amazonの商品説明にHTMLタグは使えない。楽天用の表を落とす
        a["product_description"] = one(_strip_html(draft["description_pc"]))

    # 要点（箇条書き）。5個まで
    bullets = draft.get("amazon_bullets") or []
    if bullets:
        a["bullet_point"] = [{"value": b, "marketplace_id": mp}
                             for b in bullets[:5] if str(b).strip()]

    # JANコード。新規出品にはこれが要る
    if draft.get("amazon_jan"):
        a["externally_assigned_product_identifier"] = one(
            draft["amazon_jan"], type="ean")

    # 価格と在庫。在庫は0で作り、実在庫は既存の在庫連携が入れる
    price = draft.get("price")
    if price:
        a["purchasable_offer"] = [{
            "marketplace_id": mp, "currency": "JPY",
            "our_price": [{"schedule": [{"value_with_tax": int(price)}]}],
        }]
    a["fulfillment_availability"] = [{
        "fulfillment_channel_code": "DEFAULT", "quantity": 0,
    }]
    a["condition_type"] = one("new_new")

    # 画像。R-Cabinetに上げたものは楽天用なので使わない。
    # Amazonは公開URLを渡す必要があり、別に用意する
    imgs = [u for u in (draft.get("amazon_image_urls") or []) if u]
    if imgs:
        a["main_product_image_locator"] = [
            {"marketplace_id": mp, "media_location": imgs[0]}]
        if len(imgs) > 1:
            a["other_product_image_locator"] = [
                {"marketplace_id": mp, "media_location": u} for u in imgs[1:9]]

    # 商品タイプごとの必須項目。画面で入れてもらったもの
    for k, v in (extra or {}).items():
        if v is None or str(v).strip() == "":
            continue
        a[k] = one(v)

    return a


def _strip_html(text: str) -> str:
    """HTMLを落として素の文にする。Amazonの説明文にタグは使えない。"""
    import re as _re
    t = _re.sub(r"<br\s*/?>", "\n", text or "", flags=_re.I)
    t = _re.sub(r"</(tr|table|p|div)>", "\n", t, flags=_re.I)
    t = _re.sub(r"<[^>]+>", "", t)
    t = _re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()[:2000]


def fetch_listing(sku: str) -> dict:
    """出したあとのSKUを、Amazonから読み戻す。

    送って終わりにすると、登録はできたのに親子が繋がっていない・
    画像が入っていない、といった崩れに気づけない。実際にどうなったかは
    Amazon側を見るしかないので、出したあとに突き合わせるために使う。

    summaries … ASIN・商品名・状態
    attributes … 実際に入っている値（親子の紐づき・画像・バリエーション）
    issues    … Amazonが見つけた問題
    """
    token = _get_access_token()
    params = urllib.parse.urlencode({
        "marketplaceIds": _RESEARCH_MP,
        "includedData": "summaries,attributes,issues,relationships",
        "issueLocale": "ja_JP",
    })
    url = (f"https://sellingpartnerapi-fe.amazon.com/listings/2021-08-01/items/"
           f"{_seller_id()}/{urllib.parse.quote(sku)}?{params}")
    req = urllib.request.Request(url, headers={"x-amz-access-token": token})
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            d = json.loads(res.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"ok": False, "found": False, "error": "Amazonにまだありません"}
        body = ""
        try:
            body = e.read().decode()[:300]
        except Exception:
            pass
        return {"ok": False, "found": False,
                "error": f"読み戻せませんでした（HTTP {e.code}）{body}"}
    except Exception as e:
        return {"ok": False, "found": False,
                "error": f"読み戻せませんでした（{type(e).__name__}）"}

    s = (d.get("summaries") or [{}])[0]
    attrs = d.get("attributes") or {}

    def first(name, key="value"):
        v = attrs.get(name)
        if isinstance(v, list) and v:
            x = v[0]
            return x.get(key) if isinstance(x, dict) else x
        return None

    # 画像。main と PT01〜PT08 のうち、実際に入っているものを数える
    img_keys = ["main_product_image_locator"] + [
        f"other_product_image_locator_{i}" for i in range(1, 9)]
    images = [k for k in img_keys if attrs.get(k)]
    # 画像の実物のURL。A+を作るときの元画像として使う
    image_urls = []
    for k in img_keys:
        v = attrs.get(k)
        if isinstance(v, list) and v and isinstance(v[0], dict):
            u = v[0].get("media_location")
            if u:
                image_urls.append({"slot": k, "url": u})

    # 親子の紐づき。子には親SKUとテーマが入る
    rel = (d.get("relationships") or [{}])[0].get("relationships") or []
    parent = None
    theme = None
    for r in rel:
        if not isinstance(r, dict):
            continue
        if r.get("parentSkus"):
            parent = (r.get("parentSkus") or [None])[0]
        theme = r.get("variationTheme") or theme
    # 属性側の親SKUは「こちらが送った値」であって、Amazonが実際に
    # 親子として組んだ証拠ではない。混ぜて見ていたため、送り直すだけで
    # 「紐づいている」と出てしまい、組めていないことに気づけなかった。
    # 送った値は別に返し、判定には使わない
    requested_parent = first("child_parent_sku_relationship", "parent_sku")

    # 値段。入っていないと在庫管理で「出品情報がありません」になり、
    # ASINが出ていても売れる状態にならない。枚数と同じで、
    # 実際に入ったかどうかは読み戻さないと分からない
    price = None
    try:
        offer = (attrs.get("purchasable_offer") or [{}])[0]
        price = ((offer.get("our_price") or [{}])[0]
                 .get("schedule") or [{}])[0].get("value_with_tax")
    except Exception:
        price = None
    if not theme:
        theme = first("variation_theme", "name")

    # 出荷方法。画面でFBAにしていてもFBMで出ていたことがあるので、
    # 実際にどちらで入ったかを見る
    channel = None
    fa = attrs.get("fulfillment_availability")
    if isinstance(fa, list) and fa and isinstance(fa[0], dict):
        channel = fa[0].get("fulfillment_channel_code")

    # 法令遵守まわり。在庫管理で「出品情報がありません」と出るとき、
    # 電池の申告が入っていないことがある（Amazonのエラー 90220）。
    # 送っているつもりでも入っていないことがあるので、読み戻して確かめる
    batteries = first("batteries_required")

    # ブラウズノード。空だとAmazonの中でカテゴリに並ばない
    browse = first("recommended_browse_nodes")

    return {
        "ok": True, "found": True, "sku": sku,
        "asin": s.get("asin"), "fnsku": s.get("fnSku"),
        "fulfillment_channel": channel,
        "batteries_required": batteries,
        "browse_node": browse,
        "item_name": s.get("itemName"),
        "product_type": s.get("productType"),
        "status": s.get("status") or [],
        "parent_sku": parent,                     # Amazonが組んだ親
        "requested_parent_sku": requested_parent,  # こちらが送った親
        "variation_theme": theme,
        "color": first("color"),
        "price": price,
        "image_count": len(images),
        "image_keys": images,
        "image_urls": image_urls,
        "issues": [{"message": i.get("message"), "severity": i.get("severity")}
                   for i in (d.get("issues") or []) if isinstance(i, dict)],
        # Amazonの返事そのまま。ここで拾っていない項目（ポイントなど）を
        # 読みたいときに使う。入れていなかったので、呼び出し側が
        # cur["raw"] を見ても常に空で、ポイントが全部0に見えていた
        "raw": d,
    }


def submit_listing(sku: str, product_type: str, attributes: dict,
                   issue_locale: str = "ja_JP", validate_only: bool = False) -> dict:
    """1商品をAmazonへ出品する。

    PUTなので、同じSKUへもう一度送ると差し替えになる。新規も更新も
    同じ呼び方でよい。

    validate_only=True なら実際には出品せず、Amazonに中身だけ見てもらう。
    何が足りないかを先に知るために使う（カテゴリごとの必須項目は
    数が多く、先に網羅できないため）。

    戻り値には Amazon が返した問題点（issues）をそのまま入れる。
    何が足りないかは、それを見ないと分からない。
    """
    token = _get_access_token()
    q = {
        "marketplaceIds": _RESEARCH_MP,
        "issueLocale": issue_locale,
    }
    if validate_only:
        q["mode"] = "VALIDATION_PREVIEW"
    params = urllib.parse.urlencode(q)
    url = (f"https://sellingpartnerapi-fe.amazon.com/listings/2021-08-01/items/"
           f"{_seller_id()}/{urllib.parse.quote(sku)}?{params}")
    body = json.dumps({
        "productType": product_type,
        "requirements": "LISTING",
        "attributes": attributes,
    }, ensure_ascii=False).encode()

    req = urllib.request.Request(url, data=body, method="PUT", headers={
        "x-amz-access-token": token,
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            r = json.loads(res.read())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode()[:800]
        except Exception:
            pass
        return {"ok": False, "status": e.code, "error": detail}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}

    # ACCEPTED でも issues に警告が入ることがある。そのまま返す
    issues = r.get("issues") or []
    fatal = [i for i in issues if i.get("severity") == "ERROR"]
    # 本番の送信は ACCEPTED、検証(VALIDATION_PREVIEW)は VALID が返る。
    # VALIDを失敗扱いにしていたため、検証に通っているのに画面へ
    # 「VALID」と出て、出品できたのかどうか分からなかった
    return {"ok": r.get("status") in ("ACCEPTED", "VALID") and not fatal,
            "status": r.get("status"), "sku": r.get("sku"),
            "issues": issues}


def patch_listing_title(sku: str, title: str, validate_only: bool = False) -> dict:
    """出品中の商品名だけを差し替える。

    PUT（put_listing）は中身をまるごと差し替えるので、1項目だけ直したい
    ときに使うと、送らなかった項目が消える。PATCH なら名前だけを触れる。
    商品タイプはAmazonから読んだものをそのまま使う（取り違えると弾かれる）。
    """
    cur = fetch_listing(sku)
    if not cur.get("found"):
        return {"ok": False, "error": cur.get("error") or "Amazonにありません"}
    ptype = cur.get("product_type") or (cur.get("raw") or {}).get("productType")
    if not ptype:
        return {"ok": False, "error": "商品タイプが読めませんでした"}

    token = _get_access_token()
    q = {"marketplaceIds": _RESEARCH_MP, "issueLocale": "ja_JP"}
    if validate_only:
        q["mode"] = "VALIDATION_PREVIEW"
    url = (f"https://sellingpartnerapi-fe.amazon.com/listings/2021-08-01/items/"
           f"{_seller_id()}/{urllib.parse.quote(sku)}?"
           + urllib.parse.urlencode(q))
    body = json.dumps({
        "productType": ptype,
        "patches": [{
            "op": "replace",
            "path": "/attributes/item_name",
            "value": [{"value": title, "language_tag": "ja_JP",
                       "marketplace_id": _RESEARCH_MP}],
        }],
    }, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=body, method="PATCH", headers={
        "x-amz-access-token": token,
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            r = json.loads(res.read())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode()[:800]
        except Exception:
            pass
        return {"ok": False, "status": e.code, "error": detail}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}

    issues = r.get("issues") or []
    fatal = [i for i in issues if i.get("severity") == "ERROR"]
    return {"ok": r.get("status") in ("ACCEPTED", "VALID") and not fatal,
            "status": r.get("status"), "product_type": ptype,
            "before": cur.get("item_name"), "after": title,
            "issues": issues}


def patch_listing_images(sku: str, urls: dict, clear: bool = False) -> dict:
    """出品中の画像だけを差し替える。urls は {枠: URL}（0=メイン、1〜8=サブ）。

    clear=True なら、urls に無いサブの枠に残っている古い画像を外す
    （枚数が減ったとき、前の画像が後ろに残ってしまうため）。
    """
    cur = fetch_listing(sku)
    if not cur.get("found"):
        return {"ok": False, "error": cur.get("error") or "Amazonにありません"}
    raw = cur.get("raw") or {}
    ptype = cur.get("product_type") or raw.get("productType")
    if not ptype:
        return {"ok": False, "error": "商品タイプが読めませんでした"}

    def name(n):
        return "main_product_image_locator" if n == 0 else f"other_product_image_locator_{n}"

    patches = [{"op": "replace", "path": f"/attributes/{name(n)}",
                "value": [{"marketplace_id": _RESEARCH_MP, "media_location": u}]}
               for n, u in sorted(urls.items())]
    if clear:
        have = raw.get("attributes") or {}
        patches += [{"op": "delete", "path": f"/attributes/{name(n)}", "value": have[name(n)]}
                    for n in range(1, 9) if n not in urls and have.get(name(n))]
    url = (f"https://sellingpartnerapi-fe.amazon.com/listings/2021-08-01/items/"
           f"{_seller_id()}/{urllib.parse.quote(sku)}?"
           + urllib.parse.urlencode({"marketplaceIds": _RESEARCH_MP, "issueLocale": "ja_JP"}))
    req = urllib.request.Request(
        url, method="PATCH",
        data=json.dumps({"productType": ptype, "patches": patches}).encode(),
        headers={"x-amz-access-token": _get_access_token(),
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            r = json.loads(res.read())
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "error": e.read().decode(errors="replace")[:800]}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}
    issues = r.get("issues") or []
    return {"ok": r.get("status") in ("ACCEPTED", "VALID")
            and not [i for i in issues if i.get("severity") == "ERROR"],
            "status": r.get("status"), "issues": issues}


def patch_listing_attrs(sku: str, attrs: dict, validate_only: bool = False) -> dict:
    """出品中の、渡した項目だけを差し替える。attrs は {項目名: Amazonに送る形}。"""
    cur = fetch_listing(sku)
    if not cur.get("found"):
        return {"ok": False, "error": cur.get("error") or "Amazonにありません"}
    ptype = cur.get("product_type") or (cur.get("raw") or {}).get("productType")
    if not ptype:
        return {"ok": False, "error": "商品タイプが読めませんでした"}
    q = {"marketplaceIds": _RESEARCH_MP, "issueLocale": "ja_JP"}
    if validate_only:
        q["mode"] = "VALIDATION_PREVIEW"
    url = (f"https://sellingpartnerapi-fe.amazon.com/listings/2021-08-01/items/"
           f"{_seller_id()}/{urllib.parse.quote(sku)}?" + urllib.parse.urlencode(q))
    body = {"productType": ptype,
            "patches": [{"op": "replace", "path": f"/attributes/{k}", "value": v}
                        for k, v in attrs.items()]}
    req = urllib.request.Request(
        url, method="PATCH", data=json.dumps(body, ensure_ascii=False).encode(),
        headers={"x-amz-access-token": _get_access_token(),
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            r = json.loads(res.read())
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "error": e.read().decode(errors="replace")[:800]}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}
    issues = r.get("issues") or []
    return {"ok": r.get("status") in ("ACCEPTED", "VALID")
            and not [i for i in issues if i.get("severity") == "ERROR"],
            "status": r.get("status"), "issues": issues}


def patch_listing_price(sku: str, price: int, validate_only: bool = False) -> dict:
    """出品中の売価だけを差し替える（税込）。

    PATCH なので、ほかの項目（名前・箇条書き・画像）は触らない。
    セール価格（discounted_price）は別項目なので、ここでは動かさない。
    """
    cur = fetch_listing(sku)
    if not cur.get("found"):
        return {"ok": False, "error": cur.get("error") or "Amazonにありません"}
    ptype = cur.get("product_type") or (cur.get("raw") or {}).get("productType")
    if not ptype:
        return {"ok": False, "error": "商品タイプが読めませんでした"}

    token = _get_access_token()
    q = {"marketplaceIds": _RESEARCH_MP, "issueLocale": "ja_JP"}
    if validate_only:
        q["mode"] = "VALIDATION_PREVIEW"
    url = (f"https://sellingpartnerapi-fe.amazon.com/listings/2021-08-01/items/"
           f"{_seller_id()}/{urllib.parse.quote(sku)}?"
           + urllib.parse.urlencode(q))
    body = json.dumps({
        "productType": ptype,
        "patches": [{
            "op": "replace",
            "path": "/attributes/purchasable_offer",
            "value": [{
                "marketplace_id": _RESEARCH_MP, "currency": "JPY",
                "our_price": [{"schedule": [{"value_with_tax": int(price)}]}],
            }],
        }],
    }, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=body, method="PATCH", headers={
        "x-amz-access-token": token,
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            r = json.loads(res.read())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode()[:800]
        except Exception:
            pass
        return {"ok": False, "status": e.code, "error": detail}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}

    issues = r.get("issues") or []
    fatal = [i for i in issues if i.get("severity") == "ERROR"]
    return {"ok": r.get("status") in ("ACCEPTED", "VALID") and not fatal,
            "status": r.get("status"), "sku": sku, "price": int(price),
            "issues": issues}


def patch_listing_bullets(sku: str, bullets: list,
                          validate_only: bool = False,
                          description: str = "") -> dict:
    """出品中の箇条書きだけを差し替える。description を渡すと商品説明文も一緒に。

    PATCH なので、名前・価格・画像は触らない。
    Amazonは箇条書き5つまで。1つ500文字までを目安にする。
    """
    cur = fetch_listing(sku)
    if not cur.get("found"):
        return {"ok": False, "error": cur.get("error") or "Amazonにありません"}
    ptype = cur.get("product_type") or (cur.get("raw") or {}).get("productType")
    if not ptype:
        return {"ok": False, "error": "商品タイプが読めませんでした"}

    vals = [{"value": b, "language_tag": "ja_JP",
             "marketplace_id": _RESEARCH_MP} for b in bullets[:5] if b]
    if not vals:
        return {"ok": False, "error": "箇条書きが空です"}

    token = _get_access_token()
    q = {"marketplaceIds": _RESEARCH_MP, "issueLocale": "ja_JP"}
    if validate_only:
        q["mode"] = "VALIDATION_PREVIEW"
    url = (f"https://sellingpartnerapi-fe.amazon.com/listings/2021-08-01/items/"
           f"{_seller_id()}/{urllib.parse.quote(sku)}?"
           + urllib.parse.urlencode(q))
    body = json.dumps({
        "productType": ptype,
        "patches": [{"op": "replace",
                     "path": "/attributes/bullet_point",
                     "value": vals}]
        + ([{"op": "replace",
             "path": "/attributes/product_description",
             "value": [{"value": description, "language_tag": "ja_JP",
                        "marketplace_id": _RESEARCH_MP}]}] if description else []),
    }, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=body, method="PATCH", headers={
        "x-amz-access-token": token,
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            r = json.loads(res.read())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode()[:800]
        except Exception:
            pass
        return {"ok": False, "status": e.code, "error": detail}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}

    issues = r.get("issues") or []
    fatal = [i for i in issues if i.get("severity") == "ERROR"]
    return {"ok": r.get("status") in ("ACCEPTED", "VALID") and not fatal,
            "status": r.get("status"), "sku": sku,
            "count": len(vals), "issues": issues}


def fetch_attr_definition(product_type: str, name: str) -> dict:
    """商品タイプの定義から、1項目ぶんをそのまま返す。

    選択肢が enum なのか examples なのか、どこに入っているかは
    項目によって違う。画面に出ないときはここで中身を見る。
    """
    pt = (product_type or "").strip().upper()
    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": _RESEARCH_MP, "sellerId": _seller_id(),
            "productTypeVersion": "LATEST", "locale": "ja_JP",
        })
        meta = _call_sp_api(
            f"/definitions/2020-09-01/productTypes/{pt}?{params}")
        url = (meta.get("schema") or {}).get("link", {}).get("resource")
        with urllib.request.urlopen(urllib.request.Request(url), timeout=30) as res:
            schema = json.loads(res.read())
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    prop = (schema.get("properties") or {}).get(name)
    if prop is None:
        return {"ok": False, "error": "その項目は定義にありません"}
    return {"ok": True, "name": name, "definition": prop}


# ---------- 納品プランの梱包（2024-03-20） ----------
#
# createInboundPlan のあと、セラーセントラルで「梱包」「配送」を進めていたが、
# 同じことがAPIで全部できる。画面を行き来せずに済むよう、ここに揃える。
#
# Amazonの決まった順番：
#   generatePackingOptions → listPackingOptions → confirmPackingOption
#   → setPackingInformation（箱の3辺・重量・中身）
# どれも非同期なので operationId の完了待ちが要る。

def _put_sp_api(path: str, body: dict) -> dict:
    """SP-APIへのPUT。setPackingInformation などで使う。"""
    token = _get_access_token()
    req = urllib.request.Request(
        "https://sellingpartnerapi-fe.amazon.com" + path,
        data=json.dumps(body).encode(),
        method="PUT",
        headers={"x-amz-access-token": token, "Content-Type": "application/json"},
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                return json.loads(res.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2 ** (attempt + 1))
                continue
            raise Exception(f"HTTP {e.code}: {e.read().decode()[:500]}")
    raise Exception("SP-API rate limited after retries: " + path)


def wait_inbound_operation(operation_id: str, timeout_sec: int = 90) -> dict:
    """operationId が終わるまで待つ。

    SUCCESS になれば {}、失敗なら中身の理由を添えて例外にする。
    待たずに次を叩くと「まだ用意できていない」で弾かれるため、
    呼ぶ側で毎回これを通す。
    """
    waited = 0
    while waited < timeout_sec:
        st = get_inbound_operation_status(operation_id)
        status = (st.get("operationStatus") or "").upper()
        if status == "SUCCESS":
            return st
        if status == "FAILED":
            problems = st.get("operationProblems") or []
            msg = "／".join(
                str(p.get("message") or p.get("details") or "") for p in problems)
            raise Exception(msg or "Amazon側で処理に失敗しました")
        time.sleep(3)
        waited += 3
    raise Exception("Amazonの処理が終わりませんでした（時間切れ）")


def list_packing_options(plan_id: str) -> List[dict]:
    """梱包オプションを出す。無ければ作らせてから取り直す。"""
    path = f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}/packingOptions"
    data = _call_sp_api(path)
    options = data.get("packingOptions") or []
    if options:
        return options
    op = _post_sp_api(path, {})
    wait_inbound_operation(op.get("operationId") or "")
    return (_call_sp_api(path).get("packingOptions") or [])


def peek_inbound_plan(plan_id: str) -> dict:
    """納品プランの今の状態を、作らずに読むだけ。

    packingOptions は「無ければ作る」作りのヘルパーしか無く、
    作れないプランだとエラーになって中が見られない。
    詰まったときに何が起きているのか確かめるためのもの。
    """
    base = f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}"
    out: dict = {"plan_id": plan_id}
    for key, path in (
        ("plan", base),
        ("items", f"{base}/items?pageSize=100"),
        ("packing_options", f"{base}/packingOptions"),
        ("placement_options", f"{base}/placementOptions"),
    ):
        try:
            out[key] = _call_sp_api(path)
        except Exception as e:
            out[key + "_error"] = str(e)[:400]
    return out


def confirm_packing_option(plan_id: str, packing_option_id: str) -> None:
    op = _post_sp_api(
        f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}"
        f"/packingOptions/{packing_option_id}/confirmation", {})
    wait_inbound_operation(op.get("operationId") or "")


def set_prep_details(mskus: List[str], marketplace: str,
                     category: str = "NONE",
                     prep_owner: str = "SELLER",
                     label_owner: str = "SELLER") -> dict:
    """SKUの梱包カテゴリーを決める。

    これが未設定だと、納品プランが「読み取り専用」になって
    先へ進めない（セラーセントラルでも数量欄がグレーのまま）。
    新しい商品を出すたびに設定が要るので、こちらから入れる。
    """
    # 2026-11にAmazonが prepTypes を必須にした。空で送ると
    # 「Expected one of the following prep type lists: [[ITEM_NO_PREP]]」
    # で全件弾かれ、梱包カテゴリーが入らないまま納品プランが
    # 読み取り専用になって③から先へ進めなくなる
    prep_types = ["ITEM_NO_PREP"] if (category or "NONE") == "NONE" else []
    details = [{"msku": m,
                "prepCategory": category,
                "prepTypes": prep_types,
                "prepOwner": prep_owner,
                "labelOwner": label_owner}
               for m in dict.fromkeys(mskus) if m]
    if not details:
        return {}
    return _post_sp_api(
        "/inbound/fba/2024-03-20/items/prepDetails",
        {"marketplaceId": marketplace, "mskuPrepDetails": details})


def list_inbound_plans(limit: int = 20) -> List[dict]:
    """納品プランを新しい順に返す。

    状態を指定しないと出てこないものがあるので、
    状態を変えて何度か聞き、重複を除いてまとめる。
    """
    out, seen = [], set()
    for status in (None, "ACTIVE", "SHIPPED", "READY_TO_SHIP"):
        q = {"pageSize": max(1, min(limit, 30)),
             "sortBy": "LAST_UPDATED_TIME", "sortOrder": "DESC"}
        if status:
            q["status"] = status
        try:
            data = _call_sp_api(
                "/inbound/fba/2024-03-20/inboundPlans?"
                + urllib.parse.urlencode(q))
        except Exception:
            continue
        for plan in data.get("inboundPlans") or []:
            pid = plan.get("inboundPlanId") or ""
            if pid and pid not in seen:
                seen.add(pid)
                out.append(plan)
    return out


_msku_cache: Dict[str, tuple] = {}


def find_msku_by_fnsku(fnsku: str) -> str:
    """管理番号（FNSKU）から、Amazonで実際に納品できるSKUを引く。

    親子（バリエーション）にしていると、こちらの商品マスタが親SKU
    （例 y127）を持っていることがある。親は売り物ではないので納品に
    使えず、Amazonは「MSKUs are not available for inbound」で断る。
    実際に納品するのは子SKU（例 y127_10）なので、FNSKUから引き当てる。
    """
    fnsku = (fnsku or "").strip()
    if not fnsku:
        return ""
    hit = _msku_cache.get(fnsku)
    if hit and time.time() - hit[1] < 3600:
        return hit[0]
    try:
        token = _get_access_token()
        params = urllib.parse.urlencode({
            "marketplaceIds": _RESEARCH_MP,
            "identifiers": fnsku,
            "identifiersType": "FNSKU",
            "includedData": "summaries",
            "pageSize": 10,
        })
        url = (f"https://sellingpartnerapi-fe.amazon.com/listings/2021-08-01/items/"
               f"{_seller_id()}?{params}")
        req = urllib.request.Request(url, headers={"x-amz-access-token": token})
        with urllib.request.urlopen(req, timeout=60) as res:
            d = json.loads(res.read())
        out = ""
        for it in d.get("items") or []:
            out = it.get("sku") or ""
            if out:
                break
    except Exception as e:
        _logging.getLogger("amazon_api").warning(
            f"[msku] {fnsku} から本当のSKUを引けません: {e}")
        return ""
    _msku_cache[fnsku] = (out, time.time())
    return out


def find_active_plan_for(sid: int) -> Optional[dict]:
    """その便で前に作った、まだ使える納品プラン。

    名前に「便{sid} 」を入れて作っているので、それで探す。
    数を直してやり直すときに、このプランが残っていると前の中身の
    まま進んでしまうので、押す前に気づけるようにする。
    """
    want = f"便{sid} "
    for pl in list_inbound_plans(20):
        if ((pl.get("status") or "").upper() == "ACTIVE"
                and want in (pl.get("name") or "")):
            return pl
    return None


def plan_items(plan_id: str) -> List[dict]:
    """納品プランに入っている商品（SKUと数）。"""
    out: List[dict] = []
    try:
        data = _call_sp_api(
            f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}/items?pageSize=100")
    except Exception:
        return out
    for it in data.get("items") or []:
        out.append({"sku": it.get("msku") or "", "qty": int(it.get("quantity") or 0)})
    return out


def cancel_inbound_plan(plan_id: str) -> dict:
    """納品プランを取り消す。やり直すときに前のプランを消すため。"""
    op = _put_sp_api(
        f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}/cancellation", {})
    oid = op.get("operationId") or ""
    if oid:
        try:
            wait_inbound_operation(oid, timeout_sec=120)
        except Exception as e:
            return {"ok": False, "error": str(e)[:300], "operation_id": oid}
    return {"ok": True, "operation_id": oid}


def find_shipment(confirmation_id: str) -> Optional[dict]:
    """FBA番号（FBAで始まる番号）から、プランと納品を探す。

    セラーセントラルで作った納品でも、確定済みなら
    こちらから見える。これが追跡番号を入れる入り口になる。
    """
    want = (confirmation_id or "").strip().upper()
    if not want:
        return None
    for plan in list_inbound_plans(30):
        pid = plan.get("inboundPlanId") or ""
        if not pid:
            continue
        try:
            shipments = list_plan_shipments(pid)
        except Exception:
            continue
        for sh in shipments:
            if (sh.get("shipmentConfirmationId") or "").upper() == want:
                return {"inbound_plan_id": pid,
                        "shipment_id": sh.get("shipmentId") or "",
                        "name": sh.get("name") or "",
                        "destination": ((sh.get("destination") or {})
                                        .get("warehouseId") or "")}
    return None


def list_shipment_boxes(plan_id: str, shipment_id: str) -> List[dict]:
    """納品の箱を返す。追跡番号は箱ごとに入れる。"""
    path = (f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}"
            f"/shipments/{shipment_id}/boxes")
    return _call_sp_api(path).get("boxes") or []


def set_shipment_tracking(plan_id: str, shipment_id: str,
                          tracking_by_box: List[dict]) -> None:
    """個口配送（SPD）の追跡番号を入れる。

    tracking_by_box: [{"boxId": ..., "trackingId": ...}, ...]
    1便をまとめて送るので、実際には全部同じ番号になる。
    """
    _put_sp_api(
        f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}"
        f"/shipments/{shipment_id}/trackingDetails",
        {"trackingDetails": {"spdTrackingDetail": {
            "spdTrackingItems": tracking_by_box}}},
    )


def list_placement_options(plan_id: str) -> List[dict]:
    """納品先（どのFCに、いくつの納品に分けて送るか）の候補を出す。

    Amazonの新しい流れでは、梱包情報より先にこちらを確定する。
    確定して初めて納品（FBA番号）ができ、セラセンにも現れる。
    """
    path = f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}/placementOptions"
    options = _call_sp_api(path).get("placementOptions") or []
    if options:
        return options      # 確定済みもここで返るので、作り直さない
    op = _post_sp_api(path, {})
    wait_inbound_operation(op.get("operationId") or "")
    return _call_sp_api(path).get("placementOptions") or []


def generate_placement_options(plan_id: str) -> List[dict]:
    """納品先の候補を作り直す。

    セラーセントラルの「Amazonへ納品」で途中まで進めたプランは、
    候補が画面側で作られているため、APIからは確定できない
    （Amazonが generatePlacementOptions を呼べと言ってくる）。
    """
    path = f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}/placementOptions"
    op = _post_sp_api(path, {})
    wait_inbound_operation(op.get("operationId") or "")
    return _call_sp_api(path).get("placementOptions") or []


def confirm_placement_option(plan_id: str, placement_option_id: str) -> None:
    op = _post_sp_api(
        f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}"
        f"/placementOptions/{placement_option_id}/confirmation", {})
    wait_inbound_operation(op.get("operationId") or "")


def list_plan_shipments(plan_id: str) -> List[dict]:
    """納品先を確定したあとにできる納品を返す。

    納品を一覧で取る口は無い（叩くと403）。確定済みの
    納品先の候補が納品IDを持っているので、それを1つずつ引く。
    """
    ids: List[str] = []
    try:
        for o in list_placement_options(plan_id):
            if (o.get("status") or "").upper() in ("ACCEPTED", "CONFIRMED"):
                ids = list(o.get("shipmentIds") or [])
                break
    except Exception:
        return []
    out = []
    for sid in ids:
        try:
            out.append(_call_sp_api(
                f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}"
                f"/shipments/{sid}"))
        except Exception:
            continue
    return out


def get_plan_shipment(plan_id: str, shipment_id: str) -> dict:
    return _call_sp_api(
        f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}"
        f"/shipments/{shipment_id}")


def list_packing_group_items(plan_id: str, packing_group_id: str) -> List[dict]:
    """梱包グループに入っているSKUと数を返す。

    どのSKUがどのグループかはAmazonが決めるので、箱の中身を送るときは
    グループごとに分けて渡す必要がある。
    """
    rows, token = [], None
    while True:
        params = {"pageSize": 100}
        if token:
            params["paginationToken"] = token
        data = _call_sp_api(
            f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}"
            f"/packingGroups/{packing_group_id}/items"
            f"?{urllib.parse.urlencode(params)}")
        rows.extend(data.get("items") or [])
        token = (data.get("pagination") or {}).get("nextToken")
        if not token:
            break
    return rows


def set_packing_information(plan_id: str, groups: List[dict]) -> None:
    """箱の3辺・重量・中身をまとめて登録する。

    groups: [{"packing_group_id": ..., "boxes": [
        {"l": 40, "w": 30, "h": 20, "weight_kg": 8.5,
         "items": [{"sku": ..., "qty": 10}, ...]}, ...]}, ...]
    """
    payload_groups = []
    for g in groups:
        boxes = []
        for b in g.get("boxes") or []:
            # 同じSKUが1箱に2行あるとAmazonが弾く
            # （「Items in box must be distinct」）。別々の注文から来た
            # 同じ商品が1箱に入ることは普通にあるので、足してから送る
            merged: dict = {}
            for it in (b.get("items") or []):
                sku = it.get("sku")
                qty = int(it.get("qty") or 0)
                if not sku or qty <= 0:
                    continue
                merged[sku] = merged.get(sku, 0) + qty
            items = [{"msku": sku, "quantity": qty,
                      "labelOwner": "SELLER", "prepOwner": "SELLER"}
                     for sku, qty in merged.items()]
            if not items:
                continue
            boxes.append({
                "dimensions": {"length": float(b["l"]), "width": float(b["w"]),
                               "height": float(b["h"]), "unitOfMeasurement": "CM"},
                "weight": {"value": float(b["weight_kg"]), "unit": "KG"},
                "quantity": 1,
                "contentInformationSource": "BOX_CONTENT_PROVIDED",
                "items": items,
            })
        if boxes:
            payload_groups.append({"packingGroupId": g["packing_group_id"],
                                   "boxes": boxes})
    if not payload_groups:
        raise ValueError("送る箱がありません")

    # setPackingInformation は POST。PUTで送ると存在しないルート扱いで
    # 403「Access to requested resource is denied」が返る
    # （trackingDetails のほうは仕様どおりPUT）
    op = _post_sp_api(
        f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}/packingInformation",
        {"packageGroupings": payload_groups})
    wait_inbound_operation(op.get("operationId") or "")


# ---------- 配送モード・配送業者（transportation） ----------
#
# これまではツールが何も指定せず、セラーセントラルで選んでいた。
# 箱の中身を入れる前に納品プランを作った流れだと、セラーセントラルでは
# パレット輸送（LTL）かトラック配送（FTL）しか選べなくなる。
# 箱の中身を入れてから、ここで個口配送（SPD）＋自社手配の配送業者を指定する。

def generate_transportation_options(plan_id: str, placement_option_id: str,
                                    shipment_ids: List[str],
                                    ready_date: str,
                                    with_contact: bool = False) -> None:
    """配送の候補を作らせる。ready_date は出荷できる日（YYYY-MM-DD）。

    with_contact: 連絡先を付ける。自社手配の配送業者（USE_YOUR_OWN_CARRIER）
    の候補が出てこないとき用。
    """
    # 日本時間の「今日」をそのまま 00:00Z として送ると、UTCでは9時間前に
    # なり「cannot be in the past」で断られる（出荷日が今日だと必ず起きる）。
    # 過去になっていたら、今から1時間後に寄せる
    from datetime import datetime, timedelta, timezone
    start_dt = datetime.fromisoformat(f"{ready_date}T00:00:00+00:00")
    now = datetime.now(timezone.utc)
    if start_dt <= now:
        start_dt = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    start = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    cfg = []
    contact = None
    if with_contact:
        addr = fetch_default_source_address() or {}
        if addr.get("name") and addr.get("phoneNumber"):
            contact = {"name": addr["name"], "phoneNumber": addr["phoneNumber"],
                       "email": getattr(settings, "FBA_CONTACT_EMAIL", "")
                       or "noreply@example.com"}
    for sid in shipment_ids:
        one = {"shipmentId": sid, "readyToShipWindow": {"start": start}}
        if contact:
            one["contactInformation"] = contact
        cfg.append(one)
    op = _post_sp_api(
        f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}/transportationOptions",
        {"placementOptionId": placement_option_id,
         "shipmentTransportationConfigurations": cfg})
    wait_inbound_operation(op.get("operationId") or "")


def list_transportation_options(plan_id: str, placement_option_id: str = "",
                                shipment_id: str = "") -> List[dict]:
    rows, token = [], None
    while True:
        q = {"pageSize": 20}
        if placement_option_id:
            q["placementOptionId"] = placement_option_id
        if shipment_id:
            q["shipmentId"] = shipment_id
        if token:
            q["paginationToken"] = token
        data = _call_sp_api(
            f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}/transportationOptions?"
            + urllib.parse.urlencode(q))
        rows.extend(data.get("transportationOptions") or [])
        token = (data.get("pagination") or {}).get("nextToken")
        if not token:
            break
    return rows


def pick_spd_own_carrier(options: List[dict]) -> Optional[dict]:
    """個口配送（SPD）で、Amazonパートナーキャリアではない（自社手配の）候補を選ぶ。"""
    for o in options:
        mode = (o.get("shippingMode") or "").upper()
        sol = (o.get("shippingSolution") or "").upper()
        if mode == "GROUND_SMALL_PARCEL" and sol == "USE_YOUR_OWN_CARRIER":
            return o
    return None


def confirm_transportation_options(plan_id: str, selections: List[dict]) -> None:
    """selections: [{"shipmentId": ..., "transportationOptionId": ...}, ...]"""
    op = _post_sp_api(
        f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}"
        f"/transportationOptions/confirmation",
        {"transportationSelections": selections})
    wait_inbound_operation(op.get("operationId") or "")


def confirm_delivery_window(plan_id: str, shipment_id: str,
                            ship_date: str = "", lead_days: int = 11) -> str:
    """自社手配の配送業者のときに要る「納品予定の期間」を作って確定する。

    中国から船便・航空便で日本へ送るので、出荷日からFCに着くまで日数がかかる。
    最初の候補（出荷日の直後の3日間）だと短すぎて、期間内に着かない。
    出荷日の lead_days 日後以降に始まる候補のうち、一番早いものを選ぶ。
    無ければ一番遅く始まる候補を選ぶ。確定した期間の説明を返す。
    """
    from datetime import date as _d, timedelta as _td
    base = (f"/inbound/fba/2024-03-20/inboundPlans/{plan_id}"
            f"/shipments/{shipment_id}/deliveryWindowOptions")
    # 前に作った候補が残っていても、日付を変えたいことがあるので作り直す
    try:
        op = _post_sp_api(base, {})
        wait_inbound_operation(op.get("operationId") or "")
    except Exception:
        pass
    options = _call_sp_api(base).get("deliveryWindowOptions") or []
    if not options:
        return ""
    target = ""
    if ship_date:
        try:
            target = (_d.fromisoformat(ship_date[:10]) + _td(days=lead_days)).isoformat()
        except ValueError:
            target = ""
    options = sorted(options, key=lambda x: (x.get("startDate") or ""))
    o = None
    if target:
        o = next((x for x in options if (x.get("startDate") or "")[:10] >= target), None)
    if o is None:
        o = options[-1] if target else options[0]
    op = _post_sp_api(f"{base}/{o.get('deliveryWindowOptionId')}/confirmation", {})
    wait_inbound_operation(op.get("operationId") or "")
    return f"{(o.get('startDate') or '')[:10]}〜{(o.get('endDate') or '')[:10]}"


def get_box_labels(shipment_confirmation_id: str, box_ids: List[str],
                   page_type: str = "PackageLabel_A4_4") -> str:
    """輸送箱ラベル（PDF）のダウンロードURLを返す。

    セラーセントラルの「輸送箱ラベルを印刷」と同じもの。箱ごとに違う
    ラベル（UNIQUE）なので、箱の番号を渡す。
    """
    # ラベルが取れないと出荷できないので、紙の大きさ・種類を変えて何度か試す。
    # A4に4枚 → A4に2枚 → 普通紙 → 箱数だけ指定（UNIQUEが通らないとき）の順
    tries = []
    for pt in dict.fromkeys([page_type, "PackageLabel_A4_2", "PackageLabel_Plain_Paper"]):
        tries.append({"PageType": pt, "LabelType": "UNIQUE",
                      "PackageLabelsToPrint": ",".join(box_ids)})
    tries.append({"PageType": page_type, "LabelType": "BARCODE_2D",
                  "NumberOfPackages": len(box_ids)})
    last = ""
    for q in tries:
        try:
            data = _call_sp_api(
                f"/fba/inbound/v0/shipments/{shipment_confirmation_id}/labels?"
                + urllib.parse.urlencode(q))
        except Exception as e:
            last = str(e)
            continue
        payload = data.get("payload") or data
        url = payload.get("DownloadURL") or payload.get("downloadURL") or ""
        if url:
            return url
    raise Exception(last or "Amazonからラベルが返りませんでした")


# 商品タイプの全一覧。ほとんど変わらないので一度引いたら使い回す
_PT_ALL_CACHE = {"names": None}


def all_product_type_names() -> list:
    if _PT_ALL_CACHE["names"]:
        return _PT_ALL_CACHE["names"]
    r = search_product_types("")
    names = [x["name"] for x in (r.get("items") or [])] if r.get("ok") else []
    if names:
        _PT_ALL_CACHE["names"] = names
    return names


_PT_AI_CACHE = {}


def _ai_model() -> str:
    # 他のAI生成（商品名・説明文）と同じモデルを使う
    from app.services import copywriter
    return copywriter._model()


def ai_product_type_candidates(title: str, extra: list) -> dict:
    """商品名から、合いそうな商品タイプをAIに選ばせ、ふつうの日本語名を付ける。

    Amazonの日本語表示名は「スキンクリーニングワイプ」のような
    カタカナの当て字で、何の分類か分からない。またAmazonの推薦
    （itemName）は1件しか返さないことが多く、比べようがない。
    全一覧から候補を選ばせ、「おしりふき・ウェットティッシュ」の
    ように売り場で通じる言葉に直して返す。
    extra（競合・いまのタイプ）も必ず日本語名を付けさせる。
    キーが無いときや失敗したときは {} を返し、画面はAmazonの名前で出す。
    """
    import os, json, httpx
    key = os.environ.get("ANTHROPIC_API_KEY")
    t = (title or "").strip()
    if not key:
        return {"error": "ANTHROPIC_API_KEY がサーバーに入っていません"}
    if not t:
        return {"error": "商品名がありません"}
    extra = [e for e in dict.fromkeys(x for x in extra if x)]
    ck = (t, tuple(extra))
    if ck in _PT_AI_CACHE:
        return _PT_AI_CACHE[ck]
    names = all_product_type_names()
    if not names:
        return {"error": "Amazonから商品タイプの一覧を取れませんでした"}
    prompt = (
        "Amazon.co.jp に出品する商品の「商品タイプ」を選びます。\n"
        f"商品名: {t}\n\n"
        "下の一覧から、この商品の実態に合う商品タイプを最大6個選んでください。"
        "商品そのもの（本体）が何をする物かで選び、付属品や用途の対象物と取り違えないこと"
        "（例: おしりふきウォーマーは「おしりふき」そのものではない）。使う人を一つに決めつけないこと（ベビー用にも介護用にも使える物をベビー用品だけに寄せない）。使う人を限らない分類も必ず混ぜ、見方の違う候補を並べること。\n"
        "また、次のタイプにも必ず日本語名を付けてください: "
        + (", ".join(extra) or "(なし)") + "\n\n"
        "日本語名は、カタカナの当て字ではなく売り場やカテゴリで通じる言葉にすること"
        "（例: SKIN_CLEANING_WIPE→おしりふき・ウェットティッシュ、SHOES→靴、"
        "PHONE_ACCESSORY→スマホアクセサリー）。15字程度まで。\n\n"
        "出力はJSONのみ:\n"
        '{"picks":[{"name":"一覧の名前そのまま","ja":"日本語名","why":"20字以内の理由"}],'
        '"labels":{"タイプ名":"日本語名"}}\n\n'
        "一覧:\n" + " ".join(names)
    )
    try:
        res = httpx.post(
            "https://api.anthropic.com/v1/messages",
            json={"model": _ai_model(),
                  "max_tokens": 4000,
                  "messages": [{"role": "user", "content": prompt}]},
            headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            timeout=60)
        if res.status_code != 200:
            return {"error": f"AIの呼び出しに失敗（{res.status_code}）: {res.text[:200]}"}
        body = res.json()
        text = "".join(b.get("text", "") for b in body.get("content", [])
                       if b.get("type") == "text")
        a, b = text.find("{"), text.rfind("}")
        if a < 0 or b <= a:
            # 中身が空・JSONが無いときは、何が返ってきたか分かるように返す
            kinds = ",".join(str(c.get("type")) for c in body.get("content", []))
            return {"error": "AIの返事にJSONがありません（stop_reason="
                    + str(body.get("stop_reason")) + "、中身=" + (kinds or "なし")
                    + "）: " + text[:150]}
        d = json.loads(text[a:b + 1])
    except Exception as e:
        return {"error": f"AIの呼び出しに失敗（{type(e).__name__}: {str(e)[:200]}）"}
    valid = set(names)
    picks = []
    for p in d.get("picks") or []:
        n = str(p.get("name") or "").strip().upper()
        if n in valid and n not in [x["name"] for x in picks]:
            picks.append({"name": n, "ja": str(p.get("ja") or "").strip(),
                          "why": str(p.get("why") or "").strip()})
    labels = {str(k).strip().upper(): str(v).strip()
              for k, v in (d.get("labels") or {}).items() if v}
    for p in picks:
        if p["ja"]:
            labels.setdefault(p["name"], p["ja"])
    out = {"picks": picks, "labels": labels}
    _PT_AI_CACHE[ck] = out
    return out


def listings_health() -> list:
    """出品中の全SKUの状態と、Amazonが見つけた問題を返す。

    検索対象外（メイン画像の文字など）や出品停止は、セラーセントラルを
    開かないと気づけない。検索対象外の商品は広告も出せない。
    戻り: [{sku, asin, name, status:[BUYABLE,DISCOVERABLE], issues:[{severity, message, code, categories}]}]
    """
    import time as _time
    out = []
    token_page = None
    for _ in range(50):
        params = {
            "marketplaceIds": _RESEARCH_MP,
            "includedData": "summaries,issues",
            "issueLocale": "ja_JP",
            "pageSize": 20,
        }
        if token_page:
            params["pageToken"] = token_page
        url = (f"https://sellingpartnerapi-fe.amazon.com/listings/2021-08-01/items/"
               f"{_seller_id()}?{urllib.parse.urlencode(params)}")
        req = urllib.request.Request(url, headers={"x-amz-access-token": _get_access_token()})
        with urllib.request.urlopen(req, timeout=60) as res:
            d = json.loads(res.read())
        for it in d.get("items") or []:
            sm = (it.get("summaries") or [{}])[0]
            out.append({
                "sku": it.get("sku"),
                "asin": sm.get("asin"),
                "name": (sm.get("itemName") or "")[:40],
                "status": sm.get("status") or [],
                "issues": [{"severity": x.get("severity"), "code": x.get("code"),
                            "message": (x.get("message") or "")[:300],
                            "categories": x.get("categories") or []}
                           for x in it.get("issues") or []],
            })
        token_page = (d.get("pagination") or {}).get("nextToken")
        if not token_page:
            break
        _time.sleep(0.6)
    return out

