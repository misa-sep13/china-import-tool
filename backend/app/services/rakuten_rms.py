"""
楽天RMS API サービス
受注データを取得してバリエーション別30日販売数を集計する
"""
import os
import base64
import json
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
import httpx

logger = logging.getLogger("rakuten_rms")

# 在庫取得から外したSKU。顔ぶれが変わったときだけログに出すため覚えておく
_skipped_skus: set = set()

RMS_BASE = "https://api.rms.rakuten.co.jp/es"
# Render(512MB)でOOMしないよう省メモリ設定。1回40件×3並列＝同時に載る受注は最大120件分。
# （以前は100件×6並列=600件分で、繁忙日にメモリ超過→再起動していた）
BATCH_SIZE = 40           # getOrder の1回あたりの件数
GETORDER_CONCURRENCY = 3  # getOrder の並列数

# 楽天RMSへの在庫書き込み（push）の有効/無効。
# 本番連動を正式に開始するまでは書き込まない（デフォルト無効＝安全側）。
# china-import-tool側の値で楽天の実在庫を誤って上書きする事故を防ぐため。
# 本番連動を始めるときに環境変数 RMS_PUSH_ENABLED=true を設定して有効化する。
RMS_PUSH_ENABLED = os.environ.get("RMS_PUSH_ENABLED", "false").lower() == "true"

# 在庫push(PUT)のレート制限対策。
# 10件同時＋最大4回リトライ（最大待ち4秒）では23件push時に429で4件落ちたため、
# 同時数を下げ、バッチ間に間隔を入れ、リトライ回数と待ち時間を増やしている。
PUSH_CONCURRENCY = 5        # 同時PUT数
PUSH_BATCH_INTERVAL = 1.0   # バッチ間の待機秒
PUSH_MAX_ATTEMPTS = 6       # 1SKUあたりの試行回数（429/5xxのみ再試行）

# セット在庫計算の安全マージン（本数）。
# 複数のセットページが1つの単品プールを共有する構造上、同期の隙間（約1分）に
# 複数ページで同時に売れると受注合計がプールを超えられる（売り越し）。
# プールからこの本数を差し引いてからセット在庫を計算することで、
# 残りわずかのとき少し早めに売り切れ表示になる代わりに売り越しを防ぐ。
# Renderの環境変数 RMS_SET_STOCK_BUFFER で設定（デフォルト0=マージンなし）。推奨: 3〜5
SET_STOCK_BUFFER = int(os.environ.get("RMS_SET_STOCK_BUFFER", "0") or 0)


def calc_set_avail(pool_qty, per_set_qty, shared_pages: int = 2) -> int:
    """単品プール在庫から、セット1種類ぶんのページ在庫を計算する。

    安全マージンは shared_pages（このプールを共有する販売ページ数）が2以上の
    ときだけ適用する。売り越しは複数ページが同じプールを同時に売れる場合にしか
    起きないため、単独ページの商品は最後の1個まで通常どおり販売できる。"""
    buffer = SET_STOCK_BUFFER if shared_pages >= 2 else 0
    return max(0, int(pool_qty or 0) - buffer) // max(1, int(per_set_qty or 1))


def build_component_share_counts(products) -> dict:
    """構成品SKU → それを参照する販売中セットページ数。
    2ページ以上で共有される単品プールだけが同時多発注文の売り越しリスクを持つため、
    calc_set_avail の shared_pages に渡して安全マージンの適用対象を絞る。"""
    import json as _json
    counts: dict = {}
    for p in products:
        try:
            comps = _json.loads(getattr(p, "set_components", None) or "[]")
        except Exception:
            comps = []
        if not comps:
            continue
        for s in {c.get("sku") for c in comps if c.get("sku")}:
            counts[s] = counts.get(s, 0) + 1
    return counts


def _auth_header(service_secret: str, license_key: str) -> dict:
    token = base64.b64encode(f"{service_secret}:{license_key}".encode()).decode()
    return {"Authorization": f"ESA {token}"}


async def _process_batch(
    headers: dict,
    batch: list,
    sku_daily: dict,
    now: datetime,
    sem: asyncio.Semaphore,
    order_qty_cap: int = 0,
) -> None:
    """1バッチ分(最大BATCH_SIZE件)の注文詳細をgetOrderで取得しsku_dailyに集計。
    並列実行用。HTTP取得時のみawaitし、sku_dailyへの更新はawaitを挟まないため
    asyncio(単一スレッド)では共有dictを直接更新しても安全。"""
    async with sem:
        detail_body = {"orderNumberList": batch, "version": 10}
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                res = await client.post(
                    f"{RMS_BASE}/2.0/order/getOrder",
                    headers={**headers, "Content-Type": "application/json; charset=utf-8"},
                    content=json.dumps(detail_body, ensure_ascii=False).encode("utf-8"),
                )
                if not res.is_success:
                    return
                detail_data = res.json()
        except Exception:
            return

    for order in detail_data.get("OrderModelList", []):
            if order.get("orderProgress", 0) == 900:  # キャンセル除外
                continue
            order_date_str = order.get("orderDatetime", "")
            try:
                order_date = datetime.fromisoformat(order_date_str.replace("+0900", "+09:00"))
            except Exception:
                order_date = now - timedelta(days=15)

            day_key = order_date.strftime("%Y-%m-%d")
            for package in order.get("PackageModelList", []):
                for item in package.get("ItemModelList", []):
                    qty = item.get("units", 1) or 1
                    if order_qty_cap and order_qty_cap > 0:
                        qty = min(qty, order_qty_cap)
                    # version7以降: SkuModelList の variantId を優先
                    sku_list = item.get("SkuModelList") or []
                    skus = [s.get("variantId", "") for s in sku_list if s.get("variantId")]
                    if not skus:
                        skus = [item.get("manageNumber", "") or item.get("itemNumber", "")]
                    for sku in skus:
                        if not sku:
                            continue
                        if sku not in sku_daily:
                            sku_daily[sku] = {}
                        sku_daily[sku][day_key] = sku_daily[sku].get(day_key, 0) + qty


async def _collect_order_numbers(
    headers: dict,
    range_start: datetime,
    range_end: datetime,
) -> list[str]:
    """指定期間[range_start, range_end]の注文番号を searchOrder で収集して返す。
    楽天APIは1リクエスト最大63日のため60日ずつに分割する。"""
    seen_orders: set[str] = set()
    all_order_numbers: list[str] = []

    MAX_DAYS = 60
    cursor_end = range_end
    while cursor_end > range_start:
        cursor_start = max(range_start, cursor_end - timedelta(days=MAX_DAYS))
        page = 1
        while True:
            search_body = {
                "dateType": 1,
                "startDatetime": cursor_start.strftime("%Y-%m-%dT%H:%M:%S+0900"),
                "endDatetime":   cursor_end.strftime("%Y-%m-%dT%H:%M:%S+0900"),
                "PaginationRequestModel": {
                    "requestRecordsAmount": 100,
                    "requestPage": page,
                },
            }
            # 楽天はたまに 500「不明なエラー」を返す（取り直すと通る）。
            # 1回の失敗で毎晩の同期全体を落とさないよう、間をあけて取り直す
            for attempt in range(4):
                async with httpx.AsyncClient(timeout=30) as client:
                    res = await client.post(
                        f"{RMS_BASE}/2.0/order/searchOrder",
                        headers={**headers, "Content-Type": "application/json; charset=utf-8"},
                        content=json.dumps(search_body, ensure_ascii=False).encode("utf-8"),
                    )
                if res.is_success or res.status_code < 500 or attempt == 3:
                    break
                await asyncio.sleep(5 * (attempt + 1))
            if not res.is_success:
                raise Exception(f"searchOrder HTTP {res.status_code} (page {page}): {res.text}")
            data = res.json()

            for item in data.get("orderNumberList") or []:
                num = item if isinstance(item, str) else (
                    item.get("orderNumber") or item.get("order_number") or item.get("id") or ""
                )
                num = str(num)
                if num and num not in seen_orders:
                    seen_orders.add(num)
                    all_order_numbers.append(num)

            pagination = data.get("PaginationResponseModel") or {}
            if page >= pagination.get("totalPages", 1):
                break
            page += 1

        cursor_end = cursor_start

    return all_order_numbers


def ss_period_for(d: datetime) -> Optional[tuple]:
    """指定日が属する直近（過去）のSS期間を返す。
    スーパーセールは 3/6/9/12月の 4日20:00 〜 11日02:00（JST）固定。
    戻り値: (period_key:"YYYY-MM", start:datetime, end:datetime) / 無ければNone"""
    from datetime import timezone as _tz
    jst = _tz(timedelta(hours=9))
    year = d.year
    # SS開催月（降順）で、dより前に始まったSSのうち最も新しいものを探す
    candidates = []
    for y in (year, year - 1):
        for m in (12, 9, 6, 3):
            start = datetime(y, m, 4, 20, 0, 0, tzinfo=jst)
            end = datetime(y, m, 11, 2, 0, 0, tzinfo=jst)
            candidates.append((f"{y}-{m:02d}", start, end))
    candidates.sort(key=lambda c: c[1], reverse=True)
    for key, start, end in candidates:
        if start <= d:
            return (key, start, end)
    return None


async def fetch_ss_sales(
    service_secret: str,
    license_key: str,
    ss_start: datetime,
    ss_end: datetime,
) -> dict:
    """SS期間[ss_start, ss_end]のSKU別販売数を集計して返す。
    戻り値: {sku: qty, ...}"""
    headers = _auth_header(service_secret, license_key)
    order_numbers = await _collect_order_numbers(headers, ss_start, ss_end)

    sku_daily: dict[str, dict] = {}
    sem = asyncio.Semaphore(GETORDER_CONCURRENCY)
    batches = [order_numbers[i:i + BATCH_SIZE] for i in range(0, len(order_numbers), BATCH_SIZE)]
    now = datetime.now()
    await asyncio.gather(*[_process_batch(headers, b, sku_daily, now, sem) for b in batches])

    # 期間内の合計のみ集計（_process_batchは注文日で日別格納するが、収集対象が期間内注文のため全合算でよい）
    sku_qty: dict[str, int] = {}
    for sku, daily in sku_daily.items():
        sku_qty[sku] = sum(daily.values())
    return sku_qty


async def fetch_sales_by_sku(
    service_secret: str,
    license_key: str,
    days: int = 60,
    include_daily: bool = False,
    order_qty_cap: int = 0,
) -> dict | tuple:
    """
    過去N日間の受注データを取得し、SKUごとの販売数を返す。
    楽天APIは63日以内の制限があるため60日ずつ分割してリクエストする。
    注文番号は全件メモリに溜めず、ページ取得のたびに即時 getOrder 処理してメモリを節約する。
    include_daily=True の場合、(sku_sales, sku_daily) のタプルを返す。
    """
    headers = _auth_header(service_secret, license_key)
    from datetime import timezone
    now = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=9)))
    cutoff_recent = now - timedelta(days=30)
    cutoff_prev   = now - timedelta(days=60)

    sku_daily: dict[str, dict] = {}
    seen_orders: set[str] = set()  # 重複注文番号の除去
    all_order_numbers: list[str] = []

    # 1) searchOrderで全注文番号を収集（軽量・順次）
    MAX_DAYS = 60
    fetched_days = 0
    while fetched_days < days:
        chunk = min(MAX_DAYS, days - fetched_days)
        chunk_end   = now - timedelta(days=fetched_days)
        chunk_start = now - timedelta(days=fetched_days + chunk)

        page = 1
        while True:
            search_body = {
                "dateType": 1,
                "startDatetime": chunk_start.strftime("%Y-%m-%dT00:00:00+0900"),
                "endDatetime":   chunk_end.strftime("%Y-%m-%dT23:59:59+0900"),
                "PaginationRequestModel": {
                    "requestRecordsAmount": 100,
                    "requestPage": page,
                },
            }
            # 楽天はたまに 500「不明なエラー」を返す（取り直すと通る）。
            # 1回の失敗で毎晩の同期全体を落とさないよう、間をあけて取り直す
            for attempt in range(4):
                async with httpx.AsyncClient(timeout=30) as client:
                    res = await client.post(
                        f"{RMS_BASE}/2.0/order/searchOrder",
                        headers={**headers, "Content-Type": "application/json; charset=utf-8"},
                        content=json.dumps(search_body, ensure_ascii=False).encode("utf-8"),
                    )
                if res.is_success or res.status_code < 500 or attempt == 3:
                    break
                await asyncio.sleep(5 * (attempt + 1))
            if not res.is_success:
                raise Exception(f"searchOrder HTTP {res.status_code} (page {page}): {res.text}")
            data = res.json()

            for item in data.get("orderNumberList") or []:
                num = item if isinstance(item, str) else (
                    item.get("orderNumber") or item.get("order_number") or item.get("id") or ""
                )
                num = str(num)
                if num and num not in seen_orders:
                    seen_orders.add(num)
                    all_order_numbers.append(num)

            pagination = data.get("PaginationResponseModel") or {}
            if page >= pagination.get("totalPages", 1):
                break
            page += 1

        fetched_days += chunk

    # 2) getOrderをBATCH_SIZE件ずつ並列取得してsku_dailyへ集計
    sem = asyncio.Semaphore(GETORDER_CONCURRENCY)
    batches = [all_order_numbers[i:i + BATCH_SIZE] for i in range(0, len(all_order_numbers), BATCH_SIZE)]
    await asyncio.gather(*[_process_batch(headers, b, sku_daily, now, sem, order_qty_cap=order_qty_cap) for b in batches])

    # 3) 集計
    sku_sales: dict[str, dict] = {}
    for sku, daily in sku_daily.items():
        recent = prev = total = 0
        for day_str, qty in daily.items():
            try:
                d = datetime.strptime(day_str, "%Y-%m-%d").date()
            except Exception:
                continue
            total += qty
            # cutoffはタイムゾーン付き(JST)なので .date() 同士で比較する
            if d >= cutoff_recent.date():
                recent += qty
            elif d >= cutoff_prev.date():
                prev += qty
        sku_sales[sku] = {
            "recent": recent,
            "prev": prev,
            "total_90": total,
            "stockout_days": 0,
        }

    if include_daily:
        return sku_sales, sku_daily
    return sku_sales


async def fetch_inventory_from_rms(
    service_secret: str,
    license_key: str,
    items: list[dict],  # [{"manage_number": "y49", "variant_id": "y49_pink2"}, ...]
) -> dict:
    """
    RMSから在庫数を一括取得する。
    戻り値: {"{db_sku}": quantity, ...}
    db_skuはitemsのvariant_idと一致する（RMSのvariantIdと異なる場合あり）
    """
    headers = {**_auth_header(service_secret, license_key), "Content-Type": "application/json"}
    result = {}

    # 商品管理番号が1文字以下のものは外す。RMSは2バイト未満を受け付けず、
    # 1件でも混ざると1000件まるごと400で落ちる（= 在庫の読み戻しが全部止まる）。
    # 梱包資材（z_bag_*）のように楽天に出していないSKUは商品管理番号を持たず、
    # sku.split("_")[0] が "z" になってここに来ていた。
    bad = {(it.get("variant_id") or "?") for it in items
           if len((it.get("manage_number") or "").strip()) < 2}
    if bad:
        # 1分ごとの巡回なので、同じ顔ぶれのうちは黙る。増減したときだけ出す
        global _skipped_skus
        if bad != _skipped_skus:
            _skipped_skus = bad
            logger.warning(
                "[RMS在庫取得] 商品管理番号が短いSKUを除外: %d件 %s",
                len(bad), ", ".join(sorted(bad)[:10]))
        items = [it for it in items if len((it.get("manage_number") or "").strip()) >= 2]
    elif _skipped_skus:
        _skipped_skus = set()
        logger.warning("[RMS在庫取得] 商品管理番号が短いSKUは無くなりました")

    # 1000件ずつ分割してリクエスト
    for i in range(0, len(items), 1000):
        chunk = items[i:i + 1000]
        # RMSへのリクエスト: manageNumber単品商品はvariantIdがSKUと異なる場合がある
        # variant_id == manage_numberの場合（s08-2など）、RMSはvariantIdを無視してmanageNumber配下を全返却する
        # そのためmanageNumberが同一でvariant_idが異なるケースを追跡するマップを作成
        # key: (manageNumber, variantId_sent) -> db_sku
        req_map: dict[tuple, str] = {}
        rms_items = []
        for item in chunk:
            mn = item["manage_number"]
            vi = item["variant_id"]
            req_map[(mn, vi)] = vi  # デフォルトはvariant_idをDBのSKUとして使う
            rms_items.append({"manageNumber": mn, "variantId": vi})

        body = json.dumps({"inventories": rms_items}, ensure_ascii=False).encode("utf-8")

        async with httpx.AsyncClient(timeout=30) as client:
            res = await client.post(
                f"{RMS_BASE}/2.0/inventories/bulk-get",
                headers=headers,
                content=body,
            )
            if not res.is_success:
                raise Exception(f"bulk-get HTTP {res.status_code}: {res.text[:200]}")
            data = res.json()

        # manageNumberとvariantIdの両方でDBのSKUを逆引きできるようにする
        # variant_id == manage_numberのケース（s08-2など）はmanageNumberでマッチ
        mn_to_db_sku: dict[str, str] = {}
        for item in chunk:
            mn = item["manage_number"]
            vi = item["variant_id"]
            if vi == mn:
                mn_to_db_sku[mn] = vi

        for inv in data.get("inventories", []):
            rms_mn = inv.get("manageNumber", "")
            rms_vi = inv.get("variantId", "")
            qty = inv["quantity"]
            # まずvariantIdで直接マッチ（通常ケース: y49_pink2など）
            if (rms_mn, rms_vi) in req_map:
                result[req_map[(rms_mn, rms_vi)]] = qty
            # variantIdがリクエストと異なるがmanageNumberが一致するケース（s08-2など）
            elif rms_mn in mn_to_db_sku:
                result[mn_to_db_sku[rms_mn]] = qty
            else:
                result[rms_vi] = qty

    return result


async def push_inventory_to_rms(
    service_secret: str,
    license_key: str,
    items: list[dict],  # [{"manage_number": "y49", "variant_id": "y49_pink2", "quantity": 16}, ...]
) -> dict:
    """
    在庫数をRMSに一括反映する。
    items: manage_number, variant_id, quantity を含む辞書のリスト
    戻り値: {"ok": int, "fail": int, "errors": [...]}
    """
    # 本番連動を開始するまでは楽天RMSへ書き込まない（RMS_PUSH_ENABLED=false）。
    # 書き込もうとした内容はログに残し、実際のPUTはスキップする。
    if not RMS_PUSH_ENABLED:
        import logging
        logging.getLogger("rakuten").warning(
            f"[RMS push 無効化中] 楽天への在庫書き込みをスキップしました（{len(items)}件）。"
            f"有効化するには環境変数 RMS_PUSH_ENABLED=true を設定してください。"
        )
        return {"ok": 0, "fail": 0, "errors": [], "skipped": len(items), "push_disabled": True}

    headers = {**_auth_header(service_secret, license_key), "Content-Type": "application/json"}
    ok = 0
    fail = 0
    errors = []
    details = []

    import asyncio

    import random

    async def _push_one(client, item):
        manage_number = item["manage_number"]
        variant_id = item["variant_id"]
        quantity = item["quantity"]
        url = f"{RMS_BASE}/2.0/inventories/manage-numbers/{manage_number}/variants/{variant_id}"
        body = json.dumps({"mode": "ABSOLUTE", "quantity": quantity}, ensure_ascii=False).encode("utf-8")
        last_status = None
        last_detail = None
        for attempt in range(PUSH_MAX_ATTEMPTS):
            try:
                res = await client.put(url, headers=headers, content=body)
                last_status = res.status_code
                if res.status_code == 204:
                    return ("ok", variant_id, quantity, 204, None, attempt + 1)
                if res.status_code == 429 or 500 <= res.status_code < 600:
                    last_detail = "429 Rate Limit" if res.status_code == 429 else res.text[:100]
                    # Retry-Afterがあれば従う。無ければ指数バックオフ＋ジッタ
                    # （同時に弾かれた複数SKUが一斉に再送して再び429になるのを避ける）
                    retry_after = res.headers.get("Retry-After")
                    try:
                        wait = float(retry_after) if retry_after else 0
                    except ValueError:
                        wait = 0
                    if wait <= 0:
                        wait = min(2 ** attempt, 30) + random.uniform(0, 1.0)
                    await asyncio.sleep(wait)
                    continue
                return ("fail", variant_id, quantity, res.status_code, res.text[:100], attempt + 1)
            except Exception as e:
                last_detail = str(e)
                await asyncio.sleep(min(2 ** attempt, 30) + random.uniform(0, 1.0))
        return ("fail", variant_id, quantity, last_status,
                last_detail or "too many retries", PUSH_MAX_ATTEMPTS)

    async with httpx.AsyncClient(timeout=30) as client:
        for i in range(0, len(items), PUSH_CONCURRENCY):
            batch = items[i:i + PUSH_CONCURRENCY]
            if i > 0:
                await asyncio.sleep(PUSH_BATCH_INTERVAL)
            results = await asyncio.gather(*[_push_one(client, item) for item in batch])
            for status, sku, qty, http_status, detail, attempts in results:
                details.append({"sku": sku, "qty": qty, "http": http_status, "ok": status == "ok", "attempts": attempts})
                if status == "ok":
                    ok += 1
                else:
                    fail += 1
                    errors.append({"sku": sku, "detail": detail, "attempts": attempts})

    return {"ok": ok, "fail": fail, "errors": errors, "details": details}


async def push_inventory_and_record(
    service_secret: str,
    license_key: str,
    items: list[dict],
    source: str,
    source_label: str = "",
    event_id: str | None = None,
) -> dict:
    """push_inventory_to_rms の結果をDBへ記録するラッパー。

    バックグラウンド実行だと戻り値が捨てられ失敗が消えてしまうため、
    在庫反映は必ずこの関数を通して失敗を rms_push_failures に残す。
    成功したSKUは、過去に記録された未解決の失敗を解決済みにする。
    """
    result = await push_inventory_to_rms(service_secret, license_key, items)
    try:
        _record_push_result(result, items, source, source_label, event_id)
    except Exception as e:
        import logging
        logging.getLogger("rakuten").warning(f"RMS push結果の記録に失敗: {e}")
    return result


def _record_push_result(
    result: dict,
    items: list[dict],
    source: str,
    source_label: str,
    event_id: str | None,
) -> None:
    from datetime import timezone as _tz
    from app.core.database import SessionLocal
    from app.models.rms_push_failure import RmsPushFailure

    details = result.get("details") or []
    if not details:
        return

    qty_by_sku = {i["variant_id"]: i.get("quantity", 0) for i in items}
    mn_by_sku = {i["variant_id"]: i.get("manage_number", "") for i in items}
    err_by_sku = {e.get("sku"): e for e in (result.get("errors") or [])}

    db = SessionLocal()
    try:
        now = datetime.now(_tz.utc)
        for d in details:
            sku = d.get("sku")
            if not sku:
                continue
            if d.get("ok"):
                # 後続のpushで届いたので、未解決の失敗を解決済みにする
                db.query(RmsPushFailure).filter(
                    RmsPushFailure.sku == sku,
                    RmsPushFailure.resolved == False,
                ).update({"resolved": True, "resolved_at": now})
                continue

            err = err_by_sku.get(sku) or {}
            existing = db.query(RmsPushFailure).filter(
                RmsPushFailure.sku == sku,
                RmsPushFailure.resolved == False,
            ).first()
            if existing:
                # 同じSKUの未解決失敗は増やさず最新状態に更新する
                existing.quantity = qty_by_sku.get(sku, existing.quantity)
                existing.manage_number = mn_by_sku.get(sku, existing.manage_number)
                existing.http_status = d.get("http")
                existing.detail = err.get("detail") or existing.detail
                existing.attempts = d.get("attempts") or existing.attempts
                if event_id:
                    existing.event_id = event_id
                existing.source = source
                existing.source_label = source_label or existing.source_label
            else:
                db.add(RmsPushFailure(
                    event_id=event_id,
                    source=source,
                    source_label=source_label,
                    sku=sku,
                    manage_number=mn_by_sku.get(sku, ""),
                    quantity=qty_by_sku.get(sku, 0),
                    http_status=d.get("http"),
                    detail=err.get("detail"),
                    attempts=d.get("attempts") or 0,
                    resolved=False,
                ))
        db.commit()
    finally:
        db.close()


async def fetch_recent_orders(
    service_secret: str,
    license_key: str,
    minutes: int = 3,
) -> tuple[dict, list, set]:
    """
    直近N分の注文を取得し、注文番号別のSKU数量とキャンセル注文番号を返す。
    戻り値: (orders_by_num, order_numbers, cancelled_order_numbers)
      orders_by_num: {order_number: {sku: qty}} — キャンセル含む全注文のSKU数量
      order_numbers: searchOrderが返した全注文番号リスト
      cancelled_order_numbers: orderProgress==900のキャンセル注文番号セット
    """
    headers = _auth_header(service_secret, license_key)
    from datetime import timezone
    now = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=9)))
    start = now - timedelta(minutes=minutes)

    order_numbers = []
    page = 1
    while True:
        body = {
            "dateType": 1,
            "startDatetime": start.strftime("%Y-%m-%dT%H:%M:%S+0900"),
            "endDatetime":   now.strftime("%Y-%m-%dT%H:%M:%S+0900"),
            "PaginationRequestModel": {"requestRecordsAmount": 100, "requestPage": page},
        }
        async with httpx.AsyncClient(timeout=30) as client:
            res = await client.post(
                f"{RMS_BASE}/2.0/order/searchOrder",
                headers={**headers, "Content-Type": "application/json; charset=utf-8"},
                content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            )
            if not res.is_success:
                break
            data = res.json()

        page_orders = []
        for item in (data.get("orderNumberList") or []):
            num = item if isinstance(item, str) else (
                item.get("orderNumber") or item.get("order_number") or ""
            )
            if num:
                page_orders.append(str(num))

        order_numbers.extend(page_orders)

        if len(page_orders) < 100 or page >= 10:
            break
        page += 1

    if not order_numbers:
        return {}, [], set()

    orders_by_num: dict[str, dict[str, int]] = {}
    cancelled_order_numbers: set[str] = set()
    for i in range(0, len(order_numbers), BATCH_SIZE):
        batch = order_numbers[i:i + BATCH_SIZE]
        async with httpx.AsyncClient(timeout=30) as client:
            res = await client.post(
                f"{RMS_BASE}/2.0/order/getOrder",
                headers={**headers, "Content-Type": "application/json; charset=utf-8"},
                content=json.dumps({"orderNumberList": batch, "version": 10}, ensure_ascii=False).encode("utf-8"),
            )
            if not res.is_success:
                continue
            detail = res.json()
        for order in detail.get("OrderModelList", []):
            order_num = str(order.get("orderNumber") or "")
            is_cancelled = order.get("orderProgress", 0) == 900
            if is_cancelled:
                cancelled_order_numbers.add(order_num)
            sku_map: dict[str, int] = {}
            for package in order.get("PackageModelList", []):
                for item in package.get("ItemModelList", []):
                    qty = item.get("units", 1) or 1
                    sku_list = item.get("SkuModelList") or []
                    skus = [s.get("variantId", "") for s in sku_list if s.get("variantId")]
                    if not skus:
                        skus = [item.get("manageNumber", "") or item.get("itemNumber", "")]
                    for sku in skus:
                        if not sku:
                            continue
                        sku_map[sku] = sku_map.get(sku, 0) + qty
            if order_num and sku_map:
                orders_by_num[order_num] = sku_map

    return orders_by_num, order_numbers, cancelled_order_numbers


async def test_connection(service_secret: str, license_key: str) -> dict:
    """接続テスト - 注文検索APIで確認"""
    headers = _auth_header(service_secret, license_key)
    now = datetime.now()
    body = {
        "dateType": 1,
        "startDatetime": (now - timedelta(days=1)).strftime("%Y-%m-%dT00:00:00+0900"),
        "endDatetime": now.strftime("%Y-%m-%dT23:59:59+0900"),
        "orderProgressList": [100],
        "PaginationRequestModel": {"requestRecordsAmount": 1, "requestPage": 1},
    }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            res = await client.post(
                f"{RMS_BASE}/2.0/order/searchOrder",
                headers={**headers, "Content-Type": "application/json; charset=utf-8"},
                content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            )
        if res.status_code == 200:
            return {"ok": True, "status": res.status_code}
        else:
            return {"ok": False, "status": res.status_code, "detail": res.text[:200]}
    except Exception as e:
        return {"ok": False, "status": 0, "detail": str(e)}


# ---------- 発送処理（発送待ちの確認と発送完了報告） ----------
#
# RMSの画面は一度に299件しかメールを送れない（この店舗だけの不具合）。
# APIは画面を通らないのでその制限を受けない。
#
# 発送完了報告は updateOrderShippingAsync（1回100注文まで・非同期）。
# 伝票番号はCSVで先に入れてあるので、ここでやるのは「注文を締める」こと。
# shippingDetailId を指定せずに送ると発送情報が「追加」になり、伝票番号が
# 二重に並ぶ。必ず getOrder で既存のIDを読んでから更新する。

SHIPPING_BATCH = 100          # updateOrderShippingAsync の上限
# getOrder は1回100件まで。発送待ちは数百件あるので上限で取る
GET_ORDER_BATCH = 100
_API_INTERVAL_SEC = 1.0       # 仕様書「1秒に1リクエストまでを目安に」


async def _post_rms(path: str, body: dict, headers: dict, timeout: int = 60):
    async with httpx.AsyncClient(timeout=timeout) as client:
        return await client.post(
            f"{RMS_BASE}{path}",
            headers={**headers, "Content-Type": "application/json; charset=utf-8"},
            content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        )


def _walk_sub_statuses(node, out: dict):
    """応答のどこにサブステータスが入っていても拾えるようにする。

    入れ子の名前（SubStatusModelList など）が仕様と違っていても、
    subStatusId と subStatusName の組を見つけたら拾う。
    """
    if isinstance(node, dict):
        sid = name = None
        for k, v in node.items():
            kl = k.lower().replace("_", "")
            if kl in ("substatusid", "id") and isinstance(v, (int, str)):
                sid = str(v)
            elif kl in ("substatusname", "name") and isinstance(v, str):
                name = v
        if sid is not None and name:
            out.setdefault(sid, name)
        for v in node.values():
            _walk_sub_statuses(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk_sub_statuses(v, out)


async def fetch_sub_statuses(service_secret: str, license_key: str) -> dict:
    """店舗が設定したサブステータスの一覧（本日発送分・あざみ分など）。

    仕様書に応答の形が載っていないので、叩いてみて中を探す。
    取れなかったときに黙って番号表示にならないよう、様子も一緒に返す。
    """
    headers = _auth_header(service_secret, license_key)
    attempts = [
        ("POST", "/2.0/order/getSubStatusList", {}),
        ("POST", "/2.0/order/getSubStatusList/", {}),
        ("POST", "/2.0/order/getSubStatusList",
         {"PaginationRequestModel": {"requestRecordsAmount": 100,
                                     "requestPage": 1}}),
        ("GET", "/2.0/order/getSubStatusList", None),
    ]
    debug = []
    for method, path, body in attempts:
        try:
            if method == "GET":
                async with httpx.AsyncClient(timeout=30) as client:
                    res = await client.get(f"{RMS_BASE}{path}", headers=headers)
            else:
                res = await _post_rms(path, body, headers, timeout=30)
        except Exception as e:
            debug.append({"m": method, "path": path, "error": type(e).__name__})
            continue
        info = {"m": method, "path": path, "status": res.status_code}
        if res.is_success:
            try:
                data = res.json()
            except Exception:
                data = {}
            found: dict = {}
            _walk_sub_statuses(data, found)
            # 中身の頭を持ち帰る。項目名が仕様と違っていても、これを見れば直せる
            info["sample"] = str(data)[:300]
            debug.append({**info, "found": len(found)})
            if found:
                return {"items": [{"id": k, "name": v} for k, v in found.items()],
                        "debug": debug}
        else:
            info["body"] = str(res.text)[:200]
            debug.append(info)
        await asyncio.sleep(_API_INTERVAL_SEC)
    return {"items": [], "debug": debug}


async def check_api_allowed(service_secret: str, license_key: str) -> dict:
    """使いたいAPIが、この店舗の鍵で通るかだけを確かめる。

    サブステータス一覧のAPIが401（権限なし）だったので、他も使えるとは
    限らない。中身が空のリクエストを1本ずつ投げて、返ってくるのが
    「権限がない」か「内容が不正」かを見る。空なので注文は何も変わらない。

    ・発送完了報告  updateOrderShippingAsync  → 発送メール
    ・注文確認      confirmOrder              → 受注承諾メール
    """
    headers = _auth_header(service_secret, license_key)
    targets = [
        ("shipping", "発送完了報告（発送メール）",
         "/2.0/order/updateOrderShippingAsync/", {"OrderShippingModelList": []}),
        ("confirm", "注文確認（受注承諾メール）",
         "/2.0/order/confirmOrder/", {"orderNumberList": []}),
    ]
    out = {}
    for key, label, path, body in targets:
        try:
            res = await _post_rms(path, body, headers, timeout=30)
        except Exception as e:
            out[key] = {"label": label, "ok": False, "status": 0,
                        "body": type(e).__name__}
            continue
        text = str(res.text)[:300]
        # 401 は権限が無い。それ以外（400や、200で内容エラー）は口が開いている
        denied = res.status_code == 401 or "Un-Authorised" in text
        out[key] = {"label": label, "ok": not denied,
                    "status": res.status_code, "body": text}
        await asyncio.sleep(_API_INTERVAL_SEC)
    return out


def _shipping_rows(order: dict) -> list[dict]:
    """注文の中の発送情報。送付先（basketId）ごとに1つ以上ある。

    発送完了報告に要るのは basketId と shippingDetailId。項目名が仕様と
    違っていても気づけるよう、拾えたかどうかを呼び出し側で数えている。
    """
    rows = []
    for pkg in order.get("PackageModelList") or []:
        basket_id = pkg.get("basketId")
        ships = pkg.get("ShippingModelList") or []
        if not ships:
            rows.append({"basket_id": basket_id, "shipping_detail_id": None,
                         "delivery_company": "", "shipping_number": "",
                         "shipping_date": ""})
            continue
        for sh in ships:
            rows.append({
                "basket_id": basket_id,
                "shipping_detail_id": sh.get("shippingDetailId"),
                "delivery_company": str(sh.get("deliveryCompany") or ""),
                "shipping_number": str(sh.get("shippingNumber") or ""),
                "shipping_date": str(sh.get("shippingDate") or ""),
            })
    return rows


async def fetch_shipping_targets(service_secret: str, license_key: str,
                                 days: int = 45) -> dict:
    """発送待ち（orderProgress=300）の注文を、発送情報つきで取ってくる。

    伝票番号が入っているか、どのサブステータスかを画面で見るためのもの。
    ここで basketId と shippingDetailId が取れていれば、そのまま発送完了
    報告に回せる。
    """
    headers = _auth_header(service_secret, license_key)
    now = datetime.now(timezone(timedelta(hours=9)))
    start = now - timedelta(days=days)

    order_numbers: list[str] = []
    page = 1
    while page <= 30:
        body = {
            "dateType": 1,
            "startDatetime": start.strftime("%Y-%m-%dT00:00:00+0900"),
            "endDatetime": now.strftime("%Y-%m-%dT%H:%M:%S+0900"),
            "orderProgressList": [300],       # 発送待ち
            "PaginationRequestModel": {"requestRecordsAmount": 1000,
                                       "requestPage": page},
        }
        res = await _post_rms("/2.0/order/searchOrder", body, headers)
        if not res.is_success:
            break
        data = res.json()
        nums = []
        for item in (data.get("orderNumberList") or []):
            num = item if isinstance(item, str) else (item.get("orderNumber") or "")
            if num:
                nums.append(str(num))
        order_numbers.extend(nums)
        pag = data.get("PaginationResponseModel") or {}
        if page >= (pag.get("totalPages") or 1) or not nums:
            break
        page += 1
        await asyncio.sleep(_API_INTERVAL_SEC)

    orders = []
    found_basket = found_detail = 0
    for i in range(0, len(order_numbers), GET_ORDER_BATCH):
        batch = order_numbers[i:i + GET_ORDER_BATCH]
        res = await _post_rms("/2.0/order/getOrder",
                              {"orderNumberList": batch, "version": 10}, headers)
        if not res.is_success:
            continue
        for o in (res.json().get("OrderModelList") or []):
            ships = _shipping_rows(o)
            if any(s["basket_id"] is not None for s in ships):
                found_basket += 1
            if any(s["shipping_detail_id"] is not None for s in ships):
                found_detail += 1
            orderer = o.get("OrdererModel") or {}
            orders.append({
                "order_number": str(o.get("orderNumber") or ""),
                "order_date": str(o.get("orderDatetime") or "")[:10],
                "sub_status_id": o.get("subStatusId"),
                "sub_status_name": o.get("subStatusName") or "",
                "delivery_name": o.get("deliveryName") or "",
                "orderer": f"{orderer.get('familyName') or ''}{orderer.get('firstName') or ''}",
                "total_price": o.get("totalPrice"),
                "shipments": ships,
                # 伝票番号がひとつでも入っていれば、発送完了報告に出せる
                "has_number": any(s["shipping_number"] for s in ships),
            })
        if i + GET_ORDER_BATCH < len(order_numbers):
            await asyncio.sleep(_API_INTERVAL_SEC)

    return {
        "orders": orders,
        "total": len(orders),
        # 項目名が仕様と違っていたらここが0になる。気づかず進まないための印
        "diagnostics": {"with_basket_id": found_basket,
                        "with_shipping_detail_id": found_detail},
    }


# ---------- 発送完了報告・注文確認（メールの送信） ----------
#
# RMSの画面は一度に299件しかメールを送れない。APIは画面を通らないので
# その制限を受けない。送るのは次の2つだけ。
#   ・発送メール    updateOrderShippingAsync（100注文ずつ・非同期）
#   ・受注承諾メール confirmOrder
#
# メールの文面は楽天側のテンプレート。こちらからは「報告する」だけで、
# 実際に送るのは楽天。


def _messages(res) -> list[dict]:
    """応答の MessageModelList を取り出す。形が違っても落ちない。"""
    try:
        data = res.json()
    except Exception:
        return [{"messageType": "ERROR", "message": str(res.text)[:200]}]
    if isinstance(data, dict):
        return data.get("MessageModelList") or []
    return []


async def confirm_orders(service_secret: str, license_key: str,
                         order_numbers: list[str]) -> dict:
    """注文確認（受注承諾メール）。100件ずつ送る。"""
    headers = _auth_header(service_secret, license_key)
    ok, errors = 0, []
    for i in range(0, len(order_numbers), SHIPPING_BATCH):
        chunk = order_numbers[i:i + SHIPPING_BATCH]
        try:
            res = await _post_rms("/2.0/order/confirmOrder/",
                                  {"orderNumberList": chunk}, headers)
        except Exception as e:
            errors.append({"order_number": "", "message": f"通信に失敗しました（{type(e).__name__}）"})
            continue
        bad = 0
        for m in _messages(res):
            if (m.get("messageType") or "").upper() == "ERROR":
                bad += 1
                errors.append({"order_number": m.get("orderNumber") or "",
                               "message": m.get("message") or "",
                               "code": m.get("messageCode") or ""})
        ok += max(0, len(chunk) - bad)
        if i + SHIPPING_BATCH < len(order_numbers):
            await asyncio.sleep(_API_INTERVAL_SEC)
    return {"ok": ok, "errors": errors}


async def report_shipping(service_secret: str, license_key: str,
                          models: list[dict]) -> dict:
    """発送完了報告（発送メール）。100注文ずつ、非同期で投げる。

    models は仕様書どおりの OrderShippingModel の並び。
    受付だけが同期で返り、実際の反映は非同期なので requestId を持ち帰る。
    """
    headers = _auth_header(service_secret, license_key)
    request_ids, errors = [], []
    for i in range(0, len(models), SHIPPING_BATCH):
        chunk = models[i:i + SHIPPING_BATCH]
        try:
            res = await _post_rms("/2.0/order/updateOrderShippingAsync/",
                                  {"OrderShippingModelList": chunk}, headers)
        except Exception as e:
            errors.append({"order_number": "",
                           "message": f"通信に失敗しました（{type(e).__name__}）"})
            continue
        for m in _messages(res):
            if (m.get("messageType") or "").upper() == "ERROR":
                errors.append({"order_number": m.get("orderNumber") or "",
                               "message": m.get("message") or "",
                               "code": m.get("messageCode") or ""})
            elif m.get("requestId"):
                request_ids.append(m["requestId"])
        if i + SHIPPING_BATCH < len(models):
            await asyncio.sleep(_API_INTERVAL_SEC)
    return {"request_ids": request_ids, "errors": errors,
            "sent": len(models) - len({e["order_number"] for e in errors if e["order_number"]})}


async def get_shipping_result(service_secret: str, license_key: str,
                              request_id: str) -> dict:
    """発送完了報告（非同期）の処理結果。30日間は見られる。"""
    headers = _auth_header(service_secret, license_key)
    res = await _post_rms("/2.0/order/getResultUpdateOrderShippingAsync/",
                          {"requestId": request_id}, headers)
    try:
        data = res.json()
    except Exception:
        data = {"raw": str(res.text)[:300]}
    return {"status": res.status_code, "data": data}


# ---------- 1日ぶんの発送件数と売上金額 ----------
#
# 「その日に何件出して、いくらだったか」を日ごとに数える。
# 発送日は注文の中の ShippingModel にしか入っていないので、注文日で拾って
# きてから発送日で並べ直す。注文日と発送日は数日ずれるため、注文日の範囲は
# 前後に少し広げて取る。
#
# 1注文に送付先が複数あることがある（同梱を分けた場合）。注文の件数と
# 送付先の件数を分けて数える。金額は注文に1回だけ足す。

# 注文日をどれだけ前に広げるか。船便でも国内発送なので、これだけあれば足りる
ORDER_DATE_MARGIN_DAYS = 45


def _order_amounts(o: dict) -> tuple:
    """請求金額と商品代。項目が無いときは0にする。"""
    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0
    total = num(o.get("totalPrice"))
    goods = num(o.get("goodsPrice"))
    return total, goods


async def fetch_shipping_daily(service_secret: str, license_key: str,
                               start, end, on_progress=None) -> dict:
    """発送日ごとに、件数と金額を数える。

    start / end は発送日の範囲（date）。注文日はそこから前後に広げて拾う。
    重いので、呼び出し側で月ごとに区切って使う。
    """
    headers = _auth_header(service_secret, license_key)
    o_from = start - timedelta(days=ORDER_DATE_MARGIN_DAYS)
    o_to = end + timedelta(days=1)

    # searchOrder は1回につき63日まで。発送日の前後に広げたぶんを足すと
    # ひと月でも超えるので、60日ずつに区切って聞く
    order_numbers: list[str] = []
    seen: set[str] = set()
    win_start = o_from
    while win_start <= o_to:
        win_end = min(o_to, win_start + timedelta(days=59))
        page = 1
        while page <= 30:
            body = {
                "dateType": 1,                       # 注文日
                "startDatetime": win_start.strftime("%Y-%m-%dT00:00:00+0900"),
                "endDatetime": win_end.strftime("%Y-%m-%dT23:59:59+0900"),
                "PaginationRequestModel": {"requestRecordsAmount": 1000,
                                           "requestPage": page},
            }
            res = await _post_rms("/2.0/order/searchOrder", body, headers)
            if not res.is_success:
                # 黙って終わると「0件」に見えて、何が起きたのか分からない
                raise Exception(
                    f"searchOrder HTTP {res.status_code}: {res.text[:300]}")
            data = res.json()
            nums = []
            for item in (data.get("orderNumberList") or []):
                num = item if isinstance(item, str) else (item.get("orderNumber") or "")
                num = str(num or "")
                if num and num not in seen:
                    seen.add(num)
                    nums.append(num)
            order_numbers.extend(nums)
            pag = data.get("PaginationResponseModel") or {}
            if page >= (pag.get("totalPages") or 1):
                break
            page += 1
            await asyncio.sleep(_API_INTERVAL_SEC)
        win_start = win_end + timedelta(days=1)
        await asyncio.sleep(_API_INTERVAL_SEC)

    days: dict = {}
    done = 0
    for i in range(0, len(order_numbers), GET_ORDER_BATCH):
        batch = order_numbers[i:i + GET_ORDER_BATCH]
        res = await _post_rms("/2.0/order/getOrder",
                              {"orderNumberList": batch, "version": 10}, headers)
        if res.is_success:
            for o in (res.json().get("OrderModelList") or []):
                # キャンセル確定（900）は売上にしない
                if o.get("orderProgress") == 900:
                    continue
                total, goods = _order_amounts(o)
                # その注文の発送日を集める。複数の送付先がばらばらの日に
                # 出ることがあるので、注文はいちばん早い日に数える
                ship_days = []
                for pkg in (o.get("PackageModelList") or []):
                    for sh in (pkg.get("ShippingModelList") or []):
                        d = str(sh.get("shippingDate") or "")[:10]
                        if d:
                            ship_days.append(d)
                if not ship_days:
                    continue
                first = min(ship_days)
                for d in ship_days:
                    if start.isoformat() <= d <= end.isoformat():
                        row = days.setdefault(d, {"order_count": 0,
                                                  "package_count": 0,
                                                  "total_price": 0.0,
                                                  "goods_price": 0.0})
                        row["package_count"] += 1
                if not (start.isoformat() <= first <= end.isoformat()):
                    continue
                row = days.setdefault(first, {"order_count": 0,
                                              "package_count": 0,
                                              "total_price": 0.0,
                                              "goods_price": 0.0})
                row["order_count"] += 1
                row["total_price"] += total
                row["goods_price"] += goods
        done += len(batch)
        if on_progress:
            on_progress(done, len(order_numbers))
        if i + GET_ORDER_BATCH < len(order_numbers):
            await asyncio.sleep(_API_INTERVAL_SEC)

    return {"days": days, "orders_seen": len(order_numbers)}


# ---------- 売上管理の受注データをAPIから作る ----------
#
# これまではRMSから受注CSVを落として上げてもらっていた。受注APIから同じ
# 内容を作れるので、その手間をなくす。
#
# 取り込み側（rakuten_sales_import）はCSVの列名で読むので、こちらも
# 同じ列名の辞書を作って渡す。あとの計算には一切手を入れない。
#
# 項目名が仕様と違っていても気づけるよう、どの列を何から作れたかを
# 一緒に返す。ポイント倍率が取れないと利益が多めに出てしまうため。

# 1つの値に対して、あり得る項目名を順に試す。最初に見つかったものを使う
_ORDER_FIELD_CANDIDATES = {
    "ポイント倍率": ("pointRate", "pointMagnification", "pointTimes"),
    "利用端末": ("deviceType", "terminal", "deviceId"),
    "店舗発行クーポン利用額": ("couponShopPrice", "couponShopTotalPrice",
                               "shopCouponTotalPrice"),
    "クーポン利用総額": ("couponAllTotalPrice", "couponTotalPrice"),
}


def _pick(d: dict, names) -> tuple:
    for n in names:
        if isinstance(d, dict) and d.get(n) is not None:
            return d[n], n
    return None, None


async def fetch_order_rows(service_secret: str, license_key: str,
                           year: int, month: int) -> dict:
    """その月の注文を、受注CSVと同じ列の形で返す。

    CSVは注文日で落としているので、こちらも注文日で拾う。
    """
    headers = _auth_header(service_secret, license_key)
    start = datetime(year, month, 1, tzinfo=timezone(timedelta(hours=9)))
    nxt = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    end = nxt - timedelta(seconds=1)

    order_numbers: list[str] = []
    page = 1
    while page <= 30:
        body = {
            "dateType": 1,                       # 注文日
            "startDatetime": start.strftime("%Y-%m-%dT00:00:00+0900"),
            "endDatetime": end.strftime("%Y-%m-%dT%H:%M:%S+0900"),
            "PaginationRequestModel": {"requestRecordsAmount": 1000,
                                       "requestPage": page},
        }
        res = await _post_rms("/2.0/order/searchOrder", body, headers)
        if not res.is_success:
            raise RuntimeError(f"注文の検索に失敗しました（{res.status_code}）")
        data = res.json()
        nums = []
        for item in (data.get("orderNumberList") or []):
            n = item if isinstance(item, str) else (item.get("orderNumber") or "")
            if n:
                nums.append(str(n))
        order_numbers.extend(nums)
        pag = data.get("PaginationResponseModel") or {}
        if page >= (pag.get("totalPages") or 1) or not nums:
            break
        page += 1
        await asyncio.sleep(_API_INTERVAL_SEC)

    rows: list[dict] = []
    found: dict = {k: None for k in _ORDER_FIELD_CANDIDATES}
    for i in range(0, len(order_numbers), GET_ORDER_BATCH):
        batch = order_numbers[i:i + GET_ORDER_BATCH]
        res = await _post_rms("/2.0/order/getOrder",
                              {"orderNumberList": batch, "version": 10}, headers)
        if res.is_success:
            for o in (res.json().get("OrderModelList") or []):
                rows.extend(_order_to_csv_rows(o, found))
        if i + GET_ORDER_BATCH < len(order_numbers):
            await asyncio.sleep(_API_INTERVAL_SEC)

    return {"rows": rows, "orders": len(order_numbers), "fields": found}


def _order_to_csv_rows(o: dict, found: dict) -> list:
    """注文1件を、受注CSVの明細行（商品ごと1行）に直す。"""
    out = []
    status = o.get("orderProgress")
    total_price = o.get("totalPrice")
    goods_price = o.get("goodsPrice")

    coupon_all, k = _pick(o, _ORDER_FIELD_CANDIDATES["クーポン利用総額"])
    if k:
        found["クーポン利用総額"] = k
    coupon_shop, k = _pick(o, _ORDER_FIELD_CANDIDATES["店舗発行クーポン利用額"])
    if k:
        found["店舗発行クーポン利用額"] = k
    point_rate, k = _pick(o, _ORDER_FIELD_CANDIDATES["ポイント倍率"])
    if k:
        found["ポイント倍率"] = k
    else:
        # ポイントの情報がまとめられている場合はその中も見る
        pm = o.get("PointModel") or {}
        point_rate, k = _pick(pm, _ORDER_FIELD_CANDIDATES["ポイント倍率"])
        if k:
            found["ポイント倍率"] = "PointModel." + k
    device, k = _pick(o, _ORDER_FIELD_CANDIDATES["利用端末"])
    if k:
        found["利用端末"] = k

    for pkg in (o.get("PackageModelList") or []):
        pkg_goods = pkg.get("goodsPrice")
        for item in (pkg.get("ItemModelList") or []):
            skus = item.get("SkuModelList") or []
            variant = ""
            merchant = ""
            if skus:
                variant = skus[0].get("variantId") or ""
                merchant = skus[0].get("merchantDefinedSkuId") or ""
            out.append({
                "注文番号": o.get("orderNumber"),
                "ステータス": status,
                "商品管理番号": item.get("manageNumber") or item.get("itemNumber") or "",
                "SKU管理番号": variant,
                "システム連携用SKU番号": merchant,
                "商品名": item.get("itemName") or "",
                "個数": item.get("units"),
                "単価": item.get("price"),
                "送付先商品合計金額": pkg_goods,
                "商品合計金額": goods_price,
                "合計金額": total_price,
                "クーポン利用総額": coupon_all,
                "店舗発行クーポン利用額": coupon_shop,
                "ポイント倍率": point_rate,
                "利用端末": device,
            })
    return out
