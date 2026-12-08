"""Amazon広告（スポンサープロダクト）の自動運用。

友人の店の運用（docs/Amazon広告の運用方法.md）をもとにした、毎日の自動調整。
目標は1つ：「売上を落とさずに、店全体の TACOS（広告費÷店全体の売上・税込）を目標に寄せる」。

- 広告レポートは日ごと・語ごとに残す（60日の数字で決めるため、合計だけでは足りない）
- Amazonへ送ったもの・送ろうとしたものは全部 AdsChange に残し、まとめて戻せるようにする
- 処理ごとに「止める／送らない試し／送る」を持つ（AdsOpsState）。最初は全部「送らない試し」
"""
from sqlalchemy import (Column, Integer, String, Float, Text, DateTime, Date,
                        Boolean, Index, UniqueConstraint)
from sqlalchemy.sql import func

from app.core.database import Base


class AdsReportDaily(Base):
    """広告レポートの1日1行。

    kind:
      target   … 入札の単位（キーワード・商品ターゲット・オートの4種）ごと
      term     … お客さんが実際に打った検索語ごと（オートの除外・昇格に使う）
      campaign … キャンペーンごと（予算の判定に使う）
    注文・売上は7日帰属（スポンサープロダクトの標準）。売上は税込。広告費は税抜き。
    """
    __tablename__ = "ads_report_daily"
    __table_args__ = (
        Index("ix_ads_report_kind_day", "kind", "day"),
        Index("ix_ads_report_campaign", "campaign_id", "day"),
    )

    id = Column(Integer, primary_key=True)
    kind = Column(String, nullable=False)
    day = Column(Date, nullable=False)
    campaign_id = Column(String, default="")
    campaign_name = Column(String, default="")
    ad_group_id = Column(String, default="")
    target_id = Column(String, default="")        # keywordId / targetId
    target_text = Column(String, default="")      # キーワード・ターゲットの中身
    match_type = Column(String, default="")       # EXACT / PHRASE / BROAD / TARGETING_EXPRESSION…
    search_term = Column(String, default="")
    budget = Column(Float)                        # campaign のときだけ
    impressions = Column(Integer, default=0)
    clicks = Column(Integer, default=0)
    cost = Column(Float, default=0)
    orders = Column(Integer, default=0)
    sales = Column(Float, default=0)


class AdsBudgetUsage(Base):
    """キャンペーンの予算の使い具合を毎時残す。

    「予算切れ」はレポートからは分からない（広告費＝予算でも切れていないことがある）。
    22時より前に使い切ったかを見るため、毎時の記録を取る。
    """
    __tablename__ = "ads_budget_usage"
    __table_args__ = (Index("ix_ads_budget_usage_c", "campaign_id", "at"),)

    id = Column(Integer, primary_key=True)
    at = Column(DateTime(timezone=True), nullable=False)
    day = Column(Date, nullable=False, index=True)   # 日本の日付
    hour = Column(Integer, default=0)                # 日本の時
    campaign_id = Column(String, nullable=False)
    budget = Column(Float, default=0)
    usage_pct = Column(Float, default=0)


class AdsChange(Base):
    """自動運用が送った（送ろうとした）変更の1件。

    mode:   dry（送らない試し）/ live（送った）
    status: planned（試しで出しただけ）/ sent / failed / reverted / skipped
    before / after は数字か状態をそのまま文字で持つ（戻すときに使う）。
    """
    __tablename__ = "ads_changes"
    __table_args__ = (Index("ix_ads_changes_entity", "entity", "entity_id"),)

    id = Column(Integer, primary_key=True)
    run_id = Column(String, index=True)
    job = Column(String, index=True)          # newprod / budget / promote / negative / archive / weekly / watch / sale
    rule = Column(String)                     # どの決まりか（日本語）
    entity = Column(String)                   # keyword_bid / target_bid / adgroup_bid / budget / keyword_create / target_create / negative_create / negative_delete / keyword_state / target_state / campaign_create
    entity_id = Column(String)
    campaign_id = Column(String)
    ad_group_id = Column(String)
    product = Column(String)                  # 商品のまとまり（キャンペーン名のラベル）
    text = Column(String)                     # キーワード・ASIN・検索語など
    before = Column(String)
    after = Column(String)
    why = Column(Text)
    mode = Column(String, default="dry")
    status = Column(String, default="planned", index=True)
    error = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    reverted_at = Column(DateTime(timezone=True))


class AdsOpsState(Base):
    """スイッチ・数字・最後に動いた日など。1キー1行（値はJSON）。"""
    __tablename__ = "ads_ops_state"

    key = Column(String, primary_key=True)
    value = Column(Text)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AdsControl(Base):
    """「ずっと比べる組」。この組の商品は削らない（毎週の調整・アーカイブ・赤字の入札下げの外）。

    広告費の順に2つずつ組にして、くじで片方を選ぶ。広告費の約1/4がこちらに入るようにする。
    """
    __tablename__ = "ads_control"

    product = Column(String, primary_key=True)
    is_control = Column(Boolean, default=False)
    pair_no = Column(Integer)
    spend_at_assign = Column(Float, default=0)
    assigned_at = Column(DateTime(timezone=True), server_default=func.now())
