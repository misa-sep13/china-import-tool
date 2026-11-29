"""カード明細・手入力の経費・月ごとの損益表。

楽天利益表（Excel）で手で集めていた数字を、月ごとに1枚にまとめる。
  ・売上・原価・楽天の手数料・ヤマト送料 … 月次サマリーと同じ計算をそのまま使う
  ・UPSIDERカードの利用 … CSVを取り込んで費目に振り分ける
  ・就労支援の作業代 … 作業依頼の金額（依頼の月）
  ・人件費・倉庫代・メルカリ売上など … 手入力（毎月同じものは前月から写せる）
"""
from collections import defaultdict
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.card_expense import CardTransaction, ManualExpense
from app.services import card_statement

router = APIRouter(prefix="/accounting", tags=["accounting"])

MANUAL_GROUPS = {
    "sales": "売上（楽天・Amazon以外）",
    "cogs": "仕入・外注",
    "variable": "変動費",
    "fixed": "固定費",
    "non_op_in": "営業外収益",
    "non_op_out": "営業外費用",
}

# 利益表で使っていた行。手入力の候補として画面に出す
MANUAL_SUGGEST = [
    ("sales", "メルカリ"),
    ("cogs", "KANATA外注費"), ("cogs", "就労支援倉庫代"),
    ("variable", "人件費"), ("variable", "通勤手当"), ("variable", "社保・雇保"),
    ("variable", "振込手数料"), ("variable", "別納送料"), ("variable", "EMS通関料"),
    ("variable", "郵便書簡"), ("variable", "送料用切手代"), ("variable", "材料費"),
    ("variable", "廃棄損（商品の不良）"), ("variable", "雑費"),
    ("fixed", "その他固定費"),
    ("non_op_in", "ヤマト補填"), ("non_op_in", "雑収入"),
    ("non_op_out", "支払利息"),
]


# ---------- カード明細 ----------

@router.get("/card/categories")
def card_categories():
    return {"categories": [{"key": k, "label": v[0], "group": v[1]}
                           for k, v in card_statement.CATEGORIES.items()]}


@router.post("/card/import")
async def card_import(files: List[UploadFile] = File(...), db: Session = Depends(get_db)):
    """UPSIDERの利用明細（CSVでも月ごとのZIPでも）を入れる。何度入れても増えない。

    手で費目を直した行は、取り込み直しても費目を上書きしない。
    """
    rows = []
    for f in files:
        try:
            rows += card_statement.parse_upload(f.filename, await f.read())
        except (ValueError, Exception) as e:
            raise HTTPException(400, f"{f.filename}: {e}")
    added = updated = 0
    seen = set()
    for r in rows:
        if r["key"] in seen:
            continue
        seen.add(r["key"])
        cur = db.query(CardTransaction).filter(CardTransaction.key == r["key"]).first()
        if cur is None:
            db.add(CardTransaction(**r))
            added += 1
            continue
        for k, v in r.items():
            if k == "category" and cur.category_manual:
                continue
            setattr(cur, k, v)
        updated += 1
    db.commit()
    yms = sorted({r["ym"] for r in rows})
    return {"ok": True, "found": len(seen), "added": added, "updated": updated,
            "months": yms}


@router.post("/card/reclassify")
def card_reclassify(db: Session = Depends(get_db)):
    """振り分けの決まりを変えたあと、手で決めていない行に決まりを当て直す。"""
    n = 0
    for t in db.query(CardTransaction).filter(CardTransaction.category_manual != True):
        c = card_statement.classify(t.merchant)
        if c != t.category:
            t.category = c
            n += 1
    db.commit()
    return {"ok": True, "changed": n}


@router.get("/card/months")
def card_months(db: Session = Depends(get_db)):
    """月ごと・費目ごとの合計。"""
    m: dict = defaultdict(lambda: defaultdict(float))
    cnt: dict = defaultdict(int)
    unknown: dict = defaultdict(int)
    for t in db.query(CardTransaction).all():
        m[t.ym][t.category] += t.amount or 0
        cnt[t.ym] += 1
        if t.category == "unknown":
            unknown[t.ym] += 1
    out = []
    for ym in sorted(m, reverse=True):
        cats = {k: round(v) for k, v in m[ym].items()}
        counted = sum(v for k, v in m[ym].items()
                      if card_statement.CATEGORIES.get(k, ("", "variable"))[1] != "skip")
        out.append({"ym": ym, "count": cnt[ym], "unknown": unknown[ym],
                    "by_category": cats, "total_counted": round(counted)})
    return {"months": out}


@router.get("/card")
def card_list(ym: str, db: Session = Depends(get_db)):
    rows = (db.query(CardTransaction).filter(CardTransaction.ym == ym)
            .order_by(CardTransaction.used_on.asc()).all())
    return {"rows": [{
        "key": t.key, "used_on": t.used_on, "merchant": t.merchant,
        "amount": t.amount, "currency": t.currency, "fx_amount": t.fx_amount,
        "card_name": t.card_name, "note": t.note, "memo": t.memo,
        "category": t.category, "category_manual": bool(t.category_manual),
    } for t in rows]}


class CardCategoryIn(BaseModel):
    key: str
    category: str
    # 同じ利用先の行（ほかの月も）をまとめて同じ費目にする
    same_merchant: bool = False


@router.patch("/card/category")
def card_set_category(data: CardCategoryIn, db: Session = Depends(get_db)):
    if data.category not in card_statement.CATEGORIES:
        raise HTTPException(400, "費目が違います")
    t = db.query(CardTransaction).filter(CardTransaction.key == data.key).first()
    if not t:
        raise HTTPException(404, "明細が見つかりません")
    targets = [t]
    if data.same_merchant:
        targets = db.query(CardTransaction).filter(
            CardTransaction.merchant == t.merchant).all()
    for x in targets:
        x.category = data.category
        x.category_manual = True
    db.commit()
    return {"ok": True, "changed": len(targets)}


# ---------- 手入力 ----------

class ManualIn(BaseModel):
    ym: Optional[str] = None
    group: Optional[str] = None
    item: Optional[str] = None
    amount: Optional[float] = None
    note: Optional[str] = None
    recurring: Optional[bool] = None


def _manual_out(r: ManualExpense) -> dict:
    return {"id": r.id, "ym": r.ym, "group": r.group, "item": r.item,
            "amount": r.amount or 0, "note": r.note or "",
            "recurring": bool(r.recurring)}


@router.get("/manual")
def manual_list(ym: str, db: Session = Depends(get_db)):
    rows = (db.query(ManualExpense).filter(ManualExpense.ym == ym)
            .order_by(ManualExpense.id.asc()).all())
    return {"rows": [_manual_out(r) for r in rows],
            "groups": MANUAL_GROUPS,
            "suggest": [{"group": g, "item": i} for g, i in MANUAL_SUGGEST]}


@router.post("/manual")
def manual_add(data: ManualIn, db: Session = Depends(get_db)):
    if not data.ym or not (data.item or "").strip():
        raise HTTPException(400, "月と項目は必須です")
    if (data.group or "variable") not in MANUAL_GROUPS:
        raise HTTPException(400, "区分が違います")
    r = ManualExpense(ym=data.ym, group=data.group or "variable",
                      item=data.item.strip(), amount=data.amount or 0,
                      note=data.note, recurring=bool(data.recurring))
    db.add(r)
    db.commit()
    db.refresh(r)
    return _manual_out(r)


@router.patch("/manual/{row_id}")
def manual_update(row_id: int, data: ManualIn, db: Session = Depends(get_db)):
    r = db.query(ManualExpense).filter(ManualExpense.id == row_id).first()
    if not r:
        raise HTTPException(404, "行が見つかりません")
    for k in ("group", "item", "amount", "note", "recurring"):
        v = getattr(data, k)
        if v is not None:
            if k == "group" and v not in MANUAL_GROUPS:
                raise HTTPException(400, "区分が違います")
            setattr(r, k, v)
    db.commit()
    return _manual_out(r)


@router.delete("/manual/{row_id}")
def manual_delete(row_id: int, db: Session = Depends(get_db)):
    db.query(ManualExpense).filter(ManualExpense.id == row_id).delete()
    db.commit()
    return {"ok": True}


def _prev_ym(ym: str) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


@router.post("/manual/copy-prev")
def manual_copy_prev(ym: str, db: Session = Depends(get_db)):
    """前月の「毎月」の行を、その月にまだ無い項目だけ写す。"""
    have = {(r.group, r.item) for r in db.query(ManualExpense).filter(ManualExpense.ym == ym)}
    src = db.query(ManualExpense).filter(ManualExpense.ym == _prev_ym(ym),
                                         ManualExpense.recurring == True).all()
    n = 0
    for s in src:
        if (s.group, s.item) in have:
            continue
        db.add(ManualExpense(ym=ym, group=s.group, item=s.item, amount=s.amount,
                             note=s.note, recurring=True))
        n += 1
    db.commit()
    return {"ok": True, "copied": n}


# ---------- 損益表 ----------

@router.get("/pl")
def profit_and_loss(ym: str, db: Session = Depends(get_db)):
    """その月の損益表。楽天利益表と同じ並び（売上 → 原価 → 変動費 → 固定費 → 営業外）。

    各行に「どこから取った数字か」を付ける。空の行は出さない。
    """
    from app.api.routes.accounting import monthly_summary
    from app.models.welfare import WelfarePackingOrder

    s = next((x for x in monthly_summary(months=36, db=db)["months"] if x["ym"] == ym), None)

    sections = {k: [] for k in ("sales", "cogs", "variable", "fixed", "non_op_in", "non_op_out")}

    def add(sec, label, amount, source, note=""):
        if amount is None:
            return
        if round(amount) == 0:
            return
        sections[sec].append({"label": label, "amount": round(amount),
                              "source": source, "note": note})

    has_sales = bool(s and s.get("has_rakuten_sales"))
    if s:
        add("sales", "楽天", s["sales_rakuten"], "楽天の売上管理",
            "" if has_sales else "楽天の売上がまだ取り込まれていません")
        add("sales", "Amazon", s["sales_amazon"], "Amazonの売上")
        if s.get("cogs") is not None:
            add("cogs", "売上原価（期首＋仕入−期末）", s["cogs"], "月次サマリー",
                f"中国輸入 {s.get('china_cogs') or 0:,}／メーカー品 {s.get('manu_cogs') or 0:,}"
                f"／Amazon {s.get('amazon_cogs') or 0:,}")
        sga = s.get("sga") or {}
        add("variable", "ヤマト送料", sga.get("shipping"), "ヤマトの請求書")
        add("fixed", "楽天 出店料・決済・システム利用料など", sga.get("platform_fee"),
            "楽天の内訳書" if (s.get("sga_source") or {}).get("platform_fee") == "invoice" else "率からの見込み")
        add("fixed", "楽天 広告（RPPなど）", sga.get("ad"),
            "楽天の内訳書" if (s.get("sga_source") or {}).get("ad") == "invoice" else "広告の実績")
        add("fixed", "楽天 ポイント・クーポン", sga.get("promo"),
            "楽天の内訳書" if (s.get("sga_source") or {}).get("promo") == "invoice" else "見込み")
        add("fixed", "代行（タオタロウ）の月会費など", sga.get("fixed"), "タオタロウの明細")

    # 就労支援の作業代（作業依頼の金額）
    work = sum((o.amount or 0) for o in db.query(WelfarePackingOrder)
               .filter(WelfarePackingOrder.order_month == ym))
    add("cogs", "就労支援作業代", work, "就労支援の作業依頼")

    # カード
    card: dict = defaultdict(float)
    card_unknown = 0
    for t in db.query(CardTransaction).filter(CardTransaction.ym == ym):
        card[t.category] += t.amount or 0
        if t.category == "unknown":
            card_unknown += 1
    for cat, amt in card.items():
        label, grp = card_statement.CATEGORIES.get(cat, ("未分類", "variable"))
        if grp == "skip":
            continue
        add(grp, label, amt, "UPSIDERカード",
            f"費目が決まっていない明細が{card_unknown}件" if cat == "unknown" else "")

    # 手入力
    for r in db.query(ManualExpense).filter(ManualExpense.ym == ym).order_by(ManualExpense.id):
        add(r.group if r.group in sections else "variable", r.item, r.amount, "手入力", r.note or "")

    tot = {k: sum(x["amount"] for x in v) for k, v in sections.items()}
    sales = tot["sales"]
    gross = sales - tot["cogs"]
    sga = tot["variable"] + tot["fixed"]
    operating = gross - sga
    ordinary = operating + tot["non_op_in"] - tot["non_op_out"]
    pct = (lambda v: round(v / sales * 100, 1) if sales else None)
    return {
        "ym": ym,
        "has_rakuten_sales": has_sales,
        "card_imported": bool(card),
        "sections": sections,
        "totals": tot,
        "gross_profit": gross, "gross_rate": pct(gross),
        "sga": sga,
        "operating_profit": operating, "operating_rate": pct(operating),
        "ordinary_profit": ordinary,
        "inventory": ({"begin": s.get("inventory_begin"), "end": s.get("inventory_end")}
                      if s else None),
    }
