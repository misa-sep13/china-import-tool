from sqlalchemy import Column, Integer, String, Text, DateTime
from sqlalchemy.sql import func
from app.core.database import Base


class QtyAsk(Base):
    """「初回発注数とVINEの確認」1回ぶん。聞いたことと、その答え。

    これまでは外注さんがチャットワークで聞き、ゆなさんが引用返信で
    数を書き、外注さんがそれを読んでリサーチシートの「初回」「VINE」欄に
    手で入れていた。最後の転記が外注さんの仕事を縛っていたので、
    答えをここに置き、シートが自分で取り込むようにする。

    シートの欄へサーバーから直接書かないのは、シートが全体を1つの
    JSONとして丸ごと上書き保存しているため。外注さんが開いたままだと
    次の自動保存で消される。シートの側が読みに来て、自分で入れる。
    """
    __tablename__ = "qty_asks"

    id = Column(Integer, primary_key=True, index=True)
    workspace = Column(String, index=True, default="default")
    # シートの枠ID（research.id）。答えをどの枠に入れるかの目印
    research_id = Column(String, index=True)
    sku = Column(String)
    name = Column(String)
    # 聞いた中身（JSON）。kids: [{key, label, cn}]、price・unit・asin
    body = Column(Text)
    # 答え（JSON）。{kid key: {"qty": 50, "vine": true}}
    answer = Column(Text)
    note = Column(Text)                       # 答えに添える一言
    asked_at = Column(DateTime(timezone=True), server_default=func.now())
    answered_at = Column(DateTime(timezone=True), nullable=True)
    # シートが取り込んだ時刻。入っていないものだけシートに知らせる
    applied_at = Column(DateTime(timezone=True), nullable=True)
    # 取り下げ（採用をやめた等）。一覧から外す
    is_cancelled = Column(Integer, default=0)
