from sqlalchemy import Column, Integer, String, Text, DateTime
from sqlalchemy.sql import func
from app.core.database import Base


class ImageDelivery(Base):
    """画像外注さんからチャットワークに届いた商品画像（1回ぶん）。

    zipを手で落として開き、1枚ずつシートに入れていた。届いたら取り込んで
    割り当て案を作り、LINEのリンクで見てもらってから登録・Amazonへ送る。
    """
    __tablename__ = "image_deliveries"

    id = Column(Integer, primary_key=True, index=True)
    file_ids = Column(Text)                 # チャットワークのファイルID（,区切り）
    file_name = Column(String)
    sku = Column(String, index=True)        # ファイル名の頭のSKU
    listing_id = Column(Integer, index=True, nullable=True)
    kind = Column(String, default="full")   # full=一式 / fix=直し版だけ
    #   proposed 確認待ち / sending 送っている / done 済み / error 取り込めない
    #   nolisting ツールに出品の記録が無い / skipped 使わない
    status = Column(String, default="proposed", index=True)
    plan = Column(Text)                     # 割り当て案（JSON）
    error = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ImageDeliveryFile(Base):
    """届いた画像の中身。登録が済んだら消す（登録側に写るため）。"""
    __tablename__ = "image_delivery_files"

    id = Column(Integer, primary_key=True, index=True)
    delivery_id = Column(Integer, index=True)
    name = Column(String)
    mime = Column(String)
    size = Column(Integer)
    data = Column(Text)                     # base64
    token = Column(String, index=True)
