"""リサーチ枠のコメントから、商品構成の案をクロコ（Claude）に組ませる。

ゆなさんは枠の「管理者からのコメント」に「黒とネイビーの2色」「別のリボンで
3つセット」のように文字で書く。外注さんはそれを読んで、③の子（色・セット）、
色ごとの中国語名とURL、付属品に手で落とし込んでいた。

ここでは次の3つを突き合わせて、その落とし込みの案を作る。
  ・コメントと、今シートに入っている値
  ・競合の表（売価・セット数・部材）
  ・1688ページの実際の選択肢（タオタロウの商品詳細。中国語の原文）

中国語名は1688の選択肢から選ばせ、発注の下調べと同じ当て方（match_sku）で
本当に当たるかを確かめる。当たらないものは印を付けて人に回す。
曖昧なところは推測で埋めずに質問として返させる。

組むのはクラウドで定期的に動くクロコ（精査と同じ予定タスク）。
APIで1回ずつ頼むと有料になるため、ゆなさんの判断（2026-12-18）で
今のプランの範囲で動くクロコに任せている。サーバーは材料を出し、
返ってきた案を確かめて置くだけ。
"""
import logging
import re

from app.services import taotaro

logger = logging.getLogger(__name__)

MAKER = "cloud-croco"  # 案を作った者（表の model 列）
MAX_URLS = 4          # 1688のページは多くても4枚まで見る（時間とAPIの回数）
MAX_TOLD = 3          # コメントに書かれた別の店のURLは、上とは別に3枚まで
MAX_OPTS = 150        # 1ページの選択肢は多くてもこれだけ渡す


def research_of(sheet: dict, research_id: str) -> dict | None:
    for r in (sheet or {}).get("researches") or []:
        if isinstance(r, dict) and str(r.get("id")) == str(research_id):
            return r
    return None


def urls_of(research: dict) -> list:
    """見に行く1688のURL。本体URL → 色ごとのURL → 表の1688 URL → 付属品の順。"""
    out = []

    def add(u):
        u = str(u or "").strip()
        if u.startswith("http") and u not in out:
            out.append(u)

    add(research.get("mainUrl"))
    for u in (research.get("cnUrls") or {}).values():
        add(u)
    for row in research.get("rows") or []:
        if isinstance(row, dict):
            for u in row.get("urls1688") or []:
                add(u)
    for m in (research.get("kidMix") or {}).values():
        for x in m if isinstance(m, list) else []:
            add(x.get("url") if isinstance(x, dict) else "")
    for a in research.get("accessories") or []:
        if isinstance(a, dict):
            add(a.get("url"))
    return out[:MAX_URLS]


def told_urls(research: dict) -> list:
    """コメント・商品補足に書かれた1688のURL（「ポーチはこの店で」など）。"""
    text = " ".join(str(research.get(k) or "") for k in ("comment", "imgNote"))
    out = []
    for u in re.findall(r"https?://[\w.\-]*1688\.com/[\w./?=&%\-]+", text, re.ASCII):
        if u not in out:
            out.append(u)
    return out[:MAX_TOLD]


def option_of(sku: dict) -> str:
    """選択肢の書き方。「颜色:黑色 / 规格:大号」→「黑色 大号」。

    シートの中国語名（cnNames）はこの値の部分だけで書く決まりで、
    発注の下調べ（match_sku）もこの書き方で当てている。
    """
    raw = sku.get("label_raw") or ""
    parts = [p.split(":", 1)[-1].strip() for p in raw.split(" / ") if p.strip()]
    return " ".join(p for p in parts if p)


def fetch_pages(urls: list) -> list:
    from app.services import stock_gate
    pages = []
    for u in urls:
        try:
            d = taotaro.goods_detail(u)
        except Exception as e:  # 1688で消えたページはサーバーエラーになる
            pages.append({"url": u, "error": str(e)[:200]})
            continue
        opts = []
        for s in (d.get("skus") or [])[:MAX_OPTS]:
            opts.append({"option": option_of(s), "ja": s.get("label_ja") or "",
                         "price": s.get("price"), "stock": s.get("stock")})
        prices = [x.get("price") for x in (d.get("skus") or []) if isinstance(x.get("price"), (int, float))]
        stocks = [x.get("stock") for x in (d.get("skus") or []) if isinstance(x.get("stock"), (int, float))]
        pages.append({"url": u, "title": d.get("title_trans") or d.get("title") or "",
                      "min_order": d.get("min_order_quantity"),
                      # 店を比べるための数字（URLが複数あるとき、規則10で使う）
                      "compare": {"options": len(d.get("skus") or []),
                                  "price_min": min(prices) if prices else None,
                                  "price_max": max(prices) if prices else None,
                                  "stock_total": sum(stocks) if stocks else None,
                                  "price_range": d.get("price_range") or [],
                                  "location": d.get("location") or ""},
                      "options": opts, "_skus": d.get("skus") or [],
                      # 在庫を持たない（受注生産の）店。ほかに在庫のある店があればそちらを選ばせる
                      "no_stock": stock_gate.no_stock(d.get("attributes") or "",
                                                      [o["option"] for o in opts]),
                      "_attrs": d.get("attributes") or "",
                      "_images": d.get("all_images") or d.get("images") or []})
    return pages


def context_of(research: dict, pages: list) -> dict:
    """クロコに渡す材料。個人の情報は入れない（シートの商品の中身だけ）。"""
    rows = []
    for r in research.get("rows") or []:
        if not isinstance(r, dict):
            continue
        rows.append({
            "competitor": r.get("competitor") or "",
            "asin": r.get("asin") or "",
            "price": r.get("price"),
            "monthly_sales": r.get("monthlySales"),
            "parts": [{"price": p.get("price"), "qty": p.get("qty")}
                      for p in (r.get("parts") or []) if isinstance(p, dict)],
        })
    return {
        "comment": research.get("comment") or "",
        # シートの「商品補足」。売る色をここに書くことがある
        "product_note": research.get("imgNote") or "",
        "research_title": research.get("title") or "",
        "title_parent": research.get("titleParent") or "",
        "diff_points": research.get("diffPoints") or "",
        "now": {
            "children": [c.get("name") or "" for c in (research.get("titleChildren") or [])
                         if isinstance(c, dict)],
            "cn_name": research.get("cnName") or "",
            "cn_names": research.get("cnNames") or {},
            "cn_urls": research.get("cnUrls") or {},
            "main_url": research.get("mainUrl") or "",
            "accessories": [{k: a.get(k) for k in
                             ("jp_name", "name", "url", "qty", "pack_size", "only")}
                            for a in (research.get("accessories") or [])
                            if isinstance(a, dict)],
        },
        "competitors": rows,
        "pages_1688": [{k: v for k, v in p.items() if not k.startswith("_")}
                       for p in pages],
    }


RULES = """あなたは中国輸入のAmazon物販で、商品構成を組む担当です。
社長がリサーチ枠に書いたコメントを読み、次の欄に入れる値を決めます。

・子（バリエーション）：Amazonで選ぶ色やセット。label は日本語の値だけ（例「ブラック」「3個セット」）。
  axis は「カラー」「サイズ」「セット」「タイプ」のどれか
・子ごとの中国語名 cn：1688で何を買うかの決め手
・子ごとのURL url：基本は本体URL。別ページのときだけ別のURL
・子ごとの入数 set_size：1つの販売単位に本体が何個入るか
・付属品：本体とは別に頼むもの（替えロール・収納袋など）

守ること：
1. cn は pages_1688 の options の option の文字列から、一字一句そのまま選ぶ。作らない・訳さない・混ぜない。
   合うものが無い、または候補が2つ以上あって決められないときは cn を空にし、questions に書く。
2. コメントで分からないことは推測で埋めない。questions に、社長がはい/いいえや数字で答えられる形で書く。
3. 本体を選べば一緒に届くもの（1つの選択肢に入っているもの）は付属品に入れない。
4. 付属品の qty は本体1つに付ける数、pack_size は仕入先の1つに入っている数（1個ずつ買えるなら1）。
   only は付ける子の label。全部の子に付けるなら空。
5. 今シートに入っている値（now）は、コメントで変えるよう言われていなければ活かす。
6. variants は必ず1つ以上入れる（社長の決まり：単品でも子は必ず作る。空にしない）。
   色違いもセット違いも無い単品なら1つだけ入れる。label は、色が分かれば色（例「ホワイト」）、
   セットなら「3個セット」、どちらも無ければ「1個」。main_cn にも本体の cn を入れる。
7. 1688のページが消えている（error）なら、その旨を notes に書く。
8. summary は外注さんが読んで分かる日本語2〜3文。notes は注意点（最低ロット・在庫切れ・価格差など）。
9. コメントが空のとき（採用時にシートが自動で頼んだ）は、初回に出す構成を提案する。
   ・競合（competitors）が売っている色・サイズ・セットと、1688で在庫のある選択肢の重なりから選ぶ
   ・色は多くても4つまで。競合の売れ筋に近いものを優先し、選んだ理由を reason に書く
   ・サイズやセットを競合が1種類しか出していなければ、こちらも1種類にする
   ・決めきれないもの（どのサイズにするか等）は推測で決め切らず、案を入れたうえで questions に書く
10. pages_1688 に同じ商品を売る別の店（別のURL）が2つ以上あるときは、比べて1つを main_url に選ぶ。
   ・比べる順：選びたい色・サイズがそろっているか → 在庫（compare.stock_total）→ 単価（compare.price_min〜max、
     数量帯は price_range）→ 最低ロット（min_order）→ 出荷地（location）
   ・同じ物かどうかは title と options で見る。付属品など別の物のページは比べない
   ・summary の最後に「おすすめの店：◯◯（理由を1文）」を書き、notes に各店の比較を1行ずつ書く
     （例「店B：単価¥4.2〜5.0・在庫320・最低2個・色が3色しかない」）
   ・ページが1つだけなら、この比較は書かない
11. 店への問い合わせは前提にしない（コメントにOEM・ロゴ入れ・別注とあるときだけ例外）。
   ・1688の選択肢名は「无现货（定制可咨询客服）」「现货」「默认」のように変な名前でも、普通に注文できる選択肢として扱う
   ・「样品」「拿样」「サンプル」など見本だけの選択肢は、本体として選ばない。ほかに選択肢が無いときだけ選び、notes に書く
   ・選択肢名が変だという理由で cn を空にしない。questions に「店に聞くか」「別の店を探すか」は書かない
   ・気になる点（在庫が少ない・選択肢名が変など）は notes に1行で書くだけにする
12. pages_1688 の no_stock が true のページは在庫を持たない店。no_stock が false の店がほかにあれば、
   必ずそちらを main_url に選ぶ（規則10の比べ方より先）
13. product_note（商品補足）に色・サイズ・種類の指定があれば、コメントと同じ社長の指示として扱う。
   書いてある色だけを子にし、ほかの色は足さない。中国語で書かれていたら、その選択肢を cn にする。
   競合の色や now の子と違っていても、product_note とコメントのほうが正しい（now の子は作り直す）
14. 「A&B」「AとBを1個ずつ」のように違う選択肢を組み合わせた1セットは、子を1つにする。
   set_size は合計の個数、cn は空にし、reason に「灰-平面款×1＋灰-长方单拉×1」のように中身と個数を書く。
   1個ずつ頼めばよいのは分かっているので、questions には書かない
   必ず contents にも中身を1行ずつ入れる：{cn: 選択肢の文字列, url: 別の店で買う物だけその店のURL（本体と同じ店なら空）, qty: 1セットに入る個数}
   ・「4色セット」「本体A＋別の店のポーチ」など、2種類以上を買って1セットにするものは全部この形にする
   ・同じ物を複数個のセット（「グレー4本セット」）は contents を空にし、cn と set_size に入れる
   ・contents に入れた物は accessories に入れない（二重に頼んでしまう）。
     どの子にも同じように付くおまけだけを accessories に入れる
   ・コメントに別の店のURLがあれば pages_1688 に入っている。何をそこで買うかをコメントから読み取る
15. label に空白を入れない（「グレー 2個セット」ではなく「グレー2個セット」。空白があると色が落ちる）。
   短くする。中の色の一覧は label に書かず reason に書く（「4色セット（赤・青…）」ではなく「4色セット」）"""

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "questions": {"type": "array", "items": {"type": "string"}},
        "main_url": {"type": "string"},
        "main_cn": {"type": "string"},
        "variants": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "label": {"type": "string"},
                "axis": {"type": "string"},
                "cn": {"type": "string"},
                "url": {"type": "string"},
                "set_size": {"type": "integer"},
                "contents": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"cn": {"type": "string"}, "url": {"type": "string"},
                                   "qty": {"type": "integer"}},
                    "required": ["cn", "url", "qty"], "additionalProperties": False}},
                "reason": {"type": "string"},
            },
            "required": ["label", "axis", "cn", "url", "set_size", "contents", "reason"],
            "additionalProperties": False}},
        "accessories": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "jp_name": {"type": "string"},
                "cn": {"type": "string"},
                "url": {"type": "string"},
                "qty": {"type": "integer"},
                "pack_size": {"type": "integer"},
                "only": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["jp_name", "cn", "url", "qty", "pack_size", "only"],
            "additionalProperties": False}},
        "notes": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "questions", "main_url", "main_cn", "variants",
                 "accessories", "notes"],
    "additionalProperties": False,
}


def check(plan: dict, pages: list) -> dict:
    """中国語名が本当に1688の選択肢に当たるか、発注と同じ当て方で確かめる。"""
    by_url = {p["url"]: p for p in pages if not p.get("error")}
    main = (plan.get("main_url") or "").strip() or (pages[0]["url"] if pages else "")
    plan["main_url"] = main

    def ok(cn, url):
        p = by_url.get((url or "").strip() or main)
        if not cn or not p:
            return None            # 確かめられない（ページが無い・空）
        return taotaro.match_sku(p["_skus"], "", "", cn) is not None

    warns = []
    if not plan.get("variants"):
        # 単品でも子は必ず作る（社長の決まり 2026-12-28）
        plan["variants"] = [{"label": "1個", "axis": "セット", "cn": plan.get("main_cn") or "",
                             "url": "", "set_size": 1, "reason": "単品"}]
    for v in plan.get("variants") or []:
        v["label"] = "".join(str(v.get("label") or "").split())   # 空白があると色の部分が落ちる
        if (v.get("url") or "").strip() == main:
            v["url"] = ""          # 本体と同じなら色ごとのURLは空にしておく
        inside = []
        for m in v.get("contents") or []:
            if not isinstance(m, dict) or not str(m.get("cn") or "").strip():
                continue
            u = str(m.get("url") or "").strip()
            u = "" if u == main else u
            inside.append({"cn": str(m["cn"]).strip(), "url": u, "qty": max(1, int(m.get("qty") or 1))})
            if ok(m["cn"], u) is False:
                warns.append(f"「{v.get('label')}」の中身「{m['cn']}」が1688の選択肢に当たりません")
        if len(inside) == 1:       # 1種類なら組み合わせではない
            v["cn"], v["url"], v["set_size"] = inside[0]["cn"], inside[0]["url"], inside[0]["qty"]
            inside = []
        elif inside:
            v["cn"] = v["url"] = ""
            # 同じ物が付属品にもあると二重に頼むので、付属品からその子を外す
            for a in plan.get("accessories") or []:
                au = str(a.get("url") or "").strip()
                if any(x["cn"] == str(a.get("cn") or "").strip()
                       and x["url"] == ("" if au == main else au) for x in inside):
                    only = a.get("only") or ["".join(str(x.get("label") or "").split())
                                             for x in plan["variants"]]
                    a["only"] = [x for x in only if x != v["label"]]
                    a["_drop"] = not a["only"]
        v["contents"] = inside
        v["cn_ok"] = ok(v.get("cn"), v.get("url"))
        if v["cn_ok"] is False:
            warns.append(f"「{v.get('label')}」の中国語名「{v.get('cn')}」が1688の選択肢に当たりません")
        if (v.get("set_size") or 0) < 1:
            v["set_size"] = 1
    if not plan.get("variants") and plan.get("main_cn"):
        plan["main_cn_ok"] = ok(plan["main_cn"], main)
        if plan["main_cn_ok"] is False:
            warns.append(f"本体の中国語名「{plan['main_cn']}」が1688の選択肢に当たりません")
    plan["accessories"] = [a for a in plan.get("accessories") or [] if not a.pop("_drop", False)]
    for a in plan["accessories"]:
        a["cn_ok"] = ok(a.get("cn"), a.get("url"))
        if a["cn_ok"] is False:
            warns.append(f"付属品「{a.get('jp_name')}」の中国語名「{a.get('cn')}」が選択肢に当たりません")
        a["qty"] = max(1, int(a.get("qty") or 1))
        a["pack_size"] = max(1, int(a.get("pack_size") or 1))
    plan["warnings"] = warns
    plan["no_stock_urls"] = [p["url"] for p in pages if p.get("no_stock")]
    plan["pages"] = [{"url": p["url"], "title": p.get("title") or "",
                      "error": p.get("error") or "",
                      "options": len(p.get("options") or [])} for p in pages]
    return plan



def material(research: dict) -> tuple:
    """クロコに渡す材料と、確かめに使う1688のページ（内部用）を返す。"""
    urls = urls_of(research)
    pages = fetch_pages(urls + [u for u in told_urls(research) if u not in urls])
    return context_of(research, pages), pages


def facts_of(plan: dict, pages: list) -> dict:
    """本体に選んだ1688のページから、自社商品の素材・寸法などを読む。"""
    from app.services import page_facts
    page = next((p for p in pages if p["url"] == plan.get("main_url") and not p.get("error")), None)
    if not page:
        return {"title": "", "text": "", "images": 0, "error": "1688のページが読めません"}
    return {"title": page.get("title") or "", "attrs": page.get("_attrs") or "",
            **page_facts.read(page.get("title") or "", page.get("_images") or [])}


def missing_keys(plan) -> list:
    if not isinstance(plan, dict):
        return ["（案がJSONのオブジェクトではありません）"]
    return [k for k in SCHEMA["required"] if k not in plan]
