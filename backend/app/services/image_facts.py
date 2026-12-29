"""画像依頼の「この実物で作ってください」カード。

1688のURLだけを渡していたので、同じページの別の型を見て画像が作られ、
実物に無い天窓が全画像に入った（a07）。届いた画像を実物と見比べる
手順も無かったため、そのまま出品され、低評価の原因になった。

  ・頼むとき  … 仕入れる型の写真・型の名前・サイズ・セット数を必ず添える
  ・届いたとき … 実物と並べて全項目に印を付けるまで、完成にできない
"""
import json
import re

# 届いた画像を見比べるときの項目。全部に印が付くまで先へ進めない
CHECKS = [
    ("shape", "本体の形が実物と同じ"),
    ("parts", "部品の数と位置が同じ（窓・ポケット・ファスナー・持ち手・コードなど）"),
    ("absent", "「ないもの」が写っていない・書かれていない"),
    ("color", "色と柄が、仕入れる型と同じ"),
    ("size", "サイズの数字が合っている"),
    ("count", "セット数・入る数・付属品の数が合っている"),
    ("claims", "書いてある機能や使い方が、実物でできることだけになっている"),
    ("all", "全部の画像・全部の色を1枚ずつ見た"),
]
CHECK_KEYS = [k for k, _ in CHECKS]

MAX_JSON = 4 * 1024 * 1024


def loads(raw) -> dict:
    try:
        d = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        return {}
    return d if isinstance(d, dict) else {}


def clean(d: dict) -> dict:
    """画面から来たものを、決まった形だけにそろえる。"""
    d = d if isinstance(d, dict) else {}
    items = []
    for x in (d.get("items") or [])[:40]:
        if not isinstance(x, dict):
            continue
        it = {k: str(x.get(k) or "").strip()
              for k in ("color", "sku", "cn", "url", "image", "size", "set", "extra")}
        # 画面でそのまま画像として読むので、読める形だけ通す
        if not re.match(r"^(https://|data:image/(jpeg|png|webp);base64,)", it["image"]):
            it["image"] = ""
        if not re.match(r"^https?://", it["url"]):
            it["url"] = ""
        items.append(it)
    return {"items": items,
            **{k: str(d.get(k) or "").strip()[:2000] for k in ("has", "hasnot", "ng")}}


def missing(d: dict) -> list:
    """足りないものを、人が読める言葉で返す。空なら渡してよい。"""
    out = []
    items = (d or {}).get("items") or []
    if not items:
        return ["実物の情報"]
    for i, x in enumerate(items):
        who = x.get("color") or (f"{i + 1}つ目" if len(items) > 1 else "")
        for k, label in (("image", "実物の写真"), ("cn", "型の名前"),
                         ("size", "サイズ"), ("set", "セット数")):
            if not str(x.get(k) or "").strip():
                out.append((f"［{who}］" if who else "") + label)
    if not str(d.get("has") or "").strip():
        out.append("あるもの")
    if not str(d.get("hasnot") or "").strip():
        out.append("ないもの")
    return out


WORDS_MODEL = "claude-sonnet-5-6"
WORDS_ASK = """中国から仕入れる商品の、実物の写真です。画像制作の外注さんが、実物と違う形の画像を作らないための説明を書いてください。

色・種類：{names}
{note}
■has（あるもの）
・写真で見える形・部品と、その場所。印刷や型押しの文字は、つづりと大きさと向きも書く
・色によって違うところがあれば書く
・全部で200字まで。売り文句は書かない
・写真に見えないものは書かない。商品説明の文にだけあるものは「（説明文より・写真では未確認）」と付けて1つまで

■hasnot（ないもの）
・外注さんがうっかり描き足しそうなもののうち、写真を見て「無い」とはっきり分かるもの。3つまで
・写真に写っていない面や中身のことは書かない（無いとは言い切れないため）

どちらも、書くことが無ければ「なし」とする。推測で埋めない。
次の形のJSONだけを返してください。
{{"has":"…","hasnot":"…"}}"""


def draft_words(pics: list, names: list, note: str = "") -> dict:
    """実物の写真（JPEGのbytes）から「あるもの」「ないもの」の下書きを作る。

    読めなかったときは error を入れて返す（画面は「なし」を入れて進めるようにする）。
    """
    import base64
    import os
    import httpx
    none = {"has": "なし", "hasnot": "なし"}
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key or not pics:
        return {**none, "error": "写真がありません" if key else "写真を読む設定がありません"}
    try:
        body = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(b).decode()}} for b in pics]
        note = f"商品説明の文（まちがっていることもある）：{note[:1200]}\n" if note.strip() else ""
        body.append({"type": "text", "text": WORDS_ASK.format(
            names="、".join(n for n in names if n)[:300] or "1種類", note=note)})
        r = httpx.post("https://api.anthropic.com/v1/messages", timeout=90, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01"}, json={
            "model": WORDS_MODEL, "max_tokens": 5000,
            "messages": [{"role": "user", "content": body}]})
        r.raise_for_status()
        t = "".join(x.get("text", "") for x in r.json().get("content") or []
                    if x.get("type") == "text")
        d = json.loads(t[t.index("{"):t.rindex("}") + 1])
        return {k: str(d.get(k) or "").strip()[:1000] or "なし" for k in none} | {"error": ""}
    except Exception as e:
        return {**none, "error": f"写真を読めませんでした（{type(e).__name__}）"}


def unchecked(checks: dict) -> list:
    return [label for k, label in CHECKS if not (checks or {}).get(k)]


def sku_label(s: dict) -> str:
    """「颜色:帽子盒黑色【42*22*17cm】」→ 値だけ。"""
    raw = s.get("label_raw") or s.get("label") or ""
    vals = [re.split(r"[:：]", p, maxsplit=1)[-1].strip(" ；;")
            for p in re.split(r" / |；", str(raw)) if p.strip(" ；;")]
    return " / ".join(vals)


_NUM = r"(\d+(?:\.\d+)?)"
_DIM = re.compile(
    _NUM + r"\s*(cm|mm|センチ)?\s*[×xX✕*＊]\s*[^\d\n×xX✕*＊、。]{0,8}" + _NUM
    + r"\s*(cm|mm|センチ)?(?:\s*[×xX✕*＊]\s*[^\d\n×xX✕*＊、。]{0,8}" + _NUM
    + r"\s*(cm|mm|センチ)?)?")


def dims(text: str) -> list:
    """文章の中の「22×42×17cm」を、cmにそろえた数の組で返す。

    単位の無いもの（3×2個など）は寸法か分からないので拾わない。
    """
    out = []
    for m in _DIM.finditer(str(text or "")):
        units = [u for u in (m.group(2), m.group(4), m.group(6)) if u]
        if not units:
            continue
        k = 0.1 if units[-1] == "mm" else 1.0
        out.append(tuple(sorted(float(n) * k for n in
                                (m.group(1), m.group(3), m.group(5)) if n)))
    return out


def size_hint(label: str) -> str:
    m = _DIM.search(str(label or ""))
    if not m or not (m.group(2) or m.group(4) or m.group(6)):
        return ""
    unit = m.group(6) or m.group(4) or m.group(2)
    return "×".join(n for n in (m.group(1), m.group(3), m.group(5)) if n) + unit


def size_conflict(facts: dict, text: str) -> str:
    """商品説明の寸法が、実物のどのサイズとも合わないときに知らせる文。"""
    real = [d for x in (facts or {}).get("items") or [] for d in dims(x.get("size"))]
    said = dims(text)
    if not real or not said:
        return ""
    # 同じ数の辺どうしだけ比べる（縦×横だけの記載と三辺は比べられない）
    pairs = [(s, r) for s in said for r in real if len(s) == len(r)]
    if not pairs or any(all(abs(a - b) <= 0.5 for a, b in zip(s, r)) for s, r in pairs):
        return ""
    fmt = lambda t: "×".join(f"{n:g}" for n in t) + "cm"  # noqa: E731
    return (f"サイズが実物と違います（商品説明 {fmt(pairs[0][0])}・"
            f"実物 {fmt(pairs[0][1])}）")
