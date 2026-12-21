from sqlalchemy import Column, Integer, String, Float, Boolean, Text, DateTime
from sqlalchemy.sql import func
from app.core.database import Base

class RakutenProduct(Base):
    __tablename__ = "rakuten_products"

    id           = Column(Integer, primary_key=True)
    sku          = Column(String, unique=True, index=True)  # 商品管理番号（URL）: 楽天URLキー・ITEM-001形式
    name         = Column(String)
    jan_code     = Column(String)               # JANコード
    # 発注画面に出す商品画像。仕入先（1688・淘宝）の画像URLをそのまま持つ。
    # 資材や販促品は名前だけでは見分けられない（袋のサイズ違いなど）
    photo_url    = Column(String)
    buy_url      = Column(String)               # 仕入れURL（タオタロウ発注URL）
    supplier_spec = Column(String)              # 仕入れ仕様（中国語：タオタロウB列）
    price        = Column(Float)                # 仕入れ値（元）
    spec         = Column(String)               # システム連携用SKU番号（全角48文字）
    set_size     = Column(Integer, default=1)   # セット入数
    # タオタロウAPI発注。一度人が確かめたSKUと、いつもの検品オプションを覚える。
    # Amazon側（products）と同じ考え方。詳しくは services/taotaro.py
    taotaro_inspect    = Column(Text, nullable=True)
    taotaro_product_id = Column(Integer, nullable=True)
    taotaro_sku_id     = Column(String, nullable=True)
    # 楽天管理情報
    rakuten_item_url = Column(String)           # 在庫管理番号（社内管理用）
    rakuten_sku_id   = Column(String)           # 楽天SKU管理番号（半角32文字: y60_4_black形式）
    supplier         = Column(String)           # 仕入先
    # 同じ商品をAmazonでも売っているときの、向こうの管理番号。
    # 楽天のy143とAmazonのa028_1のように番号が違うため、1688へは
    # 片方の番号でまとめて頼むことがある。数を突き合わせるときに要る
    amazon_sku       = Column(String, nullable=True)
    standard_stock   = Column(Integer, default=0)  # 発注済2（DB互換のため旧standard_stock列を利用）
    # 在庫
    stock        = Column(Integer, default=0)    # 実在庫（手持ち）
    inbound      = Column(Integer, default=0)    # 発注済1
    # 販売実績（楽天APIまたは手動入力）
    sales_30_recent  = Column(Integer, default=0) # 直近30日販売数（参考用）
    sales_30_prev    = Column(Integer, default=0) # 60日前〜31日前の販売数（参考用）
    sales_90         = Column(Integer, default=0) # 直近63日販売数（発注計算に使用・楽天API上限63日）
    stockout_days_90 = Column(Integer, default=0) # 在庫切れ日数（在庫管理機能実装後に自動更新）
    sales_updated_at = Column(DateTime, nullable=True)
    # 前回スーパーセールでの販売数。反映モード時に発注数へ上乗せする
    super_sale_qty   = Column(Integer, default=0)
    cost_jpy         = Column(Float)             # 仕入原価（円）
    selling_price    = Column(Float)             # 販売価格（円）
    shipping_fee     = Column(Integer, default=180)  # 送料（円）デフォルト:ネコポス180円
    # メモ
    customer_memo = Column(Text)                # お客様専用メモ（タオタロウG列）
    notes         = Column(Text)                # 備考（タオタロウH列）
    memo          = Column(Text)                # 内部メモ
    invoice_note  = Column(Text)                # 商品内訳メモ（楽天専用・インボイス振り分け用・TAO太郎ASIN欄に出力）
    # セット構成（在庫連動用）: JSON文字列 "[{\"sku\":\"ITEM-001\",\"qty\":2}]"
    set_components = Column(Text)
    # 発注用付属品（在庫連動しない）: JSON文字列 "[{\"sku\":\"ITEM-002\",\"qty\":1,\"memo\":\"付属フィルム\"}]"
    purchase_components = Column(Text)
    is_component = Column(Boolean, default=False)  # 単品（セット構成用内部管理）フラグ
    # 発送用の梱包資材（宅配袋・ダンボール等）。is_componentとは別物で、
    # is_component=商品に付属して一緒に売るもの（売上原価）、
    # is_material=商品を届けるために使うもの（販売費）。
    # 仕入時に送料・税の按分は受けるが、商品原価(cost_jpy)には計上しない。
    is_material  = Column(Boolean, default=False)
    # レビューキャンペーン等の販促品（楽天には出品していない・在庫は就労支援の
    # 保管数把握のためだけにマスタ登録する）。RMS push・発注推奨・在庫一覧の対象外。
    is_promo     = Column(Boolean, default=False)
    # この商品だけの発注の取り決め。仕入先が変わって条件が違う商品のためのもので、
    # 空なら全体設定（設定画面のリードタイム等）のまま。元に戻すときは空にする。
    #   lead_days_override … 発注から入荷までの日数（全体のリードタイムの代わり）
    #   order_lot          … 1回の発注数。仕入先が「この数でしか売らない」場合
    #   order_lot_group    … ロットを合算する相手。同じ文字列の商品どうしで
    #                        合計が order_lot になるよう日販の比で振り分ける
    #                        （例: 介護シューズのグレーM・Sを合わせて500個）
    #   discontinued       … 終売。在庫は売り切るが、発注推奨には出さない
    lead_days_override = Column(Integer, nullable=True)
    order_lot          = Column(Integer, nullable=True)
    order_lot_group    = Column(String,  nullable=True)
    discontinued       = Column(Boolean, default=False)
    # 季節商品。売れる時期が決まっていて、時期外は日販が0になる。
    # 直近30日だけを見ていると、冬のあいだ脇汗パッドは「売れていない」
    # 扱いのまま発注推奨に出てこず、春に売れ始めてから気づいても
    # リードタイムに間に合わない。そこで、季節が近づいたら去年の
    # 同じ時期の実績を日販の代わりに使う。
    #   seasonal           … 季節商品として扱う
    #   season_start_month … 売れ始める月（1〜12）
    #   season_end_month   … 売れ終わる月（1〜12）。start より小さければ年をまたぐ
    #   season_qty         … 1シーズンの見込み販売数（手入力）。去年の実績が
    #                        無い商品のための上書き。入っていればこちらを使う
    seasonal           = Column(Boolean, default=False)
    season_start_month = Column(Integer, nullable=True)
    season_end_month   = Column(Integer, nullable=True)
    season_qty         = Column(Integer, nullable=True)
    # 「どの商品の中身にもなっていない単品」の警告を、この商品については出さない。
    # y91_caseのように、組み立てで使うだけで売り物に紐づけない単品がある
    orphan_ok    = Column(Boolean, default=False)
    is_active    = Column(Boolean, default=True)
    created_at   = Column(DateTime, server_default=func.now())
