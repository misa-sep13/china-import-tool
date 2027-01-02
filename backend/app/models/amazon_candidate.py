from sqlalchemy import Column, Integer, String, Float, Text, DateTime
from sqlalchemy.sql import func
from app.core.database import Base


class AmazonCandidate(Base):
    """クロコが1ページ目から見つけたリサーチ候補（外注さんが1688を探す前の段階）。

    シートは画面が丸ごと保存するので、クロコは直接書かない。ここに並べておき、
    シートの「🤖クロコの候補」から外注さんが選んでシートに入れる。
    入れたら status=taken、見送りは skip。
    """
    __tablename__ = "amazon_candidates"

    id = Column(Integer, primary_key=True)
    asin = Column(String, unique=True, index=True, nullable=False)
    keyword = Column(String)          # 見つけた検索語
    source = Column(String)           # own（うちの商品から広げた）/ aba（伸びている言葉）/ scout（セラースカウト）/ sprout（🌱伸び始めの市場）/ image（🖼見せ方で勝てる市場）
    seed = Column(String)             # 広げる元（うちのSKUや元の言葉）
    title = Column(Text)
    image = Column(Text)
    price = Column(Float)
    rating = Column(Float)
    reviews = Column(Integer)
    bought = Column(Integer)          # 過去1か月で○点以上購入（無ければnull）
    volume = Column(Integer)          # 検索語の週間検索数
    same_count = Column(Integer)      # 1ページ目で同じ形の商品の数
    verdict = Column(String)          # go / maybe（◎○）
    summary = Column(Text)            # ひとことの理由
    notes = Column(Text)              # JSON [文字列]（レビュー👍👎・差別化など）
    status = Column(String, default="new", index=True)   # new / taken / skip
    status_note = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ScoutCheck(Base):
    """セラースカウトの商品を、クロコが見た記録。同じ物を2回見ないために残す。"""
    __tablename__ = "scout_checks"

    asin = Column(String, primary_key=True)
    state = Column(String, index=True)   # drop（外した）/ wait（1ページ目待ち）/ done（候補に入れた）
    keyword = Column(String)             # 1ページ目を見る語
    note = Column(Text)                  # 外した理由など
    checked_at = Column(DateTime(timezone=True))
