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
