"""SP-API Reports で日別の実績を取ってくる。

発注ロジックは「その日どうだったか」を知らないと組めない。
  ・在庫が無かった日は、売れなかったのではなく売れようがなかった
  ・Vine（レビュー用の無料配布）は有償の需要ではない
  ・まとめ買いの日を日常の実力と見なすと在庫を持ちすぎる
  ・セール日をそのまま数えても、除外しても、どちらも歪む
どれも日別が要る。ここでは2種類のレポートを取る。

  GET_FLAT_FILE_ALL_ORDERS_DATA_BY_LAST_UPDATE_GENERAL
      注文明細。日別の販売数・売上・プロモ値引き・Vineが分かる
  GET_LEDGER_SUMMARY_VIEW_DATA
      FBA在庫元帳（日次）。その日の終わりに販売可能在庫があったか

レポートは「作成を依頼 → 出来るまで待つ → ダウンロード」の3段構え。
数分かかることがあるので、画面から直接ではなく夜間の取り込みで使う。
"""
import csv
import gzip
import calendar
import io
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

from app.services.amazon_api import _get_access_token

log = logging.getLogger("amazon.reports")

BASE = "https://sellingpartnerapi-fe.amazon.com"
MARKETPLACE = "A1VC38T7YXB528"      # Amazon.co.jp

# レポートが出来るまで待つ上限。実測で数十秒〜数分
POLL_MAX_SEC = 600
POLL_INTERVAL = 10

ORDERS_REPORT = "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_LAST_UPDATE_GENERAL"
LEDGER_REPORT = "GET_LEDGER_SUMMARY_VIEW_DATA"


class ReportError(Exception):
    """取り込みを止めるべき失敗。画面にそのまま出せる日本語。"""


def _request(path: str, method: str = "GET", body: Optional[dict] = None) -> dict:
    token = _get_access_token()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={
            "x-amz-access-token": token,
            "Content-Type": "application/json",
        },
    )
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                raw = res.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2 ** (attempt + 1))
                continue
            raise ReportError(f"レポートAPIがエラーを返しました（HTTP {e.code}）"
                              f": {e.read().decode()[:300]}")
        except Exception as e:
            raise ReportError(f"レポートAPIに繋がりませんでした（{type(e).__name__}）")
    raise ReportError("レポートAPIのレート制限が続いています")


def _create_report(report_type: str, start: date, end: date,
                   options: Optional[dict] = None) -> str:
    body = {
        "reportType": report_type,
        "marketplaceIds": [MARKETPLACE],
        # 終端は翌日0時。その日ぶんを丸ごと含めるため
        "dataStartTime": datetime.combine(
            start, datetime.min.time(), timezone.utc).isoformat(),
        "dataEndTime": datetime.combine(
            end + timedelta(days=1), datetime.min.time(), timezone.utc).isoformat(),
    }
    if options:
        body["reportOptions"] = options
    d = _request("/reports/2021-06-30/reports", "POST", body)
    rid = d.get("reportId")
    if not rid:
        raise ReportError("レポートの作成を受け付けてもらえませんでした")
    return rid


def _wait_report(report_id: str) -> Optional[str]:
    """出来上がるまで待ち、ダウンロード用のIDを返す。

    対象データが1件も無いと DONE でも documentId が付かない。
    それは失敗ではないので None を返す。
    """
    waited = 0
    while waited < POLL_MAX_SEC:
        d = _request(f"/reports/2021-06-30/reports/{report_id}")
        status = d.get("processingStatus")
        if status == "DONE":
            return d.get("reportDocumentId")
        if status in ("CANCELLED", "FATAL"):
            # CANCELLED は「対象データ無し」でも起きる
            if status == "CANCELLED":
                return None
            raise ReportError(f"レポートの作成に失敗しました（{status}）")
        time.sleep(POLL_INTERVAL)
        waited += POLL_INTERVAL
    raise ReportError("レポートが時間内に出来上がりませんでした")


def _download(document_id: str) -> str:
    d = _request(f"/reports/2021-06-30/documents/{document_id}")
    url = d.get("url")
    if not url:
        raise ReportError("レポートの取り出し先が分かりませんでした")
    with urllib.request.urlopen(url, timeout=120) as res:
        raw = res.read()
    if d.get("compressionAlgorithm") == "GZIP":
        raw = gzip.decompress(raw)
    # 日本のレポートは cp932 のことがある。utf-8 で読めなければ切り替える
    for enc in ("utf-8", "cp932", "shift_jis"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _rows(text: str) -> List[dict]:
    """レポートはタブ区切り。列名は日本語のことも英語のこともある。"""
    if not text.strip():
        return []
    return list(csv.DictReader(io.StringIO(text), delimiter="\t"))


def _pick(row: dict, *names) -> str:
    """列名のゆれを吸収して値を取る。"""
    for n in names:
        if n in row and row[n] not in (None, ""):
            return str(row[n]).strip()
    return ""


def _num(s) -> float:
    try:
        return float(str(s or "0").replace(",", "").replace("¥", "").strip() or 0)
    except ValueError:
        return 0.0


def probe(kind: str, start: date, end: date, sku: str = "") -> dict:
    """レポートが空で戻るとき、何が起きているかを見る。

    「0行」だけでは、データが無いのか、権限が無いのか、
    列名が違うのかが分からない。生の状態と先頭をそのまま返す。
    """
    if kind == "ledger":
        rid = _create_report(LEDGER_REPORT, start, end,
                             {"aggregateByLocation": "COUNTRY",
                              "aggregatedByTimePeriod": "DAILY"})
    elif kind == "storage":
        # 月ごとの在庫保管手数料（商品ごと）。月が締まってから出る
        rid = _create_report("GET_FBA_STORAGE_FEE_CHARGES_DATA", start, end)
    else:
        rid = _create_report(ORDERS_REPORT, start, end)
    waited = 0
    status = None
    info = {}
    while waited < POLL_MAX_SEC:
        info = _request(f"/reports/2021-06-30/reports/{rid}")
        status = info.get("processingStatus")
        if status in ("DONE", "CANCELLED", "FATAL"):
            break
        time.sleep(POLL_INTERVAL)
        waited += POLL_INTERVAL
    out = {"report_id": rid, "status": status,
           "document_id": info.get("reportDocumentId"),
           "report": {k: v for k, v in info.items()
                      if k != "reportDocumentId"}}
    if info.get("reportDocumentId"):
        text = _download(info["reportDocumentId"])
        rows = _rows(text)
        out["chars"] = len(text)
        out["head"] = text[:600]
        out["row_count"] = len(rows)
        out["columns"] = list(rows[0].keys()) if rows else []
        if sku:
            # 1商品の行だけ。住所・注文番号は返さない。
            # 保管料レポートには sku 列が無いので ASIN・FNSKU でも引く
            out["rows"] = [{k: v for k, v in r.items()
                            if not k.startswith("ship-") and "order-id" not in k}
                           for r in rows
                           if sku in (r.get("sku"), r.get("asin"), r.get("fnsku"))][:50]
        if kind == "storage":
            # 商品ごとの保管料を一覧で返す（料率と区分の確かめに使う）
            out["storage"] = sorted(
                ({"asin": r.get("asin"),
                  "tier": r.get("product_size_tier"),
                  "category": r.get("category"),
                  "rate": _num(r.get("base_rate")),
                  "vol_l": _num(r.get("item_volume")),
                  "vol_unit": r.get("volume_units"),
                  "qty": _num(r.get("average_quantity_on_hand")),
                  "fee": _num(r.get("estimated_monthly_storage_fee")),
                  "surcharge": _num(r.get("est_sus")),
                  "waived": _num(r.get("total_incentive_fee_amount"))}
                 for r in rows),
                key=lambda x: -x["fee"])
    return out


def fetch_orders(start: date, end: date) -> List[dict]:
    """注文明細を日別に集計して返す。

    戻り: [{sku, asin, day, units, vine_units, revenue, promo_discount}]

    Vineの見分けは promotion-ids に Vine が含まれるかで行う。
    キャンセルされた注文は数えない（売れていないので）。
    """
    rid = _create_report(ORDERS_REPORT, start, end)
    doc = _wait_report(rid)
    if not doc:
        return []
    rows = _rows(_download(doc))

    agg: Dict[tuple, dict] = {}
    for r in rows:
        status = _pick(r, "order-status", "注文ステータス").lower()
        if "cancel" in status or "キャンセル" in status:
            continue

        sku = _pick(r, "sku", "SKU", "seller-sku")
        if not sku:
            continue
        asin = _pick(r, "asin", "ASIN")

        raw_day = _pick(r, "purchase-date", "購入日")
        if not raw_day:
            continue
        try:
            # 「2026-09-01T12:34:56+00:00」の形。日付だけ使う
            day = datetime.fromisoformat(raw_day.replace("Z", "+00:00")).date()
        except ValueError:
            try:
                day = datetime.strptime(raw_day[:10], "%Y-%m-%d").date()
            except ValueError:
                continue

        qty = int(_num(_pick(r, "quantity", "quantity-shipped", "数量")))
        if qty <= 0:
            continue

        promo_ids = _pick(r, "promotion-ids", "プロモーションID")
        is_vine = "vine" in promo_ids.lower()

        price = _num(_pick(r, "item-price", "商品の販売価格"))
        promo = abs(_num(_pick(r, "item-promotion-discount", "商品プロモーション割引")))

        key = (sku, day)
        e = agg.setdefault(key, {
            "sku": sku, "asin": asin, "day": day,
            "units": 0, "vine_units": 0, "revenue": 0.0, "promo_discount": 0.0,
            "vine_enrollment": "",
        })
        e["units"] += qty
        if is_vine:
            e["vine_units"] += qty
            # 「vine.enrollment.<id>:<番号>」。Vineの画面の登録IDと同じもの
            for pid in promo_ids.split(","):
                pid = pid.strip()
                if pid.lower().startswith("vine.enrollment."):
                    e["vine_enrollment"] = pid.split(":")[0]
        e["revenue"] += price
        e["promo_discount"] += promo
        if asin and not e["asin"]:
            e["asin"] = asin

    return list(agg.values())


def fetch_ledger(start: date, end: date) -> List[dict]:
    """FBA在庫元帳（日次）から、日ごとの販売可能在庫の期末残を返す。

    戻り: [{sku, day, sellable_end, fnsku}]

    sku は Amazon の出品SKU。商品マスタのSKUと違うことがある
    （母乳パッドはマスタ y127 / Amazon y127_10）ので、
    取り込む側がFNSKUで引き直せるように一緒に返す。

    在庫が無かった日を「売れなかった日」として平均に入れると、
    実力を低く見て発注を絞り、また欠品する。それを避けるための材料。
    """
    rid = _create_report(LEDGER_REPORT, start, end,
                         {"aggregateByLocation": "COUNTRY",
                          "aggregatedByTimePeriod": "DAILY"})
    doc = _wait_report(rid)
    if not doc:
        return []
    rows = _rows(_download(doc))

    out = []
    for r in rows:
        sku = _pick(r, "MSKU", "msku", "sku")
        if not sku:
            continue
        raw_day = _pick(r, "Date", "date", "日付")
        if not raw_day:
            continue
        day = None
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
            try:
                day = datetime.strptime(raw_day[:10], fmt).date()
                break
            except ValueError:
                continue
        if not day:
            continue

        disposition = _pick(r, "Disposition", "disposition")
        if disposition and disposition.upper() != "SELLABLE":
            continue

        end_bal = int(_num(_pick(r, "Ending Warehouse Balance",
                                 "ending-warehouse-balance", "期末残高")))
        out.append({"sku": sku, "day": day, "sellable_end": end_bal,
                    "fnsku": _pick(r, "FNSKU", "fnsku", "fn-sku") or ""})
    return out


def _walk_amounts(obj, path, acc):
    """入れ子の中の金額（CurrencyAmount）を、種類ごとに足し上げる"""
    if isinstance(obj, dict):
        if "CurrencyAmount" in obj and len(obj) <= 2:
            acc[path] = acc.get(path, 0.0) + float(obj.get("CurrencyAmount") or 0)
            return
        label = (obj.get("ChargeType") or obj.get("FeeType") or obj.get("PromotionType")
                 or obj.get("AdjustmentType") or obj.get("TransactionType") or "")
        for k, v in obj.items():
            if k in ("AmazonOrderId", "SellerOrderId", "MarketplaceName", "PostedDate",
                     "SellerSKU", "OrderItemId", "OrderAdjustmentItemId", "PromotionId",
                     "ChargeType", "FeeType", "PromotionType", "AdjustmentType"):
                continue
            sub = f"{path}.{k}" + (f"[{label}]" if label and k.endswith("Amount") else "")
            _walk_amounts(v, sub, acc)
    elif isinstance(obj, list):
        for v in obj:
            _walk_amounts(v, path, acc)


def probe_finances(start: date, end: date, max_pages: int = 30) -> dict:
    """お金の記録（Finances API）に何が入っているかを見る。読むだけ。

    返金・ポイント・手数料の調整・新商品特典の戻しなどがどんな名前で
    入っているかを、種類ごとの件数と合計で返す。注文番号は返さない。
    """
    after = datetime.combine(start, datetime.min.time(), timezone(timedelta(hours=9)))
    before = min(datetime.combine(end + timedelta(days=1), datetime.min.time(),
                                  timezone(timedelta(hours=9))),
                 datetime.now(timezone.utc) - timedelta(minutes=5))
    q = {"PostedAfter": after.isoformat(), "PostedBefore": before.isoformat(),
         "MaxResultsPerPage": 100}
    counts: Dict[str, int] = {}
    sums: Dict[str, float] = {}
    pages = 0
    token = None
    while pages < max_pages:
        qq = {"NextToken": token} if token else q
        d = _request("/finances/v0/financialEvents?" + urllib.parse.urlencode(qq))
        pages += 1
        ev = (d.get("payload") or {}).get("FinancialEvents") or {}
        for k, lst in ev.items():
            if isinstance(lst, list) and lst:
                counts[k] = counts.get(k, 0) + len(lst)
                _walk_amounts(lst, k, sums)
        token = (d.get("payload") or {}).get("NextToken")
        if not token:
            break
        time.sleep(2)
    return {"pages": pages, "more": bool(token), "event_counts": counts,
            "amounts": {k: round(v) for k, v in sorted(sums.items())}}


def probe_transactions(start: date, end: date, max_pages: int = 30) -> dict:
    """新しいお金の記録（Finances 2024-06-19 の transactions）を見る。読むだけ。

    旧API（financialEvents）には、支払い保留中（繰り延べ）の売上が出てこない。
    こちらは繰り延べも含む。種類ごとの件数と、内訳の名前ごとの合計を返す。
    """
    jst = timezone(timedelta(hours=9))
    after = datetime.combine(start, datetime.min.time(), jst)
    before = min(datetime.combine(end + timedelta(days=1), datetime.min.time(), jst),
                 datetime.now(timezone.utc) - timedelta(minutes=5))
    q = {"postedAfter": after.isoformat(), "postedBefore": before.isoformat(),
         "marketplaceId": MARKETPLACE}
    kinds: Dict[str, int] = {}
    status: Dict[str, int] = {}
    sums: Dict[str, float] = {}
    sample = None
    pages, token = 0, None
    def walk(bs, prefix):
        for b in bs or []:
            name = f"{prefix}/{b.get('breakdownType')}"
            amt = (b.get("breakdownAmount") or {}).get("currencyAmount") or 0
            sums[name] = sums.get(name, 0.0) + float(amt)
            walk(b.get("breakdowns"), name)
    while pages < max_pages:
        qq = dict(q, nextToken=token) if token else q
        d = _request("/finances/2024-06-19/transactions?" + urllib.parse.urlencode(qq))
        pages += 1
        pl = d.get("payload") or d
        for t in pl.get("transactions") or []:
            k = t.get("transactionType") or "?"
            kinds[k] = kinds.get(k, 0) + 1
            st = t.get("transactionStatus") or "?"
            status[st] = status.get(st, 0) + 1
            amt = (t.get("totalAmount") or {}).get("currencyAmount") or 0
            sums[k] = sums.get(k, 0.0) + float(amt)
            walk(t.get("breakdowns"), k)
            if sample is None and k == "Shipment":
                sample = {kk: vv for kk, vv in t.items()
                          if kk not in ("relatedIdentifiers", "sellingPartnerMetadata")}
                sample["items"] = [{kk: vv for kk, vv in (it or {}).items()
                                    if kk not in ("relatedIdentifiers",)}
                                   for kk2, it in enumerate(t.get("items") or [])][:2]
        token = pl.get("nextToken")
        if not token:
            break
        time.sleep(2)
    return {"pages": pages, "more": bool(token), "types": kinds, "status": status,
            "amounts": {k: round(v) for k, v in sorted(sums.items())},
            "sample": sample}


def fetch_storage_fees(year: int, month: int) -> List[dict]:
    """1か月ぶんのFBA在庫保管料を、ASINごとにまとめて返す。

    戻り: [{asin, tier, category, base_rate, vol_m3, avg_qty, fee, surcharge, waived}]

    1つのASINが倉庫（fulfillment_center）ごとに複数行になるので足し合わせる。
    料率・体積・区分は、金額がいちばん大きい行のものを使う。
    """
    last = calendar.monthrange(year, month)[1]
    rid = _create_report("GET_FBA_STORAGE_FEE_CHARGES_DATA",
                         date(year, month, 1), date(year, month, last))
    doc = _wait_report(rid)
    if not doc:
        return []
    agg: Dict[str, dict] = {}
    for r in _rows(_download(doc)):
        asin = (r.get("asin") or "").strip()
        if not asin:
            continue
        fee = _num(r.get("estimated_monthly_storage_fee"))
        waived = _num(r.get("total_incentive_fee_amount"))
        a = agg.setdefault(asin, {
            "asin": asin, "tier": "", "category": "", "base_rate": 0.0,
            "vol_m3": 0.0, "avg_qty": 0.0, "fee": 0.0, "surcharge": 0.0,
            "waived": 0.0, "_top": -1.0})
        a["fee"] += fee
        a["waived"] += waived
        a["surcharge"] += _num(r.get("est_sus"))
        a["avg_qty"] += _num(r.get("average_quantity_on_hand"))
        # 料率・体積・区分は倉庫ごとに同じはずだが、念のため金額の大きい行を採る
        if fee + waived > a["_top"]:
            a["_top"] = fee + waived
            a["tier"] = (r.get("product_size_tier") or "").strip()
            a["category"] = (r.get("category") or "").strip()
            a["base_rate"] = _num(r.get("base_rate"))
            vol = _num(r.get("item_volume"))
            # 単位は cubic meters のことが多いが、cubic feet で来ることもある
            if "feet" in (r.get("volume_units") or "").lower():
                vol *= 0.0283168
            a["vol_m3"] = vol
    for a in agg.values():
        a.pop("_top", None)
    return list(agg.values())


def fetch_receipts(start: date, end: date) -> List[dict]:
    """Amazonが納品を受領した日。在庫台帳の明細（受領）から拾う。

    戻り: [{ref: FBA番号, sku, day: "2026-12-10", qty}]
    納品のAPIは受領の「数」しか返さず、いつ受領したかが分からないため。
    """
    rid = _create_report("GET_LEDGER_DETAIL_VIEW_DATA", start, end,
                         {"eventType": "Receipts"})
    doc = _wait_report(rid)
    if not doc:
        return []
    out = []
    for r in _rows(_download(doc)):
        r = {str(k or "").strip().strip('"').lower(): v for k, v in r.items()}
        ref = _pick(r, "reference id").upper()
        if not ref.startswith("FBA") or "receipt" not in _pick(r, "event type").lower():
            continue
        raw, day = _pick(r, "date"), None
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
            try:
                day = datetime.strptime(raw[:10], fmt).date()
                break
            except ValueError:
                continue
        if day:
            out.append({"ref": ref, "sku": _pick(r, "msku"), "day": day.isoformat(),
                        "qty": int(_num(_pick(r, "quantity")))})
    return out
