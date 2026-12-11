"""発注済の自動消し込み。1日1回。

Amazonへ発送した荷物は、その時点でFBA在庫の「納品中」に入る。発注済に
残したままだと同じ荷物を二重に数え、全在庫が多く見えて発注が止まる。
納品実績と数がぴったり合う発注を、自動で納品済みにする。

数が足りない行は欠品・破損の可能性があるので自動では消さない。
発注画面の候補に残して、人が確認してから確定する。
"""
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.orm import Session

log = logging.getLogger("order_shipped_watch")

SYNC_KIND = "order_shipped_watch"


def _sync_row(db: Session):
    """最後に走った時刻を置く行。日別実績・便の費用と同じ表を使う。"""
    from app.models.daily_sales import DailySalesSync
    row = (db.query(DailySalesSync)
           .filter(DailySalesSync.kind == SYNC_KIND).first())
    if not row:
        row = DailySalesSync(kind=SYNC_KIND)
        db.add(row)
        db.flush()
    return row


def tick(db: Session, min_hours: int = 20) -> dict:
    """前回から min_hours 経っていたら消し込む。

    スケジューラは再起動でカウンタが戻るので、時刻ではなく
    「前回から何時間経ったか」で決める（便の費用の取り込みと同じ）。
    """
    row = _sync_row(db)
    now = datetime.now(timezone.utc)
    if row.last_run_at and (now - row.last_run_at) < timedelta(hours=min_hours):
        return {"skipped": True, "reason": "まだ時期ではありません"}

    from app.api.routes.orders import auto_mark_shipped
    try:
        out = auto_mark_shipped(db)
    except Exception as ex:
        row = _sync_row(db)
        row.last_error = str(ex)[:500]
        row.last_run_at = now
        db.commit()
        raise

    row = _sync_row(db)
    row.last_error = out.get("error")
    row.last_run_at = now
    row.last_day = date.today()
    db.commit()
    return out
