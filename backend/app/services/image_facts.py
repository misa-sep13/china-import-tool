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
