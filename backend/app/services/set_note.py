"""セット商品の備考（何を何個で1セットか）を作る。

4本セット・4色セットは、タオタロウでは「灰色 30個」のような色ごとの注文に
なる。備考が空だと、どれが4色セット用か現場から分からない（a037・2026-12-30。
同じ緑が、4本セット用と4色セット用の2行に並んだ）。
商品マスタに登録するときにこの1行を備考へ入れ、発注では一緒に頼む物の行にも付ける。
"""
import re

_LINE = re.compile(r"【[^【】]+用】[^/]*?で1セット")


def _int(v) -> int:
    try:
        return max(1, int(float(v or 1)))
    except (TypeError, ValueError):
        return 1


def line(label: str, spec: str, set_size, comps: list) -> str:
    """「【4色セット用】灰色×1＋绿色×1 で1セット」。セットでなければ空。

    comps は一緒に頼む物 [{"supplier_spec", "name", "qty"}]。
    """
    n = _int(set_size)
    comps = [c for c in comps or [] if isinstance(c, dict)]
    if n <= 1 and not comps:
        return ""
    label = re.sub(r"[【】/]", " ", str(label or "")).strip()
    if label.isdigit():      # 色の欄が「1」だけの商品
        label = ""
    if n > 1 and "セット" not in label:
        label = f"{label} {n}個セット".strip()
    items = [((spec or "").strip() or "本体", n)]
    items += [((c.get("supplier_spec") or c.get("name") or "付属品").strip(),
               _int(c.get("qty"))) for c in comps]
    body = "＋".join(f"{name.replace('/', '・')}×{q}" for name, q in items)
    return f"【{label or 'セット'}用】{body} で1セット"


def join(auto: str, note: str) -> str:
    """自動の1行を先頭に、人が書いた備考を後ろに。もう入っていれば足さない。"""
    note = (note or "").strip()
    return note if auto and auto in note else " / ".join(x for x in (auto, note) if x)


def pick(note: str) -> str:
    """マスタの備考から、セットの1行だけを取り出す（一緒に頼む物の行に付ける）。"""
    m = _LINE.search(note or "")
    return m.group(0) if m else ""
