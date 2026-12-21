"""季節商品の日販。

困っていたこと:
  脇汗パッドのように売れる時期が決まっている商品は、時期外の日販が0になる。
  発注計算は直近30日と31〜60日前しか見ていないので、冬のあいだは
  「売れていない商品」として提案発注数0のまま発注推奨に出てこない。
  春に売れ始めてから気づいても、中国輸入のリードタイム（春節をまたぐと
  さらに延びる）には間に合わない。

考え方:
  季節が始まる手前で、去年の同じ時期の実績を日販の代わりに使う。
  いつから使うかは「リードタイム＋在庫を持つ日数」ぶん手前から。
  こうすると春節で納期が延びる年は自動で早く出てくるし、季節が
  終われば勝手に0へ戻るので、秋に脇汗パッドを仕入れることはない。

  時期外は何もしない。今までどおり日販0・提案0のまま置く。

去年の実績が取れない商品（去年はまだ売っていなかった・日次販売の記録が
その時期まで遡れない）は、商品マスタの season_qty（1シーズンの見込み数）
を手で入れてもらう。スーパーセールの上乗せと同じ考え方。
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional


@dataclass
class SeasonInfo:
    """その商品の季節が、今どの段階にあるか。"""
    phase: str                  # pre（先回りして仕入れる時期）/ in（季節中）/ off（時期外）
    season_start: date
    season_end: date
    window_start: date          # この日から pre に入る
    daily_avg: float            # 季節中の日販（去年の実績か、手入力から）
    source: str                 # last_year（去年の実績）/ manual（手入力）/ none
    last_year_qty: int          # 去年の同じ時期に売れた数（参考表示用）
    season_days: int


def _month_last_day(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def _season_range(start_month: int, end_month: int, year: int) -> tuple[date, date]:
    """その年に始まる季節の、開始日と終了日。

    end_month が start_month より小さいときは年をまたぐ（11月〜2月など）。
    """
    start = date(year, start_month, 1)
    end_year = year if end_month >= start_month else year + 1
    end = date(end_year, end_month, _month_last_day(end_year, end_month))
    return start, end


def resolve_season(start_month: int, end_month: int, today: date) -> tuple[date, date]:
    """今の季節、または次に来る季節の期間を返す。

    季節のまっただ中なら、その回の期間。そうでなければ次に来る回。
    年をまたぐ季節があるので、前年始まりの回も候補に入れて調べる。
    """
    candidates = [
        _season_range(start_month, end_month, y)
        for y in (today.year - 1, today.year, today.year + 1)
    ]
    for start, end in candidates:
        if start <= today <= end:
            return start, end
    upcoming = [c for c in candidates if c[0] > today]
    if upcoming:
        return min(upcoming, key=lambda c: c[0])
    # ここへは来ないはずだが、来たら直近の回を返す（判断を止めないため）
    return max(candidates, key=lambda c: c[0])


def season_info(
    product,
    daily_sums: dict[date, int],
    stockout_days: set[date],
    lead_days: int,
    target_days: int,
    today: Optional[date] = None,
) -> Optional[SeasonInfo]:
    """季節商品の日販を出す。季節商品でなければ None。

    daily_sums … その商品の日付ごとの販売数（セットページぶんを集めたあと）
    stockout_days … 在庫切れだった日。分母から外す
    """
    if not getattr(product, "seasonal", False):
        return None
    start_month = getattr(product, "season_start_month", None)
    end_month = getattr(product, "season_end_month", None)
    if not start_month or not end_month:
        return None
    if not (1 <= int(start_month) <= 12 and 1 <= int(end_month) <= 12):
        return None

    today = today or date.today()
    season_start, season_end = resolve_season(int(start_month), int(end_month), today)
    # 先回りして仕入れ始める日。届くまでの日数と、何日分持つかを足したぶん手前
    window_start = season_start - timedelta(days=max(0, lead_days) + max(0, target_days))

    if season_start <= today <= season_end:
        phase = "in"
    elif window_start <= today < season_start:
        phase = "pre"
    else:
        phase = "off"

    season_days = (season_end - season_start).days + 1

    # 去年の同じ時期。うるう年で1日ずれても実用上は困らないので365日で戻す
    ly_start = season_start - timedelta(days=365)
    ly_end = season_end - timedelta(days=365)
    ly_qty = 0
    ly_stockout = 0
    d = ly_start
    while d <= ly_end:
        if d in stockout_days:
            ly_stockout += 1
        else:
            ly_qty += daily_sums.get(d, 0)
        d += timedelta(days=1)

    manual = getattr(product, "season_qty", None) or 0
    if manual > 0:
        # 手入力は1シーズンの合計。季節の長さで割って日販にする
        daily_avg = manual / max(1, season_days)
        source = "manual"
    elif ly_qty > 0:
        eff_days = max(1, season_days - ly_stockout)
        daily_avg = ly_qty / eff_days
        source = "last_year"
    else:
        daily_avg = 0.0
        source = "none"

    return SeasonInfo(
        phase=phase,
        season_start=season_start,
        season_end=season_end,
        window_start=window_start,
        daily_avg=round(daily_avg, 2),
        source=source,
        last_year_qty=ly_qty,
        season_days=season_days,
    )


def season_out(info: Optional[SeasonInfo]) -> Optional[dict]:
    """画面に出すための形。"""
    if not info:
        return None
    return {
        "phase":         info.phase,
        "season_start":  info.season_start.isoformat(),
        "season_end":    info.season_end.isoformat(),
        "window_start":  info.window_start.isoformat(),
        "daily_avg":     info.daily_avg,
        "source":        info.source,
        "last_year_qty": info.last_year_qty,
        "season_days":   info.season_days,
    }
