from sqlalchemy import Column, Integer, String, Float, Boolean, DateTime, Text
from sqlalchemy.sql import func
from app.core.database import Base
from app.core.old_brand import CleanName

class Product(Base):
    __tablename__ = "products"

    id = Column(Integer, primary_key=True, index=True)
    no = Column(Integer)
    sku = Column(String, unique=True, index=True)
    fnsku = Column(String, index=True)
    asin = Column(String, index=True)
    name = Column(CleanName)                # 旧ブランド名は読むときに落ちる
    amazon_url = Column(String)
    buy_url = Column(String)        # 仕入れURL（1688/TAOBao）
    supplier = Column(String, default="タオタロウ")  # 仕入先
    photo_url = Column(String)
    color = Column(String)
    size = Column(String)
    price = Column(Float, default=0)        # 仕入れ単価（元）
    cost_jpy = Column(Float, nullable=True) # 1個あたり原価（円）: 送料・輸入税込み
    repack = Column(String)                 # リパック要否
    spec = Column(String)                   # 仕様（Excel用・色/サイズをまとめた表示用）
    customer_memo = Column(Text)            # お客様専用メモ（Excel出力用）
    note = Column(Text)
    # 納品（FBAへ送るとき）の指示。買付のときの指示とは別に持つ。
    # 「全量検品」「写真撮影」は買付で終わっているので、FBA指示書に
    # 残っていると現場が混乱する。セット組・同梱などをここに書く
    delivery_note = Column(Text, nullable=True)
    set_size = Column(Integer, default=1)   # 1セットあたりのピース数
    # 梱包後の重さ・サイズ（1販売単位あたり）。SP-APIのカタログから取る。
    # 仕入管理で、同じ箱の中の送料を「個数」ではなく「重さ」で配るのに使う
    unit_weight_kg = Column(Float, nullable=True)
    pkg_l_cm = Column(Float, nullable=True)
    pkg_w_cm = Column(Float, nullable=True)
    pkg_h_cm = Column(Float, nullable=True)
    dims_updated_at = Column(String, nullable=True)
    extra_stock = Column(Integer, default=0)  # 別個数在庫
    order_qty = Column(Integer, default=0)  # 手動発注数
    # 発注用付属品（在庫連動しない）: JSON文字列 "[{\"sku\":\"y48_bag\",\"qty\":1}]"
    # 楽天のrakuten_products.purchase_componentsと同じ役割。
    # 本体を発注するとき、この部品も一緒にタオタロウへ発注する必要があるが、
    # FBA在庫の計算には一切関与しない（main.pyの在庫連動ロジックはこれを参照しない）
    purchase_components = Column(Text, nullable=True)
    is_component = Column(Boolean, default=False)  # 付属品（他商品から参照される側）フラグ
    # 発送用の梱包資材（宅配袋・ダンボール等）。is_componentとは別物で、
    # is_component=商品に付属して一緒に売るもの（売上原価）、
    # is_material=商品を届けるために使うもの（販売費）。
    # 仕入時に送料・税の按分は受けるが、商品原価(cost_jpy)には計上しない。
    is_material = Column(Boolean, default=False)
    # 利益計算用
    selling_price = Column(Float, nullable=True)       # 販売価格（円）
    fba_fee = Column(Float, nullable=True)             # FBA手数料（円・販売手数料込みの合計）
    # SP-APIの手数料の内訳から取れた FBA配送代行だけの額（円）。
    # 合計から「出品価格×手数料率」を引いて逆算していたが、率が10%の
    # 仮置きだったため内訳がずれていた。取れるものは実額を持つ
    fba_ship_fee = Column(Float, nullable=True)
    amazon_fee_rate = Column(Float, default=0.1)       # Amazon手数料率（例: 0.10 = 10%）
    fees_updated_at = Column(DateTime(timezone=True), nullable=True)  # 最終取得日時
    price_auto_adjust = Column(Boolean, default=True)   # 価格自動調整対象
    price_max = Column(Float, nullable=True)            # 上限価格（円）
    category = Column(String, default='標準')             # 区分: 標準/ファッション/大型
    # ---- タオタロウAPI発注用 ----
    # 検品オプション（var1〜var7,var10）。注文作成時にしか指定できず、
    # 買付が始まると変更できないため、商品ごとに「いつもの検品」を覚えておく。
    # JSON文字列 '{"var1":1,"var2":1,"var7":"色ムラを弾く"}'
    taotaro_inspect = Column(Text, nullable=True)
    # 一度照合できたSKUを覚えておく。商品詳細APIは色・サイズの表記ゆれが多く、
    # 毎回自動で当てにいくと取り違える。人が確認したものを次から使う
    taotaro_product_id = Column(Integer, nullable=True)
    taotaro_sku_id = Column(String, nullable=True)
    is_active = Column(Boolean, default=True)
    # 今後は発注しない（売り切ったら終わり）。一覧には残すが推奨発注を0にする。
    # 非表示（is_active=False）だと在庫が残っていても見えなくなるので分けて持つ
    discontinued = Column(Boolean, default=False)
    # 「今後✔しない」：発注数は出すが、発注画面で自動の✔を付けない（人がボタンで指定）
    no_auto_check = Column(Boolean, default=False)
    # 仕入先の最小ロット（個）。推奨がロットに届かないとき「あと何個」を出す
    order_lot = Column(Integer, nullable=True)
    # 最小ロットを「色ごと」に満たす必要がある（同じ仕入れ先ページの色違いと合算しない）
    order_lot_each = Column(Boolean, default=False)
    # 季節を見るためのAmazonの検索キーワード（market_trends の keyword）
    season_keyword = Column(String, nullable=True)
    # Vineに出すかどうかの判断が済んだ印。空のあいだは「納品されたら
    # Vineに出すか決める」の見張りの対象になる（vine_watch.py）
    vine_done_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
