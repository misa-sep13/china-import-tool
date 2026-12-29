"""❷商品マスタ登録を、条件がそろっていれば人の確認なしで済ませる。

前は対応表（仕入URL・単価・入数）を人が見てから押していた。推測で埋めた
まま登録すると、違うものを違う数だけ発注するため。人が見ていた点を
1688の今のページと突き合わせて確かめ、1つでも欠けたら登録せずに知らせる。

  ・仕入URLが1つに決まっている
  ・全部の子と付属品の中国語名が、1688の選択肢に当たる（発注と同じ当て方）
  ・単価が今のページの値段から離れていない（URLを入れ替えたのに前の店の
    単価が残っていると、原価が違ったまま登録される）
  ・売価・原価・入数が入っている

止まったものは覚えておき、10分おきに見直す（retry）。直れば自動で登録する。
自動で登録するのは「読んだので進める」を押した商品だけ。
"""
import logging

from sqlalchemy.orm import Session

from app.models.amazon_listing import AmazonListing, AmazonListingChild
from app.models.product import Product

logger = logging.getLogger(__name__)

WAIT_KEY = "auto_master_waiting"      # {登録ID: [止まった理由]}
# 付属品のSKUは登録のときに自動で付くので、この知らせでは止めない
_FINE = ("登録のときに自動で付けます",)


def skus_in_master(db: Session, listing_id: int) -> tuple:
    """(子のSKU, そのうち商品マスタにあるもの)"""
    skus = [(c.sku or "").strip() for c in
            db.query(AmazonListingChild)
            .filter(AmazonListingChild.listing_id == listing_id).all()]
    skus = [s for s in skus if s]
    have = {p.sku for p in db.query(Product)
            .filter(Product.sku.in_(skus)).all() if p.is_active} if skus else set()
    return skus, [s for s in skus if s in have]


def _price_ok(price, sku: dict, page: dict) -> bool:
    from app.services import qty_shop
    vals = [p for _, p in qty_shop.tiers(page.get("price_range"))]
    try:
        vals.append(float(sku.get("price")))
    except (TypeError, ValueError):
        pass
    if not vals:
        return True              # ページに値段が無ければ比べられない
    return min(vals) * 0.8 <= float(price) <= max(vals) * 1.2


def problems(p: dict, src: dict) -> list:
    """対応表の中身を確かめ、登録してはいけない理由を挙げる。"""
    from app.services import set_mix, taotaro
    out = [w for w in p.get("warnings") or [] if not any(f in w for f in _FINE)]
    rows = p.get("rows") or []
    if not rows:
        return out or ["登録するSKUがありません"]
    pages = {}
    used = {}                  # 1688の選択肢 → それに当たった子

    def page(u):
        if u not in pages:
            try:
                pages[u] = taotaro.goods_detail(u)
            except Exception as e:
                logger.warning(f"[auto-master] 1688を読めません {u}: {e}")
                pages[u] = None
        return pages[u]

    why = {}                   # 理由 → それが起きた子

    def bad(who, text):
        why.setdefault(text, []).append(who)

    for r in rows:
        who = r.get("color") or r["sku"]
        if r.get("deleted"):
            bad(who, f"（{r['sku']}）前に消した商品です。作り直してよいか見てください")
        url = (r.get("buy_url") or "").strip()
        if not url:
            bad(who, f"仕入URLがありません")
            continue
        if not r.get("selling_price"):
            bad(who, f"売価がありません")
        if not r.get("cost_jpy"):
            bad(who, f"原価が出ていません（サイズ・重さ・1688単価のどれかが空です）")
        # 中国語名が空だと、色の日本語名から近い選択肢に当ててしまう
        # （ブラウン → 深棕色＝ダークブラウン）。自動のときは推測で当てない
        cn = ((r.get("spec") if r.get("mix") else "")
              or (src.get("cn_names") or {}).get(r.get("color") or "")
              or src.get("cn_name") or "").strip()
        if not r.get("mix") and (not cn or (src.get("kid_mix") or {}).get(r.get("color") or "")
                                 or (set_mix.is_mix(who) and not (src.get("cn_names") or {})
                                     .get(r.get("color") or ""))):
            bad(who, "何を買うか（1688のどれを何個か）が決められません。"
                     "「商品マスタ登録＆Amazon出品」の「1セットの中身」で、空いている行を選んでください")
            continue
        d = page(url)
        if not d:
            bad(who, f"1688のページが読めませんでした")
            continue
        hit = taotaro.match_sku(d.get("skus") or [], r.get("color") or "",
                                r.get("size") or "", r.get("spec") or "")
        if not hit:
            bad(who, f"中国語名「{r.get('spec') or 'なし'}」が1688の選択肢に当たりません")
            continue
        same = used.setdefault((url, hit.get("sku_id")), (who, cn))
        if same[1] != cn:
            out.append(f"「{same[0]}」と「{who}」が、1688の同じ選択肢（{hit.get('label')}）に当たっています")
        if not r.get("price"):
            bad(who, f"1688単価がありません")
        elif not _price_ok(r["price"], hit, d):
            bad(who, f"単価 {r['price']}元が、今の1688の値段"
                       f"（{hit.get('price')}元）と離れています。表の1688単価を直してください")
    out += ["・".join(v) + "：" + k for k, v in why.items()]
    for c in p.get("components") or []:
        who = c.get("name") or c.get("supplier_spec") or "名前なし"
        d = page(c["buy_url"]) if c.get("buy_url") else None
        if not d or not taotaro.match_sku(d.get("skus") or [], "", "",
                                          c.get("supplier_spec") or ""):
            out.append(f"付属品「{who}」が1688の選択肢に当たりません")
    return list(dict.fromkeys(out))


def _notify(db: Session, row: AmazonListing, title: str, lines: list) -> None:
    from app.api.routes.product_plans import _sheet
    from app.services import croco_notice, line_links, plan_builder, secretary_line
    try:
        if secretary_line.is_configured():
            # 決めたばかりのSKUは、まだシートに入っていないことがある
            r = dict(plan_builder.research_of(_sheet(db), row.research_id) or {})
            r["parentSku"] = row.parent_sku or r.get("parentSku") or ""
            secretary_line.push(title + "\n" + croco_notice.label(
                r, row.research_title or "") + "\n" + "\n".join(lines)
                + "\n\n▼この商品を開く\n" + line_links.research(row.research_id, line_links.REG))
    except Exception as e:
        logger.warning(f"[auto-master] LINEに送れません: {e}")


def run(db: Session, listing_id: int) -> dict:
    """1件を登録する。{state: done|already|stopped, reasons, skus}"""
    from app.api.routes import amazon_listings as al
    from app.services.reconcile_watch import _get, _set
    row = db.get(AmazonListing, listing_id)
    if row is None:
        return {"state": "stopped", "reasons": ["登録の中身が見つかりません"], "skus": []}
    waiting = _get(db, WAIT_KEY, {}) or {}
    before = waiting.get(str(listing_id))

    def keep(reasons):
        cur = _get(db, WAIT_KEY, {}) or {}
        if reasons is None:
            cur.pop(str(listing_id), None)
        else:
            cur[str(listing_id)] = reasons
        _set(db, WAIT_KEY, cur)

    skus, have = skus_in_master(db, listing_id)
    if skus and len(have) == len(skus):
        if before is not None:
            keep(None)
        return {"state": "already", "reasons": [], "skus": have}

    src = al._src_of(db, row.research_id)
    p = al._master_rows(db, row, src) if src else None
    reasons = problems(p, src) if p else ["元のリサーチがシートにありません"]
    if reasons:
        keep(reasons)
        if before != reasons:       # 同じ理由で10分おきに鳴らさない
            _notify(db, row, "⚠️ 商品マスタの登録が止まりました",
                    ["・" + x for x in reasons]
                    + ["直すと10分以内に自動で登録します。"])
        return {"state": "stopped", "reasons": reasons, "skus": have}

    keys = set(al.MasterRowIn.model_fields)
    body = al.ToMasterIn(
        rows=[al.MasterRowIn(**{k: v for k, v in r.items()
                                if k in keys and v is not None})
              for r in p["rows"]],
        components=p.get("components") or [])
    res = al.to_master(listing_id, body, db)
    keep(None)
    from app.services import auto_attrs
    auto_attrs.queue(db, listing_id)    # 続けて、Amazonの必須項目を裏で確かめる
    made = (res.get("created") or []) + (res.get("updated") or [])
    if before is not None:          # 止まっていたものが済んだときだけ知らせる
        _notify(db, row, "✅ 商品マスタに登録しました", ["、".join(made)]
                + [f"・{r['color']}の中身：{r['mix']}" for r in p["rows"] if r.get("mix")])
    return {"state": "done", "reasons": [], "skus": made}


def waiting_reasons(db: Session, listing_id: int) -> list:
    from app.services.reconcile_watch import _get
    return (_get(db, WAIT_KEY, {}) or {}).get(str(listing_id)) or []


def retry(db: Session) -> int:
    """止まっているものを見直す。登録できた件数を返す。"""
    from app.services.reconcile_watch import _get
    n = 0
    for k in list((_get(db, WAIT_KEY, {}) or {}).keys()):
        try:
            n += run(db, int(k))["state"] == "done"
        except Exception as e:
            db.rollback()
            logger.warning(f"[auto-master] {k} の見直しで失敗: {e}")
    return n


def carry_notes(db: Session, row: AmazonListing, old: dict) -> None:
    """登録のあとに直した指示を、商品マスタにも入れる。

    ❷が自動で済むと、発注時・納品時の指示や検品オプションを書くのが
    登録のあとになる。マスタ側が空か、直す前と同じ値のときだけ入れ替える
    （商品マスタで手直しした内容は消さない）。
    """
    from app.services import taotaro
    import json

    def inspect(v):
        try:
            return json.dumps(taotaro.inspect_options(json.loads(v)),
                              ensure_ascii=False) if (v or "").strip() else ""
        except (ValueError, TypeError):
            return ""

    skus, have = skus_in_master(db, row.id)
    if not have:
        return
    pairs = [("note", (old.get("master_note") or "").strip(), (row.master_note or "").strip()),
             ("delivery_note", (old.get("delivery_note") or "").strip(),
              (row.delivery_note or "").strip()),
             ("taotaro_inspect", inspect(old.get("taotaro_inspect")),
              inspect(row.taotaro_inspect))]
    for p in db.query(Product).filter(Product.sku.in_(have)).all():
        for f, was, now in pairs:
            if was != now and (getattr(p, f, None) or "").strip() in ("", was):
                setattr(p, f, now or None)
