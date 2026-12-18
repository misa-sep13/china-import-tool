from sqlalchemy import Column, Integer, String, Text, DateTime
from sqlalchemy.sql import func
from app.core.database import Base


class DraftJob(Base):
    """出品原稿のSTEP1〜3をクロコに書いてもらう頼み（1回ぶん）。

    STEP1（キーワード・タイトル）、STEP2（5行・ターゲット・色合い）、
    STEP3（画像作成指示書）は、シートがプロンプトを組み立て、人がChatGPTなどに
    貼って、答えを貼り戻していた。そのコピペをクラウドの定期クロコに任せる
    （APIで頼むと1回ごとに有料なので、今のプランの範囲で動かす）。

    プロンプトはシートが今までどおり組み立てて置く。答えが届いたら、サーバーが
    欄に振り分けて（services/draft_apply.py）次のSTEPを頼む。シートを開いていなくても進む。
    シートには上書き防止（版の確認）があるので、開いている画面とは取り合わない。
    """
    __tablename__ = "draft_jobs"

    id = Column(Integer, primary_key=True, index=True)
    workspace = Column(String, index=True, default="default")
    research_id = Column(String, index=True)
    kind = Column(String, index=True)          # step1 / step2 / step3
    #   waiting   クロコ待ち（毎時45分ごろ）
    #   ready     答えが届いた
    #   failed    書けなかった（error に理由）
    #   applied   欄に入れた
    status = Column(String, default="waiting", index=True)
    title = Column(String)                     # 一覧で見分けるための商品名
    prompt = Column(Text)
    answer = Column(Text)
    error = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(),
                        onupdate=func.now())
    answered_at = Column(DateTime(timezone=True), nullable=True)
    applied_at = Column(DateTime(timezone=True), nullable=True)
    # 次のSTEPのプロンプトの型（JSON：{"step2": …, "step3": …}）。⟦…⟧ を入れた値で埋めて頼む
    chain = Column(Text, nullable=True)
    # サーバーが欄に入れなかった理由（手で書いた欄がある・鍵など）。人がボタンで入れる
    note = Column(Text, nullable=True)
