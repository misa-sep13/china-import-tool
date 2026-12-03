"""期間限定の値下げ。決めた期間だけ値段と商品名を変えて、終わったら戻す。

クーポンは使われるたびに55円の利用料がかかる。売価が安い商品では、
値引きぶんより手数料のほうが重くなってしまう（680円の商品に20%の
クーポンを付けると、手残りが215円から41円まで落ちる）。
そういう商品は、クーポンではなく値段そのものを下げたほうが残る。

書き換えるのは拡張機能。公開の商品API 2.0 はこの店舗ではまだ使えない
（商品一括登録サービスの申込が必要で、叩くと Un-Authorised が返る）ので、
商品名の印と同じように、RMSの商品編集の画面が使っている口を拡張が呼ぶ。
ここ（ツール側）は「いつ・何を・いくらにするか」を決めて渡すだけ。

元の値段と商品名は、拡張が書き換える前に読んだものを控えておく。戻すときは
その控えを書き戻すので、途中で人が直していなければ必ず元に戻る。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("rakuten_sale")

JST = timezone(timedelta(hours=9))


class SaleError(Exception):
    pass


def _now() -> datetime:
    return datetime.now(JST).replace(tzinfo=None)


def sale_queue(db) -> list:
    """拡張機能が今やるべき、値下げの当て・戻しの一覧。"""
    from app.models.rakuten_item_analysis import RakutenSaleJob
    now = _now()
    out = []
    for j in (db.query(RakutenSaleJob)
              .filter(RakutenSaleJob.status.in_(["waiting", "applied"])).all()):
        if j.status == "waiting" and j.revert_at and j.revert_at <= now:
            j.status = "canceled"          # 当てる前に期間が終わってしまった
            continue
        if j.status == "waiting" and j.apply_at and j.apply_at <= now:
            out.append({"id": j.id, "action": "apply",
                        "manage_number": j.manage_number,
                        "new_price": j.new_price, "only_price": j.only_price,
                        "prefix": j.title_prefix or ""})
        elif j.status == "applied" and j.revert_at and j.revert_at <= now:
            out.append({"id": j.id, "action": "revert",
                        "manage_number": j.manage_number,
                        "prefix": j.title_prefix or "",
                        "prices": json.loads(j.original_prices or "{}"),
                        "original": j.original_title or "",
                        "applied": j.applied_title or ""})
    db.commit()
    return out


def sale_done(db, results: list) -> dict:
    """拡張機能からの報告を受ける。控えはここで持つ。"""
    from app.models.rakuten_item_analysis import RakutenSaleJob
    ok = ng = 0
    for r in results or []:
        j = db.get(RakutenSaleJob, int(r.get("id") or 0))
        if not j:
            continue
        if not r.get("ok"):
            j.error = str(r.get("error") or "理由不明")[:500]
            ng += 1
            continue
        j.error = ""
        if r.get("action") == "apply":
            j.status = "applied"
            j.original_title = r.get("original") or ""
            j.applied_title = r.get("applied") or ""
            j.original_prices = json.dumps(r.get("prices") or {},
                                           ensure_ascii=False)
        else:
            j.status = "reverted"
        ok += 1
    db.commit()
    return {"ok": ok, "ng": ng}
