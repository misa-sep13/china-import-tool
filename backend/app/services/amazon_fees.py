"""Amazonの手数料を「販売手数料」と「FBA配送代行」に分ける。

商品の fba_fee には、SP-APIの手数料見積もり（TotalFeesEstimate）が入っている。
これは「販売手数料＋FBA配送代行」の合計で、そのときの出品価格で計算されたもの。
ここに「売上×販売手数料率」を足すと、販売手数料を2回引くことになる
（Amazon売上の画面・値下げ提案で、利益が売上の約1割低く出ていた）。

  FBA配送代行 = fba_fee − 出品価格 × 販売手数料率
  販売手数料   = 実際の売値 × 販売手数料率
"""
from typing import Optional


def fee_rate(p) -> float:
    return float(getattr(p, "amazon_fee_rate", None) or 0.10)


def fba_only_fee(p) -> Optional[float]:
    """1個あたりのFBA配送代行手数料（販売手数料を除いたもの）。分からなければ None

    SP-APIの手数料の内訳から実額が取れていれば、それをそのまま使う。
    無ければ、これまでどおり合計から逆算する。
    """
    real = getattr(p, "fba_ship_fee", None)
    if real is not None and float(real) > 0:
        return float(real)
    total = float(getattr(p, "fba_fee", None) or 0)
    if total <= 0:
        return None
    listed = float(getattr(p, "selling_price", None) or 0)
    if listed <= 0:
        return None
    return max(0.0, total - listed * fee_rate(p))


def unit_fees(p, price: float) -> dict:
    """売値 price で1個売ったときの手数料。

    出品価格が分からず分けられないときは、見積もりの合計をそのまま使う
    （その場合は売値が変わっても販売手数料は変わらない扱いになる）。
    """
    rate = fee_rate(p)
    fba = fba_only_fee(p)
    if fba is not None:
        return {"referral": price * rate, "fba": fba}
    total = float(getattr(p, "fba_fee", None) or 0)
    if total > 0:
        return {"referral": 0.0, "fba": total}
    return {"referral": price * rate, "fba": 0.0}
