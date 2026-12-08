"""tool4seller の「コストセンター」へ、ツールの原価を入れる。

tool4seller の利益分析は、コストセンターの仕入れ単価・物流単価が
0円のままだと粗利がまるごと売上になってしまう。これまでは
商品マスタから Excel（/products/export/t4s-cost）を落として
手で入れていたが、原価は便が届くたびに変わるので追いつかない。

入れ方は Excel と同じ：
- 仕入れ単価 ＝ ツールの原価（cost_jpy：送料・輸入税込みの1個あたり）
- 物流単価   ＝ 0（原価に送料まで入っているので、ここに入れると二重になる）

tool4seller の「デフォルトコスト」に入る。過去の期間に別のコストを
入れていない限り、過去の売上の粗利もこの値で計算し直される。

違うものだけ送るので、何度流しても同じ値は送らない。
"""
from typing import Dict, List

from sqlalchemy.orm import Session

from app.models.product import Product
from app.models.settings import OrderSettings
from app.services import tool4seller as t4s


def _t4s_children() -> List[dict]:
    """tool4seller に載っている子SKUを全部読む（出品中以外も）。"""
    out, page = [], 1
    while True:
        r = t4s._call_t4s(
            f"/commodity/search/child?pageSize=100&currentPage={page}&isCost=true",
            method="GET")
        if r.get("status") != 1:
            raise Exception(f"tool4seller の商品一覧を読めません：{r.get('message') or r}")
        c = r.get("content") or {}
        out += c.get("result") or []
        if page >= (c.get("totalPage") or 1):
            return out
        page += 1


def _our_costs(db: Session) -> Dict[str, int]:
    rows = db.query(Product).filter(Product.is_active == True).all()  # noqa: E712
    out = {}
    for p in rows:
        if not p.sku or getattr(p, "is_component", False) or getattr(p, "is_material", False):
            continue
        if p.cost_jpy and p.cost_jpy > 0:
            out[p.sku.strip()] = int(round(p.cost_jpy))
    return out


def plan(db: Session) -> dict:
    """送るものを数える（まだ送らない）。"""
    ours = _our_costs(db)
    theirs = _t4s_children()
    by_sku = {(x.get("sku") or "").strip(): x for x in theirs if x.get("sku")}
    # 店舗を取り違えていないかの見張り。ツールのSKUがほとんど
    # 見つからないなら、別の店舗（旧アカウントなど）を読んでいる
    hit = [s for s in ours if s in by_sku]
    if ours and len(hit) < max(1, len(ours) // 5):
        raise Exception(
            f"tool4seller の店舗にツールのSKUがほとんどありません"
            f"（{len(hit)}/{len(ours)}件。読んだ店舗={t4s._token_cache.get('shop_id')}・"
            f"載っているSKU {len(by_sku)}件：{'・'.join(list(by_sku)[:5])}）。店舗の指定を確かめてください")
    changes = []
    for sku in hit:
        x = by_sku[sku]
        now_p = int(round(float(x.get("purchasePrice") or 0)))
        now_l = int(round(float(x.get("logisticsExpenses") or 0)))
        want = ours[sku]
        if now_p != want or now_l != 0:
            changes.append({"sku": sku, "asin": x.get("asin"), "title": (x.get("title") or "")[:40],
                            "before_purchase": now_p, "before_logistics": now_l, "after": want})
    no_cost = sorted(s for s in by_sku if s not in ours)
    return {"changes": changes, "matched": len(hit), "t4s_total": len(by_sku),
            "not_in_t4s": sorted(s for s in ours if s not in by_sku),
            "no_cost_in_tool": no_cost}


def push(changes: List[dict]) -> int:
    """違うものを送る。tool4seller の画面の「デフォルトコスト」の保存と同じ形。"""
    if not changes:
        return 0
    t4s._login()
    if t4s._token_cache.get("shop_id") != t4s.AQUALIORA_SHOP_ID:
        raise Exception(f"書き込み先が Aqualiora の店舗ではありません（{t4s._token_cache.get('shop_id')}）")
    body = [{
        "sku": c["sku"],
        "purchasePrice": c["after"],
        "logisticsExpenses": 0,
        "currencyCode": "JPY",
        "exchangeRate": 0,
        "originalPurchase": f"{c['after']:.4f}",
        "originalLogistics": "0.0000",
    } for c in changes]
    sent = 0
    for i in range(0, len(body), 50):
        r = t4s._call_t4s("/cost/save/list?remark=%E8%BC%B8%E5%85%A5%E7%AE%A1%E7%90%86%E3%83%84%E3%83%BC%E3%83%AB",
                          body[i:i + 50])
        if r.get("status") != 1:
            raise Exception(f"tool4seller に原価を保存できません：{r.get('message') or r}")
        sent += len(body[i:i + 50])
    return sent


def tick(db: Session) -> dict:
    st = db.query(OrderSettings).first()
    if st is not None and not getattr(st, "auto_t4s_cost", True):
        return {"skipped": True, "reason": "スイッチが切れています"}
    from app.core.config import settings
    if not settings.TOOL4SELLER_EMAIL or not settings.TOOL4SELLER_PASSWORD:
        return {"skipped": True, "reason": "TOOL4SELLER_EMAIL / TOOL4SELLER_PASSWORD が未設定です"}
    p = plan(db)
    p["sent"] = push(p["changes"])
    return p
