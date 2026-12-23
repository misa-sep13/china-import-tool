from sqlalchemy import BigInteger, Column, DateTime, Integer
from sqlalchemy.sql import func

from app.core.database import Base


class WarehouseLeft(Base):
    """倉庫に残っている数（タオタロウの注文番号ごと）。

    注文の一部だけ使ったとき、タオタロウの数量は注文した数のまま変わらず、
    残りはWeChatで知らされるだけ。ここに控えて、在庫の計算に使う。
    """

    __tablename__ = "warehouse_left"

    oid = Column(BigInteger, primary_key=True, autoincrement=False)
    qty = Column(Integer, nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(),
                        onupdate=func.now())
