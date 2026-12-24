"""採用した枠の1688が、在庫を持たない店だけなら原稿を書かせずに止める。

ジュエリーポーチ（2026-12-22）は、属性の表に「是否有现货：没有」とある受注生産の
店だった。色も選べず発注できないのに、構成と原稿だけが先に進んだ。
採用・出品済みの30商品で確かめ、これに当たったのはジュエリーポーチだけ
（「加工定制：是」は普通に買えている商品にも付くので使わない）。
"""
import logging
import re

log = logging.getLogger("stock_gate")

SEEN_KEY = "stock_gate_notified"
_NONE = re.compile(r"^是否有现货：\s*(没有|无|無|否)\s*$", re.M)
_SAMPLE = re.compile(r"样品|拿样|样布")
_OUT = re.compile(r"无现货|无货")
_OEM = re.compile(r"OEM|ＯＥＭ|別注|受注生産|オリジナル|ロゴ(?!\s*(な|無|不要|は(な|無|不要)))", re.I)


def no_stock(attrs: str, options: list) -> bool:
    """在庫を持たない店か。属性の表か、見本以外の選択肢が全部「无现货」かで見る。"""
    if _NONE.search(attrs or ""):
        return True
    real = [str(o) for o in options or [] if o and not _SAMPLE.search(str(o))]
    return bool(real) and all(_OUT.search(o) for o in real)


def product_urls(research: dict) -> list:
    """本体の仕入れ先だけ（付属品は見ない）。"""
    out = [research.get("mainUrl")]
    for row in research.get("rows") or []:
        if isinstance(row, dict):
            out += row.get("urls1688") or []
    urls = []
    for u in out:
        u = str(u or "").strip()
        if u.startswith("http") and u not in urls:
            urls.append(u)
    return urls[:6]


def check(db, research: dict) -> str:
    """止めるときは理由の文を返す。進めてよければ空。

    1つでも在庫のある店があれば止めない（クロコがそちらを選ぶ）。ページが
    読めないときも止めない。別注のつもりで頼んでいる（コメントにある）ときも止めない。
    """
    from app.services import plan_builder
    if _OEM.search(str(research.get("comment") or "")):
        return ""
    urls = product_urls(research)
    if not urls:
        return ""
    pages = [p for p in plan_builder.fetch_pages(urls) if not p.get("error")]
    if not pages or not all(p.get("no_stock") for p in pages):
        return ""
    _notify(db, research, urls)
    return ("在庫を持たない（受注生産の）店なので、原稿は書かせていません。"
            "表の「1688 URL」を、在庫のある別の店に入れ替えると、自動で続きを進めます")


def _notify(db, research: dict, urls: list) -> None:
    """LINEで1回だけ。URLが変わってまた在庫なしなら、もう一度知らせる。"""
    from app.services import croco_notice, line_links, secretary_line
    from app.services.reconcile_watch import _get, _set
    key = f"{research.get('id')}|{'|'.join(sorted(urls))}"
    try:
        seen = _get(db, SEEN_KEY, []) or []
        if key in seen or not secretary_line.is_configured():
            return
        secretary_line.push(
            "⛔ 在庫を持たない店なので、原稿を止めました\n" + croco_notice.label(research)
            + "\n\n1688のページに「在庫なし（受注生産）」とあります。"
            "在庫のある別の店のURLに入れ替えてください。入れ替えると自動で続きを進めます。\n"
            + "\n▼URLを入れ替える\n" + line_links.research(research.get("id"), line_links.URL)
            + "\n\n今の店\n" + "\n".join(urls))
        _set(db, SEEN_KEY, (seen + [key])[-300:])
    except Exception as e:
        log.warning("在庫なしの知らせを送れませんでした: %s", e)
