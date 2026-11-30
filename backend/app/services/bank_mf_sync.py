"""卸への出金を、マネーフォワードから自動で取り込む。

これまでは月初に楽天銀行の入出金明細CSVを手で落として画面から
入れていた。MFが同じ明細を毎日集めているので、そこから取る。

月初だけでなく毎日走らせる。key が
「日付|金額|取引先|同じ日の何件目か」で、CSVから入れたものとも
揃えてあるので、何度流しても同じ出金は1件にしかならない。
毎日なら、取り込み忘れた月も次の巡回で自然に埋まる。

見るのは楽天銀行だけ。三井住友カード（建設用）は物販の損益表に
入れないので触らない。
"""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models.bank_payment import BankPayment, BankStatement
from app.models.daily_sales import DailySalesSync
from app.models.settings import OrderSettings
from app.services import bank_reconcile
from app.services import moneyforward as mf

SYNC_KIND = "bank_mf"
ACCOUNT_NAME = "楽天銀行"


def _sync_row(db: Session) -> DailySalesSync:
    row = (db.query(DailySalesSync)
           .filter(DailySalesSync.kind == SYNC_KIND).first())
    if not row:
        row = DailySalesSync(kind=SYNC_KIND)
        db.add(row)
        db.flush()
    return row


def daily_tick(db: Session, min_hours: int = 20,
               back_days: int = 120) -> dict:
    """1日に1回、直近のぶんを取り込む。

    スケジューラは再起動でカウンタが戻るので、時刻ではなく
    「前回から何時間経ったか」で決める（日別実績の巡回と同じ）。

    back_days を120日にしてあるのは、月末の出金が翌月に請求書と
    突き合わされることや、取り込みが何日か止まっても追いつくため。
    入れ直しても増えないので、長めでも害がない。
    """
    st = db.query(OrderSettings).first()
    if st is not None and not getattr(st, "auto_bank_from_mf", True):
        return {"skipped": True, "reason": "スイッチが切れています"}
    if not mf.configured():
        return {"skipped": True, "reason": "MF_API_KEY が設定されていません"}

    row = _sync_row(db)
    now = datetime.now(timezone.utc)
    if row.last_run_at and (now - row.last_run_at) < timedelta(hours=min_hours):
        return {"skipped": True, "reason": "まだ時期ではありません"}

    end = date.today()
    start = end - timedelta(days=max(1, back_days))
    try:
        acc = mf.find_account(ACCOUNT_NAME)
        if not acc:
            raise mf.MFError(
                f"マネーフォワードに「{ACCOUNT_NAME}」の連携がありません")
        ids = mf.account_id_set(acc)
        txs = mf.transactions(start.isoformat(), end.isoformat())
    except Exception as ex:
        row = _sync_row(db)
        row.last_error = str(ex)[:500]
        row.last_run_at = now
        db.commit()
        raise

    mine = [t for t in txs if mf.belongs_to(t, ids)]
    rows = bank_reconcile.rows_from_mf(mine)
    f_day, t_day = bank_reconcile.mf_range(mine)

    have = set()
    if rows:
        have = {k for (k,) in db.query(BankPayment.key).filter(
            BankPayment.key.in_([r["key"] for r in rows])).all()}
    fresh = [r for r in rows if r["key"] not in have]

    if f_day:
        skey = f"rakuten|{f_day}|{t_day}"
        if not db.query(BankStatement).filter(
                BankStatement.key == skey).first():
            db.add(BankStatement(key=skey, from_day=f_day, to_day=t_day))
    for r in fresh:
        db.add(BankPayment(**r))

    # 同じ明細から外注費も立てる。KANATAは請求書＋銀行振込で、
    # カードにも卸の仕入にも出てこないため、ここでしか拾えない
    try:
        from app.services import outsourcing_from_bank
        out_res = outsourcing_from_bank.apply(db, mine)
    except Exception:
        out_res = {"error": True}

    row = _sync_row(db)
    row.last_run_at = now
    row.last_error = None
    db.commit()

    by_sup: dict = {}
    for r in fresh:
        by_sup[r["supplier"]] = by_sup.get(r["supplier"], 0) + 1
    return {"skipped": False, "found": len(rows), "added": len(fresh),
            "from": f_day, "to": t_day, "suppliers": by_sup,
            "outsourcing": out_res}
