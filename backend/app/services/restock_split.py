"""タオタロウの倉庫にある在庫を「航空便／船便／倉庫に残す」に振り分ける。

発注した時点で必要だった数と、いま必要な数は違う。売れ行きが落ちれば
送りすぎになるし、落ちた商品をFBAに積むと保管料を払って寝かせることに
なる。配送依頼をかける前に、いまの売れ行きで計算し直す。

考え方：
  航空便   船便が届く日までに欠品する分だけ。送料が高いので最小限
  船便     目標在庫日数に足りない残り
  倉庫     送らずに中国へ置く。90日は無料なので、急いで送る理由はない

倉庫に残すぶんには期限がある。無料保管は入庫から90日なので、
古いものには印を付けて、保管料に変わる前に出せるようにする。
"""
from datetime import datetime, timezone
from typing import Optional

from app.models.product import Product
from app.models.rakuten_product import RakutenProduct
from app.services import taotaro

# 入庫から何日で無料保管が切れるか。残り日数がこれ以下なら印を付ける
FREE_DAYS = 90
WARN_DAYS = 20


# タオタロウの注文一覧は1ページ取るのに数秒かかる。配送依頼の画面では
# チェックを付け外すたびに確かめるので、毎回取り直すと1回50秒かかっていた。
# 少しの間だけ覚えておく（倉庫に着いた・便に入ったはすぐには変わらない）
_ORDERS_TTL = 90
_orders_cache = {}


def _list_orders_cached(page: int) -> dict:
    import time
    hit = _orders_cache.get(page)
    if hit and time.time() - hit[0] < _ORDERS_TTL:
        return hit[1]
    d = taotaro.list_orders(page=page, limit=100)
    _orders_cache[page] = (time.time(), d)
    return d


def _list_stock(db, page: int) -> dict:
    """注文の一覧。一部を使った注文は、数量を倉庫の残数に直してある。"""
    from app.services import warehouse_left
    d = _list_orders_cached(page)
    return {**d, "items": warehouse_left.apply(db, d.get("items") or [], replace=True)}


def _days_since(iso: Optional[str]) -> Optional[int]:
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except Exception:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - d).days


def warehouse_stock(db, pages: int = 5) -> dict:
    """倉庫にある在庫を自社SKUごとにまとめる。

    state=4（入庫済み）で、まだ便に入っていないものだけを数える。
    便に入っているものは、もう送る手続きが済んでいる。
    """
    prods = {p.sku: p for p in
             db.query(Product).filter(Product.is_active == True).all()}

    rows = {}
    for page in range(1, max(1, pages) + 1):
        d = _list_stock(db, page)
        for o in d.get("items") or []:
            if o.get("state") != 4:
                continue
            if o.get("sid"):
                continue                      # もう便に入っている
            sku = str(o.get("out_id") or "").strip()
            p = prods.get(sku)
            if p is None or p.is_component:
                continue
            # FNSKUもASINも無い＝Amazonに出していない。同じSKUで
            # 商品マスタにも載っているが、楽天ぶんとして発注したもの。
            # Amazonの画面に出す意味がない
            if not ((p.fnsku or "").strip() or (p.asin or "").strip()):
                continue
            qty = int(o.get("quantity") or 0)
            if qty <= 0:
                continue
            age = _days_since(o.get("arrived_at"))
            r = rows.setdefault(sku, {
                "sku": sku, "name": p.name or "", "pieces": 0,
                "set_size": max(1, p.set_size or 1),
                "oldest_days": age, "orders": [],
            })
            r["pieces"] += qty
            if age is not None and (r["oldest_days"] is None
                                    or age > r["oldest_days"]):
                r["oldest_days"] = age
            r["orders"].append({"oid": o.get("oid"), "qty": qty,
                                "arrived_days": age})
        if not d.get("has_more_pages"):
            break
    return rows


def _norm(s: str) -> str:
    """仕様の文字を比べられる形にする（空白・区切り・全角半角の差を消す）。"""
    import unicodedata
    t = unicodedata.normalize("NFKC", str(s or ""))
    for ch in " 　、,，;；/／":
        t = t.replace(ch, "")
    return t.lower()


# まだ倉庫に届いていない注文の状態（買付中〜ショップから出荷、オプション作業中、不良対応中）
_ON_THE_WAY = {1, 2, 3, 7, 9}


def _pieces(o: dict, pack: int) -> int:
    """注文の実物の個数。注文の数量は仕入先の単位なので入数を掛ける。

    倉庫から聞いた残数は、もう実物の個数（替えロール「2点」＝2巻）
    なので掛けない。
    """
    if o.get("left_quantity") is not None:
        return int(o["left_quantity"])
    return int(o.get("quantity") or 0) * pack


def pack_sizes(db) -> dict:
    """付属品ごとの入数（仕入先の1つに何個入っているか）。{付属品SKU: 入数}

    タオタロウの注文の「数量」は仕入先のページの単位で入っている。
    a030 の替えロールは「10巻で1つ」のページなので、10個の注文は
    10巻ではなく100巻。必要数（本体1つに2巻）は巻で数えているため、
    そのまま比べると足りないことになり、配送依頼が止まっていた。
    発注のときは accessories.order_qty が入数で割っている。
    こちらは逆に、届いた数に入数を掛けて巻に直す。
    """
    import json as _json
    out = {}
    rows = list(db.query(Product).filter(Product.is_active == True).all())   # noqa: E712
    rows += list(db.query(RakutenProduct)
                 .filter(RakutenProduct.is_active == True).all())            # noqa: E712
    for p in rows:
        try:
            lst = _json.loads(getattr(p, "purchase_components", None) or "[]") or []
        except (ValueError, TypeError):
            continue
        for x in lst if isinstance(lst, list) else []:
            c = str((x or {}).get("sku") or "").strip()
            if not c:
                continue
            try:
                n = int(float((x or {}).get("pack_size") or 1))
            except (TypeError, ValueError):
                n = 1
            if n > 1:
                out[c] = max(out.get(c, 1), n)
    return out


def set_tables(db):
    """セット組みを見るための表。

    戻り値: (全商品{SKU:商品}, 付属品{SKU:商品},
             本体→[(付属品SKU, 本体1個あたりの数)], 注文→付属品SKU を返す関数)
    付属品の注文は管理番号で見分け、違っていれば仕入先ページ＋仕様の文字で当てる。
    """
    import json
    from app.services.accessories import _offer

    prods = {p.sku: p for p in
             db.query(Product).filter(Product.is_active == True).all()}
    comps = {s: p for s, p in prods.items() if p.is_component}
    comps_of = {}
    for p in prods.values():
        if p.is_component:
            continue
        try:
            lst = json.loads(p.purchase_components or "[]") or []
        except (ValueError, TypeError):
            lst = []
        for x in lst if isinstance(lst, list) else []:
            c = str((x or {}).get("sku") or "").strip()
            if c in comps:
                comps_of.setdefault(p.sku, []).append((c, int(x.get("qty") or 1)))

    # 楽天のマスタにある管理番号も「正しい番号」として扱う
    rk_skus = set()
    for r in db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all():
        for k in (r.sku, r.rakuten_sku_id):
            if (k or "").strip():
                rk_skus.add(k.strip())

    def as_component(o):
        sku = str(o.get("out_id") or "").strip()
        if sku in comps:
            return sku
        # 管理番号がどちらかのマスタの本体を指していれば、それを信じる。
        # 同じフックを別の商品（y141）でも使っていることがあり、
        # 仕様だけで当てると他の商品の注文を付属品に数えてしまう
        if sku and "（" not in sku and (sku in prods or sku in rk_skus):
            return None
        offer = _offer(o.get("url") or "")
        vals = _norm("".join(str(v.get("value") or "") for v in (o.get("sku_props") or [])))
        for c in comps.values():
            spec = _norm(c.spec)
            if offer and _offer(c.buy_url) == offer and spec and vals and (
                    spec in vals or vals in spec):
                return c.sku
        return None

    return prods, comps, comps_of, as_component


def make_classifier(db):
    """注文1件が「何か」を、商品マスタだけで見分ける関数を作る（タオタロウは呼ばない）。

    戻り値: (全商品, 付属品, 本体→付属品, classify)
    classify(o) → (kind, key, 画面用の情報)
      kind: body（付属品のある本体）/ component / other / unknown（マスタに無い）/ noid（管理番号なし）
    """
    prods, comps, comps_of, as_component = set_tables(db)
    # 楽天の商品も同じ倉庫に入る。Amazonのマスタに無いからといって
    # 「マスタに無い」と出すと、楽天の商品が全部そう見えてしまう
    rk = {}
    for r in db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all():
        for k in (r.sku, r.rakuten_sku_id):
            k = (k or "").strip()
            if k:
                rk.setdefault(k, r)
    packs = pack_sizes(db)   # 付属品の入数（仕入先の1つに何個入っているか）
    # 付属品 → 使う本体（画面で本体のすぐ下に並べるため）
    parent_of = {}
    # 同じ付属品をAmazonと楽天の両方で使うことがある（介護シューズの
    # 収納袋 y48_bag）。本体を1つしか覚えていないと、先に見つかった
    # Amazon側の担当になり、楽天の配送依頼に出てこなかった
    comp_amz, comp_rak = set(), set()
    for b, lst in comps_of.items():
        for c, _q in lst:
            parent_of.setdefault(c, b)
            comp_amz.add(c)
    # 楽天の付属品。楽天の商品マスタの「発注用付属品」に挙がっているSKU
    # （石鹸置き y141_1 のフック y141 ×2 など）。Amazonの付属品しか見ていなかったので、
    # 楽天の付属品が本体と同じ名前の商品として出ていた
    import json as _json
    rk_qty, rk_comps_of = {}, {}
    for r in {id(v): v for v in rk.values()}.values():
        try:
            lst = _json.loads(getattr(r, "purchase_components", None) or "[]") or []
        except (ValueError, TypeError):
            lst = []
        for x in lst if isinstance(lst, list) else []:
            c = str((x or {}).get("sku") or "").strip()
            if c and c != r.sku and c in rk:
                parent_of.setdefault(c, r.sku)
                comp_rak.add(c)
                rk_qty.setdefault(c, int(x.get("qty") or 1))
                # 配送依頼の確かめ（付属品が足りるか）に使う。楽天の本体 → 付属品
                rk_comps_of.setdefault(r.sku, []).append((c, int(x.get("qty") or 1)))
    # Amazonと楽天の付属品をまとめた表。付属品の名前・仕様は画面の案内に使う
    from types import SimpleNamespace as _NS
    all_comps_of = dict(comps_of)
    all_comps = dict(comps)
    for b, lst in rk_comps_of.items():
        all_comps_of.setdefault(b, lst)
        for c, _q in lst:
            if c not in all_comps:
                rr = rk[c]
                # 楽天の付属品は本体と同じ名前のことがある（y141）ので、仕様で呼ぶ
                all_comps[c] = _NS(name=(getattr(rr, "supplier_spec", "") or rr.name or ""), spec="")

    def _amazon_mark(o):
        """注文にAmazon用の印があるか（FBAの指定・ASIN・FNSKU）。"""
        f = str((o or {}).get("fba") or "").strip().lower()
        return bool((f and f not in ("0", "false", "none"))
                    or str((o or {}).get("asin") or "").strip()
                    or str((o or {}).get("fnsku") or "").strip())

    def channel(sku, o=None):
        p = prods.get(sku)
        amz = bool(p and ((p.fnsku or "").strip() or (p.asin or "").strip()
                          or p.is_component))
        rak = sku in rk
        if amz and rak:
            # 同じSKUを両方で使っている。ツールからAmazon用に発注した注文には
            # FBAの印が付くので、それで決める。印が無ければ決められない
            return "amazon" if _amazon_mark(o) else "both"
        return "amazon" if amz else "rakuten" if rak else ""

    hist_cache = {}

    def ordered_by(sku, o):
        """どちらの画面から発注した注文か（amazon / rakuten / 分からなければ ""）。

        同じSKUを両方で売っている商品は、商品マスタだけでは決まらない。
        両方の発注履歴と、注文日（日本時間で前後1日）で突き合わせる。
        両方に同じ日の発注があるときは、数まで合う方が1つだけならそれにする。
        """
        if _amazon_mark(o):
            return "amazon"
        if "rows" not in hist_cache:
            hist_cache["rows"] = _order_dates(db)
        by_oid, dates = hist_cache["rows"]
        if str((o or {}).get("oid") or "") in by_oid:
            return "amazon"
        day = _jst_day((o or {}).get("created_at"))
        if not day:
            return ""
        near = {ch: [q for d, q in dates.get((ch, sku), []) if abs((d - day).days) <= 1]
                for ch in ("amazon", "rakuten")}
        hit = [ch for ch, qs in near.items() if qs]
        if len(hit) == 2:
            n = int(o.get("ordered_quantity") or o.get("quantity") or 0)
            hit = [ch for ch in hit if n in near[ch]]
        return hit[0] if len(hit) == 1 else ""

    def classify(o):
        c = as_component(o)
        sku = str(o.get("out_id") or "").strip()
        # 「y127（付属品）」はツールが付けた付属品の名前（本体SKU＋（付属品））
        base = sku.split("（")[0].strip() if "（付属品）" in sku else ""
        if c:
            kind, key = "component", c
        elif base and (base in prods or base in rk):
            kind, key = "component", sku
            parent_of.setdefault(sku, base)
        elif sku in rk and sku in rk_qty:
            kind, key = "component", sku       # 楽天の付属品（y141 など）
        elif sku in prods:
            kind, key = ("body" if sku in comps_of else "other"), sku
        elif sku in rk:
            # 付属品のある楽天の本体（y141_1 など）は、付属品が揃っているかを確かめる
            kind, key = ("body" if sku in rk_comps_of else "other"), sku
        elif not sku:
            # 管理番号の無い注文（梱包資材・管理番号を入れ忘れた注文）。
            # Amazon・楽天のどちらの画面にも混ぜず、「すべて」の最後にまとめる
            kind, key = "noid", ""
        else:
            kind, key = "unknown", sku
        p = prods.get(key)
        name = (p.name if p else "") or ((rk[key].name if key in rk else "") or "")
        if kind == "component" and parent_of.get(key) and (not name or key in rk_qty):
            pp = prods.get(parent_of[key]) or rk.get(parent_of[key])
            pname = (pp.name if pp else "") or parent_of[key]
            q = rk_qty.get(key)
            qs = f"×{q}" if q else ""
            if not name or name.strip() == pname.strip():
                # 楽天の付属品は本体と同じ名前で登録されていることがある（y141）。
                # そのままだと本体と見分けられないので「付属品×2（本体）」と出す
                name = f"付属品{qs}（{pname}）"
            elif parent_of[key] in name:
                # 名前にもう本体のSKUが書いてある（y141_hook）。重ねずに数だけ足す
                name = f"{name}{qs}"
            else:
                # 自分の名前がある付属品（ストラップなど）は名前を残し、何の付属品かを足す
                name = f"{name}（{parent_of[key]} の付属品{qs}）"
        # 再梱包・納品の指示。倉庫へ送る前に見るものなので、配送依頼の
        # 画面に出す（商品マスタを開き直さないと分からなかった）。
        # 付属品の行には、自分の指示が無ければ本体の指示を出す。
        # 「y48_bagグレー不織布袋を靴に巻きつける」のように、付属品の
        # 扱いが本体側に書いてあることが多い
        def _deliv(sk):
            pp = prods.get(sk or "")
            return (getattr(pp, "delivery_note", "") or "").strip() if pp else ""

        note = _deliv(key)
        note_from = ""
        if not note and kind == "component":
            note = _deliv(parent_of.get(key, ""))
            note_from = parent_of.get(key, "") if note else ""

        info = {
            "kind": kind, "sku": key, "name": name,
            "note": note, "note_from": note_from,
            # 付属品の担当は、使っている本体から決める。両方で使う付属品は
            # 「どちらでも」にして、両方の画面に出す
            "channel": (channel(key, o) if kind != "component"
                        else ("both" if (key in comp_amz and key in comp_rak)
                              else "rakuten" if key in comp_rak
                              else channel(parent_of.get(key, key), o) or "amazon")),
            # 付属品は本体のすぐ下に並べる
            "group": parent_of.get(key, key) if kind == "component" else key,
            # 仕入先の1つに何個入っているか。注文の数量は仕入先の単位なので、
            # 画面では「10（10個入り＝100個）」と出して取り違えを防ぐ
            "pack_size": packs.get(key, 1) if kind == "component" else 1,
        }
        # 両方で売っている商品だけ、どちらで発注したかを添える。
        # 画面の振り分け（channel）や付属品の計算には使わない
        if info["channel"] == "both" or (key in prods and key in rk):
            info["ordered_by"] = ordered_by(sku or key, o)
        return kind, key, info

    def set_size_of(sku):
        """本体の入数（1販売単位の個数）。Amazon・楽天どちらのマスタでも引く。"""
        p = prods.get(sku) or rk.get(sku)
        try:
            return max(1, int(getattr(p, "set_size", 1) or 1))
        except (TypeError, ValueError):
            return 1
    classify.set_size_of = set_size_of

    # 付属品・本体→付属品は、Amazonと楽天をまとめたものを返す
    return prods, all_comps, all_comps_of, classify


def _jst_day(v):
    """日時（文字列かdatetime）を日本時間の日付にする。時差の印が無ければUTC。"""
    from datetime import datetime, timedelta, timezone
    try:
        t = v if isinstance(v, datetime) else datetime.fromisoformat(
            str(v or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone(timedelta(hours=9))).date()


def _order_dates(db):
    """両方の発注履歴。(Amazonの注文番号の集合, {(どちら, SKU): [(日付, 数)]})"""
    from app.models.order_history import OrderHistory
    from app.models.rakuten_order import RakutenOrderHistory
    by_oid, dates = set(), {}
    for r in db.query(OrderHistory).filter(OrderHistory.is_deleted.isnot(True)).all():
        if (r.taotaro_order_id or "").strip():
            by_oid.add(r.taotaro_order_id.strip())
        d = _jst_day(r.ordered_at)
        if d:
            dates.setdefault(("amazon", (r.sku or "").strip()), []).append((d, int(r.qty or 0)))
    for r in db.query(RakutenOrderHistory).filter(
            RakutenOrderHistory.is_deleted.isnot(True)).all():
        if r.ordered_at:
            dates.setdefault(("rakuten", (r.sku or "").strip()), []).append(
                (r.ordered_at, int(r.qty or 0)))
    return by_oid, dates


def classify_orders(db, orders: list) -> dict:
    """画面が持っている注文を、商品マスタだけで見分けて返す（すぐ返る）。"""
    _p, _c, _co, classify = make_classifier(db)
    out = {}
    for o in orders or []:
        if isinstance(o, dict) and o.get("oid") is not None:
            out[o["oid"]] = classify(o)[2]
    return out


def send_check(db, oids: list, pages: int = 5, use: Optional[dict] = None) -> dict:
    """配送依頼に入れようとしている注文を確かめる。

    タオタロウの配送依頼は、セット組みの付属品が入っていなくても通る。
    選んだ本体に対して付属品が足りなければ止め、倉庫にある付属品の注文が
    あれば「これを足せば揃う」と返す。届いていなければその注文を出す。

    戻り値:
      kinds    {oid: {kind: body/component/other/unknown, sku, name}}（画面の札）
      problems [{level: error/warn, text, add_oids}]
    """
    prods, comps, comps_of, classify = make_classifier(db)
    # 付属品の注文の数量は仕入先の単位（10巻で1つ など）。必要数は個で
    # 数えているので、届いた数に入数を掛けてそろえる
    pack = pack_sizes(db)
    picked = {int(x) for x in (oids or [])}

    kinds, arrived, coming = {}, [], {}
    for page in range(1, max(1, pages) + 1):
        d = _list_stock(db, page)
        for o in d.get("items") or []:
            if o.get("sid"):
                continue                       # もう便に入っている
            st = o.get("state")
            kind, key, info = classify(o)
            if st == 4:
                kinds[o.get("oid")] = info
                arrived.append((o, kind, key))
            elif st in _ON_THE_WAY and kind == "component":
                coming.setdefault(key, []).append(
                    f"注文{o.get('oid')} "
                    f"{_pieces(o, pack.get(key, 1))}個"
                    f"（{o.get('state_label') or ''}）")
        if not d.get("has_more_pages"):
            break

    problems, noid = [], []

    def _what(o):
        """注文が何の商品かを短く。注文番号だけでは分からない。"""
        name = str(o.get("title_trans") or o.get("title") or "").strip()
        props = " / ".join(str(v.get("value") or "") for v in (o.get("sku_props") or []))
        return (f"{name[:18]}{'…' if len(name) > 18 else ''}"
                f"{'（' + props + '）' if props else ''} {int(o.get('quantity') or 0)}個"
                f"［注文{o.get('oid')}］")

    # use は {注文番号: 今回送る個数}。一部だけ送る注文は、その数で確かめる
    use = {int(k): int(v) for k, v in (use or {}).items()}
    sel = [({**o, "quantity": use[o["oid"]], "left_quantity": use[o["oid"]]}
            if o.get("oid") in use else o, k, s)
           for (o, k, s) in arrived if o.get("oid") in picked]
    body_pcs, have, undecided = {}, {}, {}
    for o, k, s in sel:
        q = int(o.get("quantity") or 0)
        if k == "body":
            # Amazonと楽天で同じ管理番号を使っている商品は、注文にFBAの印が
            # 無いとどちらへ行くか決められない（channel が "both"）。
            # そういう注文までAmazonの入数でセット数に直すと、楽天ぶんまで
            # 「10枚セット」として数えて付属品が足りないことになる
            # （y127 の母乳パッド：Amazonは10枚セット・楽天は単品。印の無い
            #  90個を混ぜたせいで、袋が50枚あるのに59枚要ると出ていた）。
            # 決まっていないものは必要数から外し、確認として出すだけにする。
            if (kinds.get(o.get("oid")) or {}).get("channel") == "both"                     and comps_of.get(s):
                undecided.setdefault(s, []).append((o.get("oid"), q))
                continue
            body_pcs[s] = body_pcs.get(s, 0) + q
        elif k == "component":
            have[s] = have.get(s, 0) + _pieces(o, pack.get(s, 1))
        elif k == "unknown":
            problems.append({"level": "warn", "add_oids": [], "text":
                f"{_what(o)}：管理番号「{s}」が商品マスタにありません。"
                "打ち間違いでないか確かめてください（取り込みで照合できません）"})
        elif k == "noid":
            noid.append(_what(o))
    # 管理番号が空の注文は、1件ずつ出すと何の注文か分からないまま並ぶので、
    # 何の商品か（名前・仕様・数）を添えて1つにまとめる
    if noid:
        problems.append({"level": "warn", "add_oids": [], "text":
            f"管理番号が空の注文 {len(noid)}件：" + "／".join(noid)
            + "。梱包資材などならそのままで構いません。商品なら、上の"
              "「ASIN・FNSKU・管理番号をタオタロウに入れる」で入れてください"})

    need, users = {}, {}
    for b, pcs in body_pcs.items():
        # 倉庫の数は個数（6足セットなら1セット6個）、付属品の数は販売単位あたり。
        # 個数のまま掛けると、y60（6足セット）で袋が6倍要ることになっていた
        ss = classify.set_size_of(b)
        units = -(-pcs // ss)
        for c, q in comps_of.get(b, []):
            need[c] = need.get(c, 0) + units * q
            users.setdefault(c, []).append(
                f"{b} {units}セット（{pcs}個）×{q}" if ss > 1 else f"{b} {pcs}個×{q}")
    for c, n in need.items():
        h = have.get(c, 0)
        if h >= n:
            continue
        cp = comps[c]
        label = f"{c}（{cp.name or cp.spec or ''}）"
        # 倉庫に着いていて、まだ選んでいない付属品の注文で埋められるか
        add, more = [], h
        for o, k, s in arrived:
            if k == "component" and s == c and o.get("oid") not in picked and more < n:
                add.append(o.get("oid"))
                more += _pieces(o, pack.get(c, 1))
        # タオタロウは、配送依頼に入れていない注文からも倉庫の残りを出して
        # 補ってくれる（a030の替えロール・y48の不織布袋が実際にそうだった）。
        # そのため数が合わなくても組めていることが多く、毎回「承知のうえで
        # 送る」を押させると、本当に危ないときまで素通りしてしまう。
        # 埋められる見込みがあるうちは止めずに「計算が合いません」と出すだけ。
        arriving = coming.get(c) or []
        text = (f"セット組みの付属品 {label} の計算が合いません：{h}/{n}個"
                f"（使う本体：{'、'.join(users[c])}）。")
        if more >= n:
            text += ("倉庫にある付属品の注文を一緒に入れれば揃います"
                     "（入れなくても、タオタロウが倉庫の残りから補うことがあります）")
            level = "warn"
        elif arriving:
            text += ("まだ届いていない注文：" + "、".join(arriving)
                     + "。届くのを待つか、タオタロウに倉庫の残りから補えるか聞いてください")
            level = "warn"
        else:
            text += "届く予定の注文もありません。発注漏れの可能性があります"
            level = "error"
        problems.append({"level": level, "add_oids": add, "text": text})

    # 行き先が決まっていない本体。付属品の必要数には数えていないので、
    # 黙って外さずに知らせる
    for b, lst in undecided.items():
        tot = sum(q for _oid, q in lst)
        cs = "・".join(c for c, _q in comps_of.get(b, []))
        problems.append({"level": "warn", "add_oids": [], "text":
            f"{b} の" + "、".join(f"注文{oid} {q}個" for oid, q in lst)
            + f"（計{tot}個）は、Amazonと楽天のどちらへ行くか決まっていません"
              f"（FBAの印が無い注文）。セット組みの付属品（{cs}）の必要数には"
              "数えていません。Amazonへ送るなら、タオタロウでFBAの指定を"
              "入れてから計算し直してください"})

    # 付属品だけ選んで、使う本体が入っていない
    for c, h in have.items():
        if c in need:
            continue
        parents = [b for b, lst in comps_of.items() if any(x[0] == c for x in lst)]
        problems.append({"level": "warn", "add_oids": [], "text":
            f"付属品 {c} が{h}個入っていますが、使う本体（{'・'.join(parents) or '不明'}）が入っていません。"
            "本体を先に送った分の追加なら、そのままで構いません"})

    return {"kinds": kinds, "problems": problems}


def set_check(db, pages: int = 5) -> list:
    """倉庫にある本体に対して、セット組みの付属品が揃っているかを見る。

    本体と付属品は別の注文で発注するので、届く日がずれる。
    タオタロウの配送依頼は、付属品が入っていなくても通ってしまう
    （a017_1 のフックが遅れて、本体だけ送りそうになった）。
    配送依頼をかける前に、足りないものと、まだ届いていない注文を出す。

    付属品の注文は管理番号で見分ける。管理番号が違う・空の古い注文もあるので、
    付属品の仕入先ページと仕様の文字でも当てる。
    """
    prods, comps, comps_of, as_component = set_tables(db)
    if not comps_of:
        return []
    pack = pack_sizes(db)   # 届いた付属品の数量を「個」に直すための入数
    # Amazonと楽天で同じ管理番号を使っている商品。FBAの印が無い注文は
    # どちらへ行くか決められないので、付属品の必要数には数えない
    # （配送依頼の画面と同じ扱い。y127 の母乳パッドで起きた）
    both = {r.sku for r in db.query(RakutenProduct)
            .filter(RakutenProduct.is_active == True).all()                  # noqa: E712
            if (r.sku or "").strip() in comps_of}
    undecided = {}

    body_pcs, have, coming, wrongs = {}, {}, {}, {}
    for page in range(1, max(1, pages) + 1):
        d = _list_stock(db, page)
        for o in d.get("items") or []:
            if o.get("sid"):
                continue                       # もう便に入っている
            st = o.get("state")
            qty = int(o.get("quantity") or 0)
            if qty <= 0:
                continue
            c = as_component(o)
            if c:
                oid_sku = str(o.get("out_id") or "").strip()
                if oid_sku and oid_sku != c:
                    wrongs.setdefault(c, []).append(
                        {"oid": o.get("oid"), "out_id": oid_sku, "qty": qty})
                if st == 4:
                    have[c] = have.get(c, 0) + _pieces(o, pack.get(c, 1))
                elif st in _ON_THE_WAY:
                    coming.setdefault(c, []).append({
                        "oid": o.get("oid"), "qty": _pieces(o, pack.get(c, 1)),
                        "state": o.get("state_label") or "",
                        "out_id": str(o.get("out_id") or "").strip(),
                    })
                continue
            sku = str(o.get("out_id") or "").strip()
            if st == 4 and sku in comps_of:
                marked = bool(str(o.get("fba") or "").strip().lower()
                              not in ("", "0", "false", "none")
                              or str(o.get("asin") or "").strip()
                              or str(o.get("fnsku") or "").strip())
                if sku in both and not marked:
                    undecided[sku] = undecided.get(sku, 0) + qty
                    continue
                body_pcs[sku] = body_pcs.get(sku, 0) + qty
        if not d.get("has_more_pages"):
            break

    # 付属品ごとに、倉庫にある本体ぶんの必要数を足し上げる
    # （a019_bag のように4つの本体が同じ付属品を使うことがある）
    need, parents = {}, {}
    for b, pcs in body_pcs.items():
        # 倉庫の数は個数、付属品の数は販売単位あたり（入数で割ってから掛ける）
        ss = max(1, int(getattr(prods.get(b), "set_size", 1) or 1))
        units = -(-pcs // ss)
        for c, q in comps_of.get(b, []):
            need[c] = need.get(c, 0) + units * q
            parents.setdefault(c, []).append({"sku": b, "pieces": units, "per": q})

    out = []
    for c, n in need.items():
        h = have.get(c, 0)
        if h >= n:
            continue
        cp = comps[c]
        wrong = wrongs.get(c, [])
        out.append({
            "component": c, "name": cp.name or "", "spec": cp.spec or "",
            "need": n, "have": h, "short": n - h,
            "parents": parents.get(c, []),
            "coming": coming.get(c, []),
            # 行き先が決まっていない本体（FBAの印が無く、楽天にも同じ番号がある）
            "undecided": {b: n for b, n in undecided.items()
                          if any(x[0] == c for x in comps_of.get(b, []))},
            # 管理番号が付属品のSKUと違う注文。取り込みや照合で迷子になるので知らせる
            "wrong_out_id": wrong,
        })
    return out


def rakuten_need(db, skus: set, lt_sea: int) -> dict:
    """楽天でも売っている商品の、取り置きが要る数。

    同じSKUで両方に出しているので、中国の在庫は1つの山になる。
    先に楽天ぶんを取り置かないと、楽天の在庫が切れる。
    次の船便が届くまで持たせる数だけ残す。
    """
    out = {}
    rows = (db.query(RakutenProduct)
            .filter(RakutenProduct.sku.in_(list(skus)))
            .filter(RakutenProduct.is_active == True).all())
    for r in rows:
        if r.is_promo or r.is_material:
            continue
        # 楽天の販売数は63日ぶん（APIの上限）。在庫切れの日は除いて日販にする
        days = max(1, 63 - int(r.stockout_days_90 or 0))
        daily = float(r.sales_90 or 0) / days
        have = int(r.stock or 0) + int(r.inbound or 0) + int(r.standard_stock or 0)
        need = max(0, round(daily * lt_sea) - have)
        out[r.sku] = {"daily": round(daily, 2), "stock": have,
                      "days": int(have / daily) if daily > 0 else None,
                      "reserve": need}
    return out


def siblings_of(db, skus: set) -> dict:
    """同じ仕入れ品から作る、別の売り方のSKUを探す。{倉庫のSKU: [兄弟SKU, ...]}

    歯ブラシスタンドは「スタンドのみ（a021_stand）」と「チューブ絞り
    セット（a021_stand_tube_squeezer）」の2通りで売っている。本体は
    同じ物なので、倉庫の在庫はどちらにも回せる。ところが画面には
    倉庫在庫を持っている側しか出ず、もう一方のFBA在庫が見えないので、
    どちらに回すか決められなかった。

    同じ仕入れページ・同じ仕様で、付属品ではなく、出品しているもの
    （ASINがある）を兄弟とする。仕様が違うチューブ絞り本体
    （a021_squeezer）は兄弟に入らない。
    """
    from app.services.accessories import _offer

    rows = [p for p in db.query(Product).filter(Product.is_active == True).all()
            if not p.is_component and (p.buy_url or "").strip()
            and (p.asin or "").strip()]
    by_key: dict = {}
    for p in rows:
        by_key.setdefault((_offer(p.buy_url), _norm(p.spec)), []).append(p.sku)
    out = {}
    for sku in skus:
        me = next((p for p in rows if p.sku == sku), None)
        if me is None:
            continue
        mates = [x for x in by_key.get((_offer(me.buy_url), _norm(me.spec)), [])
                 if x != sku]
        if mates:
            out[sku] = sorted(mates)
    return out


def split(stock: dict, plan_items: list, lt_sea: int, lt_air: int,
          target_days: int, rakuten: Optional[dict] = None,
          siblings: Optional[dict] = None) -> list:
    """倉庫の在庫を航空便・船便・倉庫に振り分ける。

    stock: warehouse_stock() の戻り値
    plan_items: 納品プランの計算結果（日販・FBA在庫を持っている）
    rakuten: 楽天でも売っている商品の取り置き数
    siblings: 同じ本体を使う別の売り方のSKU（siblings_of の戻り値）
    """
    by_sku = {it["sku"]: it for it in plan_items}
    siblings = siblings or {}

    def _mate(msku: str) -> dict:
        """兄弟1件を、本体の行と同じ形で返す。倉庫の在庫は本体の行で
        振り分けるので、こちらには便の数を入れない（同じ山を2回数えない）。"""
        m = by_sku.get(msku) or {}
        md = float(m.get("daily") or 0) * float(m.get("growth") or 1)
        mf = int(m.get("fba_available") or 0)
        mi = int(m.get("fba_inbound") or 0) + int(m.get("fba_processing") or 0)
        return {
            "sku": msku,
            "name": m.get("name") or "",
            "daily": round(md, 2),
            "fba_available": mf,
            "fba_inbound": int(m.get("fba_inbound") or 0),
            "fba_days": int((mf + mi) / md) if md > 0 else None,
        }
    rakuten = rakuten or {}
    out = []
    for sku, s in stock.items():
        it = by_sku.get(sku) or {}
        daily = float(it.get("daily") or 0) * float(it.get("growth") or 1)
        fba = int(it.get("fba_available") or 0)
        # 「もうFBA側にある分」は3つに分かれる。あと何個送るかの計算では
        # まとめて数えるが、画面には分けて出す（作業中を輸送中と書いていて、
        # 日本へ向かっている途中だと読み違えた）
        coming = int(it.get("fba_inbound") or 0)          # 納品中（下の3つの合計）
        in_work = int(it.get("fba_inbound_working") or 0)    # まだ出していない
        in_ship = int(it.get("fba_inbound_shipped") or 0)    # 発送済み＝本当の輸送中
        in_recv = int(it.get("fba_inbound_receiving") or 0)  # FCに着いて受領処理中
        proc = int(it.get("fba_processing") or 0)         # FC内で作業中
        trans = int(it.get("fba_transshipment") or 0)     # FC間を移動中
        inbound = coming + proc
        have = fba + inbound
        china_all = int(s["pieces"])

        # 楽天でも売っている商品は、先に楽天ぶんを取り置く。
        # 残りをAmazonに振り分ける（同じSKU＝同じ商品のため）
        rk = rakuten.get(sku)
        reserve = min(int(rk["reserve"]) if rk else 0, china_all)
        china = china_all - reserve

        if daily <= 0:
            # 売れ行きが無い。新商品は初回を送りたいので全部船便、
            # 既に在庫がある商品は送らない（寝かせても仕方がない）
            air = 0
            sea = china if have == 0 else 0
        else:
            # 船便が届く日までに売れる数に足りない分を空輸する
            air = max(0, round(daily * lt_sea) - have)
            air = min(air, china)
            # 目標日数に足りない残りを船便で
            need = max(0, round(daily * target_days) - have - air)
            sea = min(need, china - air)

        keep = china - air - sea
        left = (FREE_DAYS - s["oldest_days"]) if s["oldest_days"] is not None else None
        out.append({
            "sku": sku,
            "name": s["name"],
            "set_size": s["set_size"],
            "china_pieces": china_all,
            "rakuten_reserve": reserve,
            "rakuten_daily": rk["daily"] if rk else None,
            "rakuten_stock": rk["stock"] if rk else None,
            "rakuten_days": rk["days"] if rk else None,
            "amazon_pool": china,
            "daily": round(daily, 2),
            "fba_available": fba,
            "fba_inbound": coming,
            "fba_inbound_working": in_work,
            "fba_inbound_shipped": in_ship,
            "fba_inbound_receiving": in_recv,
            "fba_processing": proc,
            "fba_transshipment": trans,
            "fba_days": int(have / daily) if daily > 0 else None,
            "air_pieces": air,
            "sea_pieces": sea,
            "keep_pieces": keep,
            "oldest_days": s["oldest_days"],
            "free_days_left": left,
            # 無料保管が切れそうなのに倉庫へ残す。放っておくと保管料になる
            "warn_storage": bool(keep > 0 and left is not None and left <= WARN_DAYS),
            # 同じ本体を使う別の売り方。この倉庫在庫はどちらにも回せる
            "siblings": [_mate(x) for x in siblings.get(sku, [])],
        })
    out.sort(key=lambda x: (x["free_days_left"] is None,
                            x["free_days_left"] if x["free_days_left"] is not None else 0))
    return out
