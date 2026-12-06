from sqlalchemy import Column, String, Text, DateTime
from sqlalchemy.sql import func

from app.core.database import Base


class MarketTrend(Base):
    """Amazonの検索キーワードの週ごとの検索数（tool4sellerのブランド分析から）。

    自社のAmazonの売上は2026-11-29からしか無く、去年の比が出せない。
    代わりに市場（そのキーワードで探す人の数）の季節の形を使う。
    weekly は [["2024-01-07", 544], ...]（週の始まりの日, その週の検索数）。
    """
    __tablename__ = "market_trends"

    keyword = Column(String, primary_key=True)   # 商品に結びつけた言葉
    term = Column(String)                         # 実際に取れた検索語
    weekly = Column(Text)                         # JSON
    fetched_at = Column(DateTime(timezone=True), server_default=func.now(),
                        onupdate=func.now())
