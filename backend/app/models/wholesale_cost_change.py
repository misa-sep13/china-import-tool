"""卸の請求書から楽天マスタの原価を書き換えた記録。

歯磨き粉などのメーカー品は、仕入れる会社や時期で単価が変わる。
請求書が届くたびに「最後の請求書の単価（税込）」をマスタの原価にする。
何をいくらからいくらに変えたか、赤字にならないかをここに残して画面とLINEで見せる。

  status: applied … 原価を書き換えた
          same    … 原価は前と同じだった
          older   … もっと新しい請求書がすでに入っているので変えなかった
          near    … 品名が似ている商品はあるが、自信がないので変えなかった（要確認）
          unmatched … マスタに当たる商品が見つからなかった（要確認）
          baseline  … 仕組みを入れた時点の区切り（これより前の書類は自動では触らない）
"""
from sqlalchemy import Column, Integer, String, Float, DateTime, Text
from sqlalchemy.sql import func

from app.core.database import Base


class WholesaleCostChange(Base):
    __tablename__ = "wholesale_cost_changes"

    id = Column(Integer, primary_key=True, index=True)
    document_id = Column(Integer, index=True)      # 書類（import_permits.id）
    supplier = Column(String)
    doc_no = Column(String, index=True)
    issued = Column(String, index=True)            # 請求日 YYYY-MM-DD
    line_name = Column(String)                     # 請求書の品名
    unit_price = Column(Float)                     # 請求書の単価（税抜）
    qty = Column(Integer)
    rakuten_sku = Column(String, index=True)
    rakuten_name = Column(String)
    kind = Column(String, default="single")        # single（単品）/ set（セット）
    old_cost = Column(Float)                       # 税込
    new_cost = Column(Float)                       # 税込
    status = Column(String, index=True)
    # 書き換えたあとの利益（楽天の売価 − 原価 − 手数料 − 送料）
    selling_price = Column(Float)
    profit = Column(Float)
    profit_rate = Column(Float)
    note = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
