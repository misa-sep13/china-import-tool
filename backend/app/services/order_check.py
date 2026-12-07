"""発注画面の自動✔。友人の「✔の付け方と例外ルール」を取り入れたもの。

自動で✔が付く：発注数が出ている（目標より5日分以上足りず、10個以上）
自動の✔を外す：
  赤字        … 商品利益（広告費・保管料込み、Vine・ブランド割引は別）が直近30日でマイナス。
                 保管料は年平均の料率で見る（10〜12月の繁忙期料金で見ると、
                 季節だけで赤字に見える商品が出てしまう。amazon_money.py）。
                 30日に売れていない商品は直近90日で見る。90日にも売れていなければ判定しない
  今後✔しない … 人がボタンで指定した商品（保存する）
外したら理由を行と件数で出す。人が手で付けた✔・外した✔は画面側でそのまま。
✔そのものは保存しない（毎回計算から作り直す）。
タオタロウの発注書・発注済の数え方には触らない。
"""
from datetime import date, timedelta

from sqlalchemy.orm import Session

from app.models.product import Product


def _profit_by_sku(db: Session, days: int) -> dict:
    from app.services.amazon_money import compute_profit
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    r = compute_profit(db, start, end)
    return {i["sku"]: i for i in r.get("items", [])}


def annotate(db: Session, items: list) -> list:
    """発注画面の行に auto_check / skip_reason / profit_check を足す。"""
    try:
        p30 = _profit_by_sku(db, 30)
        p90 = _profit_by_sku(db, 90)
    except Exception:
        p30, p90 = {}, {}
    no_auto = {pid for (pid,) in db.query(Product.id)
               .filter(Product.no_auto_check == True).all()}   # noqa: E712

    # 季節（市場の検索数の形）。🍂なら発注数を少ない方にするので、✔の判定より先に
    try:
        from app.models.settings import OrderSettings
        from app.services import market_season
        row = db.query(OrderSettings).first()
        lead = int(getattr(row, "lead_days", 60) or 60) if row else 60
        target = int(getattr(row, "daily_target_days", 70) or 70) if row else 70
        mo = int(getattr(row, "min_order_qty", 10) or 10) if row else 10
        products = {p.id: p for p in db.query(Product).all()}
        market_season.annotate(db, items, products, lead, target, mo)
    except Exception:
        pass

    for it in items:
        sku = it.get("sku") or ""
        judged = None
        for days, src in ((30, p30), (90, p90)):
            r = src.get(sku)
            if r and (r.get("paid_units") or 0) > 0:
                judged = {"days": days, "profit": r.get("profit") or 0,
                          "paid_units": r.get("paid_units") or 0}
                break
        it["profit_check"] = judged
        it["no_auto_check"] = it.get("product_id") in no_auto

        reason = None
        if (it.get("season") or {}).get("zero"):
            reason = "season0"
        elif it.get("needs_order"):
            if it["no_auto_check"]:
                reason = "never"
            elif judged and judged["profit"] < 0:
                reason = "loss"
        it["skip_reason"] = reason
        it["auto_check"] = bool(it.get("needs_order")) and reason is None
    return items
