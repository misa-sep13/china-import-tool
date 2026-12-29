"""初回発注数を決めるのに要る、1688の今の条件（最低ロット・段階価格・在庫）。

質問に商品名と売価だけが載っていて、最低100個の店なのか、何個から
安くなるのかは、ゆなさんが1688を開かないと分からなかった。

見るのは、クロコが組んだ構成の本体URL（色ごとのURLがあればそれも）。
読めなくても質問は止めない（shop が空になるだけ）。
"""
import json
import logging

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


def tiers(raw) -> list:
    """段階価格を [[何個から, 単価]] にそろえる。読めない形なら空。

    形が読めないときに推測の値段を出すと、発注数の判断を誤らせる。
    """
    out = []
    for x in raw if isinstance(raw, list) else []:
        if isinstance(x, dict):
            q = next((x[k] for k in ("quantity", "min_quantity", "startQuantity",
                                     "begin_amount", "start") if x.get(k) is not None), None)
            p = x.get("price")
        elif isinstance(x, (list, tuple)) and len(x) == 2:
            q, p = x
        else:
            return []
        try:
            out.append([int(float(q)), float(p)])
        except (TypeError, ValueError):
            return []
    return sorted(out)


def _plan(db: Session, research_id: str) -> dict:
    from app.models.product_plan import ProductPlan
    r = (db.query(ProductPlan)
         .filter(ProductPlan.research_id == research_id,
                 ProductPlan.status.in_(["ready", "applied"]))
         .order_by(ProductPlan.id.desc()).first())
    try:
        d = json.loads((r.plan if r else "") or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _research(db: Session, research_id: str) -> dict:
    from app.api.routes.product_plans import _sheet
    from app.services import plan_builder
    return plan_builder.research_of(_sheet(db), research_id) or {}


def shop_of(db: Session, research_id: str, kids: list) -> dict:
    """{url, min_order, tiers, kids: {key: {price, stock, set_size}}}"""
    from app.services import plan_builder, set_mix, taotaro
    try:
        research = _research(db, research_id)
    except Exception as e:
        logger.warning(f"[qty-shop] シートを読めません: {e}")
        research = {}
    plan = _plan(db, research_id)
    urls = plan_builder.urls_of(research)
    # シートの本体URLが正（人が入れ替えていることがある）。無ければ構成のもの
    main = (research.get("mainUrl") or plan.get("main_url")
            or (urls[0] if urls else "")).strip()
    if not main:
        return {}
    pages = {}

    def page(u):
        if u not in pages:
            try:
                pages[u] = taotaro.goods_detail(u)
            except Exception as e:
                logger.warning(f"[qty-shop] 1688を読めません {u}: {e}")
                pages[u] = None
        return pages[u]

    d = page(main)
    if not d:
        return {"url": main, "error": "1688のページが読めませんでした"}
    out = {"url": main, "min_order": d.get("min_order_quantity") or 1,
           "tiers": tiers(d.get("price_range")), "kids": {}}
    cn_urls = research.get("cnUrls") or {}
    sets = research.get("kidSetSize") or {}
    cn_names = research.get("cnNames") or {}
    for k in kids or []:
        key = str(k.get("key") or "")
        cn = (k.get("cn") or cn_names.get(key) or "").strip()
        u = str(cn_urls.get(key) or "").strip() or main
        p = page(u)
        hit = taotaro.match_sku(p.get("skus") or [], "", "", cn) if (p and cn) else None
        try:
            size = max(1, int(sets.get(key) or 1))
        except (TypeError, ValueError):
            size = 1
        def skus_at(x):
            return (page(x) or {}).get("skus") or []
        mix = [] if cn or not p else set_mix.resolve(
            (research.get("kidMix") or {}).get(key), key, sets.get(key),
            set_mix.variant_of(plan, key), p.get("skus") or [], skus_at,
            colors=set_mix.same_color(plan, cn_names))
        hits = [(taotaro.match_sku(skus_at(m["url"]) if m.get("url") else p["skus"],
                                   "", "", m["cn"]), m["qty"]) for m in mix]
        if hits and all(h for h, _ in hits):
            # 組み合わせのセット。単価は1個あたりの平均、在庫はいちばん少ない色に合わせる
            n = sum(q for _, q in hits)
            prices = [h.get("price") for h, _ in hits]
            stocks = [h.get("stock") for h, _ in hits]
            hit = {"price": (round(sum(float(h["price"]) * q for h, q in hits) / n, 2)
                             if all(x is not None for x in prices) else None),
                   "stock": (min(int(h["stock"]) // q for h, q in hits) * n
                             if all(x is not None for x in stocks) else None)}
            size = n
        out["kids"][key] = {
            "price": hit.get("price") if hit else None,
            "stock": hit.get("stock") if hit else None,
            "found": bool(hit), "set_size": size, "other_shop": u != main}
    return out


def lines(shop: dict) -> list:
    """LINE・チャットワークに載せる行。"""
    if not shop or shop.get("error"):
        return [shop["error"]] if shop else []
    out = [f"最低 {shop['min_order']}個から"]
    if shop.get("tiers"):
        out.append("単価 " + "／".join(f"{q:,}個〜{p:g}元" for q, p in shop["tiers"]))
    return out
