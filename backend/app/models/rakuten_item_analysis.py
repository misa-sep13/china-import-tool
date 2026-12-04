from sqlalchemy import (Boolean, Column, Integer, String, Float, Date, DateTime, Text,
                        UniqueConstraint)
from sqlalchemy.sql import func

from app.core.database import Base


class RakutenItemAnalysis(Base):
    """RMS「アクセス・流入分析 → 商品分析」のCSV（商品ごと・期間まとめ）。

    売上 ＝ アクセス人数 × 転換率 × 客単価 に分けて、商品ごとに
    どこが弱いかを見るための元データ。APIでは取れないので週1回CSVを入れる。
    同じ期間を入れ直したら置き換える。
    """
    __tablename__ = "rakuten_item_analysis"
    __table_args__ = (UniqueConstraint("period_from", "period_to", "manage_number",
                                       name="uq_item_analysis_period_item"),)

    id = Column(Integer, primary_key=True)
    period_from = Column(Date, nullable=False, index=True)
    period_to = Column(Date, nullable=False, index=True)
    manage_number = Column(String, nullable=False, index=True)   # 商品管理番号
    item_id = Column(String)
    name = Column(String)
    genre = Column(String)
    sales = Column(Float, default=0)          # 売上（税込）
    orders = Column(Integer, default=0)       # 売上件数
    units = Column(Integer, default=0)        # 売上個数
    access = Column(Integer, default=0)       # アクセス人数
    uu = Column(Integer, default=0)           # ユニークユーザー数
    cvr = Column(Float, default=0)            # 転換率（%）
    aov = Column(Float, default=0)            # 客単価
    new_buyers = Column(Integer, default=0)
    repeat_buyers = Column(Integer, default=0)
    reviews_posted = Column(Integer, default=0)   # 期間中のレビュー投稿数
    rating = Column(Float, default=0)             # レビュー総合評価
    total_reviews = Column(Integer, default=0)    # 総レビュー数
    stay_sec = Column(Float, default=0)
    bounce = Column(Integer, default=0)
    exit_rate = Column(Float, default=0)
    fav_users = Column(Integer, default=0)        # 期間中のお気に入り登録
    fav_total = Column(Integer, default=0)
    stock = Column(Integer, default=0)
    imported_at = Column(DateTime, server_default=func.now())


class RakutenAction(Base):
    """楽天でやったこと（クーポン・広告の入札・価格・レビュー施策など）の記録。

    始めた日の前後で、日別の販売数（自動で入る）と商品分析CSVの数字を比べて、
    効いたかどうかを出す。効いた手だけ残していくため。
    """
    __tablename__ = "rakuten_actions"

    id = Column(Integer, primary_key=True)
    manage_number = Column(String, index=True)     # 商品管理番号（店全体なら空）
    kind = Column(String)        # coupon / rpp / price / review / image / title / stock / other
    detail = Column(String)      # 例：10%OFFクーポン（SS限定）
    start_date = Column(Date, index=True)
    end_date = Column(Date)
    status = Column(String, default="done")   # planned … 予定 / done … やった / stopped … やめた
    source = Column(String, default="manual")  # manual / proposal（Claudeの案から）
    note = Column(String)
    created_at = Column(DateTime, server_default=func.now())


class RakutenCoupon(Base):
    """ツールから楽天に作ったクーポン（RMSのクーポンAPI）。

    同じSSで同じ率を二重に作らないため、消すときにコードが要るために控える。
    """
    __tablename__ = "rakuten_coupons"

    id = Column(Integer, primary_key=True)
    ss_key = Column(String, index=True)          # 2026-12 など。SS以外なら空
    rate = Column(Integer)                       # 何%OFF
    name = Column(String)
    coupon_code = Column(String, index=True)
    get_url = Column(String)
    start_at = Column(DateTime)
    end_at = Column(DateTime)
    items = Column(Text)                         # 商品管理番号をカンマで
    status = Column(String, default="issued")    # issued / deleted / error
    error = Column(Text)
    source = Column(String, default="manual")    # manual / auto
    created_at = Column(DateTime, server_default=func.now())


class RakutenGrowthSettings(Base):
    """売上を伸ばす（楽天）の自動の設定と、知らせ済みの控え。1行だけ。"""
    __tablename__ = "rakuten_growth_settings"

    id = Column(Integer, primary_key=True)
    # SSクーポンを自動で作る。SS開始の coupon_days 日前に、案のとおり作る
    coupon_auto = Column(Boolean, default=False)
    coupon_days = Column(Integer, default=3)
    coupon_min_margin = Column(Float, default=15)
    # RPPの見張り：auto（在庫0は広告を止め、戻ったら再開）/ notify（知らせるだけ）/ off
    rpp_mode = Column(String, default="auto")
    # クーポンを作ったら、対象商品の商品名の頭に【SS限定○%OFFクーポン】を付け、
    # SSが終わったら元に戻す（拡張機能がRMSの商品編集で行う）
    title_link = Column(Boolean, default=True)
    # 商品ごとのクーポンの上限 {"y131": 10}（季節品で値引きを抑えたいもの等）
    coupon_caps = Column(Text)
    # クーポンを付けない卸の取引先 ["マレフィオーレ"]。歯科系は値引きをしない
    # 方針なので、商品が増えるたびに上限を足さずに、取引先ごと外す
    coupon_exclude_suppliers = Column(Text)
    rpp_state = Column(Text)                     # JSON：知らせ済み・自動で止めたもの
    last_rpp_check = Column(DateTime)


class RakutenTitleJob(Base):
    """商品名の付け外しの予約。RMSの商品APIがまだ使えないので、拡張機能が実行する。

    apply_at を過ぎたら頭に prefix を付け、revert_at を過ぎたら元に戻す。
    元の商品名は付けるときに拡張が控える（original_title）。
    """
    __tablename__ = "rakuten_title_jobs"

    id = Column(Integer, primary_key=True)
    manage_number = Column(String, index=True)
    coupon_id = Column(Integer, index=True)
    prefix = Column(String)
    apply_at = Column(DateTime)
    revert_at = Column(DateTime)
    # waiting（付ける前）/ applied（付けた）/ reverted（戻した）/ canceled / error
    status = Column(String, default="waiting", index=True)
    original_title = Column(Text)
    applied_title = Column(Text)
    error = Column(Text)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class RakutenSaleJob(Base):
    """期間限定の値下げの予約。ツールの巡回（1分ごと）が実行する。

    クーポンは1回ごとに55円かかるので、売価が安い商品では値引きより
    手数料のほうが重い。そういう商品は値段そのものを下げる。
    商品名の印（拡張機能）と違って、始まる時刻ちょうどに変えられる。

    original_* は当てる直前に控える。戻すときはそれを書き戻すだけ。
    """
    __tablename__ = "rakuten_sale_jobs"

    id = Column(Integer, primary_key=True)
    manage_number = Column(String, index=True)
    # 値下げ後の売価。空なら値段は触らず、商品名だけ変える
    new_price = Column(Integer)
    # この売価のSKUだけ下げる（色違いで値段が違うときに巻き込まない）。
    # 空なら、その商品の全SKUを下げる
    only_price = Column(Integer)
    # 商品名の頭に付ける印。空なら商品名は触らない
    title_prefix = Column(String)
    apply_at = Column(DateTime)
    revert_at = Column(DateTime)
    # waiting（まだ）/ applied（当てた）/ reverted（戻した）/ canceled / error
    status = Column(String, default="waiting", index=True)
    original_title = Column(Text)
    applied_title = Column(Text)
    original_prices = Column(Text)      # JSON {楽天SKU管理番号: 元の売価}
    note = Column(Text)
    error = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class RakutenItemDaily(Base):
    """R-Karte「商品ページ分析」の日次（商品ごと・1日ごと）。

    Chromeの拡張が毎日、前日まで抜けている日を取って送ってくる。
    売上 ＝ アクセス人数 × 転換率 × 客単価 の、どこが日々動いたかを見る元データ。
    SEOの順位（seo_rankings）と並べて、「順位は上がったのに買われない」等を見分ける。
    """
    __tablename__ = "rakuten_item_daily"
    __table_args__ = (UniqueConstraint("day", "manage_number",
                                       name="uq_item_daily_day_item"),)

    id = Column(Integer, primary_key=True)
    day = Column(Date, nullable=False, index=True)
    manage_number = Column(String, nullable=False, index=True)   # 商品管理番号
    item_id = Column(String)
    name = Column(String)
    sales = Column(Float, default=0)          # 売上
    orders = Column(Integer, default=0)       # 売上件数
    units = Column(Integer, default=0)        # 売上個数
    access = Column(Integer, default=0)       # アクセス人数
    uu = Column(Integer, default=0)           # ユニークユーザー数
    cvr = Column(Float, default=0)            # 転換率（%）
    aov = Column(Float, default=0)            # 客単価
    new_buyers = Column(Integer, default=0)
    repeat_buyers = Column(Integer, default=0)
    stay_sec = Column(Float, default=0)       # 滞在時間（秒）
    bounce = Column(Integer, default=0)       # 直帰数
    exit_rate = Column(Float, default=0)      # 離脱率（%）
    bookmark_add = Column(Integer, default=0)     # お気に入り登録（その日）
    bookmark_total = Column(Integer, default=0)   # お気に入り総数
    inventory = Column(Integer)               # 在庫
    reviews = Column(Integer)                 # レビュー数（R-Karteの値）
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

