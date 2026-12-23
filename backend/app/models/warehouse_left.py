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


class WarehouseUse(Base):
    """便ごとに、その注文から実際に使う数。注文数と違うときだけ控える。

    タオタロウの便には注文した数のまま載るので、一部だけ使う・残数を
    使い切るときは、便の中身を読むときにこの数へ読み替える。
    """

    __tablename__ = "warehouse_use"

    sid = Column(BigInteger, primary_key=True, autoincrement=False)
    oid = Column(BigInteger, primary_key=True, autoincrement=False)
    used = Column(Integer, nullable=False)        # 実物の個数
    units = Column(Integer, nullable=True)        # 仕入先の単位（入数で割り切れないときは空）
    created_at = Column(DateTime(timezone=True), server_default=func.now())
