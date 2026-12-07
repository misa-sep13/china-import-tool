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
    # 経常利益の下。6月決算なので月次は概算でよい
    "tax": "法人税等",
}

# 利益表で使っていた行。手入力の候補として画面に出す
MANUAL_SUGGEST = [
    ("sales", "メルカリ"),
    ("cogs", "KANATA外注費"), ("fixed", "家賃（就労支援倉庫）"),
    # 人件費・社保は、売れても売れなくても同じだけ出ていくので固定費。
    # 変動費に入れておくと限界利益（固定費をまかなえているか）が読めない
    ("fixed", "人件費"), ("fixed", "役員報酬"), ("fixed", "通勤手当"),
    ("fixed", "社保・雇保"), ("fixed", "法定福利費"),
    ("variable", "振込手数料"), ("variable", "別納送料"), ("variable", "EMS通関料"),
    ("variable", "郵便書簡"), ("variable", "送料用切手代"), ("variable", "材料費"),
    ("variable", "雑費"),
    # 在庫評価減・廃棄は、売った物の原価と同じ性質なので売上原価に入れる
    ("cogs", "在庫評価減（廃棄・値引処分）"), ("cogs", "廃棄損（商品の不良）"),
    ("fixed", "その他固定費"),
    ("non_op_in", "ヤマト補填"), ("non_op_in", "雑収入"),
    ("non_op_out", "支払利息"),
    ("tax", "法人税等（概算）"),
]


# 消費税がかからない項目（金額をそのまま使う）
NON_TAXABLE_WORDS = ("人件費", "給与", "給料", "役員報酬", "社保", "雇保", "保険料",
                     "利息", "補填", "租税公課", "家賃")


def _default_taxable(item: str) -> bool:
    """手入力の行の既定。家賃は住まいなら非課税だが、倉庫・事務所は課税。

    就労支援の倉庫代は課税なので「家賃」の語だけでは決めない（倉庫・事務所なら課税）。
    """
    t = item or ""
    if "倉庫" in t or "事務所" in t:
        return True
    return not any(w in t for w in NON_TAXABLE_WORDS)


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
            db.add(CardTransaction(source="csv", **r))
            added += 1
            continue
        for k, v in r.items():
            if k == "category" and cur.category_manual:
                continue
            setattr(cur, k, v)
        cur.source = "csv"
        updated += 1
    yms = sorted({r["ym"] for r in rows})
    # 同じ月にマネーフォワードから入れた仮置きがあれば消す。
    # CSVのほうが中身が多い（決済ID・通貨・外貨・保有者・明細URL）ので、
    # 残すと同じ利用が2行になってしまう
    dropped = 0
    if yms:
        dropped = (db.query(CardTransaction)
                   .filter(CardTransaction.ym.in_(yms),
                           CardTransaction.source == "mf")
                   .delete(synchronize_session=False))
    db.commit()
    return {"ok": True, "found": len(seen), "added": added, "updated": updated,
            "months": yms, "replaced_mf": dropped}


@router.post("/card/import-mf")
def card_import_mf(start_date: str, end_date: str, dry_run: bool = False,
                   db: Session = Depends(get_db)):
    """UPSIDERの利用明細を、CSVの代わりにマネーフォワードから入れる。

    CSVの取り込み（/card/import）はそのまま残してある。CSVを入れた月は
    こちらが手を出さないので、二重にはならない。

    三井住友カード（建設用）は扱わない。物販の損益表に入れないため。

    dry_run=true なら保存せずに、何が入るかだけ返す。
    """
    from datetime import date as _date
    from app.services import card_mf
    from app.services import moneyforward as mf

    try:
        s = _date.fromisoformat(start_date)
        e = _date.fromisoformat(end_date)
    except ValueError:
        raise HTTPException(400, "日付は 2026-11-01 の形で指定してください")
    if e < s:
        raise HTTPException(400, "終わりの日が始まりより前になっています")
    if (e - s).days > 366:
        raise HTTPException(400, "一度に取れるのは366日までです。年で分けてください")

    try:
        acc = mf.find_account(card_mf.ACCOUNT_NAME)
        if not acc:
            raise HTTPException(
                400, f"マネーフォワードに「{card_mf.ACCOUNT_NAME}」の連携が見つかりません")
        txs = mf.transactions(start_date, end_date)
    except mf.MFError as ex:
        raise HTTPException(400, str(ex))

    ids = mf.account_id_set(acc)
    mine = [t for t in txs if mf.belongs_to(t, ids)]
    rows = card_mf.rows_from_mf(mine, card_mf.sub_account_names(acc))

    skip = card_mf._csv_months(db, {r["ym"] for r in rows})
    have = set()
    if rows:
        have = {k for (k,) in db.query(CardTransaction.key).filter(
            CardTransaction.key.in_([r["key"] for r in rows])).all()}

    by_cat: dict = defaultdict(float)
    for r in rows:
        if r["ym"] not in skip:
            by_cat[r["category"]] += r["amount"]

    result = {"ok": True, "source": "moneyforward", "account": acc.get("name"),
              "scanned": len(txs), "in_account": len(mine), "found": len(rows),
              "skipped_months": sorted(skip),
              "by_category": {k: round(v) for k, v in by_cat.items()},
              "rows": [{"used_on": r["used_on"], "merchant": r["merchant"],
                        "amount": r["amount"], "card": r["card_name"],
                        "category": r["category"],
                        "new": r["key"] not in have and r["ym"] not in skip}
                       for r in rows]}
    if dry_run:
        result["dry_run"] = True
        result["added"] = 0
        return result

    result.update(card_mf.apply(db, rows))
    return result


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
        "non_taxable": bool(t.non_taxable), "source": t.source or "csv",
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


class CardTaxIn(BaseModel):
    key: str
    non_taxable: bool
    # 同じ利用先の行（ほかの月も）をまとめて同じ扱いにする
    same_merchant: bool = False


@router.patch("/card/tax")
def card_set_tax(data: CardTaxIn, db: Session = Depends(get_db)):
    """その利用に消費税がかかるかどうかを決める。

    郵便局の窓口払いは、切手・郵便書簡なら非課税、ゆうパックなどの
    運賃なら課税で、利用先の名前では区別できない。中身を知っている
    本人が1行ずつ印を付ける。

    same_merchant は、クリックポストのように中身がいつも同じ利用先で
    まとめて決めるためのもの。郵便局のように分かれるものには使わない。
    """
    t = db.query(CardTransaction).filter(CardTransaction.key == data.key).first()
    if not t:
        raise HTTPException(404, "明細が見つかりません")
    targets = [t]
    if data.same_merchant:
        targets = db.query(CardTransaction).filter(
            CardTransaction.merchant == t.merchant).all()
    for x in targets:
        x.non_taxable = bool(data.non_taxable)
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
    taxable: Optional[bool] = None
    channel: Optional[str] = None   # rakuten / amazon / both


def _manual_out(r: ManualExpense) -> dict:
    return {"id": r.id, "ym": r.ym, "group": r.group, "item": r.item,
            "amount": r.amount or 0, "note": r.note or "",
            "recurring": bool(r.recurring),
            "taxable": r.taxable is not False,
            "source": r.source or "manual", "ref": r.ref,
            "channel": r.channel or "rakuten"}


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
                      note=data.note, recurring=bool(data.recurring),
                      taxable=(data.taxable if data.taxable is not None
                               else _default_taxable(data.item)),
                      channel=(data.channel or "rakuten"), source="manual")
    db.add(r)
    db.commit()
    db.refresh(r)
    return _manual_out(r)


@router.patch("/manual/{row_id}")
def manual_update(row_id: int, data: ManualIn, db: Session = Depends(get_db)):
    r = db.query(ManualExpense).filter(ManualExpense.id == row_id).first()
    if not r:
        raise HTTPException(404, "行が見つかりません")
    for k in ("group", "item", "amount", "note", "recurring", "taxable",
              "channel"):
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
                             note=s.note, recurring=True, taxable=s.taxable))
        n += 1
    db.commit()
    return {"ok": True, "copied": n}


# ---------- 損益表 ----------

@router.get("/pl")
def profit_and_loss(ym: str, tax: str = "ex", db: Session = Depends(get_db)):
    """その月の損益表。楽天利益表と同じ並び（売上 → 原価 → 変動費 → 固定費 → 営業外）。

    tax="ex"（既定）… 全部を税抜に揃える（決算と同じ見方）
    tax="inc"         … 全部を税込に揃える（請求額・支払額と見比べる用）

    取り込んだ数字の基準は項目で違うので、行ごとに揃える。
      売上（楽天・Amazon）… 税込で入っている
      中国輸入の原価・関税・代行の月会費・外貨のカード払い … 消費税がかからない（どちらでも同じ）
      メーカー品の原価・楽天の手数料・ヤマト送料 … 税抜で入っている
      就労支援作業代・国内のカード払い・手入力（課税） … 税込（払った額）で入っている
    各行に「どこから取った数字か」を付ける。空の行は出さない。
    """
    from app.api.routes.accounting import monthly_summary
    from app.models.welfare import WelfarePackingOrder

    R = 1.1
    inc_mode = tax == "inc"

    def from_inc(v):   # 税込で入っている数字
        return v if inc_mode else v / R

    def from_ex(v):    # 税抜で入っている数字
        return v * R if inc_mode else v

    s = next((x for x in monthly_summary(months=36, db=db)["months"] if x["ym"] == ym), None)

    sections = {k: [] for k in ("sales", "cogs", "variable", "fixed",
                                "non_op_in", "non_op_out", "tax")}

    def add(sec, label, amount, source, note="", details=None):
        if amount is None or round(amount) == 0:
            return
        # 販路ごとにまとめて見せるための印。行の名前から決める
        # （「楽天 広告」「Amazon 広告」のように頭に販路が付いている）
        ch = ("rakuten" if label.startswith("楽天") else
              "amazon" if label.startswith("Amazon") else "")
        sections[sec].append({"label": label, "amount": round(amount),
                              "source": source, "note": note, "ch": ch,
                              # ▼で開く内訳。合計と同じ基準（税抜／税込）に揃えてある
                              "details": [x for x in (details or [])
                                          if x.get("head") or x.get("amount") is None
                                          or round(x["amount"]) != 0]})

    def d(label, amount, note="", head=False):
        return {"label": label, "amount": None if amount is None else round(amount),
                "note": note, "head": head}

    from app.models.billing_line import BillingLine
    from app.models.taotaro_transaction import TaotaroTransaction

    def bill_sum(source, buckets):
        """請求書の合計。中身は税抜で入っているので、税込のときだけ戻す。"""
        tot = 0.0
        for b in db.query(BillingLine).filter(BillingLine.source == source,
                                              BillingLine.ym == ym,
                                              BillingLine.bucket.in_(buckets)):
            tot += (b.amount or 0) * (R if (inc_mode and b.taxable is not False) else 1)
        return tot

    def bill_details(source, buckets):
        """請求書の行を品目ごとに。楽天・ヤマトとも税抜で入っている。"""
        agg: dict = defaultdict(float)
        for b in db.query(BillingLine).filter(BillingLine.source == source,
                                              BillingLine.ym == ym,
                                              BillingLine.bucket.in_(buckets)):
            nm = (b.name or b.bucket or "").strip()
            agg[nm] += (b.amount or 0) * (R if (inc_mode and b.taxable is not False) else 1)
        return [d(k, v) for k, v in sorted(agg.items(), key=lambda x: -x[1])]

    PNAMES = {"goods": "商品代", "domestic": "中国国内送料", "agency": "代行手数料",
              "international": "国際送料", "customs_fee": "通関手数料", "duty": "関税"}

    has_sales = bool(s and s.get("has_rakuten_sales"))
    if s:
        add("sales", "楽天", from_inc(s["sales_rakuten"]), "楽天の売上管理",
            "" if has_sales else "楽天の売上がまだ取り込まれていません")
        add("sales", "Amazon", from_inc(s["sales_amazon"]), "Amazonの売上")
        if s.get("cogs") is not None:
            china = s.get("china_cogs") or 0
            manu = s.get("manu_cogs") or 0
            amz = s.get("amazon_cogs") or 0
            manu_v = from_ex(manu)
            det = [d("中国輸入（楽天向け）", china, head=True),
                   d("　期首在庫", s.get("inventory_begin"))]
            for k, v in (s.get("purchase") or {}).items():
                det.append(d(f"　＋ 仕入 {PNAMES.get(k, k)}", v))
            det.append(d("　− 期末在庫", s.get("inventory_end")))
            inv_ok = s.get("manu_method") == "inventory"
            det.append(d("メーカー品", manu_v, head=True,
                         note="" if inv_ok else "在庫の記録が無いので、売れた数×原価で出しています"))
            if inv_ok:
                det.append(d("　期首在庫", from_ex(s.get("manu_inventory_begin") or 0)))
                for sup, x in (s.get("manu_by_supplier") or {}).items():
                    det.append(d(f"　＋ 仕入 {sup or '取引先が未設定の入荷'}",
                                 from_ex(x.get("used") or 0),
                                 note={"bank": "銀行の出金", "bank_invoice": "請求書（銀行で確認）",
                                       "invoice": "請求書", "receipt": "入荷履歴"}.get(
                                     x.get("source"), "")))
                det.append(d("　− 期末在庫", from_ex(s.get("manu_inventory_end") or 0)))
            amz_ok = s.get("amazon_method") == "inventory"
            det.append(d("Amazon向け", amz, head=True,
                         note="" if amz_ok else "Amazonの在庫の記録がまだ無いので、仕入は全部在庫に積んでいます"))
            if amz_ok:
                det.append(d("　期首在庫", s.get("amazon_inventory_begin")))
                for k, v in (s.get("purchase_amazon") or {}).items():
                    det.append(d(f"　＋ 仕入 {PNAMES.get(k, k)}", v))
                det.append(d("　− 期末在庫", s.get("amazon_inventory_end")))
            add("cogs", "売上原価（期首＋仕入−期末）", china + manu_v + amz, "月次サマリー",
                f"中国輸入 {round(china):,}／メーカー品 {round(manu_v):,}／Amazon {round(amz):,}",
                details=det)
        sga = s.get("sga") or {}
        src = s.get("sga_source") or {}
        from_card = src.get("shipping") == "card"
        add("variable", "ヤマト送料", from_ex(sga.get("shipping") or 0),
            "カードの引き落ち" if from_card else "ヤマトの請求書",
            ("請求書がまだ入っていません。カードの引き落ち（翌月7日・税込）を"
             "÷1.1して立てています。請求書を書類タブに入れると実額に変わります"
             if from_card else ""),
            details=bill_details("yamato", ["shipping"]))
        # 売上に連れて動くものは変動費、動かないものは固定費に分ける。
        # 楽天の手数料・広告は「固定費」に入れていたが、売れれば増え
        # 売れなければ減るものなので変動費。出店料（毎月同じ額）だけ固定費に残す。
        # Amazonの手数料と同じ扱いにそろえて、販路を同じ土俵で比べられるようにする
        bill_ok = src.get("platform_fee") == "invoice"
        rent = bill_sum("rakuten_rms", ["rent"]) if bill_ok else 0.0
        add("fixed", "楽天 出店料", rent, "楽天の内訳書",
            details=bill_details("rakuten_rms", ["rent"]))
        add("variable", "楽天 決済・システム利用料など",
            from_ex(sga.get("platform_fee") or 0) - rent,
            "楽天の内訳書" if bill_ok else "率からの見込み",
            "" if bill_ok else "内訳書が無いので出店料と分けられていません",
            details=(bill_details("rakuten_rms", ["payment_fee", "system_fee", "other"])
                     if bill_ok else []))
        add("variable", "楽天 広告（RPPなど）", from_ex(sga.get("ad") or 0),
            "楽天の内訳書" if src.get("ad") == "invoice" else "広告の実績",
            details=bill_details("rakuten_rms", ["ad"]) if src.get("ad") == "invoice" else [])
        # ポイント原資は消費税がかからない（クーポンも含めて分けられないので非課税として扱う）
        add("variable", "楽天 ポイント・クーポン", sga.get("promo") or 0,
            "楽天の内訳書" if src.get("promo") == "invoice" else "見込み",
            details=bill_details("rakuten_rms", ["promo"]) if src.get("promo") == "invoice" else [])

        # Amazonの手数料・広告・返金（お金の記録から。発生した月で計上）
        az = s.get("amazon_fees") or {}
        add("variable", "Amazon 販売手数料", from_inc(az.get("commission") or 0),
            "Amazonのお金の記録")
        add("variable", "Amazon FBA配送代行手数料", from_inc(az.get("fba") or 0),
            "Amazonのお金の記録")
        add("variable", "Amazon 在庫保管料", from_inc(az.get("storage") or 0),
            "Amazonのお金の記録", "10〜12月は繁忙期料金で高くなります")
        add("variable", "Amazon 広告", from_ex(az.get("ads") or 0),
            "Amazonの広告API")
        add("variable", "Amazon ポイント", from_inc(az.get("points") or 0),
            "Amazonのお金の記録")
        add("variable", "Amazon その他の手数料", from_inc(az.get("fee_other") or 0),
            "Amazonのお金の記録", "Vine手数料・返送料など")
        add("variable", "Amazon 返金（売上の戻し）", from_inc(az.get("refund") or 0),
            "Amazonのお金の記録")
        add("variable", "Amazon 返金関連の手数料調整", from_inc(az.get("refund_fees") or 0),
            "Amazonのお金の記録")
        add("variable", "Amazon 新商品特典（手数料の割引）",
            from_inc(az.get("incentive") or 0), "Amazonのお金の記録",
            "費用のマイナス。特典が切れたらこのぶん増えます")
        # 代行の月会費など（元建て。その月のレートで円に）
        rate = s.get("rate") or 0
        fee_agg: dict = defaultdict(float)
        for t in db.query(TaotaroTransaction).filter(TaotaroTransaction.ym == ym,
                                                     TaotaroTransaction.category == "fee"):
            fee_agg[(t.action or "その他").strip()] += -(t.money or 0) * rate
        add("fixed", "代行（タオタロウ）の月会費など", sga.get("fixed") or 0, "タオタロウの明細",
            details=[d(k, v) for k, v in sorted(fee_agg.items(), key=lambda x: -x[1])])

    # 就労支援の作業代（作業依頼の金額。税込）
    orders = db.query(WelfarePackingOrder).filter(WelfarePackingOrder.order_month == ym).all()
    work = sum((o.amount or 0) for o in orders)
    add("cogs", "就労支援作業代", from_inc(work), "就労支援の作業依頼",
        details=[d(f"{(o.order_date or '')[5:]} {o.name_jp or o.sku or ''} × {o.set_count or 0}",
                   from_inc(o.amount or 0)) for o in orders])

    # カード。円での国内の支払いは税込、外貨払い（海外のサービス）は消費税なし
    card: dict = defaultdict(float)
    card_rows: dict = defaultdict(list)
    card_unknown = 0
    for t in (db.query(CardTransaction).filter(CardTransaction.ym == ym)
              .order_by(CardTransaction.used_on)):
        amt = t.amount or 0
        foreign = (t.currency or "JPY") != "JPY"
        # 外貨払いと、印を付けた非課税の利用は、税の出し入れをしない
        v = amt if (foreign or t.non_taxable) else from_inc(amt)
        card[t.category] += v
        notes = []
        if foreign and t.fx_amount:
            notes.append(f"{t.fx_amount:g} {t.currency}（消費税なし）")
        if t.non_taxable:
            notes.append("非課税")
        if t.note:
            notes.append(t.note)
        card_rows[t.category].append(d(f"{(t.used_on or '')[5:]} {t.merchant}", v,
                                       note=" ".join(notes)))
        if t.category == "unknown":
            card_unknown += 1
    for cat, amt in card.items():
        label, grp = card_statement.CATEGORIES.get(cat, ("未分類", "variable"))
        if grp == "skip":
            continue
        add(grp, label, amt, "UPSIDERカード",
            f"費目が決まっていない明細が{card_unknown}件" if cat == "unknown" else "",
            details=card_rows[cat])

    # 手入力
    for r in db.query(ManualExpense).filter(ManualExpense.ym == ym).order_by(ManualExpense.id):
        v = r.amount or 0
        add(r.group if r.group in sections else "variable", r.item,
            from_inc(v) if r.taxable is not False else v, "手入力", r.note or "")

    tot = {k: sum(x["amount"] for x in v) for k, v in sections.items()}
    sales = tot["sales"]
    gross = sales - tot["cogs"]
    # 限界利益 … 売れたぶんだけ残るお金（粗利 − 変動費）。
    # 固定費をここから払う。固定費が限界利益を超えた月が赤字
    marginal = gross - tot["variable"]
    sga_total = tot["variable"] + tot["fixed"]
    operating = gross - sga_total
    ordinary = operating + tot["non_op_in"] - tot["non_op_out"]
    # 税引後当期純利益。法人税等は手入力（6月決算なので月次は概算）
    net = ordinary - tot["tax"]
    pct = (lambda v: round(v / sales * 100, 1) if sales else None)
    return {
        "ym": ym,
        "tax": "inc" if inc_mode else "ex",
        "has_rakuten_sales": has_sales,
        "card_imported": bool(card),
        "sections": sections,
        "totals": tot,
        "gross_profit": gross, "gross_rate": pct(gross),
        "marginal_profit": marginal, "marginal_rate": pct(marginal),
        "sga": sga_total,
        "operating_profit": operating, "operating_rate": pct(operating),
        "ordinary_profit": ordinary, "ordinary_rate": pct(ordinary),
        "net_profit": net, "net_rate": pct(net),
        "inventory": ({"begin": s.get("inventory_begin"), "end": s.get("inventory_end")}
                      if s else None),
    }
