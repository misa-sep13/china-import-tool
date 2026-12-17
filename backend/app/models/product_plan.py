from sqlalchemy import Column, Integer, String, Text, DateTime
from sqlalchemy.sql import func
from app.core.database import Base


class ProductPlan(Base):
    """クロコが組んだ商品構成の案（1回ぶん）。

    リサーチ枠の「管理者からのコメント」は1行の文字で、外注さんが読んで
    ③の子（色・セット）、色ごとの中国語名とURL、付属品に手で落とし込んで
    いた。解釈違いの往復（a032 シニヨン、a030 インコ、a035 吊り下げ）は
    ほとんどここで起きている。

    クラウドの定期クロコが、コメント・競合・1688の実際の選択肢を突き合わせて
    案を作る（APIで頼むと1回ごとに有料なので、今のプランの範囲で動かす）。
    シートへは書かない（シートは丸ごと上書き保存なので、サーバーが書くと
    開いている画面の次の保存で消える）。欄へ入れるのはシートの画面が行う。
    """
    __tablename__ = "product_plans"

    id = Column(Integer, primary_key=True, index=True)
    workspace = Column(String, index=True, default="default")
    research_id = Column(String, index=True)
    #   waiting   クロコ待ち（クラウドの定期クロコが毎時45分ごろ組む）
    #   ready     案ができた（質問が残っていることもある）
    #   failed    組めなかった（error に理由）
    #   applied   欄に入れた
    status = Column(String, default="waiting", index=True)
    # 組んだときのコメント。あとでコメントが変わったら、案が古いと分かる
    comment = Column(Text)
    plan = Column(Text)                       # 案（JSON）
    error = Column(Text)
    model = Column(String)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(),
                        onupdate=func.now())
    applied_at = Column(DateTime(timezone=True), nullable=True)
