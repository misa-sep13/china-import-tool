from sqlalchemy import Column, Integer, String, Float, Date, DateTime, UniqueConstraint
from sqlalchemy.sql import func

from app.core.database import Base


class RakutenItemAnalysis(Base):
    """RMS「アクセス・流入分析 → 商品分析」のCSV（商品ごと・期間まとめ）。

    売上 ＝ アクセス人数 × 転換率 × 客単価 に分けて、商品ごとに
    どこが弱いかを見るための元データ。APIでは取れないので週1回CSVを入れる。
    同じ期間を入れ直したら置き換える。
    """
    __tablename__ = "rakuten_item_analysis"
    __table_args__ = (UniqueConstraint("period_from", "period_to", "manage_number",
                                       name="uq_item_analysis_period_item"),)

    id = Column(Integer, primary_key=True)
    period_from = Column(Date, nullable=False, index=True)
    period_to = Column(Date, nullable=False, index=True)
    manage_number = Column(String, nullable=False, index=True)   # 商品管理番号
    item_id = Column(String)
    name = Column(String)
    genre = Column(String)
    sales = Column(Float, default=0)          # 売上（税込）
    orders = Column(Integer, default=0)       # 売上件数
    units = Column(Integer, default=0)        # 売上個数
    access = Column(Integer, default=0)       # アクセス人数
    uu = Column(Integer, default=0)           # ユニークユーザー数
    cvr = Column(Float, default=0)            # 転換率（%）
    aov = Column(Float, default=0)            # 客単価
    new_buyers = Column(Integer, default=0)
    repeat_buyers = Column(Integer, default=0)
    reviews_posted = Column(Integer, default=0)   # 期間中のレビュー投稿数
    rating = Column(Float, default=0)             # レビュー総合評価
    total_reviews = Column(Integer, default=0)    # 総レビュー数
    stay_sec = Column(Float, default=0)
    bounce = Column(Integer, default=0)
    exit_rate = Column(Float, default=0)
    fav_users = Column(Integer, default=0)        # 期間中のお気に入り登録
    fav_total = Column(Integer, default=0)
    stock = Column(Integer, default=0)
    imported_at = Column(DateTime, server_default=func.now())
