"""新商品が全色そろってFBAに届いたら「Vineに出す」をやることへ立てる。

Vineの登録はAmazonのAPIでは出せない（セラーセントラルの画面にしかない）。
勝手にやってほしくもない仕事なので、こちらは「忘れないようにする」だけに
する。立てるのは秘書のやること1件で、やるかどうかは人が決める。

商品（親ASIN）ごとに1件
    Vineの登録は親の単位で、子のバリエーションはAmazonが勝手に全部
    選ぶ。色ごとに言われても1回しか登録しないので、まとめて1件にする。

全バリエーションに在庫が入ってから
    色が欠けたままでも登録はできるが、欠けた色のぶんは動かないので
    ふつうは揃うのを待つ。早く言っても、やることが開いたまま何日も
    残るだけになる。だから「全部そろった日」に1件だけ立てる。

いつ消えるか
    拡張機能がセラーセントラルのVineの一覧を毎日送ってくる。そこに
    ASINが現れたら「出した」と分かるので、やることを済みにして印を付ける。
    画面で手で済みにしても、印が付いてもう出てこない。

もう売れている商品には立てない
    Vineはレビューをもらうための仕組みなので、売れ始めた商品に今さら
    出すものではない。初めて動かすときに、販売実績のある商品はまとめて
    「判断済み」にしてしまう。
"""
import logging
import re
from datetime import datetime, timedelta, timezone

from app.models.product import Product

logger = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))

# やることの期限。そろってから何日のうちに決めるか
DUE_DAYS = 3


def _now():
    return datetime.now(JST).replace(tzinfo=None)


def _vined_asins(db) -> set:
    """もうVineに出したASIN（親のことが多い）。

    Vineの一覧（拡張が毎日送ってくる）が本筋。まだ一度も送られていない
    ときのために、Vineで出荷された記録（AdsLaunch）も足しておく。
    """
    from app.models.ads_auto import AdsLaunch, VineEnrollment
    out = {a for (a,) in db.query(VineEnrollment.asin).all() if a}
    out |= {a for (a,) in db.query(AdsLaunch.asin).all() if a}
    return out


# これだけ売れていれば、もう立ち上がった商品とみなす。
# 「1個でも売れたら」にすると、色違いがたまたま1つ売れただけの
# 新商品まで対象から外れてしまう（帽子収納がそうだった）
SOLD_ENOUGH = 10


def _sold_skus(db) -> set:
    """もう立ち上がっているSKU。Vineは今さら要らない。"""
    from sqlalchemy import func
    from app.models.daily_sales import DailySales
    rows = (db.query(DailySales.sku, func.sum(DailySales.units))
            .group_by(DailySales.sku).all())
    return {s for s, n in rows if s and (n or 0) >= SOLD_ENOUGH}


def _short(name: str, sku: str = "") -> str:
    """やることの題に出す、短い呼び名。

    Amazonの商品名は検索に出すためのキーワード並びなので、そのまま
    題にすると一覧が読めなくなる。頭の【売り文句】を落として先頭だけ取る。
    """
    t = re.sub(r"^[【\[][^】\]]*[】\]]\s*", "", (name or "").strip())
    t = " ".join(t.split()[:3])
    return (t or sku or "")[:30]


def _parents(asins: list) -> dict:
    """子ASIN → 親ASIN。取れなかったものは自分自身を親とする。"""
    from app.services.amazon_api import fetch_catalog_info, fetch_catalog_one
    out = {}
    try:
        cat = fetch_catalog_info(asins) or {}
    except Exception as e:
        logger.warning(f"[vine_watch] カタログが引けません: {e}")
        cat = {}
    for a in asins:
        pa = (cat.get(a) or {}).get("parent_asin")
        if not pa and a not in cat:
            # 覚えてある分に入っていなければ、その1件だけ引き直す
            try:
                pa = (fetch_catalog_one(a) or {}).get("parent_asin")
            except Exception:
                pa = None
        out[a] = pa or a
    return out


def _avail(inv_by_sku: dict, inv: dict, p: Product) -> int:
    v = inv_by_sku.get(p.sku) or inv.get(p.fnsku or "") or {}
    return int(v.get("available") or 0)


def _mark(db, members: list, why: str):
    now = _now()
    for m in members:
        if m.vine_done_at is None:
            m.vine_done_at = now
    logger.info(f"[vine_watch] {[m.sku for m in members]}: {why}")


def daily_tick(db) -> dict:
    """1時間に1回。やることが増えたときだけ記録に残す。"""
    from app.models.secretary import SecretaryRun

    now = _now()
    alive = (db.query(Product)
             .filter(Product.is_active == True,          # noqa: E712
                     Product.is_component != True,       # noqa: E712
                     Product.is_material != True)        # noqa: E712
             .all())
    alive = [p for p in alive if (p.asin or "").strip()]
    if not alive:
        return {"skipped": "みるものがありません"}

    # 判断がまだの商品が1つも無ければ、重い問い合わせはしない
    if all(p.vine_done_at is not None for p in alive):
        return {"skipped": "ぜんぶ判断済みです"}

    parent_of = _parents([p.asin for p in alive])
    groups: dict = {}
    for p in alive:
        groups.setdefault(parent_of[p.asin], []).append(p)

    vined = _vined_asins(db)
    sold = _sold_skus(db)

    try:
        from app.services.amazon_api import fetch_inventory
        inv = fetch_inventory()
    except Exception as e:
        logger.warning(f"[vine_watch] FBA在庫が取れませんでした: {e}")
        return {"error": str(e)}
    inv_by_sku = {v["sku"]: v for v in inv.values() if v.get("sku")}

    # 子のASINで立てたやることが残っていれば片づける。
    # 最初は色ごとに1件立てていたが、Vineの登録は親の単位なので
    # 同じ商品が色の数だけ並んでしまっていた
    for r in db.query(SecretaryRun).filter(SecretaryRun.source == "vine",
                                           SecretaryRun.status == "open").all():
        a = (r.source_key or "").split(":", 1)[-1]
        if a and a in parent_of and parent_of[a] != a:
            db.delete(r)
    db.flush()

    runs = {r.source_key: r for r in db.query(SecretaryRun)
            .filter(SecretaryRun.source == "vine").all() if r.source_key}

    opened, waiting = 0, []
    for parent, members in groups.items():
        if all(m.vine_done_at is not None for m in members):
            continue
        # どれか1つでもVineに出ていれば、その商品はもう済み
        if parent in vined or any(m.asin in vined for m in members):
            _mark(db, members, "もうVineに出ている")
            continue
        # どれか1色でも売れていれば、いまさらVineは要らない
        if any(m.sku in sold for m in members):
            _mark(db, members, "もう売れているのでVineは要らない")
            continue

        key = f"vine:{parent}"
        r = runs.get(key)
        if r is not None:
            # 画面で「済み」にしてあれば、出さないと決めたということ
            if r.status != "open":
                _mark(db, members, "やることを済みにしてあった")
            continue

        stock = {m.sku: _avail(inv_by_sku, inv, m) for m in members}
        ready = [s for s, n in stock.items() if n > 0]
        if len(ready) < len(members):
            waiting.append({"parent": parent,
                            "name": _short(members[0].name, members[0].sku),
                            "ready": len(ready), "of": len(members),
                            "missing": [s for s, n in stock.items() if n <= 0]})
            continue

        db.add(SecretaryRun(
            title=f"Vineに出すか決める：{_short(members[0].name, members[0].sku)}",
            area="resale",
            period=now.strftime("%Y-%m"),
            due_date=(now + timedelta(days=DUE_DAYS)).date(),
            lead_days=0,
            status="open",
            source="vine",
            source_key=key,
            ref_url="https://sellercentral.amazon.co.jp/vine",
            checklist="\n".join([
                f"親ASIN {parent}（{len(members)}バリエーション）",
                "全バリエーション入荷済み："
                + " / ".join(f"{s} {n}個" for s, n in sorted(stock.items())),
                "セラーセントラルの広告 → Vine を開く",
                "この商品を探して、出す数を決めて登録する",
                "出さないと決めたら、このやることを「済み」にする",
            ]),
        ))
        runs[key] = None
        opened += 1

    # Vineに出たものは、立ててあるやることを済みにする
    closed = 0
    for r in db.query(SecretaryRun).filter(SecretaryRun.source == "vine",
                                           SecretaryRun.status == "open").all():
        asin = (r.source_key or "").split(":", 1)[-1]
        if asin and asin in vined:
            r.status = "done"
            r.done_at = now
            r.done_note = "Vineの一覧に出たので済みにしました"
            closed += 1

    db.commit()
    return {"opened": opened, "closed": closed,
            "groups": len(groups), "waiting": waiting}
