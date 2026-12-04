"""新商品がFBAに届いたら「Vineに出す」をやることへ立てる。

Vineの登録はAmazonのAPIでは出せない（セラーセントラルの画面にしかない）。
勝手にやってほしくもない仕事なので、こちらは「忘れないようにする」だけに
する。立てるのは秘書のやること1件で、やるかどうかは人が決める。

いつ立てるか
    その商品のFBA在庫が初めて入ったとき。Vineは在庫が無いと出せないので、
    届く前に言っても何もできない。

いつ消えるか
    拡張機能がセラーセントラルのVineの一覧を毎日送ってくる。そこにASINが
    現れたら「出した」と分かるので、やることを済みにして印を付ける。
    画面で手で済みにしても、印が付いてもう出てこない。

もう売れている商品には立てない
    Vineはレビューをもらうための仕組みなので、売れ始めた商品に今さら
    出すものではない。初めて動かすときに、販売実績のある商品はまとめて
    「判断済み」にしてしまう。
"""
import logging
from datetime import datetime, timedelta, timezone

from app.models.product import Product

logger = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))

# やることの期限。届いてから何日のうちに決めるか
DUE_DAYS = 3


def _now():
    return datetime.now(JST).replace(tzinfo=None)


def _vined_asins(db) -> set:
    """もうVineに出したASIN。

    Vineの一覧（拡張が毎日送ってくる）が本筋。まだ一度も送られていない
    ときのために、Vineで出荷された記録（AdsLaunch）も足しておく。
    """
    from app.models.ads_auto import AdsLaunch, VineEnrollment
    out = {a for (a,) in db.query(VineEnrollment.asin).all() if a}
    out |= {a for (a,) in db.query(AdsLaunch.asin).all() if a}
    return out


def _sold_skus(db) -> set:
    """一度でも売れたことのあるSKU。"""
    from app.models.daily_sales import DailySales
    return {s for (s,) in db.query(DailySales.sku)
            .filter(DailySales.units > 0).distinct().all() if s}


def _run_key(asin: str) -> str:
    return f"vine:{asin}"


def _short(p: Product) -> str:
    """やることの題に出す、短い呼び名。

    Amazonの商品名は検索に出すためのキーワード並びなので、そのまま
    題にすると一覧が読めなくなる。頭の【売り文句】を落として先頭だけ取る。
    """
    import re
    t = re.sub(r"^[【\[][^】\]]*[】\]]\s*", "",
               (p.name or "").strip())
    t = " ".join(t.split()[:3])
    return (t or p.sku or "")[:30]


def _close_done(db, vined: set) -> int:
    """Vineに出たものの、立ててあるやることを済みにする。"""
    from app.models.secretary import SecretaryRun
    now = _now()
    n = 0
    rows = (db.query(SecretaryRun)
            .filter(SecretaryRun.source == "vine",
                    SecretaryRun.status == "open").all())
    for r in rows:
        asin = (r.source_key or "").split(":", 1)[-1]
        if asin and asin in vined:
            r.status = "done"
            r.done_at = now
            r.done_note = "Vineの一覧に出たので済みにしました"
            n += 1
    return n


def _mark(db, p: Product, note: str = ""):
    p.vine_done_at = _now()
    if note:
        logger.info(f"[vine_watch] {p.sku}: {note}")


def daily_tick(db) -> dict:
    """1日1回。戻り値は画面には出さず、記録に残すだけ。"""
    from app.models.secretary import SecretaryRun

    vined = _vined_asins(db)
    now = _now()

    # まだ判断していない商品だけを見る
    todo = (db.query(Product)
            .filter(Product.is_active == True,          # noqa: E712
                    Product.is_component != True,       # noqa: E712
                    Product.is_material != True,        # noqa: E712
                    Product.vine_done_at.is_(None))
            .all())
    todo = [p for p in todo if (p.asin or "").strip()]
    if not todo:
        return {"skipped": "みるものがありません"}

    # 初めて動かすとき：もう売れている商品と、もうVineに出した商品は
    # まとめて判断済みにする。ここを飛ばすと、今ある商品ぶんの
    # やることが一度に全部立ってしまう
    sold = _sold_skus(db)
    opened = 0
    for p in todo:
        if p.asin in vined:
            _mark(db, p, "もうVineに出ている")
            continue
        if p.sku in sold:
            _mark(db, p, "もう売れているのでVineは要らない")
            continue

    # 残ったものが「まだ売れていない・Vineにも出していない」新商品。
    # FBAに在庫が入っていれば、Vineに出せる状態になっている
    rest = [p for p in todo if p.vine_done_at is None]
    if rest:
        try:
            from app.services.amazon_api import fetch_inventory
            inv = fetch_inventory()
        except Exception as e:
            db.commit()
            logger.warning(f"[vine_watch] FBA在庫が取れませんでした: {e}")
            return {"error": str(e)}

        # 在庫はFNSKUで返ってくる。SKUでも引けるようにしておく
        by_sku = {}
        for v in inv.values():
            if v.get("sku"):
                by_sku[v["sku"]] = v

        made = set()
        runs = {r.source_key: r for r in db.query(SecretaryRun)
                .filter(SecretaryRun.source == "vine").all() if r.source_key}

        for p in rest:
            v = by_sku.get(p.sku) or inv.get(p.fnsku or "") or {}
            if (v.get("available") or 0) <= 0:
                continue                      # まだ届いていない
            key = _run_key(p.asin)
            if key in made:
                continue
            r = runs.get(key)
            if r is not None:
                # 画面で「済み」にしてあれば、出さないと決めたということ。
                # 判断は終わっているので、もう見に来ない
                if r.status != "open":
                    _mark(db, p, "やることを済みにしてあった")
                continue
            db.add(SecretaryRun(
                title=f"Vineに出すか決める：{_short(p)}",
                area="resale",
                period=now.strftime("%Y-%m"),
                due_date=(now + timedelta(days=DUE_DAYS)).date(),
                lead_days=0,
                status="open",
                source="vine",
                source_key=key,
                ref_url="https://sellercentral.amazon.co.jp/vine",
                checklist="\n".join([
                    f"SKU {p.sku} / ASIN {p.asin}",
                    "セラーセントラルの広告 → Vine を開く",
                    "この商品を探して、出す数を決めて登録する",
                    "出さないと決めたら、このやることを「済み」にする",
                ]),
            ))
            made.add(key)
            opened += 1

    closed = _close_done(db, vined)
    db.commit()
    return {"opened": opened, "closed": closed, "looked": len(todo)}
