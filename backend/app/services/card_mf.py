"""UPSIDERカードの利用明細を、マネーフォワードから自動で取り込む。

これまでは月ごとにUPSIDERの画面からCSV（ZIP）を落として、画面から
入れていた。落とし忘れるとその月がまるごと損益表から抜ける。実際に
2026年11月のぶんが抜けていて、郵便書簡 ¥42,500 が載っていなかった。

楽天銀行の出金（bank_mf_sync）と同じ作りにしてある。MFが毎日集めて
いる明細から、UPSIDER（物販用）のぶんだけを取る。

## CSVとの住み分け

CSVのほうが持っている中身が多い（決済ID・通貨・外貨の金額・カード名・
保有者・明細URL）。なので **CSVが入ったらCSVを優先** する。

  ・MFから入れた行は source="mf"
  ・CSVを取り込むと、その月のMF行は消す（/card/import の中で）

こうしておけば、毎日の自動取込で穴は開かず、あとからCSVを入れれば
中身の濃いほうに置き換わる。

## 三井住友カード（建設用）は触らない

同じMFに連携しているが、物販の損益表には入れない。実際、郵便局の
「日本郵便/NFC」は全部そちら側だった。
"""
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.models.card_expense import CardTransaction
from app.models.daily_sales import DailySalesSync
from app.models.settings import OrderSettings
from app.services import card_statement
from app.services import moneyforward as mf

SYNC_KIND = "card_mf"
ACCOUNT_NAME = "UPSIDER"
SOURCE = "mf"


def sub_account_names(account: dict) -> dict:
    """口座IDから「カード1」「カード2」「BANK」を引けるようにする。"""
    out = {}
    for s in (account or {}).get("connected_sub_accounts") or []:
        name = (s.get("name") or "").strip()
        if not name:
            continue
        for key in ("id", "sub_account_id", "account_id"):
            v = s.get(key)
            if v:
                out[v] = name
    return out


def rows_from_mf(transactions: list, names: dict = None) -> list:
    """MFの明細を、カード明細の行にする。

    key は「mf|日付|金額|利用先|同じ組み合わせの何件目か」。
    同じ日に同じ店で同じ額が2回ある（クリックポスト185円など）ので、
    通し番号まで入れないと1件に潰れてしまう。
    """
    names = names or {}
    rows = []
    seen: dict = {}
    for t in sorted(transactions,
                    key=lambda x: ((x.get("date") or ""),
                                   (x.get("content") or ""),
                                   x.get("value") or 0,
                                   x.get("id") or "")):
        day = (t.get("date") or "").strip()
        if len(day) != 10:
            continue
        value = t.get("value") or 0
        # 出金は正、入金（払い戻し・チャージ）は負。CSVの作りに合わせる
        amount = float(value if (t.get("side") or "") == "EXPENSE" else -value)
        merchant = (t.get("content") or "").strip()

        base = f"{day}|{amount:g}|{merchant}"
        seen[base] = seen.get(base, 0) + 1
        card_name = names.get(t.get("connected_sub_account_id")) or ""

        rows.append({
            "key": f"{SOURCE}|{base}|{seen[base]}",
            "used_on": day,
            "ym": day[:7],
            "merchant": merchant,
            "amount": amount,
            "currency": "JPY",
            "fx_amount": None,
            "card_name": card_name,
            "holder": None,
            "note": "",
            "memo": None,
            "detail_url": None,
            "category": card_statement.classify(merchant),
            "source": SOURCE,
        })
    return rows


def _csv_months(db: Session, yms: set) -> set:
    """CSVから入れた行がもうある月。そこはMFで触らない。"""
    if not yms:
        return set()
    got = (db.query(CardTransaction.ym)
           .filter(CardTransaction.ym.in_(list(yms)))
           .filter(CardTransaction.source != SOURCE)
           .distinct().all())
    return {ym for (ym,) in got}


def apply(db: Session, rows: list, commit: bool = True) -> dict:
    """行をDBへ入れる。CSVが入っている月は飛ばす。"""
    yms = {r["ym"] for r in rows}
    skip = _csv_months(db, yms)
    target = [r for r in rows if r["ym"] not in skip]

    have = set()
    if target:
        have = {k for (k,) in db.query(CardTransaction.key).filter(
            CardTransaction.key.in_([r["key"] for r in target])).all()}

    added = 0
    for r in target:
        if r["key"] in have:
            continue
        db.add(CardTransaction(**r))
        added += 1
    if commit:
        db.commit()
    return {"found": len(rows), "added": added,
            "already": len(target) - added,
            "months": sorted(yms - skip),
            "skipped_months": sorted(skip)}


def _sync_row(db: Session) -> DailySalesSync:
    row = (db.query(DailySalesSync)
           .filter(DailySalesSync.kind == SYNC_KIND).first())
    if not row:
        row = DailySalesSync(kind=SYNC_KIND)
        db.add(row)
        db.flush()
    return row


def daily_tick(db: Session, min_hours: int = 20, back_days: int = 120) -> dict:
    """1日に1回、直近のぶんを取り込む。

    スケジューラは再起動でカウンタが戻るので、時刻ではなく
    「前回から何時間経ったか」で決める（銀行の取込と同じ）。
    120日ぶん見るのは、何日か止まっても追いつくため。
    入れ直しても増えない作りなので、長くても害がない。
    """
    st = db.query(OrderSettings).first()
    if st is not None and not getattr(st, "auto_card_from_mf", True):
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
    res = apply(db, rows_from_mf(mine, sub_account_names(acc)), commit=False)

    row = _sync_row(db)
    row.last_run_at = now
    row.last_error = None
    db.commit()
    res["skipped"] = False
    return res
