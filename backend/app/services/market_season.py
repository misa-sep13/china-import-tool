"""Amazonの季節のしらせ（友人の資料「季節の警告」を取り入れたもの）。

  比 r = 去年の「販売窓」の検索数 ÷ 去年の「直近60日に当たる期間」の検索数
    販売窓 = 今日発注した分が売れる期間（届いてから持ちたい日数のあいだ）
    去年の同じ日付に当てる（曜日をそろえるため364日前。2年前も見る）
  r ≦ 0.5 → 🍂季節終了   r ≦ 0.7 → 🍂下り坂   r ≧ 1.5 → 🌱季節入り

自社の去年の売上がまだ無いので、市場の形（キーワードの週ごとの検索数）を使う。
1年前と2年前の両方あれば平均（掛け算の平均）。向きが逆なら「要確認」で目安を出さない。
発注数を季節で掛けて増やすことはしない：
  🍂 … 季節換算の目安が計算どおりより少なければ、少ない方を既定の発注数にする（戻せる）
  🌱 … 「今日頼む分」を出すだけ。発注数は人が決める
"""
import json
import math
from datetime import date, timedelta

END_R = 0.5
DOWN_R = 0.7
UP_R = 1.5
MIN_WEEKS = 3          # どちらの期間も、これより少ない週しか無ければ判定しない


def _mean(weekly: list, start: date, end: date):
    vals = [v for s, v in weekly
            if v is not None and start <= date.fromisoformat(s) <= end]
    if len(vals) < MIN_WEEKS:
        return None
    return sum(vals) / len(vals)


def _ratio_one_year(weekly, today, win_from, win_to, years):
    shift = timedelta(days=364 * years)
    win = _mean(weekly, win_from - shift, win_to - shift)
    base = _mean(weekly, today - timedelta(days=60) - shift, today - shift)
    if win is None or not base:
        return None
    return win / base


def ratio(weekly: list, today: date, win_from: date, win_to: date):
    """(比, 状態)。状態は ok / check（向きが逆）/ none（データ不足）。"""
    rs = [r for r in (_ratio_one_year(weekly, today, win_from, win_to, y) for y in (1, 2))
          if r is not None and r > 0]
    if not rs:
        return None, "none"
    if len(rs) == 2 and ((rs[0] >= UP_R and rs[1] <= DOWN_R)
                         or (rs[0] <= DOWN_R and rs[1] >= UP_R)):
        return None, "check"
    r = math.exp(sum(math.log(x) for x in rs) / len(rs))
    return round(r, 2), "ok"


def label(r):
    if r is None:
        return None
    if r <= END_R:
        return "🍂季節終了"
    if r <= DOWN_R:
        return "🍂下り坂"
    if r >= UP_R:
        return "🌱季節入り"
    return None


def load(db) -> dict:
    """keyword → weekly のリスト。"""
    from app.models.market_trend import MarketTrend
    out = {}
    for t in db.query(MarketTrend).all():
        try:
            out[t.keyword] = json.loads(t.weekly or "[]")
        except Exception:
            pass
    return out


def annotate(db, items: list, products: dict, lead_days: int, target_days: int,
             min_order: int = 10, today: date = None) -> None:
    """発注画面の行に季節の印を足し、🍂のときは発注数を少ない方にする。

    products は product_id → Product。
    """
    today = today or date.today()
    trends = load(db)
    if not trends:
        return
    win_from = today + timedelta(days=lead_days)
    win_to = win_from + timedelta(days=target_days)
    near_to = today + timedelta(days=lead_days + 7)
    for it in items:
        p = products.get(it.get("product_id"))
        kw = (getattr(p, "season_keyword", None) or "").strip() if p else ""
        weekly = trends.get(kw)
        if not weekly:
            continue
        r, state = ratio(weekly, today, win_from, win_to)
        it["season"] = {"keyword": kw, "r": r, "state": state, "label": label(r)}
        lab = label(r)
        daily = float(it.get("daily") or 0)
        stock = int(it.get("stock") or 0)
        set_size = max(1, int(it.get("set_size") or 1))
        if not lab or daily <= 0:
            continue
        if lab.startswith("🍂"):
            est_pieces = max(0, math.floor(daily * r * target_days + 0.5) - stock)
            est = math.ceil(est_pieces / set_size) if est_pieces > 0 else 0
            qty = int(it.get("qty") or 0)
            if est < qty:
                it["season"]["original_qty"] = qty
                it["qty"] = est
                it["recommended_qty"] = est
                if est <= 0:
                    it["needs_order"] = False
                    it["season"]["zero"] = True
        else:
            r_near, st_near = ratio(weekly, today, today, near_to)
            if r_near:
                need = max(0, math.floor(daily * r_near * (lead_days + 7) + 0.5) - stock)
                sets = math.ceil(need / set_size) if need > 0 else 0
                it["season"]["today_need"] = sets
                it["season"]["show"] = sets >= min_order
