"""Vineに出せるようになった商品を、やることへ立てる。

Vineの登録はAmazonのAPIでは出せない（セラーセントラルの画面にしかない）。
勝手にやってほしくもない仕事なので、こちらは「忘れないようにする」だけに
する。立てるのは秘書のやること1件で、やるかどうかは人が決める。

出せるかどうかはAmazonに聞く
    Vineの画面が使っている口（get-eligible-asins）を、拡張機能が毎日
    まるごと送ってくる。そこに
      ・asin        … 登録の単位。だいたい親ASIN
      ・status      … NOT_ENROLLED ならまだ出していない
      ・numAvailable… 「登録したいユニット（在庫あり）」。0 なら出せない
    が入っている。
    最初はFBA在庫から自分で見当を付けていたが、バリエーションが揃って
    いない商品や、そもそも対象外の商品まで拾ってしまった。Amazonが
    答えを持っているので、そちらをそのまま使う。

いつ立つか
    対象に出ていて、まだ出しておらず、在庫ありが1つ以上になった日。
    これは画面の「登録」ボタンが押せる状態とそのまま同じ。

いつ消えるか
    登録するとAmazonの一覧から外れる（登録済みの一覧に移る）ので、
    次の日に済みになる。画面で手で済みにすれば、もう出てこない。
"""
import logging
import re
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))

# やることの期限。出せるようになってから何日のうちに決めるか。
# 「何日前から出すか」にも同じ日数を入れる。入れないと、出せるように
# なった日ではなく期限の当日（＝3日後）に初めて画面と毎朝のLINEに出てしまい、
# 一番知らせてほしい「今まさに出せる」日に黙ったままになる
DUE_DAYS = 3


def _now():
    return datetime.now(JST).replace(tzinfo=None)


def _short(name: str, asin: str = "") -> str:
    """やることの題に出す、短い呼び名。

    商品名は検索に出すためのキーワード並びなので、そのまま題にすると
    一覧が読めなくなる。頭の【売り文句】を落として先頭だけ取る。
    """
    t = re.sub(r"^[【\[][^】\]]*[】\]]\s*", "", (name or "").strip())
    t = " ".join(t.split()[:4])
    return (t or asin or "")[:34]


def _vined_asins(db) -> set:
    """もうVineに出したASIN。"""
    from app.models.ads_auto import AdsLaunch, VineEnrollment
    out = {a for (a,) in db.query(VineEnrollment.asin).all() if a}
    out |= {a for (a,) in db.query(AdsLaunch.asin).all() if a}
    return out


# これだけ売れていれば、もう立ち上がった商品とみなしてVineは聞かない
SOLD_ENOUGH = 10


def targets(db) -> dict:
    """拡張機能に聞いてきてもらうASIN。

    こちらの商品のうち、まだ立ち上がっていないものだけ。全部聞くと
    毎日何十回も画面の口を叩くことになるし、売れている商品に今さら
    Vineは要らない。
    """
    from sqlalchemy import func
    from app.models.daily_sales import DailySales
    from app.models.product import Product

    sold = {s for s, n in db.query(DailySales.sku, func.sum(DailySales.units))
            .group_by(DailySales.sku).all() if s and (n or 0) >= SOLD_ENOUGH}
    vined = _vined_asins(db)

    out = []
    for p in (db.query(Product)
              .filter(Product.is_active == True,          # noqa: E712
                      Product.is_component != True,       # noqa: E712
                      Product.is_material != True)        # noqa: E712
              .all()):
        a = (p.asin or "").strip()
        if not a or p.sku in sold or a in vined:
            continue
        out.append(a)
    return {"asins": sorted(set(out))}


def save_variations(db, groups: list) -> dict:
    """拡張機能が聞いてきた、商品ごとのバリエーションを残す。

    groups: [[{asin, sku, name, num_available, enrolled}, ...], ...]
    """
    from app.models.ads_auto import VineVariation
    now = _now()
    seen = 0
    for g in groups or []:
        rows = [r for r in (g or []) if r and r.get("asin")]
        if not rows:
            continue
        key = min(str(r["asin"]) for r in rows)
        for r in rows:
            asin = str(r["asin"])
            row = db.get(VineVariation, asin) or VineVariation(asin=asin)
            row.group_key = key
            row.sku = (r.get("sku") or "")[:120]
            row.name = (r.get("name") or "")[:300]
            try:
                row.num_available = int(r.get("num_available") or 0)
            except (TypeError, ValueError):
                row.num_available = 0
            row.enrolled = bool(r.get("enrolled"))
            row.seen_at = now
            db.add(row)
            seen += 1
    db.commit()
    return {"saved": seen}


def daily_tick(db) -> dict:
    """1時間に1回。やることが増えたときだけ記録に残す。"""
    from app.models.ads_auto import VineVariation
    from app.models.secretary import SecretaryRun

    now = _now()
    rows = db.query(VineVariation).all()
    if not rows:
        return {"skipped": "Amazonに聞いた答えがまだありません"}

    vined = _vined_asins(db)
    runs = {r.source_key: r for r in db.query(SecretaryRun)
            .filter(SecretaryRun.source == "vine").all() if r.source_key}

    groups: dict = {}
    for r in rows:
        groups.setdefault(r.group_key or r.asin, []).append(r)

    # まとまりの名前が変わったやることは片づける。
    # 最初は色ごと・次は親ASINごとに立てていたので、作り直すたびに
    # 同じ商品が何件も並んでしまう。いま聞いた答えに無い鍵は捨てる
    live = {f"vine:{k}" for k in groups}
    for r in list(runs.values()):
        if r is not None and r.status == "open" and r.source_key not in live:
            db.delete(r)
            runs.pop(r.source_key, None)
    db.flush()

    # 出すのが遅れる形で立ててしまった分を直す（lead_days が0だと
    # 期限の当日まで出てこない）。開いているものだけ、その場で直す
    for r in runs.values():
        if r is not None and r.status == "open" and (r.lead_days or 0) < DUE_DAYS:
            r.lead_days = DUE_DAYS
        # 物販ひとまとめで立てていた分を、Amazonの仕事として付け直す
        if r is not None and r.area != "amazon":
            r.area = "amazon"

    opened, waiting = 0, []
    for key, members in groups.items():
        run_key = f"vine:{key}"
        done = (any(m.enrolled for m in members)
                or any(m.asin in vined for m in members))

        ready = [m for m in members if (m.num_available or 0) > 0]
        name = _short(members[0].name, key)
        r = runs.get(run_key)

        if done:
            # 出したあと。立ててあれば済みにする
            if r is not None and r.status == "open":
                r.status = "done"
                r.done_at = now
                r.done_note = "Vineに登録されたので済みにしました"
            continue

        if len(ready) < len(members):
            # まだ色が欠けていて登録できない。立ててあれば引っ込める
            # （出せないものを並べておいても、やることが埋まるだけ）
            if r is not None and r.status == "open":
                db.delete(r)
                runs.pop(run_key, None)
            waiting.append({"name": name, "ready": len(ready),
                            "of": len(members),
                            "missing": [m.sku or m.asin for m in members
                                        if (m.num_available or 0) <= 0]})
            continue

        if r is not None:
            # 済みにしてあるもの（出さないと決めた）は立て直さない
            continue

        db.add(SecretaryRun(
            title=f"Vineに出すか決める：{name}",
            area="amazon",
            period=now.strftime("%Y-%m"),
            due_date=(now + timedelta(days=DUE_DAYS)).date(),
            lead_days=DUE_DAYS,
            status="open",
            source="vine",
            source_key=run_key,
            ref_url=f"https://sellercentral.amazon.co.jp/vine/vine-items?asin={key}",
            checklist="\n".join([
                f"{len(members)}バリエーションすべて在庫あり："
                + " / ".join(f"{(m.sku or m.asin)} {m.num_available}個"
                             for m in sorted(members, key=lambda x: x.sku or "")),
                "セラーセントラルの広告 → Vine を開く",
                f"右上の「ASINを入力」に {key} を入れて探す",
                "出す数を決めて登録する",
                "出さないと決めたら、このやることを「済み」にする",
            ]),
        ))
        runs[run_key] = None
        opened += 1

    db.commit()
    return {"opened": opened, "groups": len(groups), "waiting": waiting}
