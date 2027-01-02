from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func

from app.core.database import Base


class LineTalk(Base):
    """LINEでゆなさんが送った言葉1つと、その返事。

    決まった形（状況・売価・やること）はツールがその場で答え、
    それ以外はクロコに渡す。クロコへの頼みの控えも兼ねる。
    """
    __tablename__ = "line_talks"

    id = Column(Integer, primary_key=True, index=True)
    # LINEは同じものを2回届けることがある。2回動かさないための目印
    event_id = Column(String, unique=True, index=True)
    text = Column(Text)
    reply = Column(Text)
    # auto=ツールが答えた ／ waiting=クロコ待ち ／ done=クロコが答えた ／ failed=あきらめた
    status = Column(String, default="auto", index=True)
    tries = Column(Integer, default=0)                        # クロコを起こした回数
    fired_at = Column(DateTime(timezone=True), nullable=True)
    taken_at = Column(DateTime(timezone=True), nullable=True)  # クロコが受け取った
    answered_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
