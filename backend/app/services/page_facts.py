"""1688の商品ページから、自社で売る商品の事実（素材・寸法・色など）を拾う。

出品原稿のSTEP1に渡す「自社で売る商品の事実」が構成の要約だけだったため、
競合の素材や寸法をそのまま自社の仕様として書いた原稿ができた
（2026-12-22 ジュエリーポーチ。1688はベルベットなのに原稿はポリエステル）。

素材や寸法は1688の画像の中に中国語で書かれていることが多いので、画像を読む。
1商品あたり1〜数円のAPI利用料がかかる（ゆなさん了承済み）。
"""
import base64
import json
import logging
import os
import re

import httpx

log = logging.getLogger("page_facts")

MODEL = "claude-haiku-5-5"
MAX_IMAGES = 14
MAX_TOTAL = 12_000_000      # Renderは512MB。画像をためすぎない
MAX_BYTES = 3_500_000
TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")

ASK = """これは中国の仕入れサイト1688の商品画像です。商品名は「{title}」。
この商品を日本で売るので、画像から分かる事実だけを日本語で書き出してください。

次の項目を、分かるものだけ「項目：内容（根拠）」の形で1行ずつ書きます。
素材／寸法／重さ／色の種類／形・留め具／仕切り・ポケットの数／入数・付属品／使い方・注意書き

・根拠は「画像の文字」か「写真で見える」のどちらか
・寸法・重さ・素材は、画像か商品名に文字で書いてあるときだけ。見た目から推測しない
・分からない項目は書かない。画像どうしで食い違うときは両方書く
・サイズ違いの表があれば、サイズごとに全部書く
・前置きや感想は書かない。1つも分からなければ「なし」とだけ書く"""


def image_urls(raw: dict) -> list:
    """商品画像と、説明文の中の画像。同じものは1回だけ。"""
    got = [str(x) for x in raw.get("item_pics") or []]
    for k in ("desc", "description", "detail", "desc_html"):
        if isinstance(raw.get(k), str):
            got += re.findall(r"""(?:src|data-src)=["']?([^"'\s>]+\.(?:jpe?g|png|webp)[^"'\s>]*)""", raw[k], re.I)
    out = []
    for u in got:
        u = ("https:" + u) if u.startswith("//") else u
        if u.startswith("http") and u not in out:
            out.append(u)
    return out


def attributes(raw) -> str:
    """1688の商品属性の表を「材质：绒布」の形の行にする。届く形が決まっていないので広めに受ける。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return raw.strip()[:1500]
    if isinstance(raw, dict):
        raw = [{"name": k, "value": v} for k, v in raw.items()]
    out = []
    for x in raw or []:
        if isinstance(x, dict):
            k = next((x[n] for n in ("name_trans", "name", "attributeName", "key", "attr_name") if x.get(n)), "")
            v = next((x[n] for n in ("value_trans", "value", "attributeValue", "val", "attr_value") if x.get(n)), "")
            if k == "" and v == "" and len(x) == 1:
                k, v = next(iter(x.items()))
            if isinstance(v, (list, tuple)):
                v = "、".join(str(i) for i in v)
            line = f"{k}：{v}" if k and v else ""
        else:
            line = str(x)
        if line and line not in out:
            out.append(line)
    return "\n".join(out)[:1500]


def _load(urls: list) -> list:
    out, total = [], 0
    with httpx.Client(timeout=15, follow_redirects=True) as c:
        for u in urls:
            if len(out) >= MAX_IMAGES or total >= MAX_TOTAL:
                break
            try:
                r = c.get(u)
                kind = r.headers.get("content-type", "").split(";")[0].strip().lower()
                if r.status_code != 200 or kind not in TYPES or len(r.content) > MAX_BYTES:
                    continue
                total += len(r.content)
                out.append({"type": "image", "source": {
                    "type": "base64", "media_type": kind,
                    "data": base64.b64encode(r.content).decode()}})
            except Exception:
                continue
    return out


def read(title: str, urls: list) -> dict:
    """{"text", "images", "error"}。読めなくても例外は出さない（構成の受け取りを止めない）。"""
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        return {"text": "", "images": 0, "error": "ANTHROPIC_API_KEY が未設定です"}
    try:
        pics = _load(urls)
        if not pics:
            return {"text": "", "images": 0, "error": "1688の画像を読み込めませんでした"}
        r = httpx.post("https://api.anthropic.com/v1/messages", timeout=90, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01"}, json={
            "model": MODEL, "max_tokens": 6000,
            "messages": [{"role": "user", "content": pics + [
                {"type": "text", "text": ASK.format(title=title)}]}]})
        if r.status_code != 200:
            return {"text": "", "images": len(pics),
                    "error": f"読み取りに失敗しました（{r.status_code}）{r.text[:150]}"}
        d = r.json()
        if d.get("stop_reason") not in ("end_turn", "stop_sequence"):
            return {"text": "", "images": len(pics),
                    "error": f"読み取りが途中で終わりました（{d.get('stop_reason')}）"}
        text = "".join(b.get("text", "") for b in d.get("content") or []
                       if b.get("type") == "text").strip()
        return {"text": "" if text == "なし" else text, "images": len(pics), "error": ""}
    except Exception as e:
        log.warning("1688の事実を読めませんでした: %s", e)
        return {"text": "", "images": 0, "error": type(e).__name__}
