"""月次管理の自動巡回。

毎月の手作業のうち、ログインが要らないものをツール側で片付ける。

## 請求書の読み込み（週1回）

楽天の店舗別内訳書とヤマトの請求書は、書類タブに入れるだけでは
計上されない。読み込みを走らせて初めて明細になる。ところがその
ボタンが画面に無く、誰も走らせていなかった。2026年11月のヤマト送料
668,972円（売上の11.4%）が丸ごと抜けていて、限界利益率が28.3%に
見えていた（実際は15.6%）。

請求書は月に1回しか来ないので、毎日見に行く必要はない。
74枚のPDFを読み直すのはRender(512MB)に軽い処理ではないため、
週1回にしてある。何度やっても同じ請求書の行は入れ替わるだけなので、
二重計上にはならない。

## 固定費の写し（月初）

家賃・人件費・法定福利費は毎月同じ額なので、「毎月」印を付けた行を
前月から写す。画面の「前月から写す」ボタンと同じことを自動でやる。
金額が毎月変わるもの（KANATA外注費・切手代）は印が付いていないので
写らない。手入力のまま残る。

前月と当月の両方を埋める。損益表は締まった前月を見るのが普通だが、
当月も埋めておけば月の途中でも見られる。足りない項目だけ足すので、
何度やっても増えない。
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models.daily_sales import DailySalesSync

BILLING_KIND = "billing_parse"
CARRY_KIND = "manual_carry"


def _sync_row(db: Session, kind: str) -> DailySalesSync:
    row = db.query(DailySalesSync).filter(DailySalesSync.kind == kind).first()
    if not row:
        row = DailySalesSync(kind=kind)
        db.add(row)
        db.flush()
    return row


def _due(db: Session, kind: str, min_hours: int) -> bool:
    """前回から min_hours 経っていたら走る。

    スケジューラは再起動でカウンタが戻るので、時刻ではなく
    経過時間で決める（ほかの巡回と同じ）。
    """
    row = _sync_row(db, kind)
    now = datetime.now(timezone.utc)
    if row.last_run_at and (now - row.last_run_at) < timedelta(hours=min_hours):
        return False
    return True


def _mark(db: Session, kind: str, error: str = "") -> None:
    row = _sync_row(db, kind)
    row.last_run_at = datetime.now(timezone.utc)
    row.last_error = error[:500] or None
    db.commit()


def billing_tick(db: Session, min_hours: int = 160) -> dict:
    """週1回、書類タブの請求書を読み直す。"""
    if not _due(db, BILLING_KIND, min_hours):
        return {"skipped": True, "reason": "まだ時期ではありません"}

    from app.api.routes import accounting as acc
    try:
        bill = acc.billing_parse(db=db)
        whole = acc.wholesale_invoices_parse(db=db)
    except Exception as ex:
        _mark(db, BILLING_KIND, f"読めませんでした：{ex}")
        return {"error": str(ex)}

    out = {"billing_lines": bill.get("lines", 0),
           "billing_failed": len(bill.get("failed") or []),
           "wholesale_lines": whole.get("lines", 0)}
    _mark(db, BILLING_KIND)
    return out


def _ym(d) -> str:
    return d.strftime("%Y-%m")


def _prev_ym(ym: str) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


def carry_tick(db: Session, min_hours: int = 20) -> dict:
    """1日1回、「毎月」の固定費を前月から写す。

    月初だけに限っていない。月の途中で「毎月」印を付けたときも
    次の巡回で入るし、足りない項目だけ足すので増えない。
    """
    if not _due(db, CARRY_KIND, min_hours):
        return {"skipped": True, "reason": "まだ時期ではありません"}

    from app.api.routes.card_expense import manual_copy_prev
    today = datetime.now(timezone(timedelta(hours=9))).date()
    this_ym = _ym(today)
    copied = 0
    try:
        for ym in (_prev_ym(this_ym), this_ym):
            copied += (manual_copy_prev(ym=ym, db=db) or {}).get("copied", 0)
    except Exception as ex:
        _mark(db, CARRY_KIND, f"写せませんでした：{ex}")
        return {"error": str(ex)}

    _mark(db, CARRY_KIND)
    return {"copied": copied}
