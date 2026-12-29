"""違う色・型を組み合わせた1セット（4色セットなど）の中身を決める。

中国語名の欄は1つの選択肢しか書けないので、「4色セット」は空のままになり、
商品マスタの登録が止まっていた（a037）。中身を [{cn, qty}] で持ち、
商品マスタでは「1つ目＝本体・残り＝一緒に発注するもの」にする。
発注・FBA指示書のセット組みは、付属品と同じ仕組みがそのまま動く。

中身の決め方（上から順）。決まらないときは空を返し、人に選んでもらう
  1. シートの「組み合わせ」欄で選んだもの
  2. クロコの構成案の理由に「灰色×1＋绿色×1」と書いてあり、個数の合計が入数と合う
  3. 「N色セット」で、仕入先の選択肢がちょうどN種類 → 全部を同じ数ずつ

中身には店（url）も持てる。空なら本体と同じ店。本体はA店・ポーチはB店のような
セットも、同じ色の4本セットも、1個売りも、全部この形（行のリスト）で扱う（fill）。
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
    """決まった中身だけを返す。選びかけの行が1つでもあれば空（足りないまま発注しない）。"""
    out = []
    for x in raw if isinstance(raw, list) else []:
        if not isinstance(x, dict):
            continue
        cn, n = str(x.get("cn") or "").strip(), _int(x.get("qty"))
        if not cn or n < 1:
            return []
        u = str(x.get("url") or "").strip()
        out.append({"cn": cn, "qty": n, **({"url": u} if u.startswith("http") else {})})
    return out


def text(mix: list) -> str:
    return "＋".join(f"{x['cn']}×{x['qty']}" + ("（別の店）" if x.get("url") else "")
                    for x in mix or [])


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


def from_reason(set_size, reason: str, skus: list) -> list:
    """クロコが理由に書いた「灰色×1＋绿色×1」。個数の合計が入数と合うときだけ。"""
    size, opts = _int(set_size), options(skus)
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
    return []


def guess(label: str, set_size, reason: str, skus: list) -> list:
    """決められるときだけ中身を返す。当てずっぽうでは返さない。"""
    if not is_mix(label):
        return []
    rows = from_reason(set_size, reason, skus)
    if rows:
        return rows
    size, opts = _int(set_size), options(skus)
    m = re.search(r"(\d+)\s*色", label)
    n = _int(m.group(1)) if m else 0
    size = size if size > 1 else n
    if n > 1 and len(opts) == n and size % n == 0:
        return [{"cn": o["cn"], "qty": size // n} for o in opts]
    return []


# 日本語の色 → 中国語の色（「色」を除いた形）。丸ごと同じときだけ当てる。
# 近い色（深棕色・浅灰色など）には当てない
_COLORS = [
    (("ブラック", "黒", "クロ"), ("黑",)), (("ホワイト", "白", "シロ"), ("白",)),
    (("グレー", "グレイ", "灰"), ("灰",)), (("レッド", "赤"), ("红",)),
    (("ピンク", "桃"), ("粉", "粉红")), (("ブルー", "青"), ("蓝",)),
    (("ネイビー", "紺"), ("藏青", "藏蓝")), (("グリーン", "緑"), ("绿",)),
    (("イエロー", "黄"), ("黄",)), (("オレンジ",), ("橙", "橘")),
    (("パープル", "紫"), ("紫",)), (("ブラウン", "茶"), ("棕", "褐", "咖啡")),
    (("ベージュ",), ("米", "杏")),
]
_COUNT = re.compile(r"(\d+)\s*(?:個|本|枚|点|組|双|足|袋|パック|箱|コ|つ|色)")


def _core(label: str) -> tuple:
    """「グレー4本セット」→（グレー, 4）。"""
    m = _COUNT.search(label or "")
    name = re.sub(r"セット|入り|[（(].*?[）)]", "", _COUNT.sub("", label or "")).strip()
    return re.sub(r"色$", "", name) if len(name) > 1 else name, _int(m.group(1)) if m else 0


def size_for(label: str, set_size, sheet_qty) -> int:
    """入数。子ごとの入数 → 名前の数字（fillが読む）→ 表の入数 の順。"""
    if _int(set_size):
        return _int(set_size)
    return 0 if _core(label)[1] or is_mix(label) else _int(sheet_qty)


def _find(name: str, skus: list) -> str:
    """名前に当たる選択肢がちょうど1つのときだけ返す。"""
    if not name:
        return ""
    stems = next((cn for ja, cn in _COLORS if name in ja), ())
    hit = []
    for o in options(skus):
        words = [o["cn"]] + o["cn"].split()
        ja = re.split(r"[:：]", o["ja"])[-1].strip()
        if name in words or name == ja or any(re.sub("色$", "", w) in stems for w in words):
            hit.append(o["cn"])
    return hit[0] if len(hit) == 1 else ""


def _packed(cn: str, n: int) -> bool:
    """選択肢そのものが「4个装」のように、もうN個入りか。"""
    return n > 1 and bool(re.search(rf"(?<!\d){n}\s*(?:个|只|件|条|支|本|片|双|套|装|入|pcs|p\b)", cn, re.I))


def same_color(plan: dict, cn_names: dict) -> dict:
    """同じ商品のほかの子で決まっている {色の名前: 中国語名}。

    「グレー4個セット」が浅灰色なら、「グレー2個・ブルー2個セット」のグレーも浅灰色。
    同じ色に2つの中国語名があるときは使わない。
    """
    got = {}
    for v in (plan or {}).get("variants") or []:
        if isinstance(v, dict) and v.get("cn") and not v.get("url"):
            got.setdefault(_core(str(v.get("label") or ""))[0], set()).add(str(v["cn"]).strip())
    for k, cn in (cn_names or {}).items():
        if str(cn or "").strip():
            got[_core(k)[0]] = {str(cn).strip()}      # シートで人が直したほうが正しい
    return {k: next(iter(s)) for k, s in got.items() if k and len(s) == 1}


def fill(label: str, set_size, variant: dict, skus: list, page=None, extras: bool = False,
         colors: dict = None) -> dict:
    """1つの子の中身を行にして返す。{rows, done, why}

    決められない行は cn を空にして、要る行数だけ用意する（人は選ぶだけにする）。
    variant はクロコの構成案のその子。page(url) は別の店の選択肢を返す関数。
    extras は、一緒に付ける物が付属品の欄にもう入っているか。
    """
    from app.services import taotaro
    v, size = variant or {}, _int(set_size) or _int((variant or {}).get("set_size"))

    def known(cn, url):
        s = (page(url) if page else None) if url else skus
        return bool(s) and taotaro.match_sku(s, "", "", cn) is not None

    rows = clean(v.get("contents"))
    if rows and all(known(r["cn"], r.get("url")) for r in rows):
        return {"rows": rows, "done": True, "why": "クロコの構成案から入れました"}
    cn, url = str(v.get("cn") or "").strip(), str(v.get("url") or "").strip()
    if cn and known(cn, url):
        return {"rows": [{"cn": cn, "qty": size or 1, **({"url": url} if url else {})}],
                "done": True, "why": "クロコの構成案から入れました"}
    def find(name):
        cn = (colors or {}).get(name) or ""
        return cn if cn and known(cn, "") else _find(name, skus)

    rows = from_reason(size, v.get("reason"), skus) or guess(label, size, v.get("reason"), skus)
    if rows:
        return {"rows": rows, "done": True, "why": "セットの名前と1688の選択肢から入れました"}

    name, n = _core(label)
    m = re.search(r"(\d+)\s*色", label or "")
    if m and 1 < _int(m.group(1)) <= 12:
        k = _int(m.group(1))
        each = size // k if size and size % k == 0 else 1
        return {"rows": [{"cn": "", "qty": each} for _ in range(k)], "done": False,
                "why": f"{k}色のうち、どの色を入れるか選んでください"}
    parts = [x for x in re.split(r"[&＆＋+・と]", re.sub(r"[（(].*?[）)]", "", label or "")) if x.strip()]
    if len(parts) > 1 and not extras:
        got = [(find(_core(x)[0]), _core(x)[1], x.strip()) for x in parts]
        # 「・」「と」は品名の中にも出る。どれか1つは色として当たったときだけ分ける
        if any(g[0] for g in got) or re.search(r"[&＆＋+]", label):
            counted = [g[1] for g in got]
            tail = "セット" in parts[-1]          # 「赤＆青4本セット」の4は合計
            total = size or (counted[-1] if tail and not any(counted[:-1]) else 0)
            if any(counted[:-1]):
                qty = [c or 1 for c in counted]
            else:
                qty = [total // len(got) if total and total % len(got) == 0 else 1] * len(got)
            fits = not total or sum(qty) == total
            done = fits and all(g[0] for g in got)
            return {"rows": [{"cn": g[0], "qty": q, **({} if g[0] else {"hint": g[2]})}
                             for g, q in zip(got, qty)], "done": done,
                    "why": "名前の色と1688の選択肢から入れました" if done
                    else "空いている行を選んでください（別の店で買う物は、その店のURLを入れると選べます）"}
    opts = options(skus)
    cn = find(name) or (opts[0]["cn"] if len(opts) == 1 else "")
    qty = size or (1 if _packed(cn, n) else n) or 1
    return {"rows": [{"cn": cn, "qty": qty}], "done": bool(cn),
            "why": "名前と1688の選択肢から入れました" if cn else "1688の選択肢から選んでください"}


def variant_of(plan: dict, label: str) -> dict:
    key = "".join(str(label or "").split())      # 前の案は「透明 2個セット」のように空白がある
    return next((v for v in (plan or {}).get("variants") or []
                 if isinstance(v, dict) and "".join(str(v.get("label") or "").split()) == key), {})


def resolve(saved, label: str, set_size, variant: dict, skus: list, page=None,
            extras: bool = False, colors: dict = None) -> list:
    """シートで選んだもの → 自動で決まるもの。選びかけ・決まらないときは空。"""
    if saved:
        return clean(saved)
    got = fill(label, set_size, variant, skus, page, extras, colors)
    return got["rows"] if got["done"] else []
