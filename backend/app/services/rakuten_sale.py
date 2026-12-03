"""期間限定の値下げ。決めた時刻に値段と商品名を変えて、終わったら戻す。

クーポンは使われるたびに55円の利用料がかかる。売価が安い商品では、
値引きぶんより手数料のほうが重くなってしまう（680円の商品に20%の
クーポンを付けると、手残りが215円から41円まで落ちる）。
そういう商品は、クーポンではなく値段そのものを下げたほうが残る。

商品APIで直接書き換える。商品名の印を付ける拡張機能は1時間ごとにしか
動かないが、値段は「20時ちょうど」に変わってほしいので、ここはツールの
巡回（1分ごと）から実行する。

元の値段と商品名は、変える前に控えてから書き換える。戻すときは控えを
そのまま書き戻すので、途中で手で直していなければ必ず元に戻る。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx

logger = logging.getLogger("rakuten_sale")

BASE = "https://api.rms.rakuten.co.jp/es/2.0/items/manage-numbers"
JST = timezone(timedelta(hours=9))


class SaleError(Exception):
    pass


def _now() -> datetime:
    return datetime.now(JST).replace(tzinfo=None)


def _headers(secret: str, key: str) -> dict:
    import base64
    tok = base64.b64encode(f"{secret}:{key}".encode()).decode()
    return {"Authorization": f"ESA {tok}", "Content-Type": "application/json"}


def _keys(db):
    from app.models.rakuten_settings import RakutenSettings
    st = db.query(RakutenSettings).first()
    if not st or not st.rms_service_secret or not st.rms_license_key:
        return None
    return st.rms_service_secret, st.rms_license_key


def fetch_item(secret: str, key: str, mn: str) -> dict:
    r = httpx.get(f"{BASE}/{mn}", headers=_headers(secret, key), timeout=30)
    if r.status_code != 200:
        raise SaleError(f"商品が読めません（HTTP {r.status_code}）：{r.text[:200]}")
    return r.json()


def patch_item(secret: str, key: str, mn: str, body: dict) -> None:
    r = httpx.patch(f"{BASE}/{mn}", headers=_headers(secret, key),
                    content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                    timeout=30)
    if r.status_code >= 300:
        raise SaleError(f"書き換えに失敗（HTTP {r.status_code}）：{r.text[:300]}")


def _variants(item: dict) -> dict:
    """{楽天SKU管理番号: 今の売価}。"""
    out = {}
    for k, v in (item.get("variants") or {}).items():
        p = v.get("standardPrice")
        if p is not None:
            out[k] = int(float(p))
    return out


def _apply(db, job, keys) -> None:
    """値下げを当てる。元の値段と商品名を控えてから書き換える。"""
    item = fetch_item(keys[0], keys[1], job.manage_number)
    now_prices = _variants(item)
    title = item.get("title") or ""

    only = job.only_price
    targets = {k: int(job.new_price) for k, p in now_prices.items()
               if job.new_price and (only is None or p == int(only))}
    if job.new_price and not targets:
        raise SaleError(f"売価{only}円のSKUが見つかりません（今の売価：{now_prices}）")

    body = {}
    if targets:
        body["variants"] = {k: {"standardPrice": str(v)} for k, v in targets.items()}
    new_title = None
    if job.title_prefix:
        if title.startswith(job.title_prefix):
            new_title = title                      # すでに付いている
        else:
            new_title = (job.title_prefix + title)[:255]
            body["title"] = new_title

    if body:
        patch_item(keys[0], keys[1], job.manage_number, body)

    job.original_title = title
    job.applied_title = new_title or title
    job.original_prices = json.dumps(
        {k: now_prices[k] for k in targets}, ensure_ascii=False)
    job.status = "applied"
    job.error = None


def _revert(db, job, keys) -> None:
    """控えてある元の値段と商品名に戻す。"""
    body = {}
    try:
        olds = json.loads(job.original_prices or "{}")
    except Exception:
        olds = {}
    if olds:
        body["variants"] = {k: {"standardPrice": str(int(v))} for k, v in olds.items()}
    if job.title_prefix and job.original_title:
        body["title"] = job.original_title

    if body:
        patch_item(keys[0], keys[1], job.manage_number, body)
    job.status = "reverted"
    job.error = None


def run_due(db) -> dict:
    """時刻が来た値下げを当てる・戻す。巡回から1分ごとに呼ばれる。"""
    from app.models.rakuten_item_analysis import RakutenSaleJob
    now = _now()
    rows = (db.query(RakutenSaleJob)
            .filter(RakutenSaleJob.status.in_(["waiting", "applied"])).all())
    if not rows:
        return {"applied": 0, "reverted": 0}

    keys = _keys(db)
    if not keys:
        return {"error": "RMSの鍵が設定されていません"}

    applied = reverted = 0
    for job in rows:
        try:
            if job.status == "waiting" and job.revert_at and job.revert_at <= now:
                # 当てる前に期間が終わってしまった
                job.status = "canceled"
            elif job.status == "waiting" and job.apply_at and job.apply_at <= now:
                _apply(db, job, keys)
                applied += 1
            elif job.status == "applied" and job.revert_at and job.revert_at <= now:
                _revert(db, job, keys)
                reverted += 1
        except Exception as e:
            # 失敗しても status は変えない。次の巡回でもう一度試す
            job.error = str(e)[:500]
            logger.warning(f"[sale] {job.manage_number}: {e}")
        db.commit()
    return {"applied": applied, "reverted": reverted}
