"""楽天の売上を上げるための診断。

売上 ＝ アクセス人数 × 転換率 × 客単価。
RMSの「商品分析」CSVを入れると、商品ごとにどこが弱いかを見つけて、
打つ手（クーポン・レビュー・広告の入札など）と、効いたときの見込み額を出す。

基準は「店の中の普通」。アクセス100人以上の商品の転換率・アクセス人数の
真ん中を物差しにする（よその店の平均ではなく、自分の店で比べる）。
"""
import csv
import io
import re
import statistics
from datetime import date, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.rakuten_item_analysis import RakutenItemAnalysis

router = APIRouter(prefix="/rakuten/growth", tags=["rakuten-growth"])

COLS = {
    "商品管理番号": "manage_number", "商品ID": "item_id", "商品名": "name",
    "ジャンル": "genre", "売上": "sales", "売上件数": "orders", "売上個数": "units",
    "アクセス人数": "access", "ユニークユーザー数": "uu", "転換率": "cvr",
    "客単価": "aov", "新規購入件数": "new_buyers", "リピート購入件数": "repeat_buyers",
    "レビュー投稿数": "reviews_posted", "レビュー総合評価（点）": "rating",
    "総レビュー数": "total_reviews", "滞在時間（秒）": "stay_sec", "直帰数": "bounce",
    "離脱率": "exit_rate", "お気に入り登録ユーザ数": "fav_users",
    "お気に入り総ユーザ数": "fav_total", "在庫数": "stock",
}
INT_COLS = {"orders", "units", "access", "uu", "new_buyers", "repeat_buyers",
            "reviews_posted", "total_reviews", "bounce", "fav_users", "fav_total", "stock"}
TEXT_COLS = {"manage_number", "item_id", "name", "genre"}


def _num(s):
    s = (s or "").replace(",", "").replace("%", "").strip()
    try:
        return float(s) if s else 0.0
    except ValueError:
        return 0.0


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp932"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise HTTPException(400, "文字コードが読めません")


def parse_item_csv(text: str):
    rows = list(csv.reader(io.StringIO(text)))
    period = None
    for r in rows[:10]:
        line = ",".join(r)
        m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日から(\d{4})年(\d{1,2})月(\d{1,2})日", line)
        if m:
            y1, m1, d1, y2, m2, d2 = map(int, m.groups())
            period = (date(y1, m1, d1), date(y2, m2, d2))
            break
    hi = next((i for i, r in enumerate(rows) if "商品管理番号" in r and "アクセス人数" in r), None)
    if hi is None:
        raise HTTPException(400, "「商品分析」のCSVではないようです（商品管理番号・アクセス人数の列がありません）。"
                                 "RMSの「アクセス・流入分析」→「商品分析」から落としてください")
    if not period:
        raise HTTPException(400, "CSVの「表示期間」が読めません")
    head = rows[hi]
    items = []
    for r in rows[hi + 1:]:
        if len(r) < len(head):
            continue
        rec = dict(zip(head, r))
        out = {}
        for jp, key in COLS.items():
            v = rec.get(jp, "")
            if key in TEXT_COLS:
                out[key] = (v or "").strip()
            elif key in INT_COLS:
                out[key] = int(_num(v))
            else:
                out[key] = _num(v)
        if out["manage_number"]:
            items.append(out)
    return period, items


@router.post("/import")
async def import_item_csv(files: list[UploadFile] = File(...), db: Session = Depends(get_db)):
    """商品分析のCSVを入れる（何枚でも）。同じ期間は入れ直すと置き換わる。"""
    done = []
    for f in files:
        period, items = parse_item_csv(_decode(await f.read()))
        db.query(RakutenItemAnalysis).filter(
            RakutenItemAnalysis.period_from == period[0],
            RakutenItemAnalysis.period_to == period[1]).delete()
        for it in items:
            db.add(RakutenItemAnalysis(period_from=period[0], period_to=period[1], **it))
        db.commit()
        done.append({"file": f.filename, "from": period[0].isoformat(),
                     "to": period[1].isoformat(), "items": len(items)})
    return {"imported": done}


class ItemDailyIn(BaseModel):
    day: date
    items: list = []


@router.get("/item-daily/missing")
def item_daily_missing(days: int = 35, db: Session = Depends(get_db)):
    """拡張機能が聞く：R-Karteの日次で、まだ入っていない日（古い順・前日まで）。"""
    from datetime import timedelta as _td
    from app.models.rakuten_item_analysis import RakutenItemDaily
    have = {r[0] for r in db.query(RakutenItemDaily.day).distinct().all()}
    # Renderは世界時。朝9時前でも日本の「昨日」にする
    from datetime import datetime as _dt, timezone as _tz
    today = _dt.now(_tz(_td(hours=9))).date()
    end = today - _td(days=1)
    want = [end - _td(days=i) for i in range(days)]
    return {"days": sorted(d.isoformat() for d in want if d not in have)}


@router.post("/item-daily")
def item_daily_import(body: ItemDailyIn, db: Session = Depends(get_db)):
    """拡張機能が送ってくる、R-Karte「商品ページ分析」の1日ぶん（get-item-list の data）。"""
    from app.models.rakuten_item_analysis import RakutenItemDaily

    def g(d, k, default=0):
        v = (d or {}).get(k)
        return default if v is None else v

    db.query(RakutenItemDaily).filter(RakutenItemDaily.day == body.day).delete()
    n = 0
    for x in body.items or []:
        it = x.get("item") or {}
        mn = it.get("mngNumber")
        if not mn:
            continue
        sf, at, ex = x.get("salesFormula") or {}, x.get("attraction") or {}, x.get("excursion") or {}
        bm, inv = x.get("bookmark") or {}, x.get("inventory") or {}
        db.add(RakutenItemDaily(
            day=body.day, manage_number=mn, item_id=str(it.get("itemId") or ""),
            name=(it.get("itemName") or "")[:200],
            sales=g(sf, "salesAll"), orders=g(sf, "orderCountAll"), units=g(sf, "unitsAll"),
            access=g(sf, "visitAll"), uu=g(sf, "uuAll"), cvr=g(sf, "cvrAll"), aov=g(sf, "aovAll"),
            new_buyers=g(at, "newPurchaserAll"), repeat_buyers=g(at, "repeaterPurchaserAll"),
            reviews=at.get("reviewAll"),
            stay_sec=g(ex, "durationAll"), bounce=g(ex, "bounceCountAll"),
            exit_rate=g(ex, "exitRateAll"),
            bookmark_add=g(bm, "bookmarkAdd"), bookmark_total=g(bm, "bookmarkTotal"),
            inventory=inv.get("inventory"),
        ))
        n += 1
    db.commit()
    return {"day": body.day.isoformat(), "items": n}


@router.get("/item-daily")
def item_daily_list(manage_number: str = "", days: int = 30, db: Session = Depends(get_db)):
    """日次の実績を見る（商品を絞れる）。"""
    from datetime import timedelta as _td
    from app.models.rakuten_item_analysis import RakutenItemDaily
    q = db.query(RakutenItemDaily).filter(
        RakutenItemDaily.day >= date.today() - _td(days=days))
    if manage_number:
        q = q.filter(RakutenItemDaily.manage_number == manage_number)
    rows = q.order_by(RakutenItemDaily.day.desc(), RakutenItemDaily.manage_number).all()
    return {"rows": [{
        "day": r.day.isoformat(), "manage_number": r.manage_number, "name": r.name,
        "sales": r.sales, "orders": r.orders, "units": r.units, "access": r.access,
        "cvr": r.cvr, "aov": r.aov, "bookmark_add": r.bookmark_add,
        "inventory": r.inventory, "stay_sec": r.stay_sec,
    } for r in rows]}


@router.get("/periods")
def list_periods(db: Session = Depends(get_db)):
    rows = (db.query(RakutenItemAnalysis.period_from, RakutenItemAnalysis.period_to)
            .distinct().all())
    rows = sorted(rows, key=lambda r: (r[1], r[0]), reverse=True)
    return [{"from": a.isoformat(), "to": b.isoformat(),
             "days": (b - a).days + 1} for a, b in rows]


def _load(db, f: date, t: date):
    return db.query(RakutenItemAnalysis).filter(
        RakutenItemAnalysis.period_from == f, RakutenItemAnalysis.period_to == t).all()


def _summary(rows):
    acc = sum(r.access for r in rows)
    orders = sum(r.orders for r in rows)
    sales = sum(r.sales for r in rows)
    return {"sales": round(sales), "access": acc, "orders": orders,
            "cvr": round(orders / acc * 100, 2) if acc else 0,
            "aov": round(sales / orders) if orders else 0}


def _prev_period(db, f: date, t: date):
    """同じ長さで、すぐ前の期間（入っていれば）。"""
    days = (t - f).days + 1
    cands = (db.query(RakutenItemAnalysis.period_from, RakutenItemAnalysis.period_to)
             .filter(RakutenItemAnalysis.period_to < f).distinct().all())
    same = [c for c in cands if abs(((c[1] - c[0]).days + 1) - days) <= 3]
    return max(same, key=lambda c: c[1]) if same else None


def _ads_by_item(db, f: date, t: date) -> dict:
    """同じ月のRPP広告（商品別）。月まるごとの期間のときだけ。"""
    if not (f.day == 1 and (t + timedelta(days=1)).day == 1 and f.month == t.month):
        return {}
    try:
        from app.models.rakuten_ad import RakutenAdProduct
    except Exception:
        return {}
    rows = db.query(RakutenAdProduct).filter(
        RakutenAdProduct.period == f"{f.year}-{f.month:02d}").all()
    return {r.manage_number: {"clicks": r.clicks or 0, "cost": round(r.cost or 0),
                              "ad_sales": round(r.sales or 0)} for r in rows}


def diagnose(rows, prev_rows=None, ads=None):
    ads = ads or {}
    base = [r for r in rows if r.access >= 100]
    m_cvr = statistics.median([r.cvr for r in base]) if base else 0
    m_acc = statistics.median([r.access for r in base]) if base else 0

    # 高い商品ほど転換率は低くなるのが普通なので、価格帯ごとの真ん中と比べる
    # （6,000円の商品を1,000円の商品の転換率と比べると、伸びしろを大きく見誤る）
    def band(aov):
        return 0 if aov < 1500 else 1 if aov < 3000 else 2
    band_cvr = {}
    for b in (0, 1, 2):
        xs = [r.cvr for r in base if band(r.aov or 0) == b]
        band_cvr[b] = statistics.median(xs) if len(xs) >= 5 else m_cvr
    prev = {r.manage_number: r for r in (prev_rows or [])}

    out = []
    for r in rows:
        kind, actions, gain = "ok", [], 0
        if r.stock == 0 and r.access >= 20:
            kind = "stockout"
            actions = ["在庫が0のままアクセスが来ています。入荷するか、売り切りなら倉庫に入れる"]
        elif r.access >= 100 and band_cvr[band(r.aov or 0)] and r.cvr < band_cvr[band(r.aov or 0)] * 0.7:
            kind = "low_cvr"
            ref = band_cvr[band(r.aov or 0)]
            gain = r.access * (ref - r.cvr) / 100 * (r.aov or 0)
            if r.total_reviews <= 5:
                actions.append(f"レビューが{r.total_reviews}件と少ない → レビューキャンペーン（プレゼント）を付ける")
            actions.append("クーポン（10%前後・期間限定）で背中を押す")
            actions.append("商品ページの1枚目の画像・価格を、売れている競合と比べる")
            if r.stay_sec and r.stay_sec < 40:
                actions.append(f"滞在{int(r.stay_sec)}秒と短い → 1枚目で用途と違いが伝わっていない可能性")
        elif r.access >= 50 and m_cvr and r.cvr >= m_cvr * 1.5 and r.access < m_acc * 1.5:
            kind = "low_access"
            gain = r.access * 0.5 * r.cvr / 100 * (r.aov or 0)   # アクセス+50%で
            actions.append("よく売れる商品。RPP広告の入札を上げてアクセスを増やす")
            actions.append("キーワード分析で、順位が低い言葉を商品名の前の方に入れる")
            if r.aov and r.units > r.orders:
                actions.append("まとめ買いが多い → 2個・3個セットやまとめ買いクーポン")
        elif r.access >= 100 and r.total_reviews <= 5:
            kind = "few_reviews"
            actions.append(f"レビューが{r.total_reviews}件 → レビューキャンペーンでまず5件を目指す")

        p = prev.get(r.manage_number)
        out.append({
            "manage_number": r.manage_number, "name": r.name, "genre": r.genre,
            "access": r.access, "cvr": r.cvr, "aov": round(r.aov or 0),
            "sales": round(r.sales), "orders": r.orders, "units": r.units,
            "total_reviews": r.total_reviews, "rating": r.rating,
            "fav_users": r.fav_users, "stock": r.stock, "stay_sec": r.stay_sec,
            "kind": kind, "actions": actions, "gain": round(gain),
            "ad": ads.get(r.manage_number),
            "prev": {"access": p.access, "cvr": p.cvr, "sales": round(p.sales)} if p else None,
        })
    order = {"low_cvr": 0, "low_access": 1, "stockout": 2, "few_reviews": 3, "ok": 9}
    out.sort(key=lambda x: (order[x["kind"]], -x["gain"], -x["sales"]))
    return {"median_cvr": round(m_cvr, 2), "median_access": round(m_acc),
            "band_cvr": {"〜1,499円": round(band_cvr[0], 2), "1,500〜2,999円": round(band_cvr[1], 2),
                         "3,000円〜": round(band_cvr[2], 2)},
            "items": out}


@router.get("/diagnosis")
def diagnosis(period_from: Optional[date] = None, period_to: Optional[date] = None,
              db: Session = Depends(get_db)):
    if not period_from or not period_to:
        ps = list_periods(db)
        if not ps:
            return {"empty": True}
        period_from, period_to = date.fromisoformat(ps[0]["from"]), date.fromisoformat(ps[0]["to"])
    rows = _load(db, period_from, period_to)
    if not rows:
        raise HTTPException(404, "その期間のCSVが入っていません")
    pp = _prev_period(db, period_from, period_to)
    prev_rows = _load(db, *pp) if pp else []
    res = diagnose(rows, prev_rows, _ads_by_item(db, period_from, period_to))
    return {
        "from": period_from.isoformat(), "to": period_to.isoformat(),
        "prev": {"from": pp[0].isoformat(), "to": pp[1].isoformat(),
                 **_summary(prev_rows)} if pp else None,
        "summary": _summary(rows),
        **res,
    }


# ===================== SS準備（クーポン・広告の案） =====================
#
# 考え方
#  ・在庫が前回SSの販売数に届かない商品は、クーポンも広告も足さない
#    （売れても在庫が切れて、残りの期間は広告費だけ出ていく。楽天のRPPは
#      日予算が無いので、在庫切れの商品に広告が当たり続けるのが一番こわい）
#  ・在庫に余裕があって、割り引いても利益が残る商品だけクーポンを付ける
#  ・クーポン率は「割引後も利益率が下限以上残る」一番大きい率（5〜20%）
#  ・数字はClaudeの案。RMSに入れる前に必ず目で確かめる

COUPON_STEPS = (20, 15, 10, 5)
# 診断でとくに理由のない商品の上限。10%だとSSの中では埋もれるので15%。
# 利益で止まる商品は無く、15%でも一番きつい商品で19.5%残る
COUPON_DEFAULT_MAX = 15

# クーポンを付けない卸の取引先の既定。歯科系（歯磨き粉・歯ブラシ）は
# 値引きをしない方針。設定 coupon_exclude_suppliers で変えられる
DEFAULT_COUPON_EXCLUDE_SUPPLIERS = ["マレフィオーレ"]


def _mn_base(mn: str) -> str:
    """商品管理番号の家族名。s01-3・s01-5 → s01。

    卸マスタは「Ci700 S」のように1つの型番だけを持つので、同じ商品の
    別の管理番号（s14-10・s14-20）までは結び付いていない。家族でまとめて
    見ないと、片方だけクーポンが付いてしまう。
    """
    return str(mn or "").split("-")[0]


def _excluded_manage_numbers(db, supplier_names) -> dict:
    """クーポンを付けない商品管理番号の家族 → 取引先名。

    卸の取引先でまとめて外す。商品が増えても、そのつど設定を
    足さずに済む（歯科系は新商品もクーポンなしのため）。
    名前は前方一致で見る（「株式会社マレフィオーレ」のような登録ゆれ対策）。
    """
    if not supplier_names:
        return {}
    from app.models.wholesale import WholesaleSupplier, WholesaleItem
    from app.models.rakuten_product import RakutenProduct

    want = [str(n).strip() for n in supplier_names if str(n).strip()]
    hit = {}
    for sup in db.query(WholesaleSupplier).all():
        nm = (sup.name or "").strip()
        if any(w in nm or nm in w for w in want):
            hit[sup.id] = nm
    if not hit:
        return {}

    pid_to_sup = {}
    for wi in (db.query(WholesaleItem)
               .filter(WholesaleItem.supplier_id.in_(list(hit.keys())),
                       WholesaleItem.rakuten_product_id.isnot(None)).all()):
        pid_to_sup[wi.rakuten_product_id] = hit[wi.supplier_id]
    if not pid_to_sup:
        return {}

    out = {}
    for pr in (db.query(RakutenProduct)
               .filter(RakutenProduct.id.in_(list(pid_to_sup.keys()))).all()):
        # 管理番号が空の商品もあるので、無ければSKUで代用する
        base = _mn_base((pr.rakuten_item_url or "").strip() or (pr.sku or "").strip())
        if base:
            out[base] = pid_to_sup[pr.id]
    return out


def _ss_window(today: date):
    """今回のSS（開催中ならそれ、まだなら次）と前回SSの日付。"""
    starts = [(y, m) for y in (today.year - 1, today.year, today.year + 1) for m in (3, 6, 9, 12)]
    cur = 0
    for i, (y, m) in enumerate(starts):
        if today <= date(y, m, 10):
            cur = i
            break
    y, m = starts[cur]
    py, pm = starts[cur - 1]
    return {"key": f"{y}-{m:02d}", "start": date(y, m, 4), "end": date(y, m, 11),
            "prev_key": f"{py}-{pm:02d}", "prev_start": date(py, pm, 4),
            "prev_end": date(py, pm, 10)}


def _prev_ss_units(db, w) -> dict:
    """前回SSのSKU別販売数（保存済みのSS集計があればそれ、無ければ日別販売から）。"""
    from sqlalchemy import func as sa_func
    from app.models.rakuten_ss_sales import RakutenSsSales
    rows = db.query(RakutenSsSales).filter(RakutenSsSales.ss_period == w["prev_key"]).all()
    if rows:
        return {r.sku: int(r.qty or 0) for r in rows}
    from app.models.rakuten_daily_sales import RakutenDailySales
    rows = (db.query(RakutenDailySales.sku, sa_func.sum(RakutenDailySales.qty))
            .filter(RakutenDailySales.sale_date >= w["prev_start"],
                    RakutenDailySales.sale_date <= w["prev_end"])
            .group_by(RakutenDailySales.sku).all())
    return {s: int(q or 0) for s, q in rows}


# 楽天のクーポンは、使われるたびに1回55円（税込）かかる。
# 安い商品ほど効いてくるので、割引ぶんと合わせて利益から引く
COUPON_FEE = 55
# これより安い商品にはクーポンを付けない。55円が割引額と同じくらいになり、
# 1,000円の10%OFFでも実際の負担は16%になる。安い商品はポイントの方が割安
COUPON_MIN_PRICE = 800
# クーポンでSSに前回の何倍売れると見るか。SSのあと、ふだんのペースで
# 何日ぶん残れば付けてよいか（発注から入荷までのおおよその日数）
COUPON_SS_LIFT = 1.3
COUPON_KEEP_DAYS = 30
COUPON_MIN_STOCK = 20


def _profit_rate(price, cost, ship, comm, disc):
    p = price * (1 - disc / 100)
    if p <= 0:
        return -1
    fee = COUPON_FEE if disc else 0
    return (p - cost - p * comm - ship - fee) / p


@router.get("/ss-plan")
def ss_plan(min_margin: float = 15.0, db: Session = Depends(get_db)):
    from app.models.rakuten_product import RakutenProduct
    from app.models.rakuten_settings import RakutenSettings
    st_row = db.query(RakutenSettings).first()
    comm = float(getattr(st_row, "commission_rate", 0.12) or 0.12)
    w = _ss_window(date.today())
    prev_units = _prev_ss_units(db, w)
    import json as _json
    from app.services.rakuten_growth_auto import get_settings
    g_st = get_settings(db)
    caps = _json.loads(g_st.coupon_caps or "{}")
    # 歯科系などクーポンを付けない取引先の商品を外す
    excl_names = _json.loads(g_st.coupon_exclude_suppliers
                             or _json.dumps(DEFAULT_COUPON_EXCLUDE_SUPPLIERS))
    excluded = _excluded_manage_numbers(db, excl_names)

    # 最新の商品分析（あれば）の診断を借りる
    diag = {}
    ps = list_periods(db)
    if ps:
        f, t = date.fromisoformat(ps[0]["from"]), date.fromisoformat(ps[0]["to"])
        for x in diagnose(_load(db, f, t))["items"]:
            diag[x["manage_number"]] = x

    prods = db.query(RakutenProduct).filter(
        RakutenProduct.is_active == True,                    # noqa: E712
        RakutenProduct.is_component == False).all()          # noqa: E712
    groups = {}
    for p in prods:
        mn = (p.rakuten_item_url or "").strip()
        if not mn or getattr(p, "is_material", False) or getattr(p, "discontinued", False):
            continue
        groups.setdefault(mn, []).append(p)

    inbound_of = _inbound_counter(db)

    out = []
    for mn, vs in groups.items():
        stock = sum(int(v.stock or 0) for v in vs)
        inbound = sum(inbound_of(v) for v in vs)
        daily = sum(int(v.sales_30_recent or 0) for v in vs) / 30
        prev = sum(prev_units.get(v.sku, 0) for v in vs)
        priced = [v for v in vs if (v.selling_price or 0) > 0 and (v.cost_jpy or 0) > 0]
        price = statistics.median([v.selling_price for v in priced]) if priced else 0
        cost = statistics.median([v.cost_jpy for v in priced]) if priced else 0
        ship = statistics.median([v.shipping_fee or 0 for v in priced]) if priced else 0
        margin0 = _profit_rate(price, cost, ship, comm, 0) * 100 if price else None
        cover = (stock / prev) if prev else None
        dx = diag.get(mn) or {}

        coupon, ads, reason = 0, "そのまま", []
        if stock <= 0:
            ads = "RPPから外す（在庫0）"
            reason.append("在庫が0。広告が当たってもクリック代だけかかる")
        elif prev and cover < 0.7:
            ads = "RPPの入札を下げる"
            reason.append(f"在庫{stock}個が前回SSの販売数{prev}個の{cover*100:.0f}%しかない。"
                          "クーポンを付けると早く切れる")
            if inbound:
                reason.append(f"発注済{inbound}個がSSに間に合うか確かめる")
        elif price and margin0 is not None:
            best = next((d for d in COUPON_STEPS
                         if _profit_rate(price, cost, ship, comm, d) * 100 >= min_margin), 0)
            # クーポンで前回SSの1.3倍売れても、SSのあと30日ぶん（発注済も数える）残るか
            after = stock + inbound - prev * COUPON_SS_LIFT
            keep_days = (after / daily) if daily else (999 if after > 0 else 0)
            enough = stock >= COUPON_MIN_STOCK and keep_days >= COUPON_KEEP_DAYS
            if price < COUPON_MIN_PRICE:
                reason.append(f"売価{price:.0f}円。{COUPON_MIN_PRICE}円未満はクーポン利用料"
                              f"{COUPON_FEE}円が重いので付けない")
            elif not best:
                reason.append(f"利益率{margin0:.0f}%で、割り引くと{min_margin:.0f}%を切る")
            elif not enough:
                reason.append(
                    f"在庫が少ないのでクーポンは付けない（在庫{stock}個"
                    + (f"・前回SSの{COUPON_SS_LIFT}倍売れるとSS後{max(0, keep_days):.0f}日ぶんしか残らない"
                       if stock >= COUPON_MIN_STOCK else f"・{COUPON_MIN_STOCK}個未満") + "）")
            else:
                kind = dx.get("kind")
                if kind == "low_cvr":
                    coupon = best
                    reason.append("来るのに買われない商品。クーポンで背中を押す")
                elif kind == "low_access":
                    coupon = min(best, COUPON_DEFAULT_MAX)
                    ads = "RPPの入札を少し上げる"
                    reason.append("買われるのに来ない商品。クーポンは控えめにして、アクセスを増やす")
                else:
                    coupon = min(best, COUPON_DEFAULT_MAX)
                    reason.append("在庫に余裕があり、割り引いても利益が残る")
        if not price:
            reason.append("売価か原価がマスタに無いので、利益が計算できない")

        # 取引先ごとの除外。利益が残っていてもクーポンは付けない
        excl_by = excluded.get(_mn_base(mn))
        if excl_by:
            coupon = 0
            reason.append(f"{excl_by}の商品はクーポンを付けない")

        cap = caps.get(mn)
        if cap is not None and coupon > int(cap):
            coupon = int(cap)
            reason.append(f"この商品は{int(cap)}%までと決めてある" if cap else "この商品はクーポンを付けないと決めてある")
        out.append({
            "manage_number": mn, "name": (vs[0].name or "")[:40], "variants": len(vs),
            "stock": stock, "inbound": inbound, "prev_ss_units": prev,
            "cover": round(cover, 2) if cover is not None else None,
            "price": round(price), "cost": round(cost),
            "margin": round(margin0, 1) if margin0 is not None else None,
            "margin_after": (round(_profit_rate(price, cost, ship, comm, coupon) * 100, 1)
                             if coupon else None),
            "coupon": coupon, "ads": ads, "reason": reason,
            "excluded_by": excl_by,
            "kind": dx.get("kind"), "access": dx.get("access"), "cvr": dx.get("cvr"),
        })

    out.sort(key=lambda x: (0 if x["coupon"] else 1 if x["ads"] != "そのまま" else 2,
                            -(x["prev_ss_units"] or 0)))
    return {
        "ss": {"key": w["key"], "start": w["start"].isoformat(), "end": w["end"].isoformat(),
               "prev_key": w["prev_key"]},
        "commission": comm, "min_margin": min_margin, "coupon_fee": COUPON_FEE,
        "coupon_min_price": COUPON_MIN_PRICE,
        "coupon_exclude_suppliers": excl_names,
        "has_analysis": bool(ps),
        "items": out,
    }


# ===================== やったことの記録 =====================

class ActionIn(BaseModel):
    manage_number: str = ""
    kind: str = "other"
    detail: str = ""
    start_date: date
    end_date: Optional[date] = None
    status: str = "done"
    source: str = "manual"
    note: str = ""


def _units_by_item(db, f: date, t: date) -> dict:
    """商品管理番号ごとの、期間中の販売個数（日別販売から）。"""
    from sqlalchemy import func as sa_func
    from app.models.rakuten_daily_sales import RakutenDailySales
    from app.models.rakuten_product import RakutenProduct
    to_mn = {p.sku: (p.rakuten_item_url or "").strip()
             for p in db.query(RakutenProduct.sku, RakutenProduct.rakuten_item_url).all()}
    rows = (db.query(RakutenDailySales.sku, sa_func.sum(RakutenDailySales.qty))
            .filter(RakutenDailySales.sale_date >= f, RakutenDailySales.sale_date <= t)
            .group_by(RakutenDailySales.sku).all())
    out = {}
    for sku, q in rows:
        mn = to_mn.get(sku) or sku
        out[mn] = out.get(mn, 0) + int(q or 0)
    return out


# まだやっていない案（Claudeの提案・OK待ち・OK済みで未実行・見送り）は効き目を出さない
WAITING_STATUSES = ("proposed", "approved", "rejected")


def _effect(db, a) -> dict:
    """始める前14日と、始めてから（最大14日・今日まで）の1日あたり販売数を比べる。"""
    if not a.start_date or a.status in WAITING_STATUSES:
        return {}
    today = date.today()
    # 今日の分はまだ途中なので、昨日までで比べる
    a_to = min(a.end_date or today, today - timedelta(days=1), a.start_date + timedelta(days=13))
    if a_to < a.start_date:
        return {"waiting": True}
    days_after = (a_to - a.start_date).days + 1
    before = _units_by_item(db, a.start_date - timedelta(days=14),
                            a.start_date - timedelta(days=1))
    after = _units_by_item(db, a.start_date, a_to)
    if a.manage_number:
        bu, au = before.get(a.manage_number, 0), after.get(a.manage_number, 0)
    else:
        bu, au = sum(before.values()), sum(after.values())
    bpd, apd = bu / 14, au / days_after
    w = _ss_window(a.start_date)
    in_ss = not (a_to < w["start"] or a.start_date > w["end"])
    return {"before_per_day": round(bpd, 2), "after_per_day": round(apd, 2),
            "change_pct": round((apd - bpd) / bpd * 100) if bpd else None,
            "days_after": days_after, "in_ss": in_ss}


def _action_out(db, a):
    return {"id": a.id, "manage_number": a.manage_number, "kind": a.kind, "detail": a.detail,
            "start_date": a.start_date.isoformat() if a.start_date else None,
            "end_date": a.end_date.isoformat() if a.end_date else None,
            "status": a.status, "source": a.source, "note": a.note,
            "effect": _effect(db, a)}


@router.get("/actions")
def list_actions(db: Session = Depends(get_db)):
    from app.models.rakuten_item_analysis import RakutenAction
    rows = db.query(RakutenAction).order_by(RakutenAction.start_date.desc(),
                                            RakutenAction.id.desc()).limit(300).all()
    return [_action_out(db, a) for a in rows]


@router.post("/actions")
def add_actions(body: list[ActionIn], db: Session = Depends(get_db)):
    from app.models.rakuten_item_analysis import RakutenAction
    made = []
    for x in body:
        a = RakutenAction(**x.model_dump())
        db.add(a)
        made.append(a)
    db.commit()
    return [_action_out(db, a) for a in made]


@router.patch("/actions/{aid}")
def update_action(aid: int, body: ActionIn, db: Session = Depends(get_db)):
    from app.models.rakuten_item_analysis import RakutenAction
    a = db.get(RakutenAction, aid)
    if not a:
        raise HTTPException(404, "見つかりません")
    for k, v in body.model_dump().items():
        setattr(a, k, v)
    db.commit()
    return _action_out(db, a)


@router.delete("/actions/{aid}")
def delete_action(aid: int, db: Session = Depends(get_db)):
    from app.models.rakuten_item_analysis import RakutenAction
    a = db.get(RakutenAction, aid)
    if a:
        db.delete(a)
        db.commit()
    return {"ok": True}


# ===================== クーポンを楽天に作る・自動の設定 =====================

class CouponIssueIn(BaseModel):
    groups: dict[int, list[str]]
    # 商品名の印を今から付ける。既定はSS開始の1時間前から
    title_now: bool = False
    # 期間をSS全体ではなく自分で決める（初日の4時間だけ・5日だけ など）
    start: Optional[str] = None     # "2026-12-04T20:00:00"
    end: Optional[str] = None
    label: Optional[str] = None     # 同じSSで何枚も作るときの呼び分け
    # 印は別に入れる（期間を割るときは1つの文言でまとめたい）
    skip_titles: bool = False


class TitleJobIn(BaseModel):
    manage_numbers: list[str]
    prefix: str
    start: str
    end: str


class GrowthSettingsIn(BaseModel):
    coupon_auto: Optional[bool] = None
    coupon_days: Optional[int] = None
    coupon_min_margin: Optional[float] = None
    rpp_mode: Optional[str] = None
    title_link: Optional[bool] = None
    coupon_caps: Optional[dict] = None
    coupon_exclude_suppliers: Optional[list] = None


def _coupon_out(c):
    return {"id": c.id, "ss_key": c.ss_key, "rate": c.rate, "name": c.name,
            "coupon_code": c.coupon_code, "get_url": c.get_url,
            "start_at": c.start_at.isoformat() if c.start_at else None,
            "end_at": c.end_at.isoformat() if c.end_at else None,
            "items": [x for x in (c.items or "").split(",") if x],
            "status": c.status, "error": c.error, "source": c.source,
            "created_at": c.created_at.isoformat() if c.created_at else None}


def _settings_out(st):
    import json as _json
    state = _json.loads(st.rpp_state or "{}")
    return {"coupon_auto": bool(st.coupon_auto), "coupon_days": st.coupon_days or 3,
            "coupon_min_margin": st.coupon_min_margin or 15,
            "rpp_mode": st.rpp_mode or "auto",
            "title_link": st.title_link is not False,
            "coupon_caps": _json.loads(st.coupon_caps or "{}"),
            "coupon_exclude_suppliers": _json.loads(
                st.coupon_exclude_suppliers
                or _json.dumps(DEFAULT_COUPON_EXCLUDE_SUPPLIERS)),
            "rpp_auto_excluded": state.get("auto_excluded") or [],
            "last_rpp_check": st.last_rpp_check.isoformat() if st.last_rpp_check else None}


@router.get("/coupons")
def list_coupons(db: Session = Depends(get_db)):
    from app.models.rakuten_item_analysis import RakutenCoupon
    from app.services.rakuten_growth_auto import get_settings
    rows = db.query(RakutenCoupon).order_by(RakutenCoupon.id.desc()).limit(50).all()
    return {"coupons": [_coupon_out(c) for c in rows],
            "settings": _settings_out(get_settings(db))}


@router.post("/coupons/check")
def check_coupon_api(db: Session = Depends(get_db)):
    from app.services import rakuten_coupon as rc
    from app.services.rakuten_growth_auto import _keys
    keys = _keys(db)
    if not keys:
        raise HTTPException(400, "RMSの鍵が設定されていません")
    return rc.check(*keys)


@router.post("/coupons/issue")
def issue_coupons(body: CouponIssueIn, db: Session = Depends(get_db)):
    from app.services import rakuten_coupon as rc
    from app.services.rakuten_growth_auto import issue_ss_coupons
    w = _ss_window(date.today())
    ss = {"key": w["key"], "start": w["start"].isoformat(), "end": w["end"].isoformat()}
    if body.start and body.end:
        # 期間を指定されたら、同じ率を何枚も作れるように呼び名を分ける
        ss = {"key": f"{w['key']}{body.label or ''}",
              "start": body.start, "end": body.end}
    try:
        return issue_ss_coupons(db, body.groups, ss, source="manual",
                                title_now=body.title_now,
                                skip_titles=body.skip_titles)
    except rc.CouponError as e:
        raise HTTPException(400, str(e))


@router.delete("/coupons/{cid}")
def remove_coupon(cid: int, db: Session = Depends(get_db)):
    from app.services import rakuten_coupon as rc
    from app.services.rakuten_growth_auto import delete_coupon
    try:
        return delete_coupon(db, cid)
    except rc.CouponError as e:
        raise HTTPException(400, str(e))


@router.patch("/settings")
def update_settings(body: GrowthSettingsIn, db: Session = Depends(get_db)):
    import json as _json
    from app.services.rakuten_growth_auto import get_settings
    st = get_settings(db)
    for k, v in body.model_dump(exclude_none=True).items():
        if k == "rpp_mode" and v not in ("auto", "notify", "off"):
            raise HTTPException(400, "rpp_mode は auto / notify / off")
        if k == "coupon_exclude_suppliers":
            setattr(st, k, _json.dumps(v, ensure_ascii=False))
            continue
        if k == "coupon_caps":
            v = _json.dumps({str(a): int(b) for a, b in v.items()}, ensure_ascii=False)
        setattr(st, k, v)
    db.commit()
    return _settings_out(st)


@router.post("/rpp-check")
def rpp_check_now(db: Session = Depends(get_db)):
    """RPPの見張りを今すぐ1回まわす（ふだんは1時間ごと）。"""
    from app.services.rakuten_growth_auto import get_settings, rpp_tick
    return rpp_tick(db, get_settings(db))



# ===================== 商品名の付け外し（拡張機能が実行） =====================

def _shop_id(db) -> str:
    from app.services.rakuten_growth_auto import _keys
    k = _keys(db)
    m = re.search(r"(\d{5,})", (k or ("", ""))[0] or "")
    return m.group(1) if m else ""


class SaleJobIn(BaseModel):
    manage_number: str
    new_price: Optional[int] = None     # 値下げ後の売価。空なら商品名だけ
    only_price: Optional[int] = None    # この売価のSKUだけ下げる
    title_prefix: Optional[str] = None  # 商品名の頭に付ける印
    start: str                          # "2026-12-04T20:00:00"
    end: str
    note: Optional[str] = ""


@router.get("/sales")
def list_sales(db: Session = Depends(get_db)):
    """期間限定の値下げの一覧。"""
    from app.models.rakuten_item_analysis import RakutenSaleJob
    rows = (db.query(RakutenSaleJob)
            .order_by(RakutenSaleJob.id.desc()).limit(200).all())
    return [{
        "id": r.id, "manage_number": r.manage_number,
        "new_price": r.new_price, "only_price": r.only_price,
        "title_prefix": r.title_prefix or "",
        "start": r.apply_at.isoformat() if r.apply_at else None,
        "end": r.revert_at.isoformat() if r.revert_at else None,
        "status": r.status, "error": r.error or "",
        "original_title": r.original_title or "",
        "applied_title": r.applied_title or "",
        "original_prices": r.original_prices or "",
        "note": r.note or "",
    } for r in rows]


@router.post("/sales")
def create_sale(body: SaleJobIn, db: Session = Depends(get_db)):
    """期間限定の値下げを予約する。時刻が来たらツールの巡回が実行する。"""
    from datetime import datetime as _dt
    from app.models.rakuten_item_analysis import RakutenSaleJob
    try:
        start = _dt.fromisoformat(body.start)
        end = _dt.fromisoformat(body.end)
    except ValueError:
        raise HTTPException(400, "日時の形が違います（2026-12-04T20:00:00）")
    if end <= start:
        raise HTTPException(400, "終わりが始まりより前です")
    if not body.new_price and not body.title_prefix:
        raise HTTPException(400, "値下げ後の売価か、商品名の印のどちらかは要ります")
    row = RakutenSaleJob(
        manage_number=body.manage_number.strip(),
        new_price=body.new_price, only_price=body.only_price,
        title_prefix=(body.title_prefix or "").strip() or None,
        apply_at=start, revert_at=end, status="waiting",
        note=(body.note or "").strip())
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"ok": True, "id": row.id}


@router.delete("/sales/{sid}")
def cancel_sale(sid: int, db: Session = Depends(get_db)):
    """予約を取り消す。もう当たっているものは、今すぐ元に戻す。"""
    from app.models.rakuten_item_analysis import RakutenSaleJob
    from app.services.rakuten_sale import _now
    row = db.get(RakutenSaleJob, sid)
    if not row:
        raise HTTPException(404, "見つかりません")
    if row.status == "applied":
        row.revert_at = _now()      # 次の巡回（1分以内）で戻る
    else:
        row.status = "canceled"
    db.commit()
    return {"ok": True, "status": row.status}


@router.get("/sale-queue")
def get_sale_queue(db: Session = Depends(get_db)):
    """拡張機能が取りにくる、値下げの当て・戻しの一覧。"""
    from app.services.rakuten_sale import sale_queue
    return {"shop_id": _shop_id(db), "items": sale_queue(db)}


@router.post("/sale-done")
def post_sale_done(payload: dict, db: Session = Depends(get_db)):
    from app.services.rakuten_sale import sale_done
    return sale_done(db, payload.get("results") or [])


@router.get("/title-queue")
def get_title_queue(db: Session = Depends(get_db)):
    from app.services.rakuten_growth_auto import title_queue
    return {"shop_id": _shop_id(db), "items": title_queue(db)}


@router.post("/title-done")
def post_title_done(payload: dict, db: Session = Depends(get_db)):
    from app.services.rakuten_growth_auto import title_done
    return title_done(db, payload.get("results") or [])


@router.post("/titles")
def create_titles(body: TitleJobIn, db: Session = Depends(get_db)):
    """商品名の印を、文言と期間を決めて入れる。"""
    from datetime import datetime as _dt
    from app.services.rakuten_growth_auto import queue_title
    try:
        start = _dt.fromisoformat(body.start)
        end = _dt.fromisoformat(body.end)
    except ValueError:
        raise HTTPException(400, "日時の形が違います（2026-12-04T19:00:00）")
    if end <= start:
        raise HTTPException(400, "終わりが始まりより前です")
    if not body.prefix.strip():
        raise HTTPException(400, "印の文言が空です")
    ids = [queue_title(db, mn.strip(), body.prefix.strip(), start, end)
           for mn in body.manage_numbers if mn.strip()]
    return {"ok": True, "ids": ids}


@router.get("/titles")
def list_titles(db: Session = Depends(get_db)):
    from app.models.rakuten_item_analysis import RakutenTitleJob
    rows = (db.query(RakutenTitleJob).order_by(RakutenTitleJob.id.desc()).limit(300).all())
    return [{"id": j.id, "manage_number": j.manage_number, "prefix": j.prefix,
             "status": j.status, "error": j.error,
             "apply_at": j.apply_at.isoformat() if j.apply_at else None,
             "revert_at": j.revert_at.isoformat() if j.revert_at else None,
             "original_title": j.original_title, "applied_title": j.applied_title}
            for j in rows]


# ===================== 毎日の見回り（Claudeが読む材料と、出した案） =====================
# 毎朝、Claude（定期タスク）が /brief を読んで、売上を伸ばす手を1〜3個考え、
# /proposals で「提案中」として残し、LINEで知らせる。社長が画面でOKを押したら
# 次の回にClaudeが実行して「やった」にし、7日後・14日後に /brief の
# reviews で効き目を見て、結果を note に書き足す。

def _jst_today() -> date:
    from datetime import datetime, timezone
    return datetime.now(timezone(timedelta(hours=9))).date()


def _sum_item_daily(db, f: date, t: date) -> dict:
    """商品ごとの、期間中のアクセス・注文・売上など（R-Karteの日次）。"""
    from sqlalchemy import func as F
    from app.models.rakuten_item_analysis import RakutenItemDaily as D
    rows = (db.query(D.manage_number, F.sum(D.access), F.sum(D.orders), F.sum(D.units),
                     F.sum(D.sales), F.sum(D.bookmark_add), F.count(D.id))
            .filter(D.day >= f, D.day <= t).group_by(D.manage_number).all())
    out = {}
    for mn, acc, od, un, sa, bm, n in rows:
        acc, od = int(acc or 0), int(od or 0)
        out[mn] = {"access": acc, "orders": od, "units": int(un or 0), "sales": int(sa or 0),
                   "cvr": round(od / acc * 100, 2) if acc else 0.0,
                   "fav": int(bm or 0), "days": int(n or 0)}
    return out


def _sum_rpp(db, f: date, t: date) -> dict:
    from sqlalchemy import func as F
    from app.models.rakuten_ad import RakutenAdItemDaily as R
    rows = (db.query(R.manage_number, F.sum(R.clicks), F.sum(R.cost), F.sum(R.sales),
                     F.sum(R.orders), F.max(R.bid))
            .filter(R.day >= f, R.day <= t).group_by(R.manage_number).all())
    return {mn: {"clicks": int(c or 0), "cost": int(co or 0), "sales": int(sa or 0),
                 "orders": int(o or 0), "bid": int(b or 0),
                 "roas": round(sa / co * 100) if co else None}
            for mn, c, co, sa, o, b in rows}


def _seo_by_item(db, today: date) -> dict:
    """商品ごとのSEO順位：今・7日前・30日で一番よかった順位（圏外はNone）。"""
    from datetime import datetime
    from app.models.seo import SeoKeyword, SeoRanking
    kws = {k.id: k for k in db.query(SeoKeyword).filter(SeoKeyword.is_active == True).all()}  # noqa: E712
    since = datetime.combine(today - timedelta(days=30), datetime.min.time())
    rows = (db.query(SeoRanking.seo_keyword_id, SeoRanking.rank, SeoRanking.checked_at)
            .filter(SeoRanking.checked_at >= since,
                    SeoRanking.seo_keyword_id.in_(list(kws) or [0]))
            .order_by(SeoRanking.checked_at).all())
    hist = {}
    for kid, rank, at in rows:
        hist.setdefault(kid, []).append((at.date(), rank))
    out = {}
    for kid, k in kws.items():
        h = hist.get(kid) or []
        if not h:
            continue
        now_day, now = h[-1]
        if (today - now_day).days > 3:
            continue          # しばらく取れていない語は出さない
        ago = [r for d, r in h if (now_day - d).days >= 7]
        ranks = [r for _, r in h if r]
        out.setdefault(k.product_sku or "", []).append({
            "kw": k.keyword, "now": now, "d7": ago[-1] if ago else None,
            "best30": min(ranks) if ranks else None})
    return out


def _review_action(db, a, days: int) -> dict:
    """やったことの、始める前14日と始めてからdays日の比べ（アクセス・転換率・売上・RPP）。"""
    f, t = a.start_date, a.start_date + timedelta(days=days - 1)
    bf, bt = a.start_date - timedelta(days=14), a.start_date - timedelta(days=1)
    mn = a.manage_number or ""

    def per_day(d, n):
        if mn:
            d = d.get(mn) or {}
        else:  # 店全体
            tot = {}
            for v in d.values():
                for k2, v2 in v.items():
                    if isinstance(v2, (int, float)) and v2 is not None:
                        tot[k2] = tot.get(k2, 0) + v2
            d = tot
        acc, od = d.get("access", 0), d.get("orders", 0)
        return {"access": round(acc / n, 1), "orders": round(od / n, 2),
                "sales": round(d.get("sales", 0) / n), "cvr": round(od / acc * 100, 2) if acc else 0.0}

    before = per_day(_sum_item_daily(db, bf, bt), 14)
    after = per_day(_sum_item_daily(db, f, t), days)
    rb, ra = _sum_rpp(db, bf, bt).get(mn), _sum_rpp(db, f, t).get(mn)
    w = _ss_window(f)
    return {"id": a.id, "manage_number": mn, "kind": a.kind, "detail": a.detail,
            "start_date": f.isoformat(), "after_days": days, "note": a.note,
            "in_ss": not (t < w["start"] or f > w["end"]),
            "before_per_day": before, "after_per_day": after,
            "rpp_before": rb, "rpp_after": ra}


def _excluded_now(db, inv: dict) -> dict:
    """いま広告が止まっている商品と、まだ実行されていない予約。

    止まっているもの（RMSの除外一覧の控え）には、在庫と、在庫0で
    自動停止したものかどうかを付ける。自動停止ぶんは入荷で勝手に
    戻るので、戻す提案は要らない。
    """
    from app.models.rakuten_ad import (RakutenAdBidRequest, RakutenAdExcluded,
                                       RakutenAdExcludeRequest)
    import json as _json

    from app.models.rakuten_item_analysis import RakutenGrowthSettings

    st = db.query(RakutenGrowthSettings).first()
    state = _json.loads((st.rpp_state if st else None) or "{}")
    auto = set(state.get("auto_excluded") or [])

    off = []
    for r in db.query(RakutenAdExcluded).all():
        mn = r.manage_number or ""
        off.append({"mn": mn, "name": (r.item_name or "")[:40],
                    "stock": inv.get(mn), "since": r.excluded_at or "",
                    "auto": mn in auto,
                    "resume_requested": bool(r.resume_requested)})
    off.sort(key=lambda x: (x["auto"], x["mn"]))
    return {
        "off": off,
        "stop_queued": [{"mn": r.manage_number, "reason": (r.reason or "")[:80],
                         "error": r.error or ""}
                        for r in db.query(RakutenAdExcludeRequest).all()],
        "bid_queued": [{"mn": r.manage_number, "bid": r.bid,
                        "reason": (r.reason or "")[:80], "error": r.error or ""}
                       for r in db.query(RakutenAdBidRequest).all()],
    }


def _pack_variants(prods: list, sold: dict, y: date) -> dict:
    """商品ページごとの、色・サイズ別の在庫と売れ方（2種類以上あるページだけ）。

    ページの在庫は全色の合計なので、売れ筋の色だけ切れていても「在庫あり」に
    見える。y48 はグレーSが切れて転換率が落ちたのに、直前の画像変更のせいだと
    読み違えた（2026-12-28）。

    prods … {sku, sku_id, mn, name, stock, inbound, sets, hidden, discontinued}
    sold  … {sku: {日付: 個数}}
    """
    by_sku = {p["sku"]: p for p in prods}
    # 「グレーM」のような楽天SKU番号は別の商品と重なるので、1つしか無いときだけ使う
    n_id = {}
    for p in prods:
        if p["sku_id"]:
            n_id[p["sku_id"]] = n_id.get(p["sku_id"], 0) + 1

    def days_of(p):
        d = sold.get(p["sku"])
        if d is None and n_id.get(p["sku_id"]) == 1 and p["sku_id"] not in by_sku:
            d = sold.get(p["sku_id"])
        return d or {}

    def inbound_of(p):
        # セットは中身の単品で発注するので、中身の入荷待ちから何セット分かを出す
        if not p["sets"]:
            return p["inbound"]
        n = [(by_sku[c]["inbound"] if c in by_sku else 0) // max(1, q) for c, q in p["sets"]]
        return min(n) if n else 0

    groups = {}
    for p in prods:
        if p["mn"] and not p["hidden"]:
            groups.setdefault(p["mn"], []).append(p)

    out = {}
    for mn, ps in groups.items():
        vs = []
        for p in ps:
            d = {k: q for k, q in days_of(p).items() if q and k <= y}
            s30 = sum(q for k, q in d.items() if k > y - timedelta(days=30))
            if p["stock"] <= 0 and not s30:
                continue        # 前から無い色（訳あり品など）は並べない
            vs.append({
                "sku": p["sku"], "name": p["name"][:40], "stock": p["stock"],
                "inbound": inbound_of(p), "sold30": s30,
                "sold7": sum(q for k, q in d.items() if k > y - timedelta(days=7)),
                "prev7": sum(q for k, q in d.items()
                             if y - timedelta(days=14) < k <= y - timedelta(days=7)),
                "last_sold": max(d).isoformat() if d else None,
                "discontinued": p["discontinued"]})
        if len(vs) < 2:
            continue
        vs.sort(key=lambda v: -v["sold30"])
        total = sum(v["sold30"] for v in vs)
        gone = sum(v["sold30"] for v in vs if v["stock"] <= 0)
        out[mn] = {"variants": vs,
                   "out_share30": round(gone / total * 100) if total else 0}
    return out


def _inbound_counter(db):
    """商品ごとの発注済（入荷待ち）を返す関数。置き場所が仕入先で違う。

    ・卸（歯ブラシなど）… 商品マスタの inbound / standard_stock
    ・中国輸入 … 発注履歴。マスタの欄はもう更新されず、古い数が残っている
      （y48グレーSが220個発注済なのに0に見えていた。2026-12-28）
    """
    from app.api.routes.rakuten import _ordered_by_sku_stage
    from app.models.wholesale import WholesaleItem
    o1, o2 = _ordered_by_sku_stage(db)
    maker = {r[0] for r in db.query(WholesaleItem.rakuten_product_id)
             .filter(WholesaleItem.rakuten_product_id != None).all()}  # noqa: E711

    def count(p) -> int:
        if p.id in maker:
            return int(p.inbound or 0) + int(p.standard_stock or 0)
        return int(o1.get(p.sku) or 0) + int(o2.get(p.sku) or 0)
    return count


def _variants_by_item(db, y: date) -> dict:
    import json as _json
    from app.models.rakuten_daily_sales import RakutenDailySales as S
    from app.models.rakuten_product import RakutenProduct

    def comps(raw):
        try:
            return [(c.get("sku", ""), int(c.get("qty") or 1))
                    for c in (_json.loads(raw) if raw else [])]
        except Exception:
            return []

    inbound_of = _inbound_counter(db)

    prods = [{
        "sku": p.sku or "", "sku_id": (p.rakuten_sku_id or "").strip(),
        "mn": (p.rakuten_item_url or "").strip(), "name": p.name or "",
        "stock": int(p.stock or 0),
        "inbound": inbound_of(p),
        "sets": comps(p.set_components),
        "hidden": bool(p.is_component or p.is_material or p.is_promo),
        "discontinued": bool(p.discontinued),
    } for p in db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all()]  # noqa: E712
    sold = {}
    for sku, d, q in (db.query(S.sku, S.sale_date, S.qty)
                      .filter(S.sale_date > y - timedelta(days=30), S.sale_date <= y).all()):
        sold.setdefault(sku, {})[d] = int(q or 0)
    return _pack_variants(prods, sold, y)


@router.get("/brief")
def daily_brief(db: Session = Depends(get_db)):
    """毎朝Claudeが読む材料。昨日までの7日と、その前の7日を商品ごとに並べる。"""
    from app.models.rakuten_item_analysis import RakutenAction, RakutenItemDaily as D
    today = _jst_today()
    y = today - timedelta(days=1)
    last = _sum_item_daily(db, y - timedelta(days=6), y)
    prev = _sum_item_daily(db, y - timedelta(days=13), y - timedelta(days=7))
    rpp = _sum_rpp(db, y - timedelta(days=6), y)
    seo = _seo_by_item(db, today)
    variants = _variants_by_item(db, y)
    latest = db.query(D.day).order_by(D.day.desc()).first()
    inv, names = {}, {}
    if latest:
        for r in db.query(D).filter(D.day == latest[0]).all():
            inv[r.manage_number] = r.inventory
            names[r.manage_number] = (r.name or "")[:40]

    items = []
    for mn in set(last) | set(prev) | set(rpp):
        L, P = last.get(mn) or {}, prev.get(mn) or {}
        if not L.get("access") and not P.get("access") and mn not in rpp:
            continue
        items.append({"mn": mn, "name": names.get(mn, ""), "stock": inv.get(mn),
                      "last7": L or None, "prev7": P or None,
                      "rpp7": rpp.get(mn), "seo": seo.get(mn) or [],
                      **(variants.get(mn) or {})})
    items.sort(key=lambda x: -((x["last7"] or {}).get("sales", 0)))

    daily = []
    from sqlalchemy import func as F
    for d, acc, od, sa in (db.query(D.day, F.sum(D.access), F.sum(D.orders), F.sum(D.sales))
                           .filter(D.day >= y - timedelta(days=13)).group_by(D.day)
                           .order_by(D.day).all()):
        daily.append({"day": d.isoformat(), "access": int(acc or 0),
                      "orders": int(od or 0), "sales": int(sa or 0)})

    acts = (db.query(RakutenAction).filter(RakutenAction.start_date >= today - timedelta(days=45))
            .order_by(RakutenAction.start_date.desc()).all())
    open_ = [{"id": a.id, "mn": a.manage_number, "kind": a.kind, "detail": a.detail,
              "status": a.status, "source": a.source, "start_date": a.start_date.isoformat(),
              "note": a.note} for a in acts]
    # 7日・14日たったものは、効き目を並べる（Claudeが判定してnoteに書き足す）
    reviews = []
    for a in acts:
        if a.status != "done" or not a.start_date:
            continue
        el = (y - a.start_date).days + 1
        for n in (7, 14):
            tag = f"【{n}日後】"
            if el >= n and tag not in (a.note or ""):
                reviews.append(_review_action(db, a, n))
                break
    # いま広告が止まっている商品。これを渡さないと、45日たって提案の
    # 記録が材料から落ちたあと「止まったままですよ」と気づく手がかりが
    # 無くなる（在庫0の自動停止は在庫が戻れば自動で再開するが、ROASで
    # 止めたものは誰も戻さない）
    excluded = _excluded_now(db, inv)

    w = _ss_window(today)
    return {"today": today.isoformat(), "data_to": y.isoformat(),
            "item_daily_latest": latest[0].isoformat() if latest else None,
            "ss": {"key": w["key"], "start": w["start"].isoformat(), "end": w["end"].isoformat()},
            "shop_daily": daily, "items": items, "actions": open_,
            "reviews": reviews, "rpp_excluded": excluded}


class ProposalIn(BaseModel):
    manage_number: str = ""
    kind: str = "other"
    detail: str            # 何をするか（例：商品名の頭に「クリスマス」を足す）
    why: str = ""          # なぜ（数字の根拠）
    how: str = ""          # 実行のしかた（ツールでやる／人の手で など）


@router.post("/proposals")
def add_proposals(body: list[ProposalIn], db: Session = Depends(get_db)):
    """Claudeの案を「提案中」で残す。同じ商品・同じ内容がまだ提案中なら足さない。"""
    from app.models.rakuten_item_analysis import RakutenAction
    today = _jst_today()
    made = []
    for x in body:
        dup = (db.query(RakutenAction)
               .filter(RakutenAction.status.in_(("proposed", "approved")),
                       RakutenAction.manage_number == x.manage_number,
                       RakutenAction.detail == x.detail).first())
        if dup:
            made.append(dup)
            continue
        note = x.why + (f"\n実行：{x.how}" if x.how else "")
        a = RakutenAction(manage_number=x.manage_number, kind=x.kind, detail=x.detail,
                          start_date=today, status="proposed", source="claude", note=note)
        db.add(a)
        made.append(a)
    db.commit()
    return [_action_out(db, a) for a in made]


def _is_rpp_stop(a) -> bool:
    """「楽天広告（RPP）を止める」提案か。

    同じ kind="rpp" でも「入札を入れる」提案があるので、文で見分ける。
    提案はClaudeが書く自由な文なので、文に「止める」があるか、
    実行のしかたが「広告の除外」になっているか、どちらかで拾う。
    """
    if (a.kind or "") != "rpp" or not (a.manage_number or "").strip():
        return False
    text = f"{a.detail or ''} {a.note or ''}"
    return ("止める" in text) or ("広告の除外" in text)


def _queue_rpp_stop(db, a) -> dict:
    """広告停止の予約を置く。実際に止めるのは拡張機能。"""
    from app.models.rakuten_ad import RakutenAdExcludeRequest
    mn = (a.manage_number or "").strip()
    row = (db.query(RakutenAdExcludeRequest)
           .filter(RakutenAdExcludeRequest.manage_number == mn).first())
    if not row:
        row = RakutenAdExcludeRequest(manage_number=mn)
        db.add(row)
    row.reason = f"クロコの提案でOK：{a.detail or ''}"[:200]
    row.error = ""
    return {"manage_number": mn,
            "message": "広告を止める予約を入れました。1時間ごとに拡張機能が"
                       "自分で楽天RMSの広告画面を開いて止めます"}


class DecideIn(BaseModel):
    decision: str        # ok / no / done
    note: str = ""


@router.post("/actions/{aid}/decide")
def decide_action(aid: int, body: DecideIn, db: Session = Depends(get_db)):
    """提案にOK／見送り、またはOK済みを実行した印（その日から効き目を数える）。"""
    from app.models.rakuten_item_analysis import RakutenAction
    a = db.get(RakutenAction, aid)
    if not a:
        raise HTTPException(404, "見つかりません")
    queued = None
    if body.decision == "ok":
        a.status = "approved"
        # 「広告を止める」はOKを押しただけでは何も起きなかった。
        # approved を読んで動かすものが無く、画面の「次の見回りで実行します」
        # と食い違っていた（広告費が出続けていた）。ここで予約を置く。
        # RPPには楽天のAPIが無いので、実際に止めるのは拡張機能
        if _is_rpp_stop(a):
            queued = _queue_rpp_stop(db, a)
            # 予約を置いた＝こちらで実行する。approved のままにすると
            # 7日後・14日後の効き目の比べが走らない（done のものだけを
            # 見ている）ので、押し直さなくても数え始められるようにする
            a.status = "done"
            a.start_date = _jst_today()
    elif body.decision == "no":
        a.status = "rejected"
    elif body.decision == "done":
        a.status = "done"
        a.start_date = _jst_today()
    else:
        raise HTTPException(400, "decision は ok / no / done のどれかです")
    if body.note:
        a.note = ((a.note or "") + "\n" + body.note).strip()
    db.commit()
    out = _action_out(db, a)
    if queued:
        out["queued"] = queued
    return out


class NoteIn(BaseModel):
    text: str


@router.post("/actions/{aid}/note")
def add_action_note(aid: int, body: NoteIn, db: Session = Depends(get_db)):
    """効き目の判定（【7日後】… など）を書き足す。"""
    from app.models.rakuten_item_analysis import RakutenAction
    a = db.get(RakutenAction, aid)
    if not a:
        raise HTTPException(404, "見つかりません")
    a.note = ((a.note or "") + "\n" + body.text).strip()
    db.commit()
    return _action_out(db, a)


@router.post("/line")
def growth_line(body: NoteIn, db: Session = Depends(get_db)):
    """見回りの結果を社長のLINEへ送る。

    クロコの「出品原稿：◯件」「商品構成：◯件」は、商品名とSKUの行に置き換える。
    """
    from app.services import croco_notice, secretary_line
    if not secretary_line.is_configured():
        raise HTTPException(400, "LINEが未設定です")
    text = croco_notice.enrich(db, body.text)
    if not text:
        return {"ok": True, "sent": False}   # 別のLINEでもう知らせた内容だけだった
    if not croco_notice.push(db, text):
        return {"ok": True, "sent": False, "held": "夜中なので、朝8時すぎにまとめて送ります"}
    return {"ok": True}
