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

SDKは入れずhttpxで直接叩く（copywriter.py と同じ方針。依存を増やさない）。
"""
import asyncio
import json
import logging
import os

import httpx

from app.services import taotaro

logger = logging.getLogger(__name__)

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
DEFAULT_MODEL = "claude-opus-5-5"
MAX_URLS = 4          # 1688のページは多くても4枚まで見る（時間とAPIの回数）
MAX_OPTS = 150        # 1ページの選択肢は多くてもこれだけ渡す


def is_enabled() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def model() -> str:
    return os.environ.get("ANTHROPIC_PLAN_MODEL") or DEFAULT_MODEL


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
    for a in research.get("accessories") or []:
        if isinstance(a, dict):
            add(a.get("url"))
    return out[:MAX_URLS]


def option_of(sku: dict) -> str:
    """選択肢の書き方。「颜色:黑色 / 规格:大号」→「黑色 大号」。

    シートの中国語名（cnNames）はこの値の部分だけで書く決まりで、
    発注の下調べ（match_sku）もこの書き方で当てている。
    """
    raw = sku.get("label_raw") or ""
    parts = [p.split(":", 1)[-1].strip() for p in raw.split(" / ") if p.strip()]
    return " ".join(p for p in parts if p)


def fetch_pages(urls: list) -> list:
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
        pages.append({"url": u, "title": d.get("title_trans") or d.get("title") or "",
                      "min_order": d.get("min_order_quantity"),
                      "options": opts, "_skus": d.get("skus") or []})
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


SYSTEM = """あなたは中国輸入のAmazon物販で、商品構成を組む担当です。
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
6. 色違いもセット違いも無い単品なら variants は空にし、main_cn に本体の cn を入れる。
7. 1688のページが消えている（error）なら、その旨を notes に書く。
8. summary は外注さんが読んで分かる日本語2〜3文。notes は注意点（最低ロット・在庫切れ・価格差など）。"""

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
                "reason": {"type": "string"},
            },
            "required": ["label", "axis", "cn", "url", "set_size", "reason"],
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


async def ask_claude(ctx: dict) -> dict:
    payload = {
        "model": model(),
        "max_tokens": 16000,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high",
                          "format": {"type": "json_schema", "schema": SCHEMA}},
        # 安全側の判定で断られたとき、同じ依頼を別のモデルで続けてもらう
        "fallbacks": "default",
        "system": SYSTEM,
        "messages": [{"role": "user", "content":
                      "この商品の構成を組んでください。材料（JSON）:\n"
                      + json.dumps(ctx, ensure_ascii=False)}],
    }
    headers = {
        "x-api-key": os.environ.get("ANTHROPIC_API_KEY", ""),
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "server-side-fallback-2026-07-01",
        "content-type": "application/json",
    }
    async with httpx.AsyncClient(timeout=300) as client:
        res = await client.post(ANTHROPIC_URL, json=payload, headers=headers)
    if res.status_code >= 400:
        raise RuntimeError(f"クロコに頼めませんでした（{res.status_code}）: {res.text[:300]}")
    data = res.json()
    if data.get("stop_reason") == "refusal":
        raise RuntimeError("クロコが組むのを断りました。コメントを書き直してください")
    if data.get("stop_reason") == "max_tokens":
        raise RuntimeError("答えが長すぎて途中で切れました")
    text = "".join(b.get("text", "") for b in data.get("content") or []
                   if b.get("type") == "text")
    return json.loads(text)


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
    for v in plan.get("variants") or []:
        if (v.get("url") or "").strip() == main:
            v["url"] = ""          # 本体と同じなら色ごとのURLは空にしておく
        v["cn_ok"] = ok(v.get("cn"), v.get("url"))
        if v["cn_ok"] is False:
            warns.append(f"「{v.get('label')}」の中国語名「{v.get('cn')}」が1688の選択肢に当たりません")
        if (v.get("set_size") or 0) < 1:
            v["set_size"] = 1
    if not plan.get("variants") and plan.get("main_cn"):
        plan["main_cn_ok"] = ok(plan["main_cn"], main)
        if plan["main_cn_ok"] is False:
            warns.append(f"本体の中国語名「{plan['main_cn']}」が1688の選択肢に当たりません")
    for a in plan.get("accessories") or []:
        a["cn_ok"] = ok(a.get("cn"), a.get("url"))
        if a["cn_ok"] is False:
            warns.append(f"付属品「{a.get('jp_name')}」の中国語名「{a.get('cn')}」が選択肢に当たりません")
        a["qty"] = max(1, int(a.get("qty") or 1))
        a["pack_size"] = max(1, int(a.get("pack_size") or 1))
    plan["warnings"] = warns
    plan["pages"] = [{"url": p["url"], "title": p.get("title") or "",
                      "error": p.get("error") or "",
                      "options": len(p.get("options") or [])} for p in pages]
    return plan


async def build(research: dict) -> dict:
    urls = urls_of(research)
    pages = await asyncio.to_thread(fetch_pages, urls) if urls else []
    plan = await ask_claude(context_of(research, pages))
    return check(plan, pages)
