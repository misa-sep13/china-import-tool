"""Amazonの商品利益。

  純売上高   = 売上高(税込) − プロモ割引 − 返金
  総コスト   = 原価 + 販売手数料 + FBA配送代行 + 広告(税込) + 推定保管料
               + Amazonポイント + 返金関連の手数料調整
  商品利益   = 純売上高 − 総コスト（返金は純売上高の側で引く）
  1個利益    = 商品利益 ÷ 販売数（Vineを除く）

・売上・個数は注文日（daily_sales）。返金・手数料・保管料は計上日が違うので、
  手数料とポイントは「直近60日のお金の記録から出した1個あたり・率」を掛けた推定、
  返金はその期間に計上された実績、保管料は在庫×体積×単価の推定。
・原価は補充原価（いちばん新しい仕入れの1個あたり原価。送料・税込み）。
・新商品特典（保管料の免除・手数料の戻しなど）は戻した「特典なし」が土台。

【PL（月次）と商品の実力を分ける】
　profit　　　 … 商品の実力。保管料は年平均の料率で推定し、
　　　　　　　　　ブランド割引・Vine・新商品特典は入れない。
　　　　　　　　　「年間を通してこの商品は儲かるのか」を見る数字。
　　　　　　　　　発注の自動✔・値下げ提案・船便の判断はこちらを見る。
　actual_profit … その期間の実績（PL寄り）。保管料は実請求を配ったもの
　　　　　　　　　（まだ実請求が無ければその月の料率の推定）、特典と
　　　　　　　　　ブランド割引を含む。月次管理表と突き合わせる数字。
  特典込みの実績は actual_profit として併記する。
・船便：原価だけ船便の原価に置き換えた利益。船便の実績が2便以上ある商品は
  その平均、無い商品は航空便の送料を船便の運賃に置き換えた推定（est=True）。
"""
import calendar
import gzip
import json
import logging
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.models.amazon_money import AmazonMoneyDaily

log = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))

# 在庫保管手数料の単価（円／1,000cm³・1か月）。Amazon.co.jp の料金表に合わせて
# 変わったらここを直す。10〜12月は繁忙期料金
STORAGE_RATE = {
    "標準": {"normal": 5.160, "peak": 9.170},
    "大型": {"normal": 4.370, "peak": 7.760},
}

# 商品の「実力」を見るときの料率。
# 10〜12月だけ繁忙期料金なので、その月の料率で計算すると
# 同じ商品の利益率が季節で上下してしまう。発注画面の自動✔を
# 赤字で外す判定もここを見ているので、繁忙期だけ赤字に見える
# 商品が出てしまう。年平均（通夸9か月＋繁忙3か月）の料率を「実力」に使い、
# その月の実際の料率は「実績」の側で使う。
STORAGE_RATE_AVG = {
    k: (v["normal"] * 9 + v["peak"] * 3) / 12 for k, v in STORAGE_RATE.items()
}
TAX = 1.10  # 広告費は税抜きで来るので、税込みにする
FEE_WINDOW_DAYS = 60


# ---------------- お金の記録をためる ----------------

def _kind_of(name: str) -> Optional[str]:
    if name in ("ProductCharges", "Tax", "ShippingCharges", "GiftWrapCharges"):
        return "sales"
    if name == "PromoRebates":
        return "promo"
    if name == "Points":
        return "points"
    if name == "Commission":
        return "commission"
    if name in ("FBAPerUnitFulfillmentFee", "FBAFulfillmentFee"):
        return "fba"
    return None


def _walk(bs, out: dict, in_fees: bool = False):
    for b in bs or []:
        name = b.get("breakdownType") or ""
        amt = float((b.get("breakdownAmount") or {}).get("currencyAmount") or 0)
        k = _kind_of(name)
        if k in ("commission", "fba") and b.get("breakdowns"):
            # 手数料の中の「Promo」は新商品特典（ブランド）の割引。利益計算には入れず別に持つ
            for c in b["breakdowns"]:
                ca = float((c.get("breakdownAmount") or {}).get("currencyAmount") or 0)
                out["fee_discount" if c.get("breakdownType") == "Promo" else k] += ca
        elif k:
            out[k] += amt
        elif name == "AmazonFees":
            _walk(b.get("breakdowns"), out, True)
        elif in_fees:
            out["fee_other"] += amt
        elif b.get("breakdowns"):
            _walk(b.get("breakdowns"), out, in_fees)
        elif amt:
            out[f"other:{name}"] += amt


def _jst_day(s: str) -> Optional[date]:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(JST).date()
    except Exception:
        return None


def _list_transactions(start: date, end: date):
    from app.services.amazon_reports import _request, MARKETPLACE
    after = datetime.combine(start, datetime.min.time(), JST)
    before = min(datetime.combine(end + timedelta(days=1), datetime.min.time(), JST),
                 datetime.now(timezone.utc) - timedelta(minutes=5))
    q = {"postedAfter": after.isoformat(), "postedBefore": before.isoformat(),
         "marketplaceId": MARKETPLACE}
    token = None
    for _ in range(300):
        d = _request("/finances/2024-06-19/transactions?"
                     + urllib.parse.urlencode(dict(q, nextToken=token) if token else q))
        pl = d.get("payload") or d
        for t in pl.get("transactions") or []:
            yield t
        token = pl.get("nextToken")
        if not token:
            return
        time.sleep(2)


def sync_finance(db: Session, start: date, end: date) -> dict:
    acc: dict = defaultdict(float)   # (day, sku, kind) -> amount
    n = 0
    for t in _list_transactions(start, end):
        n += 1
        day = _jst_day(t.get("postedDate") or "")
        if not day:
            continue
        ttype = t.get("transactionType") or ""
        refund = ttype == "Refund"
        items = t.get("items") or []
        sku_items = []
        for it in items:
            ctx = next((c for c in it.get("contexts") or []
                        if c.get("contextType") == "ProductContext"), None)
            if ctx and ctx.get("sku"):
                sku_items.append((ctx, it))
        if ttype in ("Shipment", "Refund") and sku_items:
            for ctx, it in sku_items:
                sku = ctx["sku"]
                out: dict = defaultdict(float)
                _walk(it.get("breakdowns"), out)
                # 全額値引きの出荷はVine（無料配布）。手数料の率を狂わせるので別の名前で持つ
                vine = (not refund and out.get("sales", 0) > 0
                        and abs(out.get("sales", 0) + out.get("promo", 0)) < 1)
                if not refund:
                    acc[(day, sku, "vine_units" if vine else "units")] += float(
                        ctx.get("quantityShipped") or 0)
                for k, v in out.items():
                    if vine:
                        k = "vine_" + k
                    elif refund:
                        k = {"sales": "refund_sales", "promo": "refund_promo"}.get(
                            k, "refund_fees")
                    acc[(day, sku, k)] += v
            continue
        # 店全体のもの（月額・保管料・特典・調整など）
        total = float((t.get("totalAmount") or {}).get("currencyAmount") or 0)
        names = json.dumps(t.get("breakdowns") or [], ensure_ascii=False) + ttype \
            + (t.get("description") or "")
        if "Subscription" in names or ttype in ("DebtRecovery", "Transfer"):
            continue  # 月額と、その未払いの回収・振込。商品の利益ではない
        if "Storage" in names:
            kind = "storage"
        elif total > 0:
            kind = "incentive"
        else:
            kind = f"other:{ttype or 'unknown'}"
        sku = sku_items[0][0]["sku"] if len(sku_items) == 1 else ""
        acc[(day, sku, kind)] += total

    # お金の記録はAmazonの出品SKUで来る。マスタのSKUと違うことがある
    # （母乳パッドはマスタ y127 / Amazon y127_10）ので、
    # マスタに無いSKUはFNSKU経由でマスタのSKUに直してから入れる。
    # そのままだと手数料が商品に乗らず、利益が出せなかった
    from app.models.product import Product
    from app.services.amazon_api import fetch_inventory
    prods = db.query(Product).all()
    mine = {p.sku for p in prods if p.sku}
    by_fnsku = {(p.fnsku or "").strip(): p.sku for p in prods
                if (p.fnsku or "").strip() and p.sku}
    alias = {}
    if by_fnsku:
        try:
            for v in (fetch_inventory() or {}).values():
                amz = (v.get("sku") or "").strip()
                mast = by_fnsku.get((v.get("fnsku") or "").strip())
                if amz and mast and amz != mast and amz not in mine:
                    alias[amz] = mast
        except Exception:
            pass

    db.query(AmazonMoneyDaily).filter(
        AmazonMoneyDaily.source == "fin",
        AmazonMoneyDaily.day >= start, AmazonMoneyDaily.day <= end,
    ).delete(synchronize_session=False)
    merged = defaultdict(float)
    for (day, sku, kind), amt in acc.items():
        merged[(day, alias.get(sku, sku), kind)] += amt
    for (day, sku, kind), amt in merged.items():
        db.add(AmazonMoneyDaily(source="fin", day=day, sku=sku, kind=kind,
                                amount=round(amt, 2)))
    db.commit()
    return {"transactions": n, "rows": len(acc)}


def sync_ads(db: Session, start: date, end: date) -> dict:
    """広告レポートは1回31日まで。長い期間は分けて取る"""
    out = {"rows": 0, "cost": 0}
    s0 = start
    while s0 <= end:
        e0 = min(end, s0 + timedelta(days=30))
        r = _sync_ads_once(db, s0, e0)
        if "error" in r or "skipped" in r:
            return r
        out["rows"] += r["rows"]
        out["cost"] += r["cost"]
        s0 = e0 + timedelta(days=1)
    return out


def _sync_ads_once(db: Session, start: date, end: date) -> dict:
    """スポンサープロダクトの広告費を、日×SKUで入れ直す（税抜き）。

    広告APIは「広告をつなぐ」で取ったつなぎ情報（DBの ads_connection）を使う。
    """
    from app.services import amazon_ads
    from app.services.ads_auto_launch import get_conn
    conn = get_conn(db)
    if not (conn.refresh_token and conn.profile_id):
        return {"skipped": "広告APIがつながっていません"}
    rt, pid = conn.refresh_token, conn.profile_id
    body = {
        "name": f"sp_sku_daily_{start}_{end}_{int(time.time())}",
        "startDate": start.isoformat(), "endDate": end.isoformat(),
        "configuration": {
            "adProduct": "SPONSORED_PRODUCTS",
            "groupBy": ["advertiser"],
            "columns": ["date", "cost", "advertisedSku", "advertisedAsin"],
            "reportTypeId": "spAdvertisedProduct",
            "timeUnit": "DAILY",
            "format": "GZIP_JSON",
        },
    }
    rid = (amazon_ads._call(rt, "POST", "/reporting/reports", body, pid,
                            "application/vnd.createasyncreportrequest.v3+json")
           or {}).get("reportId")
    if not rid:
        return {"error": "広告レポートを作れませんでした"}
    url = None
    for _ in range(60):
        time.sleep(5)
        st = amazon_ads._call(rt, "GET", f"/reporting/reports/{rid}", None, pid) or {}
        if st.get("status") == "COMPLETED":
            url = st.get("url")
            break
        if st.get("status") == "FAILURE":
            return {"error": f"広告レポートが失敗しました：{st.get('failureReason')}"}
    if not url:
        return {"error": "広告レポートが時間内にできませんでした"}
    with urllib.request.urlopen(url, timeout=60) as r:
        raw = r.read()
    try:
        rows = json.loads(gzip.decompress(raw))
    except Exception:
        rows = json.loads(raw)
    acc: dict = defaultdict(float)
    for row in rows:
        try:
            day = date.fromisoformat(str(row.get("date"))[:10])
        except ValueError:
            continue
        acc[(day, row.get("advertisedSku") or "")] += float(row.get("cost") or 0)
    db.query(AmazonMoneyDaily).filter(
        AmazonMoneyDaily.source == "ads",
        AmazonMoneyDaily.day >= start, AmazonMoneyDaily.day <= end,
    ).delete(synchronize_session=False)
    for (day, sku), amt in acc.items():
        db.add(AmazonMoneyDaily(source="ads", day=day, sku=sku, kind="ad_cost",
                                amount=round(amt, 2)))
    db.commit()
    return {"rows": len(acc), "cost": round(sum(acc.values()))}


def daily_sync(db: Session, back_days: int = 14) -> dict:
    """毎日1回。返金や広告はあとから確定するので、直近を取り直す。"""
    end = date.today()
    out = {}
    try:
        out["finance"] = sync_finance(db, end - timedelta(days=back_days), end)
    except Exception as e:
        db.rollback()
        out["finance_error"] = str(e)[:200]
    try:
        out["ads"] = sync_ads(db, end - timedelta(days=back_days), end - timedelta(days=1))
    except Exception as e:
        db.rollback()
        out["ads_error"] = str(e)[:200]
    try:
        # 保管料は月ごと。すでに入っている月はそのまま返るので毎日呼んでよい
        out["storage"] = sync_storage_fees(db)
    except Exception as e:
        db.rollback()
        out["storage_error"] = str(e)[:200]
    return out


# ---------------- 商品利益 ----------------

def _storage_rate(category: str, d: date, leveled: bool = False) -> float:
    key = "大型" if (category or "") == "大型" else "標準"
    if leveled:
        return STORAGE_RATE_AVG[key]
    r = STORAGE_RATE[key]
    return r["peak"] if d.month >= 10 else r["normal"]


# 保管料の料率（円/㎥・税抜）の組。左が1〜9月、右が10〜12月。
# レポートの base_rate をこの表に照らして、その商品がどの区分かを決める。
# 寸法から当てずっぽうで決めるより確かで、靴&バッグのように料率が
# 安い区分も正しく拾える（標準として計算すると1.8倍高く見積もっていた）。
STORAGE_RATE_PAIRS = [
    (5160.0, 9170.0),      # 小型・標準
    (4370.0, 7760.0),      # 大型・特大型
    (2818.18, 5000.0),     # 服&ファッション小物・靴&バッグ
    (2980.0, 6349.09),     # 大型（別の料率で来ることがある）
]


def _rate_pair(base_rate: float):
    """レポートの料率から「通常期・繁忙期」の組を引く。分からなければ None。"""
    for n, pk in STORAGE_RATE_PAIRS:
        for r in (n, pk):
            if r > 0 and abs(base_rate - r) / r <= 0.03:
                return n, pk
    return None


def storage_table(db: Session) -> dict:
    """ASINごとの保管料の下敷き。いちばん新しい月のレポートから作る。

    戻り: {asin: {normal, peak, vol_m3, waiver}}
      normal/peak … 円/㎥。分からなければ None（寸法からの推定に戻す）
      vol_m3      … Amazonが実測した1個の体積
      waiver      … 免除された割合（0〜1）。新商品特典で保管料がタダの間は1に近い
    """
    from sqlalchemy import func as _func

    from app.models.amazon_storage_fee import AmazonStorageFee
    ym = db.query(_func.max(AmazonStorageFee.ym)).scalar()
    if not ym:
        return {}
    out = {}
    fee_all = waived_all = 0.0
    for r in db.query(AmazonStorageFee).filter(AmazonStorageFee.ym == ym).all():
        pair = _rate_pair(r.base_rate or 0)
        tot = (r.fee or 0) + (r.waived or 0)
        fee_all += r.fee or 0
        waived_all += r.waived or 0
        out[(r.asin or "").strip()] = {
            "normal": pair[0] if pair else None,
            "peak": pair[1] if pair else None,
            "vol_m3": float(r.vol_m3 or 0),
            "waiver": ((r.waived or 0) / tot) if tot > 0 else 0.0,
        }
    # レポートに載っていない商品（その月はまだ在庫が無かった新商品など）用。
    # 保管料の免除は店ぜんぶにかかるので、店の免除割合を既定値にする。
    # 0にすると、新商品だけ実績の保管料を払っていることになってしまう
    both = fee_all + waived_all
    out["_default"] = {"normal": None, "peak": None, "vol_m3": 0.0,
                       "waiver": (waived_all / both) if both > 0 else 0.0}
    return out


def storage_check(db: Session, ym: str = "") -> dict:
    """月1回の答え合わせ。自分の寸法で出した保管料とレポートを突き合わせる。

    保管料そのものはAmazonの実測で出しているので、ここは請求の検算ではなく
    「納品状態の梱包が、こちらが測った箱よりどれだけ大きいか」を見るもの。
    ずれが大きい商品は、梱包を小さくできないかタオタロウに相談する材料になる。
    """
    from sqlalchemy import func as _func

    from app.models.amazon_storage_fee import AmazonStorageFee
    from app.models.product import Product

    if not ym:
        ym = db.query(_func.max(AmazonStorageFee.ym)).scalar() or ""
    if not ym:
        return {"ym": "", "rows": [], "note": "取り込んだ保管料レポートがありません"}

    by_asin = {}
    for p in db.query(Product).all():
        if p.asin:
            by_asin[p.asin.strip()] = p

    rows, gaps = [], 0
    for r in db.query(AmazonStorageFee).filter(AmazonStorageFee.ym == ym).all():
        charged = (r.fee or 0) + (r.waived or 0)
        p = by_asin.get((r.asin or "").strip())
        own_l = 0.0
        if p and p.pkg_l_cm and p.pkg_w_cm and p.pkg_h_cm:
            own_l = p.pkg_l_cm * p.pkg_w_cm * p.pkg_h_cm / 1000.0
        est = own_l / 1000.0 * (r.avg_qty or 0) * (r.base_rate or 0) if own_l else 0.0
        diff = (est / charged - 1) * 100 if charged > 0 else None
        big = bool(own_l and charged > 0 and abs(diff) >= 15)
        gaps += 1 if big else 0
        rows.append({
            "asin": r.asin, "sku": (p.sku if p else ""),
            "name": (p.name if p else "")[:30],
            "own_l": round(own_l, 3), "report_l": round((r.vol_m3 or 0) * 1000, 3),
            "avg_qty": round(r.avg_qty or 0, 2), "rate": r.base_rate,
            "charged": round(charged), "est": round(est),
            "diff_pct": round(diff, 1) if diff is not None else None,
            "check": big, "no_dims": not own_l,
        })
    rows.sort(key=lambda x: -(abs(x["diff_pct"]) if x["diff_pct"] is not None else -1))
    return {"ym": ym, "rows": rows, "need_check": gaps,
            "charged_total": round(sum(x["charged"] for x in rows)),
            "est_total": round(sum(x["est"] for x in rows))}


def sync_storage_fees(db: Session, year: int = 0, month: int = 0,
                      force: bool = False) -> dict:
    """FBA在庫保管料のレポートを月ごとに取り込む。

    締まった月の値は変わらないので、一度入れたら取り直さない（force で上書き）。
    取り直して件数か総額が半分未満になったら、取りこぼしとみなして上書きしない。
    """
    from app.models.amazon_storage_fee import AmazonStorageFee
    from app.services import amazon_reports

    if not year or not month:
        # 締まった月のうち一番新しい月。月初の数日はレポートが出ないので前々月
        t = date.today()
        y, m = (t.year, t.month - 1) if t.month > 1 else (t.year - 1, 12)
        if t.day <= 5:
            y, m = (y, m - 1) if m > 1 else (y - 1, 12)
        year, month = y, m
    ym = f"{year:04d}-{month:02d}"

    have = db.query(AmazonStorageFee).filter(AmazonStorageFee.ym == ym).all()
    if have and not force:
        return {"ym": ym, "skipped": "すでに取り込み済み", "rows": len(have)}

    rows = amazon_reports.fetch_storage_fees(year, month)
    if not rows:
        return {"ym": ym, "rows": 0, "note": "レポートに行がありませんでした"}

    if have:
        old_n, old_sum = len(have), sum((h.fee or 0) + (h.waived or 0) for h in have)
        new_sum = sum(r["fee"] + r["waived"] for r in rows)
        if len(rows) < old_n * 0.5 or (old_sum > 0 and new_sum < old_sum * 0.5):
            return {"ym": ym, "skipped": "取りこぼしの疑い（件数か総額が半減）",
                    "old_rows": old_n, "new_rows": len(rows)}
        db.query(AmazonStorageFee).filter(AmazonStorageFee.ym == ym).delete(
            synchronize_session=False)

    for r in rows:
        db.add(AmazonStorageFee(ym=ym, **r))
    db.commit()
    return {"ym": ym, "rows": len(rows),
            "fee": round(sum(r["fee"] for r in rows)),
            "waived": round(sum(r["waived"] for r in rows))}


def _sea_costs(db: Session) -> dict:
    """SKUごとの船便の原価。{sku: (1個原価, 推定か)}"""
    from app.models.cost_history import CostHistory
    from app.models.invoice import Invoice
    invs = {i.invoice_no: i for i in db.query(Invoice).all() if i.invoice_no}

    def is_sea(no):
        i = invs.get(no)
        return bool(i and (i.customs_fee_jpy or 0) > 0)

    def per_kg(sea: bool):
        yen = kg = 0.0
        for i in invs.values():
            if is_sea(i.invoice_no) != sea or not (i.total_weight or 0) > 0:
                continue
            yen += (i.international_freight or 0) * (i.exchange_rate or 0)
            kg += i.total_weight
        return yen / kg if kg else None

    sea_kg, air_kg = per_kg(True), per_kg(False)
    ratio = (sea_kg / air_kg) if (sea_kg and air_kg) else None

    hist = defaultdict(list)
    for h in db.query(CostHistory).filter(CostHistory.source == "amazon").all():
        if h.cost_jpy and h.sell_units:
            hist[h.sku].append(h)
    out = {}
    for sku, hs in hist.items():
        seas = [h for h in hs if is_sea(h.invoice_no)]
        if len(seas) >= 2:
            w = sum(h.sell_units for h in seas)
            out[sku] = (sum(h.cost_jpy * h.sell_units for h in seas) / w, False)
            continue
        latest = max(hs, key=lambda h: h.invoice_date or "")
        if is_sea(latest.invoice_no):
            out[sku] = (latest.cost_jpy, True)
        elif ratio is not None:
            fr = (latest.freight_alloc_cny or 0) * (latest.exchange_rate or 0) / latest.sell_units
            out[sku] = (latest.cost_jpy - fr + fr * ratio, True)
    return out


def compute_profit(db: Session, start: date, end: date) -> dict:
    from app.models.daily_sales import DailySales
    from app.models.product import Product
    from app.services.amazon_fees import unit_fees

    products = {p.sku: p for p in db.query(Product).all()}
    ds = db.query(DailySales).filter(DailySales.day >= start, DailySales.day <= end).all()
    s = defaultdict(lambda: {"units": 0, "vine": 0, "revenue": 0.0, "promo": 0.0,
                             "onhand": {}})
    for r in ds:
        v = s[r.sku]
        v["units"] += r.units or 0
        v["vine"] += r.vine_units or 0
        v["revenue"] += r.revenue or 0
        v["promo"] += r.promo_discount or 0
        if r.sellable_end is not None:
            v["onhand"][r.day] = r.sellable_end

    # 手数料・ポイントの率は直近60日のお金の記録から
    fs = end - timedelta(days=FEE_WINDOW_DAYS - 1)
    money = db.query(AmazonMoneyDaily).filter(
        AmazonMoneyDaily.day >= min(fs, start), AmazonMoneyDaily.day <= end).all()
    rate = defaultdict(lambda: defaultdict(float))
    inwin = defaultdict(lambda: defaultdict(float))
    shop = defaultdict(float)
    for m in money:
        if m.source == "fin" and m.day >= fs and m.kind in (
                "units", "sales", "promo", "commission", "fba", "points", "fee_other"):
            rate[m.sku][m.kind] += m.amount
        if start <= m.day <= end:
            if m.sku:
                inwin[m.sku][m.kind] += m.amount
            elif m.kind in ("storage", "incentive") or m.kind.startswith("other:"):
                shop[m.kind] += m.amount
    for sku in inwin:
        if sku not in s and sku in products and any(
                k.startswith("refund") or k == "ad_cost" for k in inwin[sku]):
            s[sku]  # 売れていなくても広告費・返金があれば出す

    # 店の在庫（台帳が無い商品は今の在庫で代用）
    inv_now = {}
    try:
        from app.services.amazon_api import fetch_inventory
        for it in fetch_inventory().values():
            if it.get("sku"):
                inv_now[it["sku"]] = int(it.get("available") or 0) + int(
                    it.get("transshipment") or 0) + int(it.get("processing") or 0)
    except Exception as e:
        log.warning("在庫の取得に失敗（保管料の推定は台帳だけで行う）: %s", e)

    sea = _sea_costs(db)
    stor = storage_table(db)     # ASINごとの体積・料率・免除割合
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    items = []
    for sku, v in s.items():
        p = products.get(sku)
        paid = v["units"] - v["vine"]
        # Vine（レビュー用の無料配布）は立ち上げの一度きりの費用。
        # 商品利益に混ぜると1個利益が読めなくなるので、別に「Vine費用」として出す。
        # Vineの売上は全額値引きされているので、その分を売上と値引きの両方から外す
        vine_rev = (v["revenue"] * v["vine"] / v["units"]) if v["units"] else 0.0
        if v["vine"] and not paid:
            vine_rev = v["revenue"]
        revenue = v["revenue"] - vine_rev
        promo = max(0.0, v["promo"] - vine_rev)
        net = revenue - promo
        rt = rate.get(sku) or {}
        base = (rt.get("sales", 0) + rt.get("promo", 0))
        fee_src = "実績"
        if rt.get("units", 0) > 0:
            fba_unit = -rt.get("fba", 0) / rt["units"]
            fba = fba_unit * paid
            other_fee = -rt.get("fee_other", 0) / rt["units"] * paid
            if base > 0:
                commission = -rt.get("commission", 0) / base * net
                points = -rt.get("points", 0) / base * net
            else:
                f = unit_fees(p, net / paid if paid else 0) if p else {"referral": net * 0.1}
                commission, points = f["referral"] * (paid or 0) if paid else 0.0, 0.0
                fee_src = "実績(FBA)＋見積(販売手数料)"
        elif p:
            unit_price = net / paid if paid else (p.selling_price or 0)
            f = unit_fees(p, unit_price)
            commission = f["referral"] * paid
            fba_unit = f["fba"]
            fba = fba_unit * paid
            other_fee = points = 0.0
            fee_src = "見積"
        else:
            commission, fba, other_fee, points = net * 0.10, 0.0, 0.0, 0.0
            fba_unit = 0.0
            fee_src = "見積"

        w = inwin.get(sku) or {}
        refund_sales = -(w.get("refund_sales", 0) + w.get("refund_promo", 0))
        refund_fees = -w.get("refund_fees", 0)
        ads = w.get("ad_cost", 0) * TAX
        incentive_sku = w.get("incentive", 0)
        brand_discount = w.get("fee_discount", 0) + w.get("vine_fee_discount", 0)

        cost_unit = float(getattr(p, "cost_jpy", 0) or 0) if p else 0.0
        cost = cost_unit * paid
        vine_cost = (cost_unit + fba_unit) * v["vine"]

        storage = 0.0          # 実力：年平均の料率
        storage_season = 0.0   # 実績：その月の料率（10〜12月は繁忙期）
        vol = 0.0
        waiver = 0.0           # 新商品特典で免除されている割合
        rate_src = "体積が分かりません（寸法もレポートも無し）"
        # 体積と料率は、Amazonの保管料レポート（ASINごと）があればそちらを使う。
        # 商品マスタの寸法より確かで、寸法を入れていない商品も拾える
        st = stor.get((getattr(p, "asin", "") or "").strip()) if p else None
        waiver = (stor.get("_default") or {}).get("waiver", 0.0)
        if st:
            waiver = st["waiver"]
        # 体積はAmazonが測った実測（保管料レポート）を使う。保管料はその実測で
        # 請求されるので、こちらが箱を測り直しても請求は変わらないため。
        # レポートの表示は0.1L刻みに丸められているが、丸めの幅は±0.05Lで、
        # 寸法との食い違い（a017_1は2割）に比べれば小さい。
        # 自分の寸法は、レポートにまだ載っていない新商品のときだけ使う。
        rep_l = st["vol_m3"] * 1000.0 if st else 0.0     # ㎥ → L
        own_l = (p.pkg_l_cm * p.pkg_w_cm * p.pkg_h_cm / 1000.0
                 if p and p.pkg_l_cm and p.pkg_w_cm and p.pkg_h_cm else 0.0)
        if rep_l:
            vol = rep_l
            rate_src = "Amazonの実測"
            if own_l and abs(own_l - rep_l) / rep_l > 0.15:
                rate_src = "Amazonの実測（寸法と15%以上ちがう）"
        elif own_l:
            vol = own_l
            rate_src = "寸法から推定（レポート待ち）"
        if vol > 0:
            n = pk = None
            if st and st.get("normal"):
                n, pk = st["normal"] / 1000.0, st["peak"] / 1000.0
                avg_rate = (n * 9 + pk * 3) / 12
            fallback = inv_now.get(sku, 0)
            for d in days:
                oh = v["onhand"].get(d, fallback)
                dim = calendar.monthrange(d.year, d.month)[1]
                if n:
                    r_avg, r_season = avg_rate, (pk if d.month >= 10 else n)
                else:
                    cat = getattr(p, "category", "") if p else ""
                    r_avg = _storage_rate(cat, d, True)
                    r_season = _storage_rate(cat, d)
                storage += oh * vol * r_avg / dim
                storage_season += oh * vol * r_season / dim

        net_sales = net - refund_sales
        total_cost = (cost + commission + fba + other_fee + ads + storage
                      + points + refund_fees)
        profit = net_sales - total_cost
        item = {
            "sku": sku, "name": (p.name if p else "") or "",
            "photo_url": (p.photo_url if p else "") or "",
            "units": v["units"], "vine_units": v["vine"], "paid_units": paid,
            "revenue": round(revenue), "promo": round(promo),
            "vine_cost": round(vine_cost),
            "refund": round(refund_sales), "net_sales": round(net_sales),
            "cost": round(cost), "cost_unit": round(cost_unit, 1),
            "commission": round(commission), "fba": round(fba),
            "fee_other": round(other_fee), "ads": round(ads),
            "storage_est": round(storage),
            "storage_season": round(storage_season), "points": round(points),
            "refund_fees": round(refund_fees), "total_cost": round(total_cost),
            "profit": round(profit),
            "profit_rate": round(profit / net_sales * 100, 1) if net_sales > 0 else None,
            "per_unit": round(profit / paid) if paid > 0 else None,
            "fee_source": fee_src,
            "no_cost": cost_unit <= 0, "no_dims": vol <= 0,
            "storage_waiver": round(waiver, 3), "storage_rate_src": rate_src,
            "incentive": round(incentive_sku),
            "brand_discount": round(brand_discount),
        }
        sc = sea.get(sku)
        if sc and cost_unit > 0:
            ps = profit + (cost_unit - sc[0]) * paid
            item.update({
                "sea_cost_unit": round(sc[0], 1), "sea_est": sc[1],
                "sea_profit": round(ps),
                "sea_profit_rate": round(ps / net_sales * 100, 1) if net_sales > 0 else None,
                "sea_per_unit": round(ps / paid) if paid > 0 else None,
            })
        items.append(item)

    # 特典込みの実績：保管料は実際の請求（店全体）を推定の割合で配り、SKUの特典を足す
    actual_storage = -shop.get("storage", 0)
    # 新商品特典で免除された分は請求に出ない。ASINごとの免除割合を掛けて
    # 「実際に払う額」にする（特典が切れたら戻る）
    pay = [i["storage_season"] * (1 - i.get("storage_waiver", 0)) for i in items]
    pay_total = sum(pay) or 0
    for i, p0 in zip(items, pay):
        # 実績の保管料。店全体の実請求があればそれを配り、まだ無ければ
        # その月の料率で出した推定を使う（0にすると実績が良く見えてしまう）
        if actual_storage > 0 and pay_total > 0:
            real = actual_storage * p0 / pay_total
            i["storage_src"] = "実額"
        else:
            real = float(p0)
            i["storage_src"] = ("免除を引いた推定" if i.get("storage_waiver")
                                else "季節料率の推定")
        i["storage_real"] = round(real)
        i["actual_profit"] = round(i["profit"] + i["storage_est"] - real
                                   + i["incentive"] + i["brand_discount"])
    items.sort(key=lambda x: x["net_sales"], reverse=True)

    keys = ["units", "vine_units", "paid_units", "revenue", "promo", "refund", "vine_cost",
            "net_sales", "cost", "commission", "fba", "fee_other", "ads",
            "storage_est", "storage_season", "storage_real",
            "points", "refund_fees", "total_cost", "profit",
            "actual_profit", "incentive", "brand_discount"]
    tot = {k: sum(i.get(k) or 0 for i in items) for k in keys}
    tot["profit_rate"] = (round(tot["profit"] / tot["net_sales"] * 100, 1)
                          if tot["net_sales"] > 0 else None)
    tot["per_unit"] = round(tot["profit"] / tot["paid_units"]) if tot["paid_units"] else None
    sea_items = [i for i in items if "sea_profit" in i]
    tot["sea_profit"] = sum(i["sea_profit"] for i in sea_items) + sum(
        i["profit"] for i in items if "sea_profit" not in i)
    tot["sea_profit_rate"] = (round(tot["sea_profit"] / tot["net_sales"] * 100, 1)
                              if tot["net_sales"] > 0 else None)

    last_fin = db.query(AmazonMoneyDaily.day).filter(
        AmazonMoneyDaily.source == "fin").order_by(AmazonMoneyDaily.day.desc()).first()
    last_ads = db.query(AmazonMoneyDaily.day).filter(
        AmazonMoneyDaily.source == "ads").order_by(AmazonMoneyDaily.day.desc()).first()
    return {
        "start": start.isoformat(), "end": end.isoformat(),
        "items": items, "totals": tot,
        "shop": {"storage_actual": round(actual_storage),
                 "incentive": round(shop.get("incentive", 0)),
                 "other": {k: round(v) for k, v in shop.items()
                           if k.startswith("other:")}},
        "data": {"finance_to": last_fin[0].isoformat() if last_fin else None,
                 "ads_to": last_ads[0].isoformat() if last_ads else None},
        "no_cost": [i["sku"] for i in items if i["no_cost"] and i["units"]][:20],
        "no_dims": [i["sku"] for i in items if i["no_dims"] and i["units"]][:20],
    }


def monthly_promo(db: Session) -> dict:
    """月次管理表に出す、Amazonの販促（利益計算とは別に見るもの）。

    {YYYY-MM: {vine_units, vine_cost, vine_fba, brand_discount}}
      vine_cost      Vineで配った数 × 原価（注文日の月）
      vine_fba       VineのFBA配送代行など（お金の記録の計上月。正の額）
      brand_discount 新商品特典の手数料割引（計上月）
    """
    from app.models.daily_sales import DailySales
    from app.models.product import Product
    cost = {p.sku: float(p.cost_jpy or 0) for p in db.query(Product).all()}
    out = defaultdict(lambda: {"vine_units": 0, "vine_cost": 0.0, "vine_fba": 0.0,
                               "brand_discount": 0.0})
    for r in db.query(DailySales).filter(DailySales.vine_units > 0).all():
        o = out[r.day.strftime("%Y-%m")]
        o["vine_units"] += r.vine_units or 0
        o["vine_cost"] += (r.vine_units or 0) * cost.get(r.sku, 0)
    for m in db.query(AmazonMoneyDaily).filter(
            AmazonMoneyDaily.source == "fin",
            AmazonMoneyDaily.kind.in_(["vine_fba", "vine_fee_other", "vine_commission",
                                       "fee_discount", "vine_fee_discount"])).all():
        o = out[m.day.strftime("%Y-%m")]
        if m.kind.endswith("fee_discount"):
            o["brand_discount"] += m.amount
        else:
            o["vine_fba"] += -m.amount
    return {k: {kk: round(vv) for kk, vv in v.items()} for k, v in out.items()}
