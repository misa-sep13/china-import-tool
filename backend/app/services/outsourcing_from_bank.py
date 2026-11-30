"""銀行の出金から、外注費を損益表に立てる。

KANATA（画像の外注）は請求書が来て銀行振込。カード明細にも卸の仕入にも
出てこないので、どこからも拾えていなかった（2026-06〜11で¥248,000が
損益表から丸ごと抜けていた）。

マネーフォワードが楽天銀行の明細を毎日集めているので、そこから拾う。
振込名義で見分ける。KANATAは「タナカ チカ」名義。

支払いは月末締め翌月払い（毎月1日ごろの振込）。卸のPAY_TERMSと同じ
考え方で、出金月の前月の費用として立てる。

手で入れた行は上書きしない。同じ月に手入力があれば、そちらを正とする
（請求書を見て入れたほうが確かなので）。
"""
from collections import defaultdict
from typing import Dict, List

from sqlalchemy.orm import Session

from app.models.card_expense import ManualExpense
from app.services.bank_reconcile import _norm

# 振込名義に含まれる文字 → (損益表の項目, 区分, 販路)
#   販路 … rakuten / amazon / both
#   KANATAはAmazonが大半（2026-11の請求書は品目が全部Amazonの商品だった）。
#   楽天のy系が混じった月は、画面で比率を直す
OUTSOURCE_PATTERNS = [
    (("タナカチカ",), "KANATA外注費", "cogs", "amazon"),
]

SOURCE = "bank"


def _prev_ym(ym: str) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


def match_item(content: str):
    """振込の文面から、どの外注先かを見分ける。"""
    t = _norm(content)
    for words, item, group, channel in OUTSOURCE_PATTERNS:
        if all(w in t for w in words):
            return item, group, channel
    return None


def rows_from_mf(transactions: List[dict]) -> Dict[tuple, dict]:
    """(費用の月, 項目) → {amount, group, channel, refs}。

    同じ月に2回振り込んでいればまとめる。
    """
    out: Dict[tuple, dict] = {}
    for t in transactions:
        if (t.get("side") or "") != "EXPENSE":
            continue
        hit = match_item(t.get("content") or "")
        if not hit:
            continue
        item, group, channel = hit
        try:
            amt = int(t.get("value") or 0)
        except (TypeError, ValueError):
            continue
        if amt <= 0:
            continue
        day = (t.get("date") or "")[:10]
        if len(day) != 10:
            continue
        ym = _prev_ym(day[:7])          # 月末締め翌月払い
        key = (ym, item)
        cur = out.setdefault(key, {"amount": 0.0, "group": group,
                                   "channel": channel, "refs": []})
        cur["amount"] += float(amt)
        cur["refs"].append(f"{day}|{amt}")
    return out


def apply(db: Session, transactions: List[dict]) -> dict:
    """損益表の手入力の表に、自動の行として立てる。

    同じ(月, 項目)の自動行があれば金額を入れ替える。手入力の行がある
    月は触らない（請求書を見て入れたほうが確かなので）。
    """
    want = rows_from_mf(transactions)
    added, updated, skipped = [], [], []
    for (ym, item), v in sorted(want.items()):
        manual = (db.query(ManualExpense)
                  .filter(ManualExpense.ym == ym, ManualExpense.item == item,
                          ManualExpense.source != SOURCE).first())
        if manual is not None:
            skipped.append({"ym": ym, "item": item, "why": "手入力があります"})
            continue
        ref = ",".join(v["refs"])
        row = (db.query(ManualExpense)
               .filter(ManualExpense.ym == ym, ManualExpense.item == item,
                       ManualExpense.source == SOURCE).first())
        note = f"銀行の出金から（{ref}・出金月の前月に計上）"
        if row is None:
            db.add(ManualExpense(
                ym=ym, group=v["group"], item=item, amount=v["amount"],
                note=note, recurring=False, taxable=True,
                source=SOURCE, ref=ref, channel=v["channel"]))
            added.append({"ym": ym, "item": item, "amount": v["amount"]})
        elif round(row.amount or 0) != round(v["amount"]) or row.ref != ref:
            before = row.amount
            row.amount = v["amount"]
            row.note = note
            row.ref = ref
            row.channel = v["channel"]
            updated.append({"ym": ym, "item": item,
                            "before": before, "after": v["amount"]})
    db.commit()
    return {"added": added, "updated": updated, "skipped": skipped,
            "months": len(want)}
