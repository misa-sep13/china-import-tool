"""タオタロウの営業日カレンダーを取り込む。週1回。

春節に工場が何日止まるかは年ごとに違う。これまでは旧暦の表から
「春節の前7日・後15日」と見当をつけていたが、タオタロウが
GET /api/v1/calendar で実際の休みを返すようになったので、そちらを使う。

取り込んだ休みは china_holiday が読み、発注のリードタイムに足す。
取れない年（カレンダーの先）は、これまでどおり表で見当をつける。
"""
import json
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.orm import Session

log = logging.getLogger("china_calendar")

SYNC_KIND = "china_calendar"
# 1回に取れるのは366日まで（超えると「一次最多查询 366 天」で断られる）。
# 今かかっている休みも見たいので、少し前から1年弱先までを取る
BACK_DAYS = 14
SPAN_DAYS = 350


def _sync_row(db: Session):
    from app.models.daily_sales import DailySalesSync
    row = (db.query(DailySalesSync)
           .filter(DailySalesSync.kind == SYNC_KIND).first())
    if not row:
        row = DailySalesSync(kind=SYNC_KIND)
        db.add(row)
        db.flush()
    return row


def refresh(db: Session, today: date = None) -> dict:
    """カレンダーを取り直して保存する。"""
    from app.models.settings import OrderSettings
    from app.services import china_holiday, taotaro

    today = today or date.today()
    start = today - timedelta(days=BACK_DAYS)   # 今かかっている休みも見たい
    end = today + timedelta(days=SPAN_DAYS)
    days = taotaro.calendar_days(start.isoformat(), end.isoformat())
    # 営業日は持たない（休みだけで足りる。保存が小さくなる）。
    # 日本事務所の休み（3）も持つ。長く止まると配送依頼と支払いが進まない
    off = [d for d in days
           if int(d.get("type") or 1) in china_holiday.OFF_TYPES]

    row = db.query(OrderSettings).first()
    if not row:
        row = OrderSettings(id=1)
        db.add(row)
        db.flush()
    row.china_calendar = json.dumps({
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "from": start.isoformat(), "to": end.isoformat(),
        "days": off,
    }, ensure_ascii=False)
    db.commit()

    china_holiday.set_calendar(off)
    blocks = china_holiday.calendar_blocks()
    return {
        "fetched": len(days), "off_days": len(off),
        "from": start.isoformat(), "to": end.isoformat(),
        "blocks": [{"name": b.name, "start": b.start.isoformat(),
                    "end": b.end.isoformat(), "days": b.days}
                   for b in blocks],
    }


def tick(db: Session, min_hours: int = 24 * 7) -> dict:
    """前回から min_hours 経っていたら取り直す。"""
    row = _sync_row(db)
    now = datetime.now(timezone.utc)
    if row.last_run_at and (now - row.last_run_at) < timedelta(hours=min_hours):
        return {"skipped": True}
    out = refresh(db)
    row = _sync_row(db)
    row.last_run_at = now
    db.commit()
    return out
