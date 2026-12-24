"""LINEの知らせに付けるリンク。スマホで押したら、その操作の画面が直接開くようにする。

・画面のリンクには ?openExternalBrowser=1 を付ける。付けないとLINEの中のブラウザで
  開き、ふだんのブラウザのログインが使えない（LINEの決まりで、これが付いていると
  ふだんのブラウザで開く）。付けるのは送る直前（secretary_line.push）の1か所
・リサーチシートは商品が100件を超えるので、?r=商品&p=開く所 で1商品だけを出す
"""
import re
import urllib.parse

SITE = "https://misa-sep13.github.io/china-import-tool"

# リサーチシートの、開いた状態で出す所
DRAFT = "draft"     # 出品原稿（読んで「進める」を押す）
REG = "reg"         # 商品マスタ登録＆Amazon出品
URL = "url"         # 1688のURLの入れ替え


def app(path: str) -> str:
    return f"{SITE}/#/{path.lstrip('/')}"


def research(research_id, panel: str = DRAFT) -> str:
    """その商品だけを開くリンク。どの商品か分からないときは一覧。"""
    if not research_id:
        return app("research")
    return app("research?r=" + urllib.parse.quote(str(research_id), safe="") + "&p=" + panel)


def research_of_sku(db, sku: str, panel: str = REG) -> str:
    """SKUからその商品のリンク。登録の記録に無い（ツールで出していない）商品は空。"""
    from app.models.amazon_listing import AmazonListing, AmazonListingChild
    try:
        hit = (db.query(AmazonListing.research_id)
               .join(AmazonListingChild, AmazonListingChild.listing_id == AmazonListing.id)
               .filter(AmazonListingChild.sku == sku)
               .order_by(AmazonListing.id.desc()).first())
    except Exception:
        return ""
    return research(hit[0], panel) if hit and hit[0] else ""


def seller(sku: str) -> str:
    """セラーセントラルの商品の管理を、そのSKUで絞って開く。"""
    return ("https://sellercentral.amazon.co.jp/myinventory/inventory"
            "?searchField=all&searchTerm=" + urllib.parse.quote(str(sku or ""), safe=""))


SELLER_SHIPMENTS = "https://sellercentral.amazon.co.jp/manage/shipments"

_APP = re.compile(re.escape(SITE) + r"/?#/")


def external(text: str) -> str:
    """文中の画面のリンクを、ふだんのブラウザで開く形にする。"""
    return _APP.sub(SITE + "/?openExternalBrowser=1#/", text or "")
