from sqlalchemy import Column, Integer, String, Float, Boolean, Text, DateTime
from sqlalchemy.sql import func

from app.core.database import Base


class CardTransaction(Base):
    """法人カード（UPSIDER）の利用明細。1行＝CSVの1行。

    MFにも連携しているが、MFの明細はAPIで取れないので、UPSIDERの
    CSVを取り込んで費目に振り分ける。費目は利用先から自動で決め、
    画面で手直しできる（手で決めたものは取り込み直しても上書きしない）。

    key は「決済ID|取引日|金額|備考」。同じ決済IDでも、払い戻しや
    為替の反映で日付・金額の違う行が出るので、それも別の行として持つ。
    """
    __tablename__ = "card_transactions"

    key = Column(String, primary_key=True)
    card = Column(String, default="upsider", index=True)
    used_on = Column(String, index=True)          # "2026-07-04"
    ym = Column(String, index=True)               # 取引日の月
    merchant = Column(String)                     # 利用先（全角カナに揃えたもの）
    amount = Column(Float)                        # 円。出金は正、入金（払い戻し）は負
    currency = Column(String)
    fx_amount = Column(Float, nullable=True)      # 外貨の金額
    card_name = Column(String)                    # カード1 / カード2
    holder = Column(String)
    note = Column(String)                         # 備考（為替反映・カード残高にチャージ など）
    memo = Column(String)                         # UPSIDER側のメモ
    category = Column(String, index=True)
    category_manual = Column(Boolean, default=False)
    detail_url = Column(String)
    # どこから来た行か。csv … UPSIDERの明細CSV / mf … マネーフォワード
    # CSVのほうが中身が多い（決済ID・通貨・外貨・保有者・明細URL）ので、
    # CSVを入れたらその月のmf行は消す。毎日の自動取込で穴を開けないための
    # 仮置きがmf、確定がcsv、という関係
    source = Column(String, default="csv", index=True)
    # 消費税がかからない利用。既定は課税（国内の円払いは税込とみなす）。
    # 郵便局の切手・郵便書簡のように、同じ利用先でも中身で分かれるものが
    # あるので、利用先の名前では決められない。画面で1行ずつ印を付ける
    non_taxable = Column(Boolean, default=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ManualExpense(Base):
    """明細から取れない月ごとの数字（人件費・倉庫代・メルカリ売上など）。

    利益表（Excel）で手で書いていた行。group で損益表のどこに載るかを決める。
      sales        … 売上（楽天・Amazon以外）
      cogs         … 仕入・外注（原価）
      variable     … 変動費
      fixed        … 固定費
      non_op_in    … 営業外収益（ヤマト補填など）
      non_op_out   … 営業外費用（支払利息など）
    """
    __tablename__ = "manual_expenses"

    id = Column(Integer, primary_key=True)
    ym = Column(String, index=True)
    group = Column(String, default="variable")
    item = Column(String)
    amount = Column(Float, default=0)
    note = Column(Text)
    # 毎月同じ額の行（人件費など）。「前月から写す」で次の月に引き継ぐ
    recurring = Column(Boolean, default=False)
    # 金額に消費税が入っているか。人件費・社保・利息・補填などは入っていない
    taxable = Column(Boolean, default=True)

    # どこから来た行か。manual … 画面で手入力 / bank … 銀行の出金から自動
    # 自動のぶんは毎日作り直すので、手で直したものを消さないよう分けて持つ
    source = Column(String, default="manual")
    # 自動のときの出どころ（銀行の出金のkey）。二重に作らないための目印
    ref = Column(String, index=True)
    # どの販路の費用か。rakuten / amazon / both
    # 販管費・外注費はこれまで全部楽天に寄せていたが、ランサーズはAmazon、
    # KANATAもAmazonが大半なので、販路別の利益が歪む
    channel = Column(String, default="rakuten")

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
