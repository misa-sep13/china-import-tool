from sqlalchemy import Column, Integer, String, Text, DateTime
from sqlalchemy.sql import func

from app.core.database import Base


class AmazonSerp(Base):
    """Amazonの検索1ページ目（リサーチの精査で「似た商品が何個あるか」を見るため）。

    Claude in ChromeではAmazonを開けなくなったので、社長のChromeの拡張機能
    （輸入管理ツール連携）が裏で検索ページを読み、ここへ送る。
      status: pending（頼んだ）/ done（読めた）/ error
      items:  [{pos, asin, title, image, sponsored, prime, price, rating, reviews}]
    """
    __tablename__ = "amazon_serps"

    id = Column(Integer, primary_key=True)
    keyword = Column(String, nullable=False, index=True)
    status = Column(String, default="pending")
    items = Column(Text)
    total = Column(String)          # 「○件以上の結果」の文字
    error = Column(Text)
    debug = Column(Text)            # 広告・primeの見分けを確かめる手がかり（最初の数件）
    requested_at = Column(DateTime(timezone=True), server_default=func.now())
    fetched_at = Column(DateTime(timezone=True))
    seen_at = Column(DateTime(timezone=True))      # クロコが候補を選び終えた日時（空＝まだ見ていない）
