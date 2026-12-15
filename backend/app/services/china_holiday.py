"""中国の長期休暇で工場が止まるぶん、発注のリードタイムを自動で延ばす。

春節と国慶節は工場が長期間止まるので、その前に多めに発注しておかないと
在庫が切れる。かといって一年中多めに持つと資金が寝るので、休暇が
近づいたときだけ自動で発注数が増える形にしている。

やっていることは「発注してから入荷するまでの間に工場の休みが何日
入るかを数えて、そのぶんリードタイムに足す」だけ。休みを過ぎれば
足す日数が0に戻るので、終わったあとの戻し忘れが起きない。
"""
import json
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

log = logging.getLogger("china_holiday")

# 春節（旧正月）の元日。旧暦なので毎年ずれる。
CNY_DATES = {
    2025: date(2025, 1, 29),
    2026: date(2026, 2, 17),
    2027: date(2027, 2, 6),
    2028: date(2028, 1, 26),
    2029: date(2029, 2, 13),
    2030: date(2030, 2, 3),
    2031: date(2031, 1, 23),
    2032: date(2032, 2, 11),
    2033: date(2033, 1, 31),
    2034: date(2034, 2, 19),
    2035: date(2035, 2, 8),
}

# 国慶節は毎年10月1日から。法定休日は7日間。
NATIONAL_DAY_MONTH = 10
NATIONAL_DAY_DAY = 1


@dataclass
class ClosedPeriod:
    name:  str
    start: date
    end:   date   # この日まで止まる（この日を含む）

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def overlap_days(self, start: date, end: date) -> int:
        """[start, end] と重なる日数。"""
        s = max(self.start, start)
        e = min(self.end, end)
        return (e - s).days + 1 if e >= s else 0


# ---------- タオタロウの営業日カレンダー ----------
# 春節の日付は旧暦なので下の表で持っているが、工場が何日止まるかは年ごとに
# 違う。タオタロウの営業日カレンダー（GET /api/v1/calendar）を取り込んで、
# 実際の休みが分かる年はそちらを使う。取れていない年は下の表で見当をつける。
#
# カレンダーの type は 1＝営業日・2＝中国事務所の休日・3＝日本事務所の休日・
# 4＝全社休日。工場と買付・検品が止まるのは中国側（2・4）。
# 日本事務所（3）が長く止まると、配送依頼や支払いの手続きが進まないので、
# 5日以上続くときだけ数える（土日や日本の祝日1日は数えない）。
CHINA_OFF_TYPES = (2, 4)
JP_OFF_TYPE = 3
OFF_TYPES = (2, 3, 4)

_CAL: dict = {}        # 'YYYY-MM-DD' -> {"type": int, "remark": str}
_CAL_AT: float = 0.0   # 最後に読み込んだ時刻
_CAL_TTL = 6 * 3600    # これを過ぎたらDBから読み直す


def set_calendar(days) -> None:
    """取り込んだカレンダーを覚える。days は calendar_days() の形。"""
    global _CAL, _CAL_AT
    out = {}
    for r in (days or []):
        if isinstance(r, dict):
            day = str(r.get("date") or "")[:10]
            if day:
                out[day] = {"type": int(r.get("type") or 1),
                            "remark": str(r.get("remark") or "")}
    _CAL = out
    _CAL_AT = time.monotonic()


def saved_calendar(db) -> list:
    """DBに保存してあるカレンダーを読む（無ければ空）。"""
    from app.models.settings import OrderSettings
    row = db.query(OrderSettings).first()
    raw = getattr(row, "china_calendar", None) if row else None
    if not raw:
        return []
    try:
        d = json.loads(raw)
    except Exception:
        return []
    return d.get("days") or []


def _calendar() -> dict:
    """今のカレンダー。古ければDBから読み直す。

    発注の計算はいろいろな経路から呼ばれるので、呼び出し側に読み込みを
    任せると入れ忘れる。ここで面倒を見る。DBが読めなくても計算は
    止めない（下の表で見当をつけるぶんは動く）。
    """
    global _CAL_AT
    # 空でも「読んだ」ことを _CAL_AT で覚える。中身の有無で見ると、
    # カレンダーが空の間じゅう毎回DBを読みに行ってしまう
    # （発注の計算はこの関数を何百回も呼ぶ）
    if _CAL_AT and (time.monotonic() - _CAL_AT) < _CAL_TTL:
        return _CAL
    try:
        from app.core.database import SessionLocal
        db = SessionLocal()
        try:
            set_calendar(saved_calendar(db))
        finally:
            db.close()
    except Exception as e:
        log.warning(f"営業日カレンダーを読めません: {e}")
        _CAL_AT = time.monotonic()
    return _CAL


def _block_name(start: date, end: date, remarks: list) -> str:
    """休みのかたまりに名前を付ける（中国側）。"""
    text = "".join(remarks)
    if "春節" in text or "春节" in text or "旧正月" in text:
        return f"春節{start.year}"
    if "国慶" in text or "国庆" in text:
        return f"国慶節{start.year}"
    days = (end - start).days + 1
    if start.month in (1, 2, 3) and days >= 5:
        return f"春節{start.year}"
    if start.month == 10 and start.day <= 3:
        return f"国慶節{start.year}"
    for word, name_ja in (("労働節", "労働節"), ("劳动节", "労働節"),
                          ("メーデー", "労働節"), ("中秋", "中秋節"),
                          ("端午", "端午節"), ("清明", "清明節"),
                          ("元旦", "元旦"), ("元日", "元旦")):
        if word in text:
            return f"{name_ja}（タオタロウの休み）"
    short = next((r for r in remarks if r), "")
    if short:
        return f"{short}（タオタロウの休み）"
    return f"タオタロウの休み（{start.month}月）"


def calendar_blocks(cal: dict = None) -> list:
    """カレンダーの休みを、続いている日ごとのかたまりにする。"""
    cal = _calendar() if cal is None else cal
    days = sorted(d for d, v in cal.items()
                  if int(v.get("type") or 1) in OFF_TYPES)
    out: list = []
    run: list = []
    for d in days:
        try:
            cur = datetime.strptime(d, "%Y-%m-%d").date()
        except ValueError:
            continue
        if run and (cur - run[-1]).days == 1:
            run.append(cur)
        else:
            if run:
                out.append(run)
            run = [cur]
    if run:
        out.append(run)
    blocks = []
    for run in out:
        start, end = run[0], run[-1]
        remarks = [cal.get(d.isoformat(), {}).get("remark", "") for d in run]
        types = {int(cal.get(d.isoformat(), {}).get("type") or 1) for d in run}
        days_n = (end - start).days + 1
        if types & set(CHINA_OFF_TYPES):
            # 中国側の休み。工場・買付・検品が止まる
            name = _block_name(start, end, remarks)
            # 春節は短くても数える。国慶節は10月の頭の本番だけ（連休明けの
            # 飛び石の休みまで数えると、休みが二重に出る）
            keep = (name.startswith("春節")
                    or (name.startswith("国慶節") and start.day <= 3)
                    or days_n >= 5)
        else:
            # 日本事務所だけの休み。配送依頼や支払いの手続きが止まる
            short = next((r for r in remarks if r), "")
            name = (f"{short}（タオタロウ日本の休み）" if short
                    else f"タオタロウ日本の休み（{start.month}月）")
            keep = days_n >= 5
        if keep:
            blocks.append(ClosedPeriod(name=name, start=start, end=end))
    return blocks


def closed_periods(
    year_from: int,
    year_to: int,
    cny_before: int = 7,
    cny_after: int = 15,
    national_days: int = 7,
    use_calendar: bool = True,
) -> list[ClosedPeriod]:
    """工場が止まる期間の一覧。

    春節は法定休日より長く止まる工場が多いので、前後に日数を足せるように
    している（既定は前7日・後15日のおよそ3週間）。

    タオタロウの営業日カレンダーが取り込めている年は、見当ではなく
    実際の休みの日付を使う（春節には前後の余裕をそのまま足す。工場は
    タオタロウの事務所より早く止まり、遅く動き出すため）。
    """
    out: list[ClosedPeriod] = []
    blocks = calendar_blocks() if use_calendar else []
    known_cny = {b.start.year for b in blocks if b.name.startswith("春節")}
    known_nat = {b.start.year for b in blocks if b.name.startswith("国慶節")}
    for b in blocks:
        if not (year_from <= b.start.year <= year_to):
            continue
        if b.name.startswith("春節"):
            # カレンダーはタオタロウの事務所の休み。工場はそれより早く
            # 止まり、遅く動き出す。設定の前後の余裕（春節の日からの
            # 前7日・後15日）と、実際の休みの、広いほうを取る。
            # 休みに余裕を足し算すると二重に延びてしまう
            cny = CNY_DATES.get(b.start.year)
            start, end = b.start, b.end
            if cny:
                start = min(start, cny - timedelta(days=max(0, cny_before)))
                end = max(end, cny + timedelta(days=max(0, cny_after)))
            else:
                start -= timedelta(days=max(0, cny_before))
                end += timedelta(days=max(0, cny_after))
            out.append(ClosedPeriod(name=b.name, start=start, end=end))
        else:
            out.append(b)
    for y in range(year_from, year_to + 1):
        cny = CNY_DATES.get(y)
        if cny and y not in known_cny:
            out.append(ClosedPeriod(
                name=f"春節{y}",
                start=cny - timedelta(days=max(0, cny_before)),
                end=cny + timedelta(days=max(0, cny_after)),
            ))
        if national_days > 0 and y not in known_nat:
            nd = date(y, NATIONAL_DAY_MONTH, NATIONAL_DAY_DAY)
            out.append(ClosedPeriod(
                name=f"国慶節{y}",
                start=nd,
                end=nd + timedelta(days=national_days - 1),
            ))
    out.sort(key=lambda p: p.start)
    return out


@dataclass
class LeadTimeEffect:
    base_lead_days:      int
    effective_lead_days: int                 # 今日発注したぶんが実際に入荷するまでの日数
    plan_lead_days:      int                 # 発注数の計算に使う日数（次回発注の遅れも織り込む）
    extra_days:          int                 # plan - base
    reason:              str | None          # 効いている休暇の名前
    arrival_date:        date | None         # 今日発注したぶんの入荷見込み日
    next_period:         ClosedPeriod | None # 次に来る休暇（まだ効いていなくても返す）


def lead_time_effect(
    today: date,
    base_lead_days: int,
    cny_before: int = 7,
    cny_after: int = 15,
    national_days: int = 7,
) -> LeadTimeEffect:
    """今日発注したら何日で入荷するかを、工場の休みを考慮して出す。

    リードタイムを延ばすと入荷日が後ろにずれ、ずれた先にさらに休みが
    かかることがあるので、変化しなくなるまで数回まわして収束させる。
    """
    periods = closed_periods(today.year - 1, today.year + 2,
                             cny_before, cny_after, national_days)
    lead = max(0, base_lead_days)
    hit: list[str] = []
    for _ in range(10):
        arrival = today + timedelta(days=lead)
        extra = 0
        hit = []
        for p in periods:
            # 発注日の翌日から入荷予定日までに挟まる休みを数える
            d = p.overlap_days(today + timedelta(days=1), arrival)
            if d > 0:
                extra += d
                hit.append(p.name)
        new_lead = max(0, base_lead_days) + extra
        if new_lead == lead:
            break
        lead = new_lead

    future = [p for p in periods if p.end >= today]
    return LeadTimeEffect(
        base_lead_days=max(0, base_lead_days),
        effective_lead_days=lead,
        plan_lead_days=lead,
        extra_days=lead - max(0, base_lead_days),
        reason="・".join(dict.fromkeys(hit)) if hit else None,
        arrival_date=today + timedelta(days=lead),
        next_period=future[0] if future else None,
    )


def order_lead_effect(
    today: date,
    base_lead_days: int,
    review_days: int,
    cny_before: int = 7,
    cny_after: int = 15,
    national_days: int = 7,
) -> LeadTimeEffect:
    """発注数の計算に使うリードタイム。

    今日のぶんの遅れだけを見ていると、休み前に間に合う最後の発注が
    通常数量のままになり、その次の入荷までの穴が埋まらない。

    かといって「今日」と「review_days後」の2点だけを比べると、
    休みの直前に数量がいったん下がってまた跳ね上がる谷ができる。
    次に発注するまでの間（0〜review_days日後）のどこで発注しても
    足りるように、その期間でいちばん長くなる日数を採用する。

    入荷見込み日（arrival_date）は今日のぶんの実際の日付を返す。
    発注数に使うのは plan_lead_days のほう。
    """
    now = lead_time_effect(today, base_lead_days, cny_before, cny_after, national_days)
    plan, reason = now.effective_lead_days, now.reason
    for k in range(1, max(0, review_days) + 1):
        e = lead_time_effect(today + timedelta(days=k), base_lead_days,
                             cny_before, cny_after, national_days)
        if e.effective_lead_days > plan:
            plan, reason = e.effective_lead_days, e.reason
    return LeadTimeEffect(
        base_lead_days=now.base_lead_days,
        effective_lead_days=now.effective_lead_days,
        plan_lead_days=plan,
        extra_days=plan - now.base_lead_days,
        reason=reason,
        arrival_date=now.arrival_date,
        next_period=now.next_period,
    )
