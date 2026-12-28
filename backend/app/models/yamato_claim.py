from sqlalchemy import Column, Date, DateTime, Integer, LargeBinary, String, Text
from sqlalchemy.sql import func

from app.core.database import Base


class YamatoClaimSetting(Base):
    """ヤマトへの請求書に載せる自社の情報と、送り先。

    リポジトリは誰でも見られるので、角印・振込先・電話番号・宛先は
    コードに書かず、必ずここ（データベース）にだけ置く。
    """
    __tablename__ = "yamato_claim_settings"

    id = Column(Integer, primary_key=True)
    data = Column(Text)                 # JSON。項目は services/yamato_claim.py の FIELDS
    stamp = Column(LargeBinary)         # 角印（PNG）


class YamatoClaim(Base):
    """ヤマトの破損・紛失で、代品の代金を請求した1件。

    status: sending（送信中）/ sent（送信済み）/ failed（送れなかった）
    """
    __tablename__ = "yamato_claims"

    id = Column(Integer, primary_key=True)
    kind = Column(String, nullable=False)              # damage / lost
    order_number = Column(String, index=True)
    tracking = Column(String, nullable=False, index=True)
    lines = Column(Text, nullable=False)               # [{name, qty, unit_price, manage_number}]
    invoice_date = Column(Date, nullable=False)
    total = Column(Integer, nullable=False)            # 請求額（税込）
    file_name = Column(String)
    mail_to = Column(String)
    subject = Column(String)
    body = Column(Text)
    photos = Column(Integer, default=0)
    status = Column(String, nullable=False, default="sending")
    error = Column(Text)
    note = Column(Text)
    sent_at = Column(DateTime(timezone=True))
    paid_at = Column(Date)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
