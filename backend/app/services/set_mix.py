"""違う色・型を組み合わせた1セット（4色セットなど）の中身を決める。

中国語名の欄は1つの選択肢しか書けないので、「4色セット」は空のままになり、
商品マスタの登録が止まっていた（a037）。中身を [{cn, qty}] で持ち、
商品マスタでは「1つ目＝本体・残り＝一緒に発注するもの」にする。
発注・FBA指示書のセット組みは、付属品と同じ仕組みがそのまま動く。

中身の決め方（上から順）。決まらないときは空を返し、人に選んでもらう
  1. シートの「組み合わせ」欄で選んだもの
  2. クロコの構成案の理由に「灰色×1＋绿色×1」と書いてあり、個数の合計が入数と合う
  3. 「N色セット」で、仕入先の選択肢がちょうどN種類 → 全部を同じ数ずつ
"""
import re

_SET = re.compile(r"(\d+)\s*色|組み合わせ|ミックス|アソート|[&＆]")


def is_mix(label: str) -> bool:
    """名前から、違うものを組み合わせたセットだと分かるか。"""
    return bool(_SET.search(label or ""))


def _int(v, default=0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def clean(raw) -> list:
    out = []
    for x in raw if isinstance(raw, list) else []:
        cn = str((x or {}).get("cn") or "").strip() if isinstance(x, dict) else ""
        n = _int(x.get("qty")) if cn else 0
        if n > 0:
            out.append({"cn": cn, "qty": n})
    return out


def text(mix: list) -> str:
    return "＋".join(f"{x['cn']}×{x['qty']}" for x in mix or [])


def options(skus: list) -> list:
    from app.services.plan_builder import option_of
    out, seen = [], set()
    for s in skus or []:
        cn = option_of(s)
        if cn and cn not in seen:
            seen.add(cn)
            out.append({"cn": cn, "ja": s.get("label_ja") or "", "image": s.get("image") or "",
                        "price": s.get("price"), "stock": s.get("stock")})
    return out


def guess(label: str, set_size, reason: str, skus: list) -> list:
    """決められるときだけ中身を返す。当てずっぽうでは返さない。"""
    if not is_mix(label):
        return []
    size = _int(set_size)
    opts = options(skus)
    # 長い名前から見る（「深蓝色」を「蓝色」と取り違えない）
    rest, found = str(reason or ""), {}
    for o in sorted(opts, key=lambda o: -len(o["cn"])):
        pat = r"(?<![^\s、，,＋+（(：:])" + re.escape(o["cn"]) + r"\s*[×xX✕]\s*(\d+)"
        m = re.search(pat, rest)
        if m and _int(m.group(1)) > 0:
            found[o["cn"]] = _int(m.group(1))
            rest = rest[:m.start()] + "、" + rest[m.end():]
    if len(found) > 1 and size and sum(found.values()) == size:
        return [{"cn": o["cn"], "qty": found[o["cn"]]} for o in opts if o["cn"] in found]
    m = re.search(r"(\d+)\s*色", label)
    n = _int(m.group(1)) if m else 0
    size = size if size > 1 else n
    if n > 1 and len(opts) == n and size % n == 0:
        return [{"cn": o["cn"], "qty": size // n} for o in opts]
    return []


def resolve(saved, label: str, set_size, reason: str, skus: list) -> list:
    return clean(saved) or guess(label, set_size, reason, skus)


def reasons_of(plan: dict) -> dict:
    """構成案の {子の名前: 理由}。"""
    return {str(v.get("label") or ""): str(v.get("reason") or "")
            for v in (plan or {}).get("variants") or [] if isinstance(v, dict)}
