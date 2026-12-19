from sqlalchemy import Column, Integer, String, Float, DateTime, UniqueConstraint
from sqlalchemy.sql import func

from app.core.database import Base


class AmazonStorageFee(Base):
    """FBA在庫保管料のレポート（GET_FBA_STORAGE_FEE_CHARGES_DATA）を月×ASINでためる。

    締まった月の値は変わらないので、取ったら保存して使い回す
    （レポートの作成は回数制限があり、毎回作ると429になる）。

    base_rate  その月の料率（円/㎥・税抜）。10〜12月は繁忙期の料率
    vol_m3     Amazonが実測した1個の体積（㎥）。商品マスタの寸法より確か
    avg_qty    その月の平均在庫数
    fee        推定保管料（免除を引いたあと）
    surcharge  保管率サーチャージ
    waived     新商品特典などで免除された額
    """
    __tablename__ = "amazon_storage_fee"
    __table_args__ = (
        UniqueConstraint("ym", "asin", name="uq_amazon_storage_fee"),
    )
    id = Column(Integer, primary_key=True)
    ym = Column(String(7), nullable=False, index=True)      # 2026-11
    asin = Column(String(16), nullable=False, index=True)
    tier = Column(String(40), default="")                   # Standard-Size など
    category = Column(String(60), default="")               # shoes & bags / Others
    base_rate = Column(Float, default=0.0)
    vol_m3 = Column(Float, default=0.0)
    avg_qty = Column(Float, default=0.0)
    fee = Column(Float, default=0.0)
    surcharge = Column(Float, default=0.0)
    waived = Column(Float, default=0.0)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(),
                        onupdate=func.now())
