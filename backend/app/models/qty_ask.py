from sqlalchemy import Column, Integer, String, Text, DateTime
from sqlalchemy.sql import func
from app.core.database import Base


class QtyAsk(Base):
    """「初回発注数とVINEの確認」1回ぶん。聞いたことと、その答え。

    これまでは外注さんがチャットワークで聞き、ゆなさんが引用返信で
    数を書き、外注さんがそれを読んで発注画面に手で打っていた。
    答えた数でそのまま初回発注まで進める（services/qty_order.py）。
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
    # 使っていない（シートへ書き戻していた頃の名残。列は消さずに置く）
    applied_at = Column(DateTime(timezone=True), nullable=True)
    # 答えた数で初回発注まで進める。その進み具合。
    #   ""               まだ（答えが無い）
    #   waiting_master   商品マスタ登録（❷）待ち。10分おきに見直す
    #   ordering         送っている最中（二重に送らないための札）
    #   ordered          発注した
    #   stopped          止まった。自動では送り直さない（二重発注を防ぐ）
    order_state = Column(String, default="", index=True)
    order_note = Column(Text)                 # 止まった理由・発注の中身
    ordered_at = Column(DateTime(timezone=True), nullable=True)
    # 取り下げ（採用をやめた等）。一覧から外す
    is_cancelled = Column(Integer, default=0)
