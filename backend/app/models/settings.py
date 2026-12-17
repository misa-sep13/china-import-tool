from sqlalchemy import Column, Integer, String, Float, Boolean, Date, Text
from app.core.database import Base

class OrderSettings(Base):
    __tablename__ = "order_settings"

    id = Column(Integer, primary_key=True, default=1)
    threshold_days = Column(Integer, default=75)
    target_days_normal = Column(Integer, default=75)
    target_days_sale = Column(Integer, default=90)
    weight_d7 = Column(Float, default=0.05)
    weight_d15 = Column(Float, default=0.10)
    weight_d30 = Column(Float, default=0.30)
    weight_d60 = Column(Float, default=0.55)
    growth_ratio_threshold = Column(Float, default=1.3)
    growth_multiplier = Column(Float, default=1.0)
    decline_ratio_threshold = Column(Float, default=0.7)
    decline_multiplier = Column(Float, default=0.8)
    min_order_qty = Column(Integer, default=10)
    lead_days = Column(Integer, default=75)
    # 発注数の計算のしかた。daily＝日別実績（品切れの日を除く・Vineを引く・
    # セール日を割り戻す）、legacy＝前の5期間の加重平均。戻すときは legacy に
    order_method = Column(String, default="daily")
    # 日別実績の計算で「何日分の在庫を持ちたいか」
    daily_target_days = Column(Integer, default=70)
    sale_enabled = Column(Boolean, default=False)
    sale_start = Column(Date, nullable=True)
    sale_end = Column(Date, nullable=True)
    sale_multiplier = Column(Float, default=3.0)
    exchange_rate = Column(Float, default=21.0)          # 円/元
    price_adjust_enabled = Column(Boolean, default=False) # 価格自動調整ON/OFF
    price_drop_threshold = Column(Float, default=0.20)    # 値下げ判定: 前期比20%減
    price_change_pct = Column(Float, default=0.03)        # 変更幅3%
    min_profit_rate = Column(Float, default=0.10)         # 下限利益率10%
    new_product_exclude_vine = Column(Boolean, default=True) # VINEを販売数から除外
    order_qty_cap = Column(Integer, default=3)               # 1注文あたり数量上限（まとめ買い除外）
    # FBA納品プラン用リードタイム詳細
    lt_order_to_warehouse = Column(Integer, default=7)       # 発注〜TAO太郎倉庫着
    lt_shipping_request = Column(Integer, default=7)         # 配送依頼〜支払待ち
    lt_sea_to_fba = Column(Integer, default=18)              # 船便発送〜FBA着
    lt_air_to_fba = Column(Integer, default=10)              # 航空便発送〜FBA着
    free_storage_days = Column(Integer, default=90)          # TAO太郎無料保管日数
    air_threshold_days = Column(Integer, default=18)         # 航空便判断: FBA残日数がこれ以下
    hold_daily_threshold = Column(Float, default=0.1)        # 保留判断: 日販がこれ以下なら送らない
    # タオタロウのサイトにログインした状態のクッキー。
    # FBA指示書は公式APIに無く、画面が使っているGraphQL(exportFBA)でしか
    # 取れない。画像認証があるので自動ログインはできず、ブラウザで
    # ログインしたときの値を貼ってもらう。1か月ほどで切れる
    taotaro_web_cookie = Column(Text, nullable=True)
    # 月次管理表を税理士に見せるための合言葉。これが入ったURLでだけ
    # 開ける。空なら公開ページは開かない（既定で閉じておく）
    accounting_share_token = Column(String)
    # 配送依頼ごとに前回見た状態（JSON）。支払い待ちになった瞬間を
    # 知らせるために持つ。消えても次の巡回で入り直る
    send_order_states = Column(Text, nullable=True)
    # 1688のログイン認証番号の受け渡し（JSON）。1688は週に一度ほど
    # ログインが切れ、認証番号はゆなさんの携帯に届く。これまでは
    # 外注さんがチャットワークで頼み、ゆなさんが番号を書き込み、
    # 外注さんが読みに来ていた（2026年の半年で20回以上）。
    # 頼んだことと番号をここに置き、どちらの画面にも出す
    login_code_state = Column(Text, nullable=True)
    # タオタロウの営業日カレンダー（JSON）。春節など工場が止まる日を
    # 実際の日付で持ち、発注のリードタイムに足す。1日1回取り直す
    china_calendar = Column(Text, nullable=True)
    # 輸入許可書から原価を自動で計算するか／途中で止まったもの（JSON）
    auto_cost_from_permit = Column(Boolean, default=True)
    cost_watch = Column(Text, nullable=True)
    # 配達は終わったのに取り込まれていない便（JSON）。
    # 二度知らせないため、巡回のあいだ覚えておく
    delivery_watch = Column(Text, nullable=True)
    # 配達が終わった便を、自動で入荷（在庫加算）するか。
    # 止めたいときは画面のスイッチで切る
    auto_receive_on_delivery = Column(Boolean, default=True)
    # 卸への出金を、マネーフォワードが集めた明細から自動で取り込むか。
    # 止めると月初に楽天銀行のCSVを手で入れることになる
    auto_bank_from_mf = Column(Boolean, default=True)
    # UPSIDERカードの利用明細を、マネーフォワードから自動で取り込むか。
    # 止めると月ごとにCSV（ZIP）を手で落として入れることになる
    auto_card_from_mf = Column(Boolean, default=True)
    # ツールの原価を tool4seller のコストセンターへ自動で入れるか。
    # 止めると商品マスタからExcelを落として手で入れることになる
    auto_t4s_cost = Column(Boolean, default=True)
    # 配達済のまま入荷されない便に催促を出すまでの日数
    receive_remind_days = Column(Integer, default=2)
    # FBAに何日分の在庫を持たせるか。0なら無料保管日数から自動で出す
    # （90−7＝83日）。船便の間隔に合わせて決め直したいことがある
    fba_target_days = Column(Integer, default=0)
    # 中国の長期休暇で工場が止まる期間。楽天側と同じ考え方で、
    # 春節は法定休日より長く止まる工場が多いので前後に日数を足せる
    cny_closed_before = Column(Integer, default=7)    # 春節の何日前から止まるか
    cny_closed_after = Column(Integer, default=15)    # 春節の何日後まで止まるか
    national_closed_days = Column(Integer, default=7) # 国慶節の停止日数（10/1から）
