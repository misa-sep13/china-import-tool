from sqlalchemy import Column, Integer, String, Date, DateTime, func

from app.core.database import Base


class AmazonAction(Base):
    """Amazonの「売上を伸ばす」案と、やったこと。

    楽天の RakutenAction と同じ役割。違うのは相手がSKUであること。
    クロコ（定期タスク）が proposed で置き、社長が画面でOK／見送りを
    押す。done になった日から7日後・14日後に効き目を数える。
    """
    __tablename__ = "amazon_actions"

    id = Column(Integer, primary_key=True)
    sku = Column(String, index=True)      # 商品のSKU（店全体の案なら空）
    kind = Column(String)                 # ads / price / image / title / review / stock / listing / other
    detail = Column(String)               # 何をするか（1行）
    start_date = Column(Date, index=True)
    end_date = Column(Date)
    status = Column(String, default="proposed")   # proposed / approved / done / rejected / stopped
    source = Column(String, default="claude")     # claude / manual
    note = Column(String)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
