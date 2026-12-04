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

# やることの期限。出せるようになってから何日のうちに決めるか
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


def save_eligible(db, items: list) -> dict:
    """拡張機能が送ってきた「Vineに出せる商品」を残す。"""
    from app.models.ads_auto import VineEligible
    now = _now()
    seen = 0
    keep = set()
    for it in items or []:
        asin = str(it.get("asin") or "").strip()
        if not asin:
            continue
        row = db.get(VineEligible, asin) or VineEligible(asin=asin)
        row.name = (it.get("name") or it.get("productName") or "")[:300]
        row.asin_type = str(it.get("asin_type") or it.get("asinType") or "")
        row.status = str(it.get("status") or "")
        row.error_code = str(it.get("error_code") or it.get("errorCode") or "")
        try:
            row.num_available = int(it.get("num_available")
                                    if it.get("num_available") is not None
                                    else (it.get("numAvailable") or 0))
            row.suggested = int(it.get("suggested")
                                if it.get("suggested") is not None
                                else (it.get("suggestedEnrollmentQuantity") or 0))
        except (TypeError, ValueError):
            pass
        row.seen_at = now
        db.add(row)
        seen += 1
        keep.add(asin)

    # 一覧から消えたもの（登録した・対象外になった）は残さない。
    # 残すと「まだ出していない」と言い続けることになる
    dropped = 0
    if keep:
        for row in db.query(VineEligible).all():
            if row.asin not in keep:
                db.delete(row)
                dropped += 1
    db.commit()
    return {"saved": seen, "dropped": dropped}


def _vined_asins(db) -> set:
    """もうVineに出したASIN。"""
    from app.models.ads_auto import AdsLaunch, VineEnrollment
    out = {a for (a,) in db.query(VineEnrollment.asin).all() if a}
    out |= {a for (a,) in db.query(AdsLaunch.asin).all() if a}
    return out


def daily_tick(db) -> dict:
    """1時間に1回。やることが増えたときだけ記録に残す。"""
    from app.models.ads_auto import VineEligible
    from app.models.secretary import SecretaryRun

    now = _now()
    rows = db.query(VineEligible).all()
    if not rows:
        # 拡張機能がまだ一度もVineの画面を見ていない
        return {"skipped": "Amazonからの一覧がまだありません"}

    vined = _vined_asins(db)
    runs = {r.source_key: r for r in db.query(SecretaryRun)
            .filter(SecretaryRun.source == "vine").all() if r.source_key}

    opened, waiting = 0, []
    for e in rows:
        key = f"vine:{e.asin}"
        done = (e.status or "") != "NOT_ENROLLED" or e.asin in vined

        r = runs.get(key)
        if r is not None:
            # 出したあとは、立ててあるやることを済みにする
            if done and r.status == "open":
                r.status = "done"
                r.done_at = now
                r.done_note = "Vineに登録されたので済みにしました"
            continue
        if done:
            continue

        if (e.num_available or 0) <= 0:
            # 対象ではあるが、まだ在庫が無いので登録できない
            waiting.append({"asin": e.asin,
                            "name": _short(e.name, e.asin),
                            "suggested": e.suggested or 0})
            continue

        db.add(SecretaryRun(
            title=f"Vineに出すか決める：{_short(e.name, e.asin)}",
            area="resale",
            period=now.strftime("%Y-%m"),
            due_date=(now + timedelta(days=DUE_DAYS)).date(),
            lead_days=0,
            status="open",
            source="vine",
            source_key=key,
            ref_url="https://sellercentral.amazon.co.jp/vine/eligibility",
            checklist="\n".join([
                f"ASIN {e.asin}（{e.asin_type or ''}）".strip(),
                f"いま出せる数 {e.num_available}個"
                + (f" / Amazonのすすめ {e.suggested}個" if e.suggested else ""),
                "セラーセントラルの広告 → Vine →"
                "「Amazon Vineで取り扱うことのできる製品」",
                "出す数を決めて登録する",
                "出さないと決めたら、このやることを「済み」にする",
            ]),
        ))
        runs[key] = None
        opened += 1

    # もうAmazonの一覧から消えたもの（登録した・対象外になった）も閉じる
    live = {e.asin for e in rows}
    closed = 0
    for r in db.query(SecretaryRun).filter(SecretaryRun.source == "vine",
                                           SecretaryRun.status == "open").all():
        a = (r.source_key or "").split(":", 1)[-1]
        if a and (a in vined or a not in live):
            r.status = "done"
            r.done_at = now
            r.done_note = "Vineの対象から外れたので済みにしました"
            closed += 1

    db.commit()
    return {"opened": opened, "closed": closed,
            "eligible": len(rows), "waiting": waiting}
