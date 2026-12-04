"""Amazon広告（スポンサープロダクト）の自動開始まわり。

Vineでレビューが付いた新商品に、オートのキャンペーンを1つ作る。
レビュー0のうちに広告を回すと、クリックされても買われずに広告費だけ出ていく。
"""
from sqlalchemy import (Column, Integer, String, Float, Text, DateTime,
                        Boolean)
from sqlalchemy.sql import func

from app.core.database import Base


class AdsConnection(Base):
    """広告APIのつなぎ込み（1行だけ）と、自動開始の設定。

    リフレッシュトークンは環境変数ではなくここに持つ。
    「広告をつなぐ」ボタンでAmazonの許可画面から戻ってきたときに入る。
    """
    __tablename__ = "ads_connection"

    id = Column(Integer, primary_key=True, default=1)
    refresh_token = Column(Text)
    profile_id = Column(String)
    profile_name = Column(String)
    connected_at = Column(DateTime)
    # 許可画面へ送り出したときの合言葉。戻ってきた値と照らし合わせる
    oauth_state = Column(String)
    # off … 何もしない / propose … レビューが付いたら知らせるだけ（送らない試し）
    # auto … レビューが付いたら自動で広告を始める
    mode = Column(String, default="propose")
    daily_budget = Column(Integer, default=200)   # 1日の予算（円）
    default_bid = Column(Integer, default=16)     # オートの入札（円）
    last_check_at = Column(DateTime)


class AdsLaunch(Base):
    """商品ごとの「広告を始めたか」。

    waiting  … Vineは始まったがレビュー待ち
    ready    … レビューが付いた（propose のときは押されるのを待つ）
    launched … こちらで広告を始めた
    existing … もう広告がある（手で作ったものなど）ので作らない
    skipped  … 広告を出さないことにした
    error    … 作ろうとして失敗した
    """
    __tablename__ = "ads_launch"

    asin = Column(String, primary_key=True)
    sku = Column(String, index=True)
    name = Column(String)
    status = Column(String, default="waiting", index=True)
    rating = Column(Float)
    vine_since = Column(DateTime)
    # Vineの登録ID と、Vineの画面に出ているレビュー数（拡張機能が毎日送ってくる）
    vine_enrollment = Column(String, index=True)
    vine_reviews = Column(Integer)
    vine_reviews_at = Column(DateTime)
    review_seen_at = Column(DateTime)
    notified_at = Column(DateTime)
    campaign_id = Column(String)
    ad_group_id = Column(String)
    launched_at = Column(DateTime)
    note = Column(Text)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class VineEnrollment(Base):
    """セラーセントラルのVineの一覧に出ているもの。

    拡張機能が毎日まるごと送ってくるので、ここが「この商品はもうVineに
    出した」の答えになる。AdsLaunch は Vineで出荷された（＝レビュー待ちの）
    ものしか持っておらず、出したばかりで出荷ゼロのものが抜ける。
    出し忘れを見張るには「出した全部」が要るので、別に持つ。
    """
    __tablename__ = "vine_enrollments"

    asin = Column(String, primary_key=True)
    enrollment_id = Column(String, index=True)
    name = Column(String)
    status = Column(String)
    reviews = Column(Integer, default=0)
    enrolled = Column(Integer, default=0)
    seen_at = Column(DateTime)


class VineVariation(Base):
    """Vineの画面に、商品ごとに聞いた答え（get-product-variations）。

    Vineの画面のおすすめ一覧に出ていなくても、ASINを入れれば
    登録できる商品がある。おすすめだけを見ていると取りこぼすので、
    こちらの商品を1つずつ聞いて、その答えをそのまま持つ。

    1行が1バリエーション。num_available が「登録したいユニット
    （在庫あり）」で、空や0なら、その色はまだ出せない。
    """
    __tablename__ = "vine_variations"

    asin = Column(String, primary_key=True)        # 子ASIN
    # 同じ商品のまとまり。聞いたときに返ってきた子のうち一番小さいASIN。
    # どの色から聞いても同じ値になるので、まとまりの名前に使える
    group_key = Column(String, index=True)
    sku = Column(String)
    name = Column(String)
    num_available = Column(Integer, default=0)
    enrolled = Column(Boolean, default=False)      # もうVineに出してある
    seen_at = Column(DateTime)
