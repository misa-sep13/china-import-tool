"""発注数の計算を、設定で「日別実績（新）」と「加重平均（前）」に切り替える。

発注管理・全在庫一覧・発注プレビューは、ここを通して発注数を出す。
設定の order_method を legacy にすると前の計算にすぐ戻る。

新しい計算（order_logic）：
  日販   = 在庫があった日だけで割る。Vineは引く。まとめ買いは頭打ち。
           セールの日は実際の倍率でふだんの数に直す。新商品は売り始めからの日数
  勢い   = (直近の数えられる7日の販売 + 5) ÷ (日販×日数 + 5)、0.5〜1.0
  目標   = (持ちたい日数70 + セール上乗せ + 中国の休みの上乗せ) × 勢い
  発注   = 日販×目標 − 全在庫。目標より5日分以上足りず、10個以上のときだけ
全在庫（FBA販売可＋輸送中＋梱包中＋発注済＋別個数在庫）の数え方は前と同じ。
発注済はタオタロウへの自分の発注のうち未出荷の分（タオタロウ仕様のまま）。
"""
import math
from dataclasses import dataclass
from typing import Optional

from app.services.calc import (CalcSettings, calc_order_qty, calc_sale_extra_days,
                               weighted_daily)
from app.services.order_logic import LogicSettings


@dataclass
class Ctx:
    method: str                 # "daily" / "legacy"
    logic: LogicSettings
    holiday_extra: float
    sale_extra: float


@dataclass
class SwitchResult:
    qty: int
    qty_pieces: int
    days_left: int
    daily: float
    stock: int
    growth: float
    target: int
    available: int
    inbound: int
    is_sale: bool
    need_signed: int            # 目標との差（足りなければプラス、余っていればマイナス）
    hold_reason: str = ""
    method: str = "daily"


def context(db, row, s: CalcSettings) -> Ctx:
    method = (getattr(row, "order_method", None) or "daily") if row else "daily"
    logic = LogicSettings()
    if row is not None:
        logic.base_target_days = getattr(row, "daily_target_days", None) or 70
        logic.min_order_qty = getattr(row, "min_order_qty", None) or logic.min_order_qty
    sale = 0.0
    if method == "daily":
        try:
            from app.services.order_plan import sale_extra
            sale = sale_extra(db, logic) or 0.0
        except Exception:
            sale = 0.0
        if not sale:
            # セール期間の登録が無いときは、発注設定のセール欄を使う
            sale = calc_sale_extra_days(s)
    return Ctx(method=method, logic=logic,
               holiday_extra=float(s.holiday_extra_days or 0), sale_extra=sale)


def compute(ctx: Ctx, db, p, available: int, inbound: int, processing: int,
            extra_stock: int, s7: float, s15: float, s30: float, s60: float,
            s90: float, s: CalcSettings) -> SwitchResult:
    """1商品の発注数。inbound には発注済（未出荷）を足して渡す（前と同じ）。"""
    set_size = max(1, p.set_size or 1)
    stock = available + inbound + processing + extra_stock
    if ctx.method != "daily":
        c = calc_order_qty(available=available, inbound=inbound, processing=processing,
                           extra_stock=extra_stock, sales_7=s7, sales_15=s15,
                           sales_30=s30, sales_60=s60, set_size=set_size, s=s,
                           sales_90=s90)
        daily = weighted_daily(s7, s15, s30, s60, s90, s)
        need = (round(daily * c.growth * (s.lead_days + calc_sale_extra_days(s)
                                          + (s.holiday_extra_days or 0)) - stock)
                if daily > 0 else 0)
        return SwitchResult(qty=c.qty, qty_pieces=c.qty_pieces, days_left=c.days_left,
                            daily=c.daily, stock=c.stock, growth=c.growth,
                            target=c.target, available=available, inbound=inbound,
                            is_sale=c.is_sale, need_signed=need, method="legacy")

    from app.services.order_plan import plan_for
    r = plan_for(db, p, stock, ctx.logic, holiday_extra=ctx.holiday_extra,
                 sale_extra_days=ctx.sale_extra)
    d = r.daily or 0.0
    target = int(math.floor(d * r.target_days + 0.5)) if d > 0 else 0
    return SwitchResult(
        qty=r.qty, qty_pieces=r.qty_pieces,
        days_left=int(r.days_left) if d > 0 else 9999,
        daily=round(d, 2), stock=stock, growth=r.trend, target=target,
        available=available, inbound=inbound, is_sale=ctx.sale_extra > 0,
        need_signed=(target - stock) if d > 0 else 0,
        hold_reason=r.hold_reason, method="daily",
    )
