"""卸の請求書から、楽天マスタの原価を書き換える（メーカー品）。

歯磨き粉は仕入れる会社や時期で単価が変わる（同じ取引先でも請求書ごとに
違うことがある）。社長の決め事：請求書が届くたびに、最後の請求書の単価で
マスタの原価を変える。

  ・原価 ＝ 請求書の単価（税抜）× 1.1 を円に丸めたもの（マスタは税込で持っている）
  ・1枚の請求書に同じ商品が何行かあれば、数量で平均した単価を使う
  ・もっと新しい請求書がすでに入っていれば変えない（古い請求書を後から入れたとき）
  ・その単品を使っているセット（set_components）の原価も、差額×入数だけ動かす
  ・卸商品（発注書の単価）も、同じ取引先の商品なら請求書の単価にそろえる
  ・品名がぴったり当たったものだけ書き換える。似ているだけのもの・当たらないものは
    「要確認」として残し、勝手には変えない（お箸の右手用・左手用のように取り違えが怖い）
  ・書き換えたら、楽天の売価で利益を計算し、赤字・薄利をLINEで知らせる

仕組みを入れた時点より前の書類は、自動では触らない（区切り＝baseline）。
過去ぶんをそろえたいときは latest_plan / apply_latest を画面から使う。
"""
import json
import logging
import re
import unicodedata
from typing import Optional

from sqlalchemy.orm import Session

from app.models.import_permit import ImportPermit
from app.models.rakuten_product import RakutenProduct
from app.models.wholesale import WholesaleItem, WholesaleSupplier
from app.models.wholesale_cost_change import WholesaleCostChange
from app.models.wholesale_invoice import WholesaleInvoiceLine

logger = logging.getLogger("wholesale_cost")

TAX = 1.1
THIN_RATE = 5.0       # 利益率がこれ未満なら「薄利」として知らせる（%）。楽天のメーカー品は5〜9%が多いので5%

# 品名をそろえるときに落とす言葉（メーカー名・容量の言い方など）
_NOISE = ["DENT.", "DENT", "ライオン", "LION", "スリーエム", "3M", "スタンダード", "単品",
          "歯磨きペースト", "ハミガキ", "歯みがき", "F1450", "SYSTEMA", "システマ"]
# 書き方の違うものを1つにそろえる
_SYN = [("コドモ", "KODOMO"), ("KODOMO", "KODOMO"), ("KODOM", "KODOMO"), ("こども", "KODOMO"),
        ("JUNIOR", "ジュニア"), ("HAGUKIPLUSP-PRO", "ハグキプラスPPRO"),
        ("HAGUKIPLUSPPRO", "ハグキプラスPPRO"), ("ブドウ", "ぶどう")]


def name_key(s: str) -> str:
    """請求書と発注書で書き方の違う品名を、突き合わせられる形にする。

    「DENT. チェックアップ スタンダード ﾏｲﾙﾄﾞﾋﾟｭｱﾐﾝﾄ 135g」と
    「チェックアップ マイルドピュアミント 1本」が同じ形になる。
    """
    t = unicodedata.normalize("NFKC", s or "").upper()
    for w in _NOISE:
        t = t.replace(w.upper(), " ")
    t = re.sub(r"\d+\s*(G|ML|本|個)(セット)?", " ", t)
    t = re.sub(r"(?<!\d)500(?!\d)", " ", t)          # 「kodomo 500」の500
    t = re.sub(r"[\s　.・/()（）\-'’]+", "", t)
    for a, b in _SYN:
        t = t.replace(a.upper(), b)
    return t.replace("KODOMOO", "KODOMO")


def _candidates(db: Session) -> dict:
    """{品名の形: {楽天商品id: [卸商品, ...]}}"""
    out: dict = {}
    for wi in db.query(WholesaleItem).filter(WholesaleItem.rakuten_product_id != None).all():  # noqa: E711
        k = name_key(wi.name or "")
        if k:
            out.setdefault(k, {}).setdefault(wi.rakuten_product_id, []).append(wi)
    return out


def match(name: str, cands: dict):
    """(楽天商品id, 卸商品の一覧, 'exact'|'near'|'none', 似ている商品名)"""
    import difflib
    k = name_key(name)
    hit = cands.get(k)
    if hit and len(hit) == 1:
        rid = next(iter(hit))
        return rid, hit[rid], "exact", ""
    if hit:   # 同じ形の品名が別々の楽天商品に結び付いている
        return None, [], "near", " / ".join(w[0].name for w in hit.values())
    best = sorted(((difflib.SequenceMatcher(None, k, ck).ratio(), ck) for ck in cands),
                  reverse=True)
    if best and best[0][0] >= 0.75:
        names = [w[0].name for w in cands[best[0][1]].values()]
        return None, [], "near", " / ".join(names)
    return None, [], "none", ""


def _commission(db: Session) -> float:
    from app.models.rakuten_settings import RakutenSettings
    s = db.query(RakutenSettings).first()
    return (s.commission_rate if s and s.commission_rate else 0.12)


def profit_of(p: RakutenProduct, cost: Optional[float], rate: float):
    """楽天の在庫・損益一覧と同じ式。売価 − 原価 − 手数料 − 送料。"""
    sell = p.selling_price
    if not sell:
        return None, None
    ship = p.shipping_fee if p.shipping_fee is not None else 180
    pr = round(sell - (cost or 0) - round(sell * rate) - ship)
    return pr, round(pr / sell * 100, 1)


def _sets_using(db: Session, sku: str) -> list:
    """その単品を使っているセット [(セット商品, 入数)]"""
    out = []
    for sp in db.query(RakutenProduct).filter(RakutenProduct.set_components != None).all():  # noqa: E711
        try:
            comps = json.loads(sp.set_components or "[]") or []
        except ValueError:
            continue
        n = sum(int(c.get("qty") or 1) for c in comps if str(c.get("sku") or "") == sku)
        if n:
            out.append((sp, n))
    return out


def _latest_issued(db: Session, sku: str) -> str:
    r = (db.query(WholesaleCostChange.issued)
         .filter(WholesaleCostChange.rakuten_sku == sku, WholesaleCostChange.kind == "single",
                 WholesaleCostChange.status.in_(["applied", "same"]))
         .order_by(WholesaleCostChange.issued.desc()).first())
    return (r[0] or "") if r else ""


def baseline_id(db: Session) -> int:
    """区切り。初めて動いたときの最後の書類の番号を残し、それより前は自動では触らない。"""
    b = db.query(WholesaleCostChange).filter(WholesaleCostChange.status == "baseline").first()
    if b:
        return b.document_id or 0
    last = (db.query(ImportPermit.id).filter(ImportPermit.kind == "wholesale")
            .order_by(ImportPermit.id.desc()).first())
    bid = last[0] if last else 0
    db.add(WholesaleCostChange(document_id=bid, status="baseline",
                               note="この番号までの書類は、自動では原価を変えない"))
    db.commit()
    return bid


def _group_lines(lines: list) -> list:
    """同じ品名の行をまとめ、数量で平均した単価にする。"""
    by: dict = {}
    for ln in lines:
        k = name_key(ln.name or "")
        g = by.setdefault(k, {"name": ln.name, "qty": 0, "amount": 0.0,
                              "issued": ln.issued or "", "supplier": ln.supplier,
                              "doc_no": ln.doc_no, "document_id": ln.document_id})
        g["qty"] += ln.qty or 0
        g["amount"] += ln.amount or 0
    out = []
    for g in by.values():
        if g["qty"] > 0 and g["amount"] > 0:
            g["unit"] = round(g["amount"] / g["qty"], 2)
            out.append(g)
    return out


def _apply_group(db: Session, g: dict, cands: dict, rate: float, sup_ids: dict,
                 force: bool = False) -> list:
    """1品目ぶん。書いた記録（WholesaleCostChange）の一覧を返す。"""
    base = dict(document_id=g["document_id"], supplier=g["supplier"], doc_no=g["doc_no"],
                issued=g["issued"], line_name=g["name"], unit_price=g["unit"], qty=g["qty"])
    rid, wis, how, similar = match(g["name"], cands)
    if not rid:
        row = WholesaleCostChange(**base, status=("near" if how == "near" else "unmatched"),
                                  note=(f"似ている商品：{similar}" if similar else
                                        "マスタ（卸商品）に当たる商品がありません"))
        db.add(row)
        return [row]
    p = db.get(RakutenProduct, rid)
    if not p:
        row = WholesaleCostChange(**base, status="unmatched", note="結び付いた楽天商品が消えています")
        db.add(row)
        return [row]
    new = float(round(g["unit"] * TAX))
    old = p.cost_jpy
    latest = _latest_issued(db, p.sku)
    if latest and g["issued"] and g["issued"] < latest and not force:
        row = WholesaleCostChange(**base, rakuten_sku=p.sku, rakuten_name=p.name,
                                  old_cost=old, new_cost=new, status="older",
                                  note=f"{latest} の請求書がもう入っているので変えません")
        db.add(row)
        return [row]
    rows = []
    status = "same" if old is not None and abs(old - new) < 0.5 else "applied"
    pr, prr = profit_of(p, new, rate)
    rows.append(WholesaleCostChange(**base, rakuten_sku=p.sku, rakuten_name=p.name,
                                    old_cost=old, new_cost=new, status=status,
                                    selling_price=p.selling_price, profit=pr, profit_rate=prr))
    if status == "applied":
        p.cost_jpy = new
        # セットは差額×入数だけ動かす（梱包などを足してあるセットも崩さない）
        for sp, n in _sets_using(db, p.sku):
            if old is None or sp.cost_jpy is None:
                continue
            s_old = sp.cost_jpy
            s_new = float(round(s_old + n * (new - old)))
            sp.cost_jpy = s_new
            spr, sprr = profit_of(sp, s_new, rate)
            rows.append(WholesaleCostChange(**base, rakuten_sku=sp.sku, rakuten_name=sp.name,
                                            kind="set", old_cost=s_old, new_cost=s_new,
                                            status="applied", selling_price=sp.selling_price,
                                            profit=spr, profit_rate=sprr,
                                            note=f"{p.sku} ×{n}"))
    # 発注書の単価も、同じ取引先の卸商品なら請求書にそろえる
    sid = sup_ids.get(g["supplier"])
    for wi in wis:
        if sid and wi.supplier_id == sid and abs((wi.unit_price or 0) - g["unit"]) >= 0.5:
            wi.unit_price = g["unit"]
    for r in rows:
        db.add(r)
    return rows


def apply_docs(db: Session, doc_ids: Optional[list] = None, force: bool = False) -> dict:
    """書類ごとに原価を書き換える。doc_ids を省くと、区切りより後でまだ見ていない書類ぜんぶ。"""
    bid = baseline_id(db)
    seen = {r[0] for r in db.query(WholesaleCostChange.document_id)
            .filter(WholesaleCostChange.status != "baseline").distinct()}
    q = db.query(WholesaleInvoiceLine)
    if doc_ids:
        q = q.filter(WholesaleInvoiceLine.document_id.in_(doc_ids))
    else:
        q = q.filter(WholesaleInvoiceLine.document_id > bid)
    by_doc: dict = {}
    for ln in q.all():
        if ln.document_id in seen and not force:
            continue
        by_doc.setdefault(ln.document_id, []).append(ln)
    if not by_doc:
        return {"documents": 0, "changes": [], "review": [], "alerts": []}
    cands = _candidates(db)
    rate = _commission(db)
    sup_ids = {s.name: s.id for s in db.query(WholesaleSupplier).all()}
    rows = []
    # 古い請求書から順に。最後に入った請求書の単価が残る
    for did in sorted(by_doc, key=lambda d: (by_doc[d][0].issued or "", d)):
        if force:
            db.query(WholesaleCostChange).filter(WholesaleCostChange.document_id == did,
                                                 WholesaleCostChange.status != "baseline").delete()
        for g in _group_lines(by_doc[did]):
            rows += _apply_group(db, g, cands, rate, sup_ids, force=force)
    db.commit()
    out = summarize(rows)
    out["documents"] = len(by_doc)
    try:
        notify(out)
    except Exception as e:
        logger.warning(f"[wholesale-cost] 知らせられませんでした: {e}")
    return out


def _row(r: WholesaleCostChange) -> dict:
    return {"id": r.id, "document_id": r.document_id, "supplier": r.supplier, "doc_no": r.doc_no,
            "issued": r.issued, "line_name": r.line_name, "unit_price": r.unit_price, "qty": r.qty,
            "sku": r.rakuten_sku, "name": r.rakuten_name, "kind": r.kind,
            "old_cost": r.old_cost, "new_cost": r.new_cost, "status": r.status,
            "selling_price": r.selling_price, "profit": r.profit, "profit_rate": r.profit_rate,
            "note": r.note,
            "created_at": r.created_at.isoformat() if r.created_at else None}


def _alert(r: dict) -> str:
    if r.get("profit") is None:
        return ""
    if r["profit"] < 0:
        return "赤字"
    if (r.get("profit_rate") or 0) < THIN_RATE:
        return "薄利"
    return ""


def summarize(rows: list) -> dict:
    ds = [_row(r) for r in rows]
    for d in ds:
        d["alert"] = _alert(d)
    return {
        "changes": [d for d in ds if d["status"] == "applied"],
        "same": [d for d in ds if d["status"] == "same"],
        "older": [d for d in ds if d["status"] == "older"],
        "review": [d for d in ds if d["status"] in ("near", "unmatched")],
        "alerts": [d for d in ds if d["status"] in ("applied", "same") and d["alert"]],
    }


def notify(out: dict) -> None:
    """原価を変えたら LINE で知らせる。赤字・薄利は先頭に。"""
    from app.services import secretary_line
    ch, rv = out.get("changes") or [], out.get("review") or []
    if not ch and not rv and not out.get("alerts"):
        return
    lines = ["🧾卸の請求書から原価を更新しました"]
    al = out.get("alerts") or []
    if al:
        lines.append("")
        lines.append("⚠️利益の確認")
        for d in al:
            lines.append(f"・{d['alert']}：{d['name'][:24]}（{d['sku']}）売価{int(d['selling_price'] or 0):,}円・"
                         f"原価{int(d['new_cost'] or 0):,}円 → 利益{int(d['profit']):,}円（{d['profit_rate']}%）")
    singles = [d for d in ch if d["kind"] == "single"]
    if singles:
        lines.append("")
        for d in singles:
            o = f"{int(d['old_cost']):,}" if d["old_cost"] is not None else "空"
            lines.append(f"・{d['name'][:24]}：{o}円 → {int(d['new_cost']):,}円（{d['supplier']} {d['issued']}）")
        n_set = len([d for d in ch if d["kind"] == "set"])
        if n_set:
            lines.append(f"（セット {n_set}件の原価も合わせて変えました）")
    if rv:
        lines.append("")
        lines.append(f"要確認 {len(rv)}件（マスタの商品と結び付けられませんでした）：" +
                     "、".join(d["line_name"][:20] for d in rv[:5]))
    lines.append("")
    lines.append("▼ 卸の請求書\nhttps://misa-sep13.github.io/china-import-tool/#/accounting?tab=wholesale")
    if secretary_line.is_configured():
        secretary_line.push("\n".join(lines))


def recent(db: Session, limit: int = 200) -> dict:
    rows = (db.query(WholesaleCostChange).filter(WholesaleCostChange.status != "baseline")
            .order_by(WholesaleCostChange.id.desc()).limit(limit).all())
    ds = [_row(r) for r in rows]
    for d in ds:
        d["alert"] = _alert(d)
    return {"rows": ds}


def latest_plan(db: Session) -> dict:
    """過去ぶん：商品ごとに一番新しい請求書の単価と、今のマスタの原価の差（書き換えない）。"""
    cands = _candidates(db)
    rate = _commission(db)
    best: dict = {}
    review = {}
    for ln in db.query(WholesaleInvoiceLine).all():
        rid, _w, how, similar = match(ln.name or "", cands)
        if not rid:
            review[ln.name] = {"line_name": ln.name, "status": how, "note": similar}
            continue
        cur = best.get(rid)
        if not cur or (ln.issued or "", ln.document_id or 0) > (cur["issued"], cur["document_id"]):
            best[rid] = {"issued": ln.issued or "", "document_id": ln.document_id or 0,
                         "doc_no": ln.doc_no, "supplier": ln.supplier, "lines": [ln]}
        elif cur and ln.document_id == cur["document_id"]:
            cur["lines"].append(ln)
    out = []
    for rid, b in best.items():
        p = db.get(RakutenProduct, rid)
        if not p:
            continue
        qty = sum(x.qty or 0 for x in b["lines"])
        amt = sum(x.amount or 0 for x in b["lines"])
        if not qty:
            continue
        unit = round(amt / qty, 2)
        new = float(round(unit * TAX))
        pr, prr = profit_of(p, new, rate)
        d = {"sku": p.sku, "name": p.name, "supplier": b["supplier"], "issued": b["issued"],
             "doc_no": b["doc_no"], "unit_price": unit, "old_cost": p.cost_jpy, "new_cost": new,
             "diff": round(new - (p.cost_jpy or 0)), "selling_price": p.selling_price,
             "profit": pr, "profit_rate": prr}
        d["alert"] = _alert(d)
        out.append(d)
    out.sort(key=lambda d: -abs(d["diff"]))
    return {"rows": out, "review": list(review.values())}


def apply_latest(db: Session, skus: Optional[list] = None) -> dict:
    """latest_plan の内容でマスタを書き換える（社長が画面で選んだぶんだけ）。"""
    plan = latest_plan(db)
    want = set(skus or [])
    rate = _commission(db)
    sup_ids = {s.name: s.id for s in db.query(WholesaleSupplier).all()}
    cands = _candidates(db)
    rows = []
    for d in plan["rows"]:
        if want and d["sku"] not in want:
            continue
        if d["old_cost"] is not None and abs(d["diff"]) < 0.5:
            continue
        g = {"name": None, "qty": 0, "amount": 0, "issued": d["issued"], "supplier": d["supplier"],
             "doc_no": d["doc_no"], "document_id": None, "unit": d["unit_price"]}
        # 品名は、その商品に結び付いた請求書の行から取る
        ln = (db.query(WholesaleInvoiceLine).filter(WholesaleInvoiceLine.doc_no == d["doc_no"]).all())
        for x in ln:
            rid, _w, how, _s = match(x.name or "", cands)
            p = db.get(RakutenProduct, rid) if rid else None
            if p and p.sku == d["sku"]:
                g.update(name=x.name, document_id=x.document_id)
                g["qty"] += x.qty or 0
                g["amount"] += x.amount or 0
        if not g["name"]:
            continue
        rows += _apply_group(db, g, cands, rate, sup_ids, force=True)
    db.commit()
    out = summarize(rows)
    try:
        notify(out)
    except Exception as e:
        logger.warning(f"[wholesale-cost] 知らせられませんでした: {e}")
    return out
