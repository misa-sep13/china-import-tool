from sqlalchemy import Column, Integer, String, Float, Date, DateTime, Index, UniqueConstraint
from sqlalchemy.sql import func

from app.core.database import Base


class AmazonMoneyDaily(Base):
    """Amazonのお金の動きを、日×SKU×種類でためる。商品利益の計算に使う。

    source:
      fin … お金の記録（Finances 2024-06-19 transactions）。日は計上日（日本時間）
      ads … 広告レポート（スポンサープロダクト）。日は広告の日。金額は税抜き
    kind（fin）:
      units       出荷した数（quantityShipped）
      sales       商品代金（ProductCharges）
      promo       値引き（PromoRebates。マイナス）
      commission  販売手数料（マイナス。税込み）
      fba         FBA配送代行（マイナス。税込み）
      points      Amazonポイント（マイナス）
      fee_other   ほかのAmazon手数料（マイナス）
      fee_discount 手数料の割引（新商品特典のブランド割引。プラス）。利益計算には入れない
      refund_sales / refund_promo / refund_fees  返金（返した代金・値引きの戻し・手数料の調整）
      storage     在庫保管手数料（店全体。sku は空）
      incentive   特典・補てん（店全体またはSKU。プラス）
      other:<名前> 上のどれでもないもの
    kind（ads）: ad_cost
    """
    __tablename__ = "amazon_money_daily"
    __table_args__ = (
        UniqueConstraint("source", "day", "sku", "kind", name="uq_amazon_money_daily"),
        Index("ix_amazon_money_daily_day", "day"),
    )

    id = Column(Integer, primary_key=True)
    source = Column(String, nullable=False)
    day = Column(Date, nullable=False)
    sku = Column(String, nullable=False, default="")
    kind = Column(String, nullable=False)
    amount = Column(Float, default=0)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(),
                        onupdate=func.now())
