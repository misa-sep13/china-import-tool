"""日別実績をレポートから取り込んでDBに溜める。

毎日走らせる前提。取り込んだところまでを daily_sales_sync に残し、
古くなったら発注計算を止める（鮮度が落ちると「直近日が欠品扱い」→
「平常日が減る」→「セールを信じすぎる」方向に倒れるため）。
"""
import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.models.daily_sales import DailySales, DailySalesSync
from app.services import amazon_reports

log = logging.getLogger("daily_sales")

# 発注ロジックが見る窓は60日。少し余裕を持って遡る
KEEP_DAYS = 90
# 元帳はAmazonが遅れて出すので、この日数ぶんは毎回取り直す
LEDGER_REDO_DAYS = 30
# レポートは1回で取れる期間に限りがあるので、この日数ずつに切る
CHUNK_DAYS = 30
# 売上APIを続けて叩くときの間隔（秒）。毎秒0.5回までなので少し余裕を見る
API_GAP_SEC = 2.2


def _sync_row(db: Session, kind: str) -> DailySalesSync:
    row = db.query(DailySalesSync).filter(DailySalesSync.kind == kind).first()
    if not row:
        row = DailySalesSync(kind=kind)
        db.add(row)
        db.flush()
    return row


def _upsert(db: Session, sku: str, day: date, **fields) -> None:
    row = (db.query(DailySales)
           .filter(DailySales.sku == sku, DailySales.day == day).first())
    if not row:
        row = DailySales(sku=sku, day=day)
        db.add(row)
    for k, v in fields.items():
        if v is not None:
            setattr(row, k, v)


def _ranges(start: date, end: date):
    """レポートの取得期間を CHUNK_DAYS ずつに切る。"""
    cur = start
    while cur <= end:
        last = min(cur + timedelta(days=CHUNK_DAYS - 1), end)
        yield cur, last
        cur = last + timedelta(days=1)


def sync_orders(db: Session, start: Optional[date] = None,
                end: Optional[date] = None) -> dict:
    """注文明細を取り込む。日別の販売数・売上・プロモ値引き・Vine。"""
    today = date.today()
    # 今日はまだ終わっていないので昨日まで
    end = end or (today - timedelta(days=1))
    if start is None:
        row = _sync_row(db, "orders")
        # 前回の続きから。初回は窓のぶんだけ遡る
        start = (row.last_day + timedelta(days=1)) if row.last_day \
            else (end - timedelta(days=KEEP_DAYS - 1))
    if start > end:
        return {"skipped": True, "reason": "取り込む日がありません"}

    row = _sync_row(db, "orders")
    total = 0
    try:
        for s, e in _ranges(start, end):
            for x in amazon_reports.fetch_orders(s, e):
                _upsert(db, x["sku"], x["day"],
                        asin=x.get("asin") or None,
                        units=x["units"], vine_units=x["vine_units"],
                        revenue=x["revenue"], promo_discount=x["promo_discount"])
                total += 1
            db.flush()
        row.last_day = end
        row.last_error = None
        # ここまではVineの判定が付いた。注文レポートはVineの区別を持つ
        _set_vine_through(db, end)
    except amazon_reports.ReportError as ex:
        row.last_error = str(ex)
        row.last_run_at = datetime.now(timezone.utc)
        db.commit()
        raise
    row.last_run_at = datetime.now(timezone.utc)
    db.commit()
    return {"from": str(start), "to": str(end), "rows": total}


def sync_ledger(db: Session, start: Optional[date] = None,
                end: Optional[date] = None) -> dict:
    """在庫元帳を取り込む。その日の終わりに売れる在庫があったか。

    元帳に行が無い日は「その倉庫に在庫が無かった」ことを意味するので、
    注文が付いている日だけを在庫ありに倒すのではなく、
    元帳の期末残がある日を在庫ありとして印を付ける。
    """
    today = date.today()
    end = end or (today - timedelta(days=1))
    if start is None:
        row = _sync_row(db, "ledger")
        # 元帳はAmazon側が遅れて出す。続きから取るだけだと、
        # まだ空だった日を「取り込み済み」にしてしまい、あとから
        # 出てきてもう取りに行かない（11/20〜11/30と12/11〜12/19が
        # まるごと抜け、保管料と日販がその分ずれていた）。
        # 直近はいつも取り直す
        start = ((row.last_day + timedelta(days=1) - timedelta(days=LEDGER_REDO_DAYS))
                 if row.last_day else (end - timedelta(days=KEEP_DAYS - 1)))
    if start > end:
        return {"skipped": True, "reason": "取り込む日がありません"}

    row = _sync_row(db, "ledger")
    seen: set = set()
    # Amazonの出品SKUと商品マスタのSKUが違うことがある
    # （母乳パッドはマスタ y127 / Amazon y127_10）。そのままだと
    # 在庫の履歴がマスタに乗らないので、FNSKUでマスタのSKUに直す
    from app.models.product import Product
    mine = {p.sku for p in db.query(Product).all() if p.sku}
    by_fnsku = {(p.fnsku or "").strip(): p.sku
                for p in db.query(Product).all()
                if (p.fnsku or "").strip() and p.sku}
    try:
        for s, e in _ranges(start, end):
            for x in amazon_reports.fetch_ledger(s, e):
                sku = x["sku"]
                if sku not in mine:
                    sku = by_fnsku.get((x.get("fnsku") or "").strip(), sku)
                x["sku"] = sku
                _upsert(db, x["sku"], x["day"],
                        sellable_end=x["sellable_end"],
                        in_stock=bool(x["sellable_end"] > 0))
                seen.add((x["sku"], x["day"]))
            db.flush()

        # 元帳に出てこなかった日は在庫が無かった日。
        # ただし注文が付いている日は、元帳の粒度の問題なので在庫ありに残す
        rows = (db.query(DailySales)
                .filter(DailySales.day >= start, DailySales.day <= end).all())
        for r in rows:
            if (r.sku, r.day) in seen:
                continue
            if (r.units or 0) > 0:
                continue
            r.in_stock = False

        row.last_day = end
        row.last_error = None
    except amazon_reports.ReportError as ex:
        row.last_error = str(ex)
        row.last_run_at = datetime.now(timezone.utc)
        db.commit()
        raise
    row.last_run_at = datetime.now(timezone.utc)
    db.commit()
    return {"from": str(start), "to": str(end), "skus": len({s for s, _ in seen})}


def sync_order_metrics(db: Session, start: date, end: date,
                       offset: int = 0, limit: int | None = None) -> dict:
    """売上API（orderMetrics）から日別の販売数を取り込む。

    レポートAPI（全注文・在庫元帳）はこのアカウントだと
    見出し行だけで戻る（権限が足りていない）。発注画面が日販を
    出すのに使っている売上APIは動くので、過去を遡るときはそちらを使う。

    制約が2つある。
      ・ASIN単位なので、同じASINに商品が複数ぶら下がっていると
        どのSKUの売れかが決められない。その分は入れずに数だけ返す
      ・在庫があったかどうかは分からない。欠品していた日も
        「売れなかった日」になるので、季節性は少し薄く出る
    """
    import time as _time

    from app.models.product import Product
    from app.services import amazon_api

    by_asin: dict[str, list] = {}
    for p in db.query(Product).filter(Product.is_active == True).all():
        if p.asin and p.sku:
            by_asin.setdefault(p.asin, []).append(p)

    # ASINの順を固定しないと、offsetで区切ったときに取りこぼす
    all_asins = sorted(by_asin)
    chunk = all_asins[offset:offset + limit] if limit else all_asins[offset:]

    rows, skipped, asins, failed = 0, 0, 0, []
    for i, asin in enumerate(chunk):
        products = by_asin[asin]
        if len(products) > 1:
            skipped += 1
            continue
        sku = products[0].sku
        if i:
            # 売上APIは毎秒0.5回まで。間を空けずに叩くと429が返り、
            # 指数バックオフで1商品に1分かかることがある
            _time.sleep(API_GAP_SEC)
        try:
            daily = amazon_api.fetch_order_metrics_daily(asin, start, end)
        except Exception as e:
            log.warning("orderMetrics %s: %s", asin, e)
            failed.append(asin)
            continue
        asins += 1
        for day, units, revenue in daily:
            # 売れなかった日も残す。日販は「記録のある日で割る」ので、
            # 0の日を捨てると1日しか売れていない商品が「毎日その数だけ
            # 売れる」ことになり、発注数が日数ぶん跳ね上がる
            # （a010_white 12/06の6個 → 日販6 → 推奨520個）
            _upsert(db, sku, day, asin=asin, units=units, revenue=revenue)
            rows += 1
        db.flush()
    db.commit()
    done = offset + len(chunk)
    return {"from": str(start), "to": str(end), "asins": asins,
            "rows": rows, "skipped_shared_asin": skipped,
            "failed": failed,
            "offset": offset, "done": done,
            "total_asins": len(all_asins),
            "next_offset": done if done < len(all_asins) else None}


# Vineの判定がどの日まで付いたか。これより新しい日の「実売」は当てにならない
VINE_THROUGH_KEY = "vine_synced_through"


def vine_through(db: Session):
    """Vineの判定が済んでいる最後の日。まだ一度も走っていなければ None。"""
    from app.models.ads_ops import AdsOpsState
    row = (db.query(AdsOpsState)
           .filter(AdsOpsState.key == VINE_THROUGH_KEY).first())
    if not row or not row.value:
        return None
    try:
        return date.fromisoformat(json.loads(row.value))
    except Exception:
        return None


def _set_vine_through(db: Session, day: date) -> None:
    from app.models.ads_ops import AdsOpsState
    row = (db.query(AdsOpsState)
           .filter(AdsOpsState.key == VINE_THROUGH_KEY).first())
    if row is None:
        row = AdsOpsState(key=VINE_THROUGH_KEY)
        db.add(row)
    cur = None
    try:
        cur = date.fromisoformat(json.loads(row.value)) if row.value else None
    except Exception:
        cur = None
    if cur is None or day > cur:
        row.value = json.dumps(str(day))


def sync_vine(db: Session, start: date, end: date) -> dict:
    """注文レポートから、Vineの数とプロモの値引きだけを書き足す。

    日々の販売数は売上API（orderMetrics）から取っているが、そちらには
    Vineの区別もプロモの値引きも無い。Vineは定価で「売れた」ことになり、
    売上・利益が多く出るうえ、Vineのあとの広告も始まらない。
    販売数そのものは売上APIのままにして、ここでは2つの列だけ直す。
    """
    from app.models.daily_sales import DailySales
    got: dict = {}
    for s, e in _ranges(start, end):
        for x in amazon_reports.fetch_orders(s, e):
            got[(x["sku"], x["day"])] = x
    vine_total, rows = 0, 0
    for (sku, day), x in got.items():
        row = (db.query(DailySales)
               .filter(DailySales.sku == sku, DailySales.day == day).first())
        if row is None:
            # 売上APIに無い日（同じASINに複数SKUがある等）はレポートの数で入れる
            _upsert(db, sku, day, asin=x.get("asin") or None,
                    units=x["units"], revenue=x["revenue"],
                    vine_units=x["vine_units"],
                    promo_discount=x["promo_discount"],
                    vine_enrollment=x.get("vine_enrollment") or None)
        else:
            row.vine_units = min(x["vine_units"], max(row.units or 0, x["units"]))
            row.promo_discount = x["promo_discount"]
            if x.get("vine_enrollment"):
                row.vine_enrollment = x["vine_enrollment"]
            if x["vine_units"] and (row.units or 0) < x["units"]:
                row.units = x["units"]
        vine_total += x["vine_units"]
        rows += 1
    # ここまでの日はVineの判定が付いた、という印。
    # 販売数は売上APIから当日すぐ入るが、Vineかどうかは注文レポートが
    # 来てから分かる。その間の数字を「実売」と読むと、新商品はほぼ外す
    # （a028_1 の 12/09 の2個を実売と見てしまった）
    _set_vine_through(db, end)
    db.commit()
    return {"from": str(start), "to": str(end), "rows": rows,
            "vine_units": vine_total}


def daily_tick(db: Session, min_hours: int = 20,
               back_days: int = 10) -> dict:
    """1日に1回、売上APIから日別実績をつめる。

    季節商品の判定には去年の同じ時期が要るが、過去に遡って
    取れるのは売れていた分だけ。その日に残しておかないと、
    来年の今ごろにまた「データが無い」になる。

    スケジューラは再起動でカウンタが戻るので、時刻ではなく
    「前回から何時間経ったか」で決める。直近数日を毎回取り直すのは、
    あとから確定する注文があるため。
    """
    row = _sync_row(db, "order_metrics")
    now = datetime.now(timezone.utc)
    if row.last_run_at and (now - row.last_run_at) < timedelta(hours=min_hours):
        return {"skipped": True, "reason": "まだ時期ではありません"}

    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=max(1, back_days) - 1)
    try:
        out = sync_order_metrics(db, start, end)
    except Exception as ex:
        row = _sync_row(db, "order_metrics")
        row.last_error = str(ex)[:500]
        row.last_run_at = now
        db.commit()
        raise
    # Vineの数とプロモの値引きは注文レポートにしか無い。
    # 取れなくても日販は入っているので、止めずに記録だけする
    try:
        out["vine"] = sync_vine(db, start, end)
    except Exception as ex:
        log.warning("Vineの取り込みに失敗: %s", ex)
        out["vine_error"] = str(ex)[:200]
    # sync_order_metrics が commit するので、取り直してから書く
    row = _sync_row(db, "order_metrics")
    row.last_day = end
    row.last_run_at = now
    row.last_error = None
    db.commit()
    return out


def purge_old(db: Session, keep_days: int = KEEP_DAYS + 30) -> int:
    """古い日別データを捨てる。窓は60日なので、これ以上は使わない。"""
    limit = date.today() - timedelta(days=keep_days)
    n = db.query(DailySales).filter(DailySales.day < limit).delete()
    db.commit()
    return n


def freshness(db: Session) -> dict:
    """どこまで取り込めているか。発注計算を止めるかの判断に使う。

    仕様書のfail-closed: 検査が「実行できなかった」ことと「不合格」を
    同じ扱いにする。取り込めていない＝古い、として止める。
    """
    today = date.today()
    out = {"ok": True, "kinds": {}, "reasons": []}
    for kind in ("orders", "ledger"):
        row = db.query(DailySalesSync).filter(DailySalesSync.kind == kind).first()
        last = row.last_day if row else None
        age = (today - last).days if last else None
        out["kinds"][kind] = {
            "last_day": str(last) if last else None,
            "age_days": age,
            "error": (row.last_error if row else None),
        }
        if last is None:
            out["ok"] = False
            out["reasons"].append(f"{kind} をまだ一度も取り込めていません")
        elif age > 7:
            out["ok"] = False
            out["reasons"].append(f"{kind} が {age} 日前で止まっています")
    return out
