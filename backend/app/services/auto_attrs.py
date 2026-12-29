"""Amazonに「必須です」と言われた項目を、分かる分だけ自動で埋める。

使うのは、自分たちで決めた値（シートの入数・付属品）と、本体に選んだ1688の
ページに書いてある事実だけ。競合の記載からは入れない（2026-12-22 競合の素材を
自社の仕様として書いた原稿ができた）。決めきれないものは入れずに ask に出す。

入れた値は出品レコードの attrs に残すので、画面で見て直せる。人が入れた値は
上書きしない（自動で入れたままの値だけ、元が変わったら入れ替える）。
"""
import json
import logging
import re

from sqlalchemy.orm import Session

from app.models.amazon_listing import AmazonListing, AmazonListingChild

logger = logging.getLogger("auto_attrs")

FILLED_KEY = "auto_attrs_filled"    # {listing_id: {項目名: 自動で入れた値}}
TODO_KEY = "auto_attrs_todo"        # {listing_id: 失敗した回数}
ASK_KEY = "auto_attrs_ask"          # {listing_id: [{name, label, note}]}
MAX_TRY = 3

COUNT_NAMES = ("unit_count", "number_of_items", "number_of_pieces")
# 色名に「替えロール付き」「2個セットのみ」などとあれば、中身が子ごとに違う
_MIXED = re.compile(r"[+＋]|付き|のみ|セット")
# 「グレー4本セット」「4色セット」は、数が入数と同じなら入数を言い直しただけ
_COUNT_SET = re.compile(r"(\d+)\s*(?:本|個|枚|色|冊|点|組|足|袋)?\s*セット")
# 保証内容は、これまで聞かれた6商品すべてで社長が30日間と答えている（2026-12-30）
WARRANTY = "30日間保証"


def is_mixed(name: str, size: int) -> bool:
    """色・種類の名前から、子ごとに中身が違いそうか。"""
    rest = _COUNT_SET.sub(lambda m: "" if int(m.group(1)) == size else m.group(0), name or "")
    return bool(_MIXED.search(rest))


# 1688の素材の言い方 → 日本語（Amazonの選択肢にあるほうを使う）
_MATERIALS = (
    (("304不锈钢", "不锈钢"), ("ステンレス鋼", "ステンレス")),
    (("硅胶",), ("シリコン", "シリコーン")),
    (("PU皮", "PU革", "PU"), ("合成皮革", "PUレザー", "ポリウレタン")),
    (("天鹅绒", "丝绒", "绒布"), ("ベルベット", "ベロア")),
    (("涤纶", "聚酯纤维", "聚酯"), ("ポリエステル",)),
    (("锦纶", "尼龙"), ("ナイロン",)),
    (("牛津布",), ("オックスフォード生地", "オックスフォード")),
    (("无纺布",), ("不織布",)),
    (("帆布",), ("キャンバス", "帆布")),
    (("亚麻",), ("リネン", "麻")),
    (("纯棉", "全棉", "棉"), ("コットン", "綿")),
    (("真皮", "牛皮"), ("レザー", "革")),
    (("铝合金", "铝"), ("アルミニウム",)),
    (("合金",), ("合金",)),
    (("ABS", "ABS塑料"), ("アクリロニトリルブタジエンスチレン", "ABS樹脂", "プラスチック")),
    (("PVC",), ("ポリ塩化ビニル", "PVC")),
    (("PP", "PP塑料", "聚丙烯"), ("ポリプロピレン", "プラスチック")),
    (("塑料",), ("プラスチック",)),
    (("亚克力",), ("アクリル",)),
    (("陶瓷",), ("セラミック", "陶器")),
    (("玻璃",), ("ガラス",)),
    (("竹", "竹制"), ("竹",)),
    (("实木", "木质", "木"), ("木材", "木")),
)
_LINE = re.compile(r"^\s*([^：:]{1,20})[：:]\s*(.+?)\s*$")
_NUM = r"(\d+(?:\.\d+)?)"
_UNIT = r"\s*(cm|厘米|センチ|mm|毫米|ミリ)?"
_X = r"\s*[*×xX✕]\s*"
_D3 = re.compile(_NUM + _UNIT + _X + _NUM + _UNIT + _X + _NUM + _UNIT, re.I)
_SIZE_KEYS = ("尺寸", "规格", "大小", "寸法", "サイズ")
_PACK_KEYS = ("包装", "外箱", "装箱", "梱包")


def _pairs(text: str) -> list:
    return [m.groups() for m in (_LINE.match(x) for x in (text or "").splitlines()) if m]


def _cm(v: str, unit: str) -> float:
    return round(float(v) / (10 if (unit or "").lower() in ("mm", "毫米", "ミリ") else 1), 2)


def facts(db: Session, research: dict) -> dict:
    """本体の1688ページの事実。URLを入れ替えた後の古い案は使わない。"""
    from app.models.product_plan import ProductPlan
    from app.services import plan_builder
    main = (research.get("mainUrl") or "").strip()
    if not main:
        us = plan_builder.urls_of(research)
        main = us[0] if len(us) == 1 else ""

    def offer(u):
        m = re.search(r"offer/(\d+)", u or "")
        return m.group(1) if m else (u or "").strip()

    for p in (db.query(ProductPlan)
              .filter(ProductPlan.research_id == research.get("id"))
              .order_by(ProductPlan.id.desc()).limit(5)):
        try:
            d = json.loads(p.plan or "{}")
        except ValueError:
            continue
        if main and d.get("facts") and offer(d.get("main_url")) == offer(main):
            return d["facts"]
    return {}


def read_size(f: dict) -> dict:
    """{"width","depth","height","source"} か {"said"}。決めきれないときは said だけ。

    中国の書き方は 长×宽×高（幅×奥行×高さ）。3つそろって1通りのときだけ使う。
    """
    got, said = {}, []
    for k, v in _pairs(f.get("attrs")) + _pairs(f.get("text")):
        if any(x in k for x in _PACK_KEYS) or not any(x in k for x in _SIZE_KEYS):
            continue
        if not re.search(r"\d", v):
            continue
        said.append(f"{k}：{v}"[:60])
        for m in _D3.finditer(v):
            g = m.groups()
            last = next((u for u in (g[5], g[3], g[1]) if u), "")
            dims = tuple(_cm(g[i], g[i + 1] or last) for i in (0, 2, 4))
            if all(0.1 <= x <= 300 for x in dims):
                got.setdefault(dims, f"{k}：{v}"[:60])
    if len(got) == 1:
        (w, d, h), src = next(iter(got.items()))
        return {"width": w, "depth": d, "height": h, "source": src}
    return {"said": " / ".join(said[:3])} if said else {}


def read_material(f: dict, choices: list) -> dict:
    """{"value","source"} か {"said"}。選択肢があるときは、その中の言葉だけを使う。"""
    vals = [c.get("value") if isinstance(c, dict) else c for c in choices or []]
    said = [(k, v) for k, v in _pairs(f.get("attrs"))
            if k.strip() in ("材质", "材料", "面料", "主面料成分", "面料名称", "主要材质")]
    hits = {}
    for k, v in said:
        # 部分一致では見ない（TPU→PU、珍珠棉（発泡材）→綿 と取り違える）
        for w in re.split(r"[\s,，、/+＋;；]+", re.sub(r"\d+(?:\.\d+)?\s*[%％]", " ", v)):
            if not w:
                continue
            ja = next((ja for cn, ja in _MATERIALS
                       if w.upper() in [c.upper() for c in cn]), ())
            pick = next((j for j in ja if j in vals), "") if vals else (ja[0] if ja else "")
            hits.setdefault(pick, f"{k}：{v}")      # 分からない言葉は "" で残す
    if len(hits) == 1 and "" not in hits:
        v, src = next(iter(hits.items()))
        return {"value": v, "source": src}
    return {"said": " / ".join(f"{k}：{v}" for k, v in said[:3])} if said else {}


def values(db: Session, row: AmazonListing, kids: list, need: list) -> tuple:
    """(全部の子に同じ値, 子ごとの値, 出どころ, 決められなかったものの手がかり)"""
    from app.api.routes import amazon_listings as al
    from app.services import plan_builder
    research = plan_builder.research_of(al._sheet(db), row.research_id) or {}
    f = facts(db, research)
    same, each, src, note = {}, {}, {}, {}
    src_row = al._src_of(db, row.research_id) or {}
    parts = src_row.get("parts") or []
    try:
        base = max(1, int(float((parts[0] if parts else {}).get("qty") or 1)))
    except (TypeError, ValueError):
        base = 1
    size = {c.id: int(c.set_size or base) for c in kids}
    acc = [a for a in research.get("accessories") or []
           if isinstance(a, dict) and (a.get("jpName") or a.get("name"))]
    mixed = any(is_mixed((c.axis1 or "") + (c.axis2 or ""), size[c.id]) for c in kids)

    def put(name, by_kid, why):
        vals = set(by_kid.values())
        if len(vals) == 1:
            same[name] = vals.pop()
        elif vals:
            each[name] = by_kid
        src[name] = why

    for item in need:
        n = item["name"]
        base_n, _, leaf = n.partition(".")
        if n in COUNT_NAMES:
            if mixed and not acc:
                note[n] = "色・種類の名前に「付き」「セット」などがあり、中身が決めきれません"
                continue
            put(n, {c.id: str(size[c.id]) for c in kids}, "入数")
        elif n == "warranty_description":
            same[n], src[n] = WARRANTY, "いつもの保証"
        elif n == "included_components":
            if any(not (a.get("jpName") or "").strip() for a in acc):
                note[n] = "付属品の日本語名が空です"
                continue
            if mixed and not acc:
                note[n] = "色・種類の名前に「付き」「セット」などがあり、中身が決めきれません"
                continue

            def text(c):
                out = ["本体" + (f"×{size[c.id]}" if size[c.id] > 1 else "")]
                for a in acc:
                    only = [str(x).strip() for x in a.get("only") or [] if str(x).strip()]
                    if only and (c.axis1 or "").strip() not in only:
                        continue
                    q = int(float(a.get("qty") or 1))
                    out.append(a["jpName"].strip() + (f"×{q}" if q > 1 else ""))
                return "、".join(out)
            put(n, {c.id: text(c) for c in kids}, "入数と付属品")
        elif n == "material":
            m = read_material(f, item.get("choices"))
            if m.get("value"):
                same[n], src[n] = m["value"], "1688「" + m["source"] + "」"
            elif m.get("said"):
                note[n] = "1688には「" + m["said"] + "」とあります"
        elif leaf in ("width", "depth", "height", "length") and (
                base_n.startswith("item_") and "package" not in base_n):
            z = read_size(f)
            if z.get("source"):
                # length は幅と奥行の長いほう。width と並ぶときは短いほうを width に
                a, b = max(z["width"], z["depth"]), min(z["width"], z["depth"])
                pick = {"length": a, "height": z["height"], "depth": z["depth"],
                        "width": b if "length" in base_n else z["width"]}
                same[n], src[n] = str(pick[leaf]), "1688「" + z["source"] + "」"
            elif z.get("said"):
                note[n] = "1688には「" + z["said"] + "」とあります"
    return same, each, src, note


def fill(db: Session, row: AmazonListing, need: list) -> dict:
    """分かるものを attrs に入れる。{"filled": {名前: 出どころ}, "note": {...}}"""
    from app.services.reconcile_watch import _get, _set
    from app.api.routes.amazon_listings import _loads, memo_values
    kids = (db.query(AmazonListingChild)
            .filter(AmazonListingChild.listing_id == row.id)
            .order_by(AmazonListingChild.sort_order).all())
    need = [f for f in need if f.get("kind") in ("item", "type")]
    if not kids or not need:
        return {"filled": {}, "changed": False, "note": {}}
    same, each, src, note = values(db, row, kids, need)
    memo = memo_values(db, row.product_type)
    book = _get(db, FILLED_KEY, {}) or {}
    mine = book.get(str(row.id)) or {}
    attrs = _loads(row.attrs, {}) or {}
    kid_attrs = {c.id: (_loads(c.attrs, {}) or {}) for c in kids}
    blank = (None, "")
    changed = False
    for n in list(same) + list(each):
        by_kid = {c.id: (same[n] if n in same else each[n][c.id]) for c in kids}
        was = mine.get(n) or {}
        top = attrs.get(n)
        hand = (top not in blank and top != was.get("same")) or any(
            v.get(n) not in blank and v.get(n) != (was.get("each") or {}).get(str(k))
            for k, v in kid_attrs.items())
        if hand or (n in memo and memo[n] not in blank):
            src.pop(n, None)            # 人が決めた値がある
            continue
        if n in same:
            new_top, new_kid = same[n], {}
        else:
            new_top, new_kid = None, by_kid
        if top != new_top and not (top in blank and new_top is None):
            changed = True
        if new_top is None:
            attrs.pop(n, None)
        else:
            attrs[n] = new_top
        for k, v in kid_attrs.items():
            w = new_kid.get(k)
            if (v.get(n) or None) != w:
                changed = True
            if w is None:
                v.pop(n, None)
            else:
                v[n] = w
        mine[n] = {"same": new_top, "each": {str(k): x for k, x in new_kid.items()}}
    if changed:
        row.attrs = json.dumps(attrs, ensure_ascii=False)
        for c in kids:
            c.attrs = json.dumps(kid_attrs[c.id], ensure_ascii=False)
        db.commit()
        book = _get(db, FILLED_KEY, {}) or {}
        book[str(row.id)] = mine
        _set(db, FILLED_KEY, book)
    return {"filled": src, "changed": changed, "note": note}


def _has(db: Session, row: AmazonListing, name: str) -> bool:
    from app.api.routes.amazon_listings import _loads, memo_values
    if (_loads(row.attrs, {}) or {}).get(name) not in (None, "") \
            or memo_values(db, row.product_type).get(name) not in (None, ""):
        return True
    kids = db.query(AmazonListingChild).filter(AmazonListingChild.listing_id == row.id).all()
    return bool(kids) and all((_loads(c.attrs, {}) or {}).get(name) not in (None, "") for c in kids)


def keep_ask(db: Session, listing_id: int, ask: list) -> None:
    from app.services.reconcile_watch import _get, _set
    cur = _get(db, ASK_KEY, {}) or {}
    if ask:
        cur[str(listing_id)] = ask
    elif cur.pop(str(listing_id), None) is None:
        return
    _set(db, ASK_KEY, cur)


def asking(db: Session, row: AmazonListing) -> list:
    """まだ人の答えが要る項目。欄に入れたらその場で消える。"""
    from app.services.reconcile_watch import _get
    got = (_get(db, ASK_KEY, {}) or {}).get(str(row.id)) or []
    return [x for x in got if not _has(db, row, x["name"])]


def queue(db: Session, listing_id: int) -> None:
    """商品マスタに登録できたものを、次の回でAmazonに見てもらう。"""
    from app.services.reconcile_watch import _get, _set
    cur = _get(db, TODO_KEY, {}) or {}
    cur[str(listing_id)] = 0
    _set(db, TODO_KEY, cur)


def _lines(ask: list) -> list:
    """寸法は奥行・幅・高さの3項目で来るので、1行にまとめる。"""
    ja = {"depth": "奥行", "width": "幅", "height": "高さ", "length": "長さ"}
    dims, out = {}, []
    for x in ask:
        base, _, leaf = x["name"].partition(".")
        tail = f"（{x['note']}）" if x.get("note") else ""
        if leaf in ja:
            dims.setdefault((base, tail), []).append(ja[leaf])
        else:
            out.append(f"・{x['label']}{tail}")
    return out + ["・商品の寸法cm：" + "・".join(v) + t for (_b, t), v in dims.items()]


def run_queue(db: Session) -> int:
    """待ちを1件だけ見る（1件に30秒ほどかかる）。足りないものだけLINEで聞く。"""
    from app.api.routes import amazon_listings as al
    from app.services import auto_master
    from app.services.reconcile_watch import _get, _set
    todo = _get(db, TODO_KEY, {}) or {}
    if not todo:
        return 0
    k = next(iter(todo))
    row = db.get(AmazonListing, int(k))
    err = None
    if row is not None:
        try:
            v = al.validate(int(k), db)
            bad = [c for c in v["checked"] if c.get("error")]
            err = str(bad[0]["error"]) if bad else None
        except Exception as e:
            db.rollback()
            err = f"{type(e).__name__}: {e}"
    todo = _get(db, TODO_KEY, {}) or {}
    n = todo.pop(k, 0) + 1
    if err and n < MAX_TRY:
        todo[k] = n                     # 後ろに回して、次の回にもう一度
    _set(db, TODO_KEY, todo)
    if err:
        logger.warning(f"[auto-attrs] {k} を確かめられません（{n}回目）: {err}")
        return 0
    if row is not None:
        ask = asking(db, row)
        if ask:
            auto_master._notify(
                db, row, "❓ Amazonの出品に、あと少し情報が要ります",
                _lines(ask)
                + ["下のリンクを開いて「この商品だけの必須項目」に入れてください。"])
        # 合格していれば、載る中身をLINEで見せる。足りなければ直るのを待つ
        from app.services import ready_notice
        ready_notice.after_check(db, row, v["checked"], ask)
    return 1
