"""Amazon競合リサーチ。

1商品1行で候補を並べ、リサーチ段階で手に入る情報だけから原価と粗利率を出す。
計算式は app/services/amazon_research_calc.py にまとめてある（画面ごとに
計算がずれないよう、原価はサーバー側で出して保存する）。
"""
import hashlib
import io
import json
import secrets
import urllib.parse
import os
import re
from datetime import datetime, timezone
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import (bindparam as sa_bindparam, func as sa_func,
                        text as sa_text)
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.amazon_research import (
    AmazonResearch, AmazonResearchItem, AmazonResearchSettings,
    AmazonResearchSheet, AmazonResearchSheetBackup, JanCode,
)
from app.models.amazon_research_page import AmazonResearchPage
from app.services import amazon_research_calc as calc

router = APIRouter(prefix="/amazon-research", tags=["amazon-research"])


@router.get("/asin")
def research_asin(asin: str, price: Optional[float] = None):
    """リサーチシートの1行ぶんをSP-APIから取る。

    以前は手元の中継サーバー(127.0.0.1:8765)が担っていたが、入れた人しか
    使えず実際には誰も動かしていなかった。SP-APIは正規のAPIなので
    サーバーから叩ける。ここに寄せて、外注さんの画面でも埋まるようにする。
    """
    from app.services import amazon_api
    return amazon_api.fetch_research_asin(asin, price)


# ---------- 設定 ----------

class SettingsIn(BaseModel):
    gs1_prefix: Optional[str] = None
    brand_name: Optional[str] = None
    brand_ready: Optional[bool] = None
    exchange_rate: Optional[float] = None
    rate_adjust: Optional[float] = None
    china_fixed: Optional[float] = None
    tariff_rate: Optional[float] = None
    pack_factor: Optional[int] = None
    ship_yuan: Optional[float] = None
    ship_mode: Optional[str] = None
    customs_fee_jpy: Optional[float] = None


def _get_settings(db: Session) -> AmazonResearchSettings:
    row = db.query(AmazonResearchSettings).first()
    if row is None:
        # 初期値はタオタロウの実測（もらったツールはラクマート実績だった）
        row = AmazonResearchSettings(
            id=1, exchange_rate=None, rate_adjust=6, china_fixed=0.50,
            tariff_rate=15.4, pack_factor=100, ship_yuan=7.0,
            ship_mode="sea", customs_fee_jpy=2000,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def _settings_out(s: AmazonResearchSettings) -> dict:
    return {
        "exchange_rate": s.exchange_rate,
        "rate_adjust": s.rate_adjust,
        "china_fixed": s.china_fixed,
        "tariff_rate": s.tariff_rate,
        "pack_factor": s.pack_factor,
        "ship_yuan": s.ship_yuan,
        "ship_mode": s.ship_mode,
        "customs_fee_jpy": s.customs_fee_jpy,
        "settle_rate": round(calc.settle_rate(s), 4) if s.exchange_rate else None,
        "rate_updated_at": s.rate_updated_at.isoformat() if s.rate_updated_at else None,
        "gs1_prefix": s.gs1_prefix,
        "brand_name": s.brand_name,
        "brand_ready": bool(s.brand_ready),
    }


@router.get("/settings")
def get_settings(db: Session = Depends(get_db)):
    return _settings_out(_get_settings(db))


@router.put("/settings")
def update_settings(data: SettingsIn, db: Session = Depends(get_db)):
    s = _get_settings(db)
    for f in ("exchange_rate", "rate_adjust", "china_fixed", "tariff_rate",
              "pack_factor", "ship_yuan", "ship_mode", "customs_fee_jpy",
              "gs1_prefix", "brand_name", "brand_ready"):
        v = getattr(data, f, None)
        if v is not None:
            setattr(s, f, v)
    if data.exchange_rate is not None:
        s.rate_updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(s)
    # 前提が変わると全行の原価が変わるので、まとめて計算し直す
    _recalc_all(db, s)
    return _settings_out(s)


# ---------- リサーチ ----------

class ResearchIn(BaseModel):
    name: Optional[str] = None
    note: Optional[str] = None
    is_archived: Optional[bool] = None


@router.get("/researches")
def list_researches(include_archived: bool = False, db: Session = Depends(get_db)):
    q = db.query(AmazonResearch)
    if not include_archived:
        q = q.filter(AmazonResearch.is_archived == False)
    rows = q.order_by(AmazonResearch.id.desc()).all()
    counts = {}
    for r in db.query(AmazonResearchItem).all():
        counts[r.research_id] = counts.get(r.research_id, 0) + 1
    return {"researches": [{
        "id": r.id, "name": r.name, "note": r.note,
        "is_archived": r.is_archived, "item_count": counts.get(r.id, 0),
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]}


@router.post("/researches")
def create_research(data: ResearchIn, db: Session = Depends(get_db)):
    if not (data.name or "").strip():
        raise HTTPException(400, "リサーチ名を入れてください")
    row = AmazonResearch(name=data.name.strip(), note=data.note or "")
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"id": row.id, "name": row.name, "note": row.note, "item_count": 0}


@router.patch("/researches/{research_id:int}")
def update_research(research_id: int, data: ResearchIn, db: Session = Depends(get_db)):
    row = db.query(AmazonResearch).filter(AmazonResearch.id == research_id).first()
    if not row:
        raise HTTPException(404, "リサーチが見つかりません")
    for f in ("name", "note", "is_archived"):
        v = getattr(data, f, None)
        if v is not None:
            setattr(row, f, v)
    db.commit()
    return {"id": row.id, "name": row.name, "is_archived": row.is_archived}


@router.delete("/researches/{research_id:int}")
def delete_research(research_id: int, db: Session = Depends(get_db)):
    row = db.query(AmazonResearch).filter(AmazonResearch.id == research_id).first()
    if not row:
        raise HTTPException(404, "リサーチが見つかりません")
    db.query(AmazonResearchItem).filter(
        AmazonResearchItem.research_id == research_id).delete()
    db.delete(row)
    db.commit()
    return {"deleted": research_id}


# ---------- 候補商品 ----------

class ItemIn(BaseModel):
    research_id: Optional[int] = None
    sort_order: Optional[int] = None
    asin: Optional[str] = None
    image_url: Optional[str] = None
    competitor_name: Optional[str] = None
    monthly_sales: Optional[int] = None
    review_count: Optional[int] = None
    review_rate: Optional[float] = None
    winning_factors: Optional[list] = None
    note: Optional[str] = None
    len_a: Optional[float] = None
    len_b: Optional[float] = None
    len_c: Optional[float] = None
    weight: Optional[float] = None
    size_type: Optional[str] = None
    price: Optional[float] = None
    fulfill: Optional[str] = None
    fee: Optional[float] = None
    seller_count: Optional[int] = None
    spec: Optional[str] = None
    rank_text: Optional[str] = None
    urls_1688: Optional[list] = None
    parts: Optional[list] = None
    options: Optional[list] = None
    pack_factor: Optional[int] = None
    status: Optional[str] = None


_JSON_FIELDS = ("winning_factors", "urls_1688", "parts", "options")


def _item_out(r: AmazonResearchItem, c: dict | None = None) -> dict:
    def jload(v):
        if not v:
            return []
        try:
            d = json.loads(v)
            return d if isinstance(d, list) else []
        except (ValueError, TypeError):
            return []

    d = {
        "id": r.id, "research_id": r.research_id, "sort_order": r.sort_order,
        "asin": r.asin, "image_url": r.image_url,
        "competitor_name": r.competitor_name,
        "monthly_sales": r.monthly_sales, "review_count": r.review_count,
        "review_rate": r.review_rate,
        "winning_factors": jload(r.winning_factors), "note": r.note,
        "len_a": r.len_a, "len_b": r.len_b, "len_c": r.len_c, "weight": r.weight,
        "size_type": r.size_type, "price": r.price, "fulfill": r.fulfill,
        "fee": r.fee, "seller_count": r.seller_count,
        "spec": r.spec, "rank_text": r.rank_text,
        "urls_1688": jload(r.urls_1688), "parts": jload(r.parts),
        "options": jload(r.options), "pack_factor": r.pack_factor,
        "status": r.status,
    }
    if c:
        d.update({
            "billable_kg": c["billable_kg"], "vol_kg": c["vol_kg"],
            "tier": c["tier"], "tier_label": c["tier_label"],
            "missing": c["missing"], "warns": c["warns"],
            "china_jpy": c["china_jpy"], "ship_jpy": c["ship_jpy"],
            "cost_jpy": c["cost_jpy"], "profit_jpy": c["profit_jpy"],
            "profit_rate": c["profit_rate"], "ship_share": c["ship_share"],
        })
    return d


def _apply(row: AmazonResearchItem, data: ItemIn):
    for f, v in data.model_dump(exclude_unset=True).items():
        if v is None:
            continue
        if f in _JSON_FIELDS:
            setattr(row, f, json.dumps(v, ensure_ascii=False))
        else:
            setattr(row, f, v)


def _save_calc(row: AmazonResearchItem, c: dict):
    """計算結果を行にも保存する。並べ替えや絞り込みに使うため"""
    row.billable_kg = c["billable_kg"]
    row.china_jpy = c["china_jpy"]
    row.ship_jpy = c["ship_jpy"]
    row.cost_jpy = c["cost_jpy"]
    row.profit_jpy = c["profit_jpy"]
    row.profit_rate = c["profit_rate"]


def _recalc_all(db: Session, s: AmazonResearchSettings):
    for row in db.query(AmazonResearchItem).all():
        _save_calc(row, calc.compute(row, s))
    db.commit()


@router.get("/items")
def list_items(
    research_id: Optional[int] = None,
    status: Optional[str] = None,
    db: Session = Depends(get_db),
):
    s = _get_settings(db)
    q = db.query(AmazonResearchItem)
    if research_id:
        q = q.filter(AmazonResearchItem.research_id == research_id)
    if status:
        q = q.filter(AmazonResearchItem.status == status)
    rows = q.all()
    rows.sort(key=lambda r: (r.sort_order or 0, r.id))
    items = [_item_out(r, calc.compute(r, s)) for r in rows]
    return {"items": items, "settings": _settings_out(s)}


@router.post("/items")
def create_item(data: ItemIn, db: Session = Depends(get_db)):
    if not data.research_id:
        raise HTTPException(400, "リサーチを選んでください")
    s = _get_settings(db)
    n = db.query(AmazonResearchItem).filter(
        AmazonResearchItem.research_id == data.research_id).count()
    row = AmazonResearchItem(research_id=data.research_id, sort_order=n,
                             status="researching")
    _apply(row, data)
    c = calc.compute(row, s)
    _save_calc(row, c)
    db.add(row)
    db.commit()
    db.refresh(row)
    return _item_out(row, calc.compute(row, s))


@router.patch("/items/{item_id:int}")
def update_item(item_id: int, data: ItemIn, db: Session = Depends(get_db)):
    row = db.query(AmazonResearchItem).filter(AmazonResearchItem.id == item_id).first()
    if not row:
        raise HTTPException(404, "候補商品が見つかりません")
    s = _get_settings(db)
    # 空文字での消去も受けたいので、明示的に送られた項目はそのまま入れる
    for f, v in data.model_dump(exclude_unset=True).items():
        if f in _JSON_FIELDS:
            setattr(row, f, json.dumps(v or [], ensure_ascii=False))
        else:
            setattr(row, f, v)
    c = calc.compute(row, s)
    _save_calc(row, c)
    db.commit()
    db.refresh(row)
    return _item_out(row, calc.compute(row, s))


@router.delete("/items/{item_id:int}")
def delete_item(item_id: int, db: Session = Depends(get_db)):
    row = db.query(AmazonResearchItem).filter(AmazonResearchItem.id == item_id).first()
    if not row:
        raise HTTPException(404, "候補商品が見つかりません")
    db.delete(row)
    db.commit()
    return {"deleted": item_id}


@router.post("/items/bulk")
def bulk_create_items(data: List[ItemIn], db: Session = Depends(get_db)):
    """セラースカウトなどから複数まとめて入れる。

    同じリサーチに同じASINが既にあれば、行を増やさず空欄だけ埋める
    （手入力を上書きしないため）。
    """
    s = _get_settings(db)
    created = updated = 0
    for d in data:
        if not d.research_id:
            continue
        asin = (d.asin or "").strip()
        row = None
        if asin:
            row = db.query(AmazonResearchItem).filter(
                AmazonResearchItem.research_id == d.research_id,
                AmazonResearchItem.asin == asin).first()
        if row is None:
            n = db.query(AmazonResearchItem).filter(
                AmazonResearchItem.research_id == d.research_id).count()
            row = AmazonResearchItem(research_id=d.research_id, sort_order=n,
                                     status="researching")
            db.add(row)
            created += 1
            _apply(row, d)
        else:
            # 既にある行は空欄だけ埋める
            for f, v in d.model_dump(exclude_unset=True).items():
                if v is None or f in ("research_id", "sort_order"):
                    continue
                cur = getattr(row, f, None)
                if cur in (None, "", 0) or (f in _JSON_FIELDS and not cur):
                    if f in _JSON_FIELDS:
                        setattr(row, f, json.dumps(v, ensure_ascii=False))
                    else:
                        setattr(row, f, v)
            updated += 1
        _save_calc(row, calc.compute(row, s))
    db.commit()
    return {"created": created, "updated": updated}


# ============================================================
# 競合リサーチシート（HTML版）の保存先
#
# もらったHTMLは1枚で完結していて、状態を丸ごとJSONで持っている。
# そのHTMLをそのまま埋め込み、保存先だけ localStorage からここへ差し替える。
# ブラウザの5MB制限を受けず、別のPCからも同じシートが見える。
# ============================================================

# 残す世代の数。シートには画像のdata URLも入るので1世代が数MBになり、
# 60世代持つとデータベースの容量をこれだけで使い切る（実際に無料枠を
# 超えた）。1世代10分間隔なので、12世代で直近2時間ぶんは戻せる
_BACKUP_KEEP = 12
_BACKUP_INTERVAL_SEC = 600 # この間隔を空けて世代を作る（保存のたびだと増えすぎる）


class SheetIn(BaseModel):
    data: dict | list | None = None
    workspace: Optional[str] = None
    # この画面が最後に読んだ（または保存した）ときの updated_at。
    # その後に別の画面が保存していたら、上書きせずに 409 で断る
    # （シートは丸ごと保存なので、古い画面の保存が他の人の変更を消していた）。
    base_updated_at: Optional[str] = None


def _same_time(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(b, str):
        try:
            b = datetime.fromisoformat(b)
        except ValueError:
            return False
    if a.tzinfo is None:
        a = a.replace(tzinfo=timezone.utc)
    if b.tzinfo is None:
        b = b.replace(tzinfo=timezone.utc)
    return a == b


@router.get("/sheet/stats")
def sheet_stats(workspace: str = "default", db: Session = Depends(get_db)):
    """シートの中身の内訳。何が容量を食っているかを見るためのもの。

    シートを丸ごと往復しているせいで通信量とメモリを使い切ったので、
    減らす前に「どこが大きいのか」を数字で押さえる。
    """
    row = (db.query(AmazonResearchSheet)
           .filter(AmazonResearchSheet.workspace == workspace).first())
    if row is None or not row.data:
        raise HTTPException(404, "シートがありません")
    total = len(row.data.encode("utf-8"))

    def walk(node, path, acc):
        """葉（文字列・数値）の大きさを、キーごとに足していく。"""
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}" if path else str(k), acc)
        elif isinstance(node, list):
            for v in node:
                walk(v, f"{path}[]", acc)
        else:
            if node is None or node is True or node is False:
                return
            n = len(str(node).encode("utf-8"))
            e = acc.setdefault(path, {"bytes": 0, "count": 0, "data_url": 0})
            e["bytes"] += n
            e["count"] += 1
            if isinstance(node, str) and node.startswith("data:"):
                e["data_url"] += n

    acc: dict = {}
    try:
        walk(json.loads(row.data), "", acc)
    except (ValueError, TypeError):
        raise HTTPException(400, "シートの中身が読めません")

    rows = sorted(acc.items(), key=lambda kv: -kv[1]["bytes"])
    img = sum(v["data_url"] for v in acc.values())
    bk = db.query(AmazonResearchSheetBackup).filter(
        AmazonResearchSheetBackup.workspace == workspace).count()
    bk_bytes = db.query(sa_func.coalesce(
        sa_func.sum(AmazonResearchSheetBackup.size_bytes), 0)).filter(
        AmazonResearchSheetBackup.workspace == workspace).scalar() or 0

    def mb(n):
        return round(n / 1024 / 1024, 2)

    return {
        "workspace": workspace,
        "シート本体MB": mb(total),
        "うち画像(data URL)MB": mb(img),
        "画像の割合%": round(img / total * 100, 1) if total else 0,
        "控えの世代数": bk,
        "控え合計MB": mb(bk_bytes),
        "大きい項目": [
            {"場所": k or "(直下)", "MB": mb(v["bytes"]),
             "件数": v["count"], "画像MB": mb(v["data_url"])}
            for k, v in rows[:20] if v["bytes"] > 1024
        ],
    }


def _mark(v) -> str:
    """中身が変わったかを見分ける短い印。"""
    raw = json.dumps(v, ensure_ascii=False, sort_keys=True)
    return hashlib.blake2b(raw.encode("utf-8", "surrogatepass"), digest_size=8).hexdigest()


def _marks(data) -> dict | None:
    """枠ごと・設定ごとの印。IDの無い枠や重なりがあるときは None（丸ごと送る）。"""
    if not isinstance(data, dict) or not isinstance(data.get("researches"), list):
        return None
    rs = {}
    for r in data["researches"]:
        if not isinstance(r, dict) or r.get("id") is None or str(r["id"]) in rs:
            return None
        rs[str(r["id"])] = _mark(r)
    return {"rs": rs, "top": {k: _mark(v) for k, v in data.items() if k != "researches"}}


class SheetDeltaIn(BaseModel):
    rs: dict[str, str] = {}
    top: dict[str, str] = {}


@router.post("/sheet/delta")
def sheet_delta(body: SheetDeltaIn, workspace: str = "default", db: Session = Depends(get_db)):
    """画面が持っている版と違う枠だけを返す（読むだけ）。

    ほかの端末の保存のたびに約1MBを丸ごと返していて、通信量を食っていた。
    ids が今の並び。rs / top に入っていないものは、画面が持っている中身のまま。
    """
    row = db.query(AmazonResearchSheet).filter(
        AmazonResearchSheet.workspace == workspace).first()
    try:
        data = json.loads(row.data) if row is not None and row.data else None
    except (ValueError, TypeError):
        data = None
    marks = _marks(data)
    if marks is None:
        return {"full": True}
    return {
        "full": False,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "ids": list(marks["rs"]),
        "rs": {str(r["id"]): r for r in data["researches"]
               if body.rs.get(str(r["id"])) != marks["rs"][str(r["id"])]},
        "top": {k: v for k, v in data.items()
                if k != "researches" and body.top.get(k) != marks["top"][k]},
        "marks": marks,
    }


@router.get("/sheet")
def get_sheet(workspace: str = "default", db: Session = Depends(get_db)):
    row = db.query(AmazonResearchSheet).filter(
        AmazonResearchSheet.workspace == workspace).first()
    if row is None or not row.data:
        return {"data": None, "updated_at": None, "size_bytes": 0}
    try:
        data = json.loads(row.data)
    except (ValueError, TypeError):
        data = None
    return {
        "data": data,
        "marks": _marks(data),
        "size_bytes": row.size_bytes or 0,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


# ── 粗利（シートの画面と同じ計算） ─────────────────────────────
# 画面（frontend/public/research/sheet.html の computeCost / computeProfit）と
# 同じ式。クラウドで動く精査は画面を開けないので、ここで出す。
# 画面の式を変えたら、ここも合わせること。
_AGENT_OPTIONS = {
    "商品ラベル貼り付け作業": 0.50, "全量開封検品": 0.50, "アパレル検品・詳細検品": 2.00,
    "写真撮影": 3.00, "ネームタグ取り外し": 1.00, "ネームタグ縫い付け": 2.00,
    "品質表示タグ取り外し": 1.00, "品質表示タグ取り付け": 2.00,
    "OPP袋入替（タオタロウ支給）": 0.50, "OPP袋入替（自社支給）": 0.30,
    "おもちゃ年齢表示シール": 0.20, "Made in Chinaシール": 0.20,
    "説明書・チラシのセット": 0.50, "圧縮梱包": 4.00,
}


def _num(v):
    try:
        n = float(v)
        return n if n == n and n not in (float("inf"), float("-inf")) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _has(v):
    return v not in ("", None)


def calc_row_profit(row: dict, settings: dict) -> dict:
    """1行の原価・粗利・粗利率。足りない入力があれば missing に入れて粗利は None。"""
    s = settings or {}
    rate = _num(s.get("exchangeRate")) * (1 + _num(s.get("rateAdjust")) / 100)
    dims_ok = all(_has(row.get(k)) for k in ("lenA", "lenB", "lenC", "weight"))
    pack = (_num(row.get("packFactor")) if _has(row.get("packFactor")) else 100.0) / 100 or 1
    goods = 0.0
    for part in row.get("parts") or []:
        if not isinstance(part, dict):
            continue
        qty = _num(part.get("qty")) if _has(part.get("qty")) else 1
        goods += _num(part.get("price")) * (qty or 1)
    missing = []
    if not all(_has(row.get(k)) for k in ("lenA", "lenB", "lenC")):
        missing.append("三辺")
    if not _has(row.get("weight")):
        missing.append("実重量")
    if not goods:
        missing.append("1688単価")
    if not rate:
        missing.append("為替")
    out = {"missing": missing, "cost": None, "profit": None, "profit_rate": None}
    if missing:
        return out
    vol = _num(row["lenA"]) * _num(row["lenB"]) * _num(row["lenC"]) / 6000 * pack
    kg = max(vol, _num(row["weight"]))
    sel = row.get("optSel") if isinstance(row.get("optSel"), list) else []
    opts = sum(p for k, p in _AGENT_OPTIONS.items() if k in sel) + _num(row.get("extra"))
    china_yen = (goods + _num(s.get("chinaFixed")) + opts) * rate
    ship_jpy = kg * _num(s.get("shipYuan")) * rate
    cost = (china_yen + ship_jpy) * (1 + _num(s.get("tariffRate")) / 100)
    out.update(cost=round(cost), billable_kg=round(kg, 3))
    if not _has(row.get("price")):
        out["missing"] = ["売価"]
        return out
    price = _num(row["price"])
    amount = price - _num(row.get("points")) - cost - _num(row.get("fee"))
    out.update(profit=round(amount), profit_rate=round(amount / price * 100, 1) if price else 0)
    return out


@router.get("/sheet/version")
def sheet_version(workspace: str = "default", db: Session = Depends(get_db)):
    """シートの最終更新時刻だけ。開いている画面が、他の端末の保存に気づくために見る。"""
    v = (db.query(AmazonResearchSheet.updated_at)
         .filter(AmazonResearchSheet.workspace == workspace).limit(1).scalar())
    return {"updated_at": v.isoformat() if v else None}


@router.get("/sheet/profit")
def sheet_profit(workspace: str = "default", db: Session = Depends(get_db)):
    """枠ごと・行ごとの粗利率（画面と同じ計算）。{枠id: [{asin, cost, profit, profit_rate, missing}]}"""
    row = db.query(AmazonResearchSheet).filter(
        AmazonResearchSheet.workspace == workspace).first()
    if row is None or not row.data:
        raise HTTPException(404, "シートがありません")
    data = json.loads(row.data)
    settings = data.get("settings") or {}
    out = {}
    for r in data.get("researches") or []:
        out[r.get("id")] = [dict(asin=x.get("asin"), **calc_row_profit(x, settings))
                            for x in r.get("rows") or []]
    return out


@router.put("/sheet")
def put_sheet(body: SheetIn, workspace: str = "default", db: Session = Depends(get_db)):
    """シート全体を保存する。丸ごと上書きなので、間隔を空けて世代も残す。"""
    if body.data is None:
        raise HTTPException(400, "データがありません")
    ws = (body.workspace or workspace or "default").strip() or "default"
    raw = json.dumps(body.data, ensure_ascii=False)

    # シートは画像をそのまま抱えるので数MBになる。data を Python 側へ
    # 読み込むとそれだけメモリを食うので、ここでは触らない
    # （控えの作成も古い世代の削除も、データベースの中だけで済ませる）。
    # 以前は「控え1つ＋消す世代ぶん全部」をメモリに載せていて、
    # サーバーがメモリ上限を超えて再起動していた
    now = datetime.now(timezone.utc)
    cur = (db.query(AmazonResearchSheet.id, AmazonResearchSheet.size_bytes,
                    AmazonResearchSheet.updated_at)
           .filter(AmazonResearchSheet.workspace == ws).first())
    if cur is not None:
        # 古い画面からの丸ごと上書きを断る。画面は最新を読み直して、
        # 自分が触った枠だけを差し替えてから送り直す
        if not body.base_updated_at:
            raise HTTPException(409, {"code": "stale_client",
                                      "message": "画面が古い版です。読み直してください",
                                      "updated_at": cur.updated_at.isoformat() if cur.updated_at else None})
        if not _same_time(cur.updated_at, body.base_updated_at):
            raise HTTPException(409, {"code": "conflict",
                                      "message": "ほかの画面が先に保存しました",
                                      "updated_at": cur.updated_at.isoformat() if cur.updated_at else None})
    last_at = (db.query(AmazonResearchSheetBackup.created_at)
               .filter(AmazonResearchSheetBackup.workspace == ws)
               .order_by(AmazonResearchSheetBackup.created_at.desc())
               .limit(1).scalar())
    should_backup = cur is not None and (
        last_at is None
        or (now - last_at).total_seconds() >= _BACKUP_INTERVAL_SEC
    )
    if should_backup:
        # 上書き前の中身を、読み出さずにそのまま控えへ写す
        db.execute(sa_text(
            "INSERT INTO amazon_research_sheet_backups"
            " (workspace, data, size_bytes, created_at)"
            " SELECT workspace, data, size_bytes, :now"
            " FROM amazon_research_sheets WHERE workspace = :ws"
            " AND data IS NOT NULL"), {"ws": ws, "now": now})
        # 古い世代を落とす。idだけ引いてから消す（中身は読まない）
        keep = [r[0] for r in db.execute(sa_text(
            "SELECT id FROM amazon_research_sheet_backups WHERE workspace = :ws"
            " ORDER BY created_at DESC, id DESC LIMIT :keep"),
            {"ws": ws, "keep": _BACKUP_KEEP}).fetchall()]
        if keep:
            db.execute(sa_text(
                "DELETE FROM amazon_research_sheet_backups"
                " WHERE workspace = :ws AND id NOT IN :keep"
            ).bindparams(sa_bindparam("keep", expanding=True)),
                {"ws": ws, "keep": keep})

    size = len(raw.encode("utf-8"))
    if cur is None:
        db.add(AmazonResearchSheet(workspace=ws, data=raw, size_bytes=size))
    else:
        # 読んでから書くまでのあいだに別の保存が割り込んだら、ここで当たらなくなる
        hit = db.execute(sa_text(
            "UPDATE amazon_research_sheets SET data = :d, size_bytes = :n,"
            " updated_at = :now WHERE workspace = :ws AND updated_at = :base"),
            {"d": raw, "n": size, "now": now, "ws": ws, "base": cur.updated_at})
        if hit.rowcount == 0:
            db.rollback()
            raise HTTPException(409, {"code": "conflict",
                                      "message": "ほかの画面が先に保存しました"})
    db.commit()
    row = db.query(AmazonResearchSheet.size_bytes,
                   AmazonResearchSheet.updated_at).filter(
        AmazonResearchSheet.workspace == ws).first()
    return {
        "saved": True,
        "marks": _marks(body.data),
        "size_bytes": row.size_bytes,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.get("/sheet/backups")
def list_sheet_backups(workspace: str = "default", db: Session = Depends(get_db)):
    rows = (db.query(AmazonResearchSheetBackup)
            .filter(AmazonResearchSheetBackup.workspace == workspace)
            .order_by(AmazonResearchSheetBackup.created_at.desc())
            .limit(_BACKUP_KEEP).all())
    return {"backups": [{
        "id": r.id,
        "size_bytes": r.size_bytes or 0,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]}


@router.get("/sheet/backups/{backup_id:int}")
def get_sheet_backup(backup_id: int, db: Session = Depends(get_db)):
    row = db.query(AmazonResearchSheetBackup).filter(
        AmazonResearchSheetBackup.id == backup_id).first()
    if not row:
        raise HTTPException(404, "控えが見つかりません")
    try:
        data = json.loads(row.data)
    except (ValueError, TypeError):
        raise HTTPException(500, "控えを読めませんでした")
    return {"data": data,
            "created_at": row.created_at.isoformat() if row.created_at else None}


# ---------- JANコードの採番 ----------
#
# 新規出品にはJANが要る。GS1事業者コードは自社に割り当てられた固定値で、
# 後ろに商品アイテムコードを順番に付け、最後にチェックデジットを足して13桁にする。
# 同じ番号を2回使うと別商品が同一視されるので、発番したものは必ず台帳に残し、
# 取り消しても番号は再利用しない（一度Amazonへ送った可能性があるため）。


def _check_digit(body12: str) -> str:
    """JAN13のチェックデジット。奇数桁×1・偶数桁×3の合計を10の倍数に切り上げる。"""
    total = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(body12))
    return str((10 - total % 10) % 10)


# 前のAmazonアカウントで使った商品アイテムコードは、二度と発番しない。
# GS1の一覧（2026-09-27 時点）で 1〜87 が使用済み。うち多くは
# 「GTIN使用中」で過去のASINに紐づいており、同じ番号で別の商品を
# 出そうとすると弾かれる。台帳（jan_codes）が空の環境や、
# 消えた場合に 1 から採り直してしまうため、下限として持っておく。
#
# 増やすことはあっても、減らしてはいけない。
JAN_SEQ_FLOOR = 87


def next_jan_seq(db: Session) -> int:
    """次に使える商品アイテムコード。

    台帳の最大値と、過去に使い切った分（JAN_SEQ_FLOOR）の
    両方を超えた番号を返す。台帳だけを見ると、空のときに
    使用済みの番号を出してしまう。
    """
    last = db.query(JanCode).order_by(JanCode.item_seq.desc()).first()
    used = (last.item_seq or 0) if last else 0
    return max(used, JAN_SEQ_FLOOR) + 1


def _make_jan(prefix: str, seq: int) -> str:
    room = 12 - len(prefix)          # 商品アイテムコードに使える桁数
    if room <= 0:
        raise HTTPException(400, "GS1事業者コードの桁数が正しくありません（7桁か9桁）")
    if seq >= 10 ** room:
        raise HTTPException(
            400,
            f"採番できる番号を使い切りました（{len(prefix)}桁の事業者コードでは"
            f"{10 ** room - 1}件まで）")
    body = prefix + str(seq).zfill(room)
    return body + _check_digit(body)


class JanIssueIn(BaseModel):
    sku: Optional[str] = None
    name: Optional[str] = None
    note: Optional[str] = None


def _jan_out(j: JanCode):
    return {"id": j.id, "code": j.code, "item_seq": j.item_seq, "sku": j.sku,
            "asin": j.asin, "name": j.name, "status": j.status, "note": j.note,
            "created_at": j.created_at.isoformat() if j.created_at else None}


@router.get("/jan")
def list_jan(status: Optional[str] = None, db: Session = Depends(get_db)):
    q = db.query(JanCode)
    if status:
        q = q.filter(JanCode.status == status)
    rows = q.order_by(JanCode.item_seq.desc()).limit(500).all()
    st = _get_settings(db)
    return {"rows": [_jan_out(x) for x in rows],
            "gs1_prefix": st.gs1_prefix,
            "issued": db.query(JanCode).count()}


@router.post("/jan/issue")
def issue_jan(data: JanIssueIn, db: Session = Depends(get_db)):
    """次の番号を1つ発番して台帳に残す。"""
    st = _get_settings(db)
    prefix = (st.gs1_prefix or "").strip()
    if not prefix.isdigit() or len(prefix) not in (7, 9):
        raise HTTPException(400, "先にGS1事業者コード（7桁か9桁）を設定してください")

    seq = next_jan_seq(db)
    code = _make_jan(prefix, seq)
    if db.query(JanCode).filter(JanCode.code == code).first():
        raise HTTPException(409, "その番号はすでに使われています")

    row = JanCode(code=code, item_seq=seq, sku=(data.sku or None),
                  name=(data.name or None), note=(data.note or None), status="issued")
    db.add(row)
    db.commit()
    return _jan_out(row)


class JanPatchIn(BaseModel):
    sku: Optional[str] = None
    asin: Optional[str] = None
    name: Optional[str] = None
    status: Optional[str] = None
    note: Optional[str] = None


@router.patch("/jan/{jan_id:int}")
def update_jan(jan_id: int, data: JanPatchIn, db: Session = Depends(get_db)):
    row = db.query(JanCode).filter(JanCode.id == jan_id).first()
    if not row:
        raise HTTPException(404, "見つかりません")
    for k, v in data.model_dump(exclude_none=True).items():
        setattr(row, k, v)
    db.commit()
    return _jan_out(row)


class JanImportIn(BaseModel):
    """GS1側で採番済みの番号を台帳に取り込む。

    ツールを使う前に発番した分。ここを入れておかないと、次の採番が
    1番から始まって既存商品と衝突する。
    """
    code: str
    name: Optional[str] = None
    sku: Optional[str] = None
    asin: Optional[str] = None
    note: Optional[str] = None


@router.post("/jan/import")
def import_jan(data: JanImportIn, db: Session = Depends(get_db)):
    code = (data.code or "").strip()
    if not code.isdigit() or len(code) != 13:
        raise HTTPException(400, "JANは13桁の数字で入れてください")
    if _check_digit(code[:12]) != code[-1]:
        raise HTTPException(400, "チェックデジットが合いません。桁の写し間違いがないか確認してください")

    st = _get_settings(db)
    prefix = (st.gs1_prefix or "").strip()
    if not prefix or not code.startswith(prefix):
        raise HTTPException(400, "自社のGS1事業者コードで始まっていません")

    if db.query(JanCode).filter(JanCode.code == code).first():
        raise HTTPException(409, "その番号はすでに台帳にあります")

    row = JanCode(code=code, item_seq=int(code[len(prefix):12]),
                  name=(data.name or None), sku=(data.sku or None),
                  asin=(data.asin or None), status="used",
                  note=(data.note or "ツール導入前にGS1で採番済み"))
    db.add(row)
    db.commit()
    return _jan_out(row)


class JanImportBulkIn(BaseModel):
    """何件もまとめて台帳へ入れる。

    Amazonの登録テンプレート（Excel）へ外で振ったJANを、あとから
    台帳へ入れるためのもの。1件ずつだと数十件で手が止まる。
    1行＝「JAN（タブ）SKU（タブ）商品名」。SKUと商品名は省いてよい。
    """
    text: str
    status: Optional[str] = "used"
    note: Optional[str] = None


@router.post("/jan/import-bulk")
def import_jan_bulk(data: JanImportBulkIn, db: Session = Depends(get_db)):
    st = _get_settings(db)
    prefix = (st.gs1_prefix or "").strip()
    if not prefix:
        raise HTTPException(400, "先にGS1事業者コードを設定してください")

    added, skipped, bad, old = [], [], [], []
    for line in (data.text or "").splitlines():
        parts = [p.strip() for p in line.replace(",", "\t").split("\t")]
        parts = [p for p in parts if p != ""]
        if not parts:
            continue
        code = parts[0]
        sku = parts[1] if len(parts) > 1 else None
        name = parts[2] if len(parts) > 2 else None
        if not code.isdigit() or len(code) != 13 or not code.startswith(prefix):
            bad.append(line.strip()[:60])
            continue
        if db.query(JanCode).filter(JanCode.code == code).first():
            skipped.append(code)
            continue
        # 前のAmazonアカウントで使った番号。GS1に別商品として登録されて
        # いるので、新しいSKUに結び付けてはいけない
        if 0 < int(code[len(prefix):12]) <= JAN_SEQ_FLOOR:
            old.append(code)
            continue
        db.add(JanCode(code=code, item_seq=int(code[len(prefix):12]),
                       sku=sku, name=name,
                       status=(data.status or "used"),
                       note=(data.note or "Amazonの登録テンプレートで使用")))
        added.append(code)
    db.commit()
    return {"入れた": len(added), "すでにあった": len(skipped),
            "読めなかった": bad, "前のアカウントの番号": old, "codes": added}


# ---------- 出品カテゴリ（商品タイプ） ----------
#
# Amazonは商品タイプごとに必須項目が違う。何を入れればよいかは
# 決め打ちできないので、Amazonから定義を取ってきて画面に出す。
# 競合のASINが分かっていれば、その商品タイプをそのまま使うのが確実
# （同じ棚に並べたいのだから、競合と同じ型でよい）。


@router.get("/product-type")
def product_type_of_asin(asin: str):
    """競合ASINの商品タイプを調べる。"""
    from app.services import amazon_api
    return amazon_api.fetch_product_type(asin)


@router.get("/product-type/{product_type}/schema")
def product_type_schema(product_type: str):
    """その商品タイプで何を入れないといけないかを返す。"""
    from app.services import amazon_api
    return amazon_api.fetch_product_type_schema(product_type)


# ---------- Amazonサジェスト ----------
#
# 検索窓に出る入力候補。実際に検索されている言い回しなので、そのまま
# 需要の証拠になる。Amazonの補完APIは公開されていて、鍵は要らない。
#
# もともと手元のPCで動かすサーバーに置いていたが、起動していないと
# 使えず、外注さんのPCでも動かない。ここに移して常に使えるようにした。

_SUGGEST_URL = "https://completion.amazon.co.jp/api/2017/suggestions"
# 深掘りで足す文字。ひらがな・英字・数字を後ろに付けて総当たりする
_DEEP_SUFFIX = ([chr(c) for c in range(ord("あ"), ord("ん") + 1)]
                + [chr(c) for c in range(ord("a"), ord("z") + 1)]
                + [str(n) for n in range(10)])


# ブラウザを名乗らないと、200は返るが候補が空になる（実測）
_SUGGEST_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


async def _fetch_suggest(client, word: str) -> list:
    """1語ぶんの候補を取る。人気順で返ってくる。"""
    # 空文字のパラメータ（wc・last-prefix）やダミーのsession-idを混ぜると、
    # 200は返るが候補が空になる。動くことを確かめた組み合わせだけ送る
    params = {
        "limit": 11, "prefix": word, "suggestion-type": "KEYWORD",
        "page-type": "Gateway", "alias": "aps", "site-variant": "desktop",
        "version": 3, "event": "onKeyPress", "lop": "ja_JP",
        "mid": "A1VC38T7YXB528", "client-info": "amazon-search-ui",
    }
    try:
        r = await client.get(_SUGGEST_URL, params=params, timeout=10,
                             headers={"User-Agent": _SUGGEST_UA,
                                      "Accept": "application/json"})
        if r.status_code != 200:
            return []
        return [s.get("value") for s in (r.json().get("suggestions") or [])
                if s.get("value")]
    except Exception:
        return []


@router.get("/suggest/debug")
async def suggest_debug(q: str = "ガーゼハンカチ"):
    """サジェストが空で返る原因を見る。応答をそのまま返す。

    Amazonはデータセンターからの通信を弾くことがあり、その場合は
    200で中身が空になる（403やエラーにはならない）ので判別しづらい。
    """
    import httpx
    params = {
        "limit": 11, "prefix": q, "suggestion-type": "KEYWORD",
        "page-type": "Gateway", "alias": "aps", "site-variant": "desktop",
        "version": 3, "event": "onKeyPress", "lop": "ja_JP",
        "mid": "A1VC38T7YXB528", "client-info": "amazon-search-ui",
    }
    async with httpx.AsyncClient() as client:
        r = await client.get(_SUGGEST_URL, params=params, timeout=15,
                             headers={"User-Agent": _SUGGEST_UA,
                                      "Accept": "application/json"})
    return {"status": r.status_code, "body": r.text[:600],
            "sent_ua": _SUGGEST_UA[:40]}


@router.get("/suggest")
async def suggest(q: str, deep: int = 0):
    """検索窓の入力候補。カンマか改行で複数語を渡せる（5語まで）。

    deep=1 で「語＋あ〜ん／a〜z／0〜9」の総当たり。10倍ほど広く集まるが
    時間がかかり、関係ない語も混ざる。
    """
    import httpx

    seeds = [w.strip() for w in re.split(r"[,\n、]", q or "") if w.strip()][:5]
    if not seeds:
        return {"ok": False, "error": "元の語がありません"}

    groups = []
    async with httpx.AsyncClient() as client:
        for seed in seeds:
            # まず素の語。これが人気順の本命
            found = await _fetch_suggest(client, seed)
            seen = set(found)

            if deep:
                # 総当たり。順番は保ちつつ、重複は落とす
                import asyncio
                tasks = [_fetch_suggest(client, f"{seed}{s}") for s in _DEEP_SUFFIX]
                for res in await asyncio.gather(*tasks):
                    for v in res:
                        if v not in seen:
                            seen.add(v)
                            found.append(v)

            groups.append({"seed": seed, "suggestions": found})

    # 全体でも返す。古い呼び方をしている画面のため
    flat = []
    for g in groups:
        flat.extend(g["suggestions"])
    return {"ok": True, "groups": groups, "suggestions": flat[:300]}


# ---------- 商品画像の文字 ----------
#
# 競合のメイン画像・サブ画像に書かれている文字を、そのまま書き出す。
# 画像の中の文言は検索では拾えないが、売り文句がそのまま出ているので
# 分析や商品説明を作るときの材料になる。
#
# 画像はSP-APIのカタログから取る（A+の画像は取れないので対象外）。

@router.get("/imgtext")
async def image_text(asin: str):
    """競合の商品画像に書かれている文字を書き出す。

    1商品あたり1〜3円ほどのAPI利用料がかかる。
    """
    import base64 as _b64
    import httpx
    from app.services import amazon_api
    from app.services import copywriter

    asin = (asin or "").strip().upper()
    if not asin:
        return {"ok": False, "error": "ASINがありません"}
    if not copywriter.is_enabled():
        return {"ok": False,
                "error": "ANTHROPIC_API_KEY が未設定です。Renderの環境変数に入れてください"}

    # カタログから画像のURLを取る
    try:
        params = urllib.parse.urlencode({
            "marketplaceIds": "A1VC38T7YXB528",
            "includedData": "images",
        })
        data = amazon_api._call_sp_api(f"/catalog/2022-04-01/items/{asin}?{params}")
    except Exception as e:
        # 中身が分からないと直しようがないので、返ってきた文言もそのまま出す
        return {"ok": False,
                "error": f"画像を取れませんでした: {type(e).__name__}: {e}"[:400]}

    urls = []
    for grp in (data.get("images") or []):
        for im in (grp.get("images") or []):
            # 大きすぎると重いので、程よい大きさのものを選ぶ
            if im.get("link") and 300 <= (im.get("width") or 0) <= 1200:
                urls.append(im["link"])
    # 同じ画像が複数サイズで返るので、重複を落とす
    seen, picked = set(), []
    for u in urls:
        key = u.rsplit("/", 1)[-1].split("._")[0]
        if key not in seen:
            seen.add(key)
            picked.append(u)
    picked = picked[:7]          # メイン＋サブ6枚まで
    if not picked:
        return {"ok": False, "error": "この商品の画像が取れませんでした"}

    # 画像を読み込んでAIに渡す
    content = []
    async with httpx.AsyncClient(timeout=30) as client:
        for u in picked:
            try:
                r = await client.get(u)
                if r.status_code != 200:
                    continue
                content.append({
                    "type": "image",
                    "source": {"type": "base64",
                               "media_type": r.headers.get("content-type", "image/jpeg"),
                               "data": _b64.b64encode(r.content).decode()},
                })
            except Exception:
                continue
    if not content:
        return {"ok": False, "error": "画像を読み込めませんでした"}

    content.append({"type": "text", "text": (
        "これはAmazonの商品画像です。画像の中に書かれている日本語の文字を、"
        "そのまま書き出してください。\n"
        "・言い換えや要約はせず、原文のまま写してください\n"
        "・画像ごとに「1枚目」「2枚目」と見出しを付けてください\n"
        "・文字が無い画像は「（文字なし）」と書いてください\n"
        "・あなたの感想や説明は要りません")})

    payload = {
        # 画像の読み取りは軽いモデルで足りる。4.5のままだったが、
        # 5.5のほうが読み取りが良く、しかも料金は10分の1だった
        "model": "claude-haiku-5-5",
        # 5.5は既定で考えてから答える。文字を写すだけの作業に考える
        # 時間は要らないので、いちばん浅くする（遅くなるのを防ぐ）
        "output_config": {"effort": "low"},
        # 考えたぶんも枠を食う。2000のままだと、画像が多いときに
        # 写し終える前に切れる
        "max_tokens": 4000,
        "messages": [{"role": "user", "content": content}],
    }
    headers = {"x-api-key": os.environ.get("ANTHROPIC_API_KEY", ""),
               "anthropic-version": "2023-06-01",
               "content-type": "application/json"}
    async with httpx.AsyncClient(timeout=120) as client:
        res = await client.post("https://api.anthropic.com/v1/messages",
                                json=payload, headers=headers)
    if res.status_code != 200:
        return {"ok": False, "error": f"読み取りに失敗しました（{res.status_code}）: "
                                      f"{res.text[:200]}"}
    body = res.json()
    # 枠を使い切って途中で切れたものを、読み終えたことにしない。
    # 黙って返すと、写し漏れた文字が「無かった」ことになる
    if body.get("stop_reason") == "max_tokens":
        return {"ok": False,
                "error": "文字が多く、途中で切れました。画像を減らしてお試しください"}
    text = "".join(b.get("text", "") for b in body.get("content", [])
                   if b.get("type") == "text").strip()
    return {"ok": True, "asin": asin, "images": len(content) - 1, "text": text}


# ---------- ①②のキーワードをAIに作らせる ----------
#
# tool4sellerのキーワードは「CVが0より大きい語」だけを残している。
# よく売れている商品なら数十語残るが、ニッチな商品だと数語しか残らず、
# しかもその数語は商品タイトルにも入っているので、①が空になる。
#
# 語が集まらないのは取り込みの不具合ではなく、材料がその商品には
# 存在しないということ。なので、集める代わりに作る道を用意する。
#
# 商品タイトル・競合のタイトル・レビュー・商品仕様を材料にして、
# 買う人が実際に打ちそうな言葉を出させる。

# Amazonの検索キーワード欄で使えない語。シート側のNG_KEYWORDSと同じもの。
# ここでも弾くのは、AIに「入れるな」と言うだけでは混ざることがあるため。
_NG_WORDS = [
    '無料', '送料込', '最低価格', '最安', '激安', '格安', '安い', '特価', '特売', '特別価格',
    '半額', '割引', '値下げ', 'お得', 'お買い得', 'バーゲン', 'アウトレット', 'クリアランス',
    'セール', '破格', 'プライスダウン', '%オフ', '％オフ', '%off', '％off',
    '最高', '最強', '最上級', '世界一', '世界初', '業界初', '日本一', '決定版',
    '高品質', '品質保証', '効果絶大', '優位性', '権威', '完璧', 'ベストセラー',
    'no.1', 'ナンバーワン', '素晴らしい',
    '人気', '売れ筋', '話題', 'ランキング', '口コミ', 'レビュー', '体験談', '愛用',
    'おすすめ', 'オススメ', 'お勧め', 'お薦め', 'おススメ', '推奨', '推選',
    '限定', '新作', '新発売', '最新', '即納', '入荷', '在庫限り', '先着', '早い者勝ち',
    '注文殺到', '今なら', '年末商戦', '希少', '現行モデル',
    'amazon', 'アマゾン', '他社', '保証付',
]


def _ng_hit(word: str) -> bool:
    import re as _re
    import unicodedata
    w = unicodedata.normalize("NFKC", word or "").lower()
    if _re.match(r"^b0[a-z0-9]{8}$", w):
        return True
    return any(ng in w for ng in _NG_WORDS)


class KwGenIn(BaseModel):
    title: str = ""             # ③で決めた自社の商品タイトル
    have: str = ""              # すでに①に入っている語（重ねない）
    rival_titles: list = []     # 競合の商品名
    specs: str = ""             # competitor product specs
    reviews: str = ""           # 競合のレビュー
    limit: int = 500            # ①のバイト上限（カテゴリーで違う）


@router.post("/keywords-ai")
async def keywords_ai(body: KwGenIn):
    """①検索キーワードと②必須キーワードをAIに作らせる。

    tool4sellerで語が集まらない商品のための逃げ道。
    1商品あたり1円ほどのAPI利用料がかかる。
    """
    import httpx
    from app.services import copywriter

    title = (body.title or "").strip()
    if not title:
        return {"ok": False, "error": "先に③の商品タイトルを入れてください"}
    if not copywriter.is_enabled():
        return {"ok": False,
                "error": "ANTHROPIC_API_KEY が未設定です。Renderの環境変数に入れてください"}

    rivals = [str(x).strip() for x in (body.rival_titles or []) if str(x).strip()]
    material = [f"自社の商品タイトル: {title}"]
    if body.have.strip():
        material.append(f"すでに入れてある語: {body.have.strip()}")
    if rivals:
        material.append("競合の商品名:\n" + "\n".join("・" + r for r in rivals[:15]))
    if body.specs.strip():
        material.append("競合の商品仕様:\n" + body.specs.strip()[:2000])
    if body.reviews.strip():
        # レビューは買う人の言葉そのものなので、検索語の材料として一番効く
        material.append("競合のレビュー:\n" + body.reviews.strip()[:4000])

    prompt = (
        "あなたはAmazonのSEOに詳しい人です。次の商品について、日本のお客さんが"
        "Amazonの検索窓に実際に打ちそうな言葉を挙げてください。\n\n"
        + "\n\n".join(material)
        + "\n\n次の2つをJSONで返してください。\n"
        "search: 検索キーワード欄に入れる語の配列（40語まで）。\n"
        "  ・商品タイトルに既に入っている語は入れない（繰り返しても効かないため）\n"
        f"  ・全部を半角スペースでつないで{body.limit}バイト未満に収まる量\n"
        "  ・ひらがな・カタカナ・漢字の表記ゆれ、略語、用途や悩みの言葉を入れる\n"
        "  ・1語ずつの短い語にする（長い文にしない）\n"
        "spec: 商品説明に自然に織り込む語の配列（15語まで）。\n"
        "  ・こちらは商品タイトルと重なってよい\n\n"
        "どちらも次は入れないでください。\n"
        "・販促や価格の訴求（激安・送料無料・セールなど）\n"
        "・主観的な主張（最高・高品質など）\n"
        "・人気やレビューへの言及（人気・口コミなど）\n"
        "・一時的な表現（限定・新作・最新など）\n"
        "・他社のブランド名、ASIN\n"
        "・その商品と関係のない語（検索に出ても買われないため）\n\n"
        'JSONだけを返してください。例: {"search":["語1","語2"],"spec":["語3"]}'
    )

    payload = {
        # 語選びは質が効くので軽量モデルにしない。
        # 5.6は既定の考える深さが medium。5は high だったので明示する
        "model": "claude-sonnet-5-6",
        "output_config": {"effort": "high"},
        # 500バイトぶんの語＋説明用15語。途中で切れると
        # JSONが閉じず「読めませんでした」になるので余裕を持たせる。
        # 考えたぶんもこの枠を食うので、effort high なら広めに要る
        "max_tokens": 8000,
        "messages": [{"role": "user", "content": prompt}],
    }
    headers = {"x-api-key": os.environ.get("ANTHROPIC_API_KEY", ""),
               "anthropic-version": "2023-06-01",
               "content-type": "application/json"}
    async with httpx.AsyncClient(timeout=120) as client:
        res = await client.post("https://api.anthropic.com/v1/messages",
                                json=payload, headers=headers)
    if res.status_code != 200:
        return {"ok": False,
                "error": f"AIの呼び出しに失敗しました（{res.status_code}）: {res.text[:200]}"}

    body_json = res.json()
    # 枠を使い切って切れたものを読まない。閉じていないJSONを
    # 読むと「読めませんでした」としか出ず、理由が分からない
    if body_json.get("stop_reason") == "max_tokens":
        return {"ok": False,
                "error": "語が多く、途中で切れました。もう一度お試しください"}
    text = "".join(b.get("text", "") for b in body_json.get("content", [])
                   if b.get("type") == "text").strip()
    if not text:
        # 文章が1つも返らなかった。止まった理由が分かると直しようがある
        stop = body_json.get("stop_reason") or "不明"
        kinds = "/".join(sorted({b.get("type", "?")
                                 for b in body_json.get("content", [])})) or "なし"
        return {"ok": False,
                "error": f"AIが文章を返しませんでした（stop_reason: {stop} / "
                         f"中身: {kinds}）。もう一度お試しください"}

    # ```json ... ``` や「はい、承知しました」のような前置きが付くことがある。
    # 記号を削るのではなく、本文から最初の { … } を取り出すほうが確実
    raw = text
    if "```" in text:
        parts = text.split("```")
        if len(parts) >= 2:
            text = parts[1]
            if text.lstrip().lower().startswith("json"):
                text = text.lstrip()[4:]
    text = text.strip()
    # 前置きだけでなく「以上です」のような後書きが付くこともあるので、
    # 最初の { から最後の } までを常に切り出す
    i, j = text.find("{"), text.rfind("}")
    if i >= 0 and j > i:
        text = text[i:j + 1]
    try:
        data = json.loads(text)
    except Exception:
        # 途中で切れたのか、そもそもJSONでないのかで直し方が違う。
        # 判定はraw（切り出す前）で行う。切り出すと末尾の } が消えるため
        stop = body_json.get("stop_reason") or ""
        out_tok = (body_json.get("usage") or {}).get("output_tokens")
        # JSONを書き始めてはいるのに閉じていない＝途中で切れた。
        # そもそも { が無いものは、切れたのではなく別の返事をしている
        started = "{" in raw and "}" not in raw
        if stop == "max_tokens" or started:
            return {"ok": False,
                    "error": "AIの返事が途中で切れました"
                             + (f"（出力{out_tok}トークン）" if out_tok else "")
                             + "。もう一度お試しください"}
        return {"ok": False, "error": f"AIの返事を読めませんでした: {raw[:300]}"}

    def clean(items, cap):
        """禁止語とASINを落とし、重複を消す。AIに言うだけでは混ざるため。"""
        out, seen, dropped = [], set(), []
        for x in items if isinstance(items, list) else []:
            w = str(x).strip()
            if not w:
                continue
            key = w.lower()
            if key in seen:
                continue
            if _ng_hit(w):
                dropped.append(w)
                continue
            seen.add(key)
            out.append(w)
            if len(out) >= cap:
                break
        return out, dropped

    search, ng1 = clean(data.get("search"), 80)
    spec, ng2 = clean(data.get("spec"), 30)

    # ①はバイト上限に収める。超える手前で切る
    kept = []
    for w in search:
        if len((" ".join(kept + [w])).encode("utf-8")) >= body.limit:
            break
        kept.append(w)

    return {"ok": True,
            "search": kept, "spec": spec,
            "bytes": len((" ".join(kept)).encode("utf-8")),
            "dropped_ng": ng1 + ng2}


# ---------- 競合1商品ぶんの調査メモ ----------
#
# 商品仕様・レビュー・キーワード・画像の文字・分析結果。
# もとはブラウザにだけ置いていたが、PCを変えると消えてしまい、
# 「取り込み済みなのに商品仕様が空」という状態が起きていた。
# 商品登録の画面からも材料として使いたいので、ここへ移した。
#
# レビューは1件で数千文字になる。一覧では中身を返さず、字数だけ返す。

class PageIn(BaseModel):
    spec: Optional[str] = None
    reviews: Optional[str] = None
    keywords: Optional[str] = None
    imgtext: Optional[str] = None
    # 認証チェックの結果（タオタロウの判定API）。JSON文字列
    cert: Optional[str] = None
    analysis: Optional[str] = None


class PagesBulkIn(BaseModel):
    # {row_id: {spec, reviews, ...}}。ブラウザに溜まっているぶんの引っ越し用
    pages: dict


_PAGE_FIELDS = ("spec", "reviews", "keywords", "imgtext", "cert", "analysis")


def _page_out(p: AmazonResearchPage, full: bool = True) -> dict:
    d = {"row_id": p.row_id,
         "updated_at": p.updated_at.isoformat() if p.updated_at else None,
         "analysis_at": p.analysis_at.isoformat() if p.analysis_at else None}
    for f in _PAGE_FIELDS:
        v = getattr(p, f) or ""
        d[f + "_len"] = len(v)
        if full:
            d[f] = v
    return d


@router.get("/pages")
def list_pages(workspace: str = "default", full: int = 0,
               db: Session = Depends(get_db)):
    """調査メモをまとめて返す。

    既定では字数だけ（レビューは数千文字あり、全部返すと重いため）。
    full=1 で中身も返す。
    """
    rows = (db.query(AmazonResearchPage)
            .filter(AmazonResearchPage.workspace == workspace).all())
    return {"pages": {r.row_id: _page_out(r, full=bool(full)) for r in rows}}


@router.get("/pages/{row_id}")
def get_page(row_id: str, workspace: str = "default",
             db: Session = Depends(get_db)):
    r = (db.query(AmazonResearchPage)
         .filter(AmazonResearchPage.workspace == workspace,
                 AmazonResearchPage.row_id == row_id).first())
    if not r:
        return {"row_id": row_id, **{f: "" for f in _PAGE_FIELDS},
                **{f + "_len": 0 for f in _PAGE_FIELDS}}
    return _page_out(r)


def _upsert_page(db: Session, workspace: str, row_id: str, data: dict):
    r = (db.query(AmazonResearchPage)
         .filter(AmazonResearchPage.workspace == workspace,
                 AmazonResearchPage.row_id == row_id).first())
    if r is None:
        r = AmazonResearchPage(workspace=workspace, row_id=row_id)
        db.add(r)
    for f in _PAGE_FIELDS:
        if f in data and data[f] is not None:
            setattr(r, f, data[f])
            if f == "analysis":
                r.analysis_at = datetime.now(timezone.utc) if data[f] else None
    return r


@router.put("/pages/{row_id}")
def put_page(row_id: str, body: PageIn, workspace: str = "default",
             db: Session = Depends(get_db)):
    """1商品ぶんを保存する。渡した項目だけ書き換える。"""
    r = _upsert_page(db, workspace, row_id,
                     body.model_dump(exclude_unset=True))
    db.commit()
    db.refresh(r)
    return _page_out(r)


@router.post("/pages/import")
def import_pages(body: PagesBulkIn, workspace: str = "default",
                 overwrite: int = 0, db: Session = Depends(get_db)):
    """ブラウザに溜まっているぶんをまとめて引き取る。

    既定では、サーバー側が空の項目だけ埋める。手元のほうが古いことも
    あるので、勝手に上書きはしない。
    """
    saved, skipped = 0, 0
    for row_id, data in (body.pages or {}).items():
        if not isinstance(data, dict):
            continue
        r = (db.query(AmazonResearchPage)
             .filter(AmazonResearchPage.workspace == workspace,
                     AmazonResearchPage.row_id == row_id).first())
        put = {}
        for f in _PAGE_FIELDS:
            v = (data.get(f) or "").strip() if isinstance(data.get(f), str) else None
            if not v:
                continue
            if r is not None and (getattr(r, f) or "").strip() and not overwrite:
                skipped += 1
                continue
            put[f] = v
        if put:
            _upsert_page(db, workspace, row_id, put)
            saved += 1
    db.commit()
    return {"saved": saved, "skipped": skipped}


# ---------- GS1への届け出 ----------
#
# JANを発番しただけでは、GS1 Japan（Japan Trade Item Data）に商品情報が
# 登録されない。溜まったら一括登録フォーム（Excel）で届け出る運用なので、
# 未登録の件数を出し、その様式で書き出せるようにしてある。
#
# 分類コード（取扱品目・JICFS・GPC）と商品名カナは商品ごとに違い、
# 機械では決められない。空のまま出すので、GS1の画面へ上げる前に入れること。

_GS1_FORM = "gjdb_product_uploadform.xlsx"


_SKU_PREFIX_RE = re.compile(r"^[A-Za-z]+\d+(?:_[A-Za-z0-9]+)*[_\s-]+")


def _strip_sku_prefix(s: str) -> str:
    """商品名の頭に付いているSKUを外す。

    台帳の名前は「y127_母乳パッド」のようにSKU込みで入っている。
    GS1の商品名は全角しか受け付けないので、このまま出すと
    半角の「y127_」が残って弾かれる。
    外した結果が空になるときは、元のまま返す（名前が消えるほうが困る）。
    """
    out = _SKU_PREFIX_RE.sub("", (s or "").strip()).strip()
    return out or (s or "").strip()


def _gs1_zen(s: str) -> str:
    """半角の英数字・記号を全角にする。

    GS1のブランド名辞書は全角でしか登録できない（画面にも
    「全角（英数字含む）で入力してください」と出る）。半角のまま
    上げると、辞書に登録してあっても「辞書に登録されていない
    ブランド名です」で全件エラーになる。
    """
    return "".join(chr(ord(c) + 0xFEE0) if 0x21 <= ord(c) <= 0x7E else c
                   for c in (s or ""))

# 一括登録フォームの列番号（1始まり）。様式が変わったらここを直す
_GS1_COL = {
    "status": 1,      # GTINステータスコード。02＝新規登録
    "gtin": 3,        # GTIN（＝JAN13桁）
    "name": 6,        # 商品名
    "kana": 7,        # 商品名（カナ）
    "item_code": 8,   # 取扱品目コード
    "jicfs": 10,      # JICFS分類コード
    "gpc": 12,        # GPC（GS1商品分類）コード
    "brand": 14,      # ブランド名
    "detail": 19,     # 商品名（詳細）
    "own_code": 21,   # 自社商品コード
}


@router.get("/jan/gs1-pending")
def gs1_pending(db: Session = Depends(get_db)):
    """GS1へまだ届け出ていないJANの件数と一覧。"""
    # 取り消した番号（void）だけ外す。
    # テスト用でも、GS1に登録しないとAmazonが受け付けないため対象に含める
    rows = (db.query(JanCode)
            .filter(JanCode.gs1_registered_at.is_(None),
                    JanCode.status != "void")
            .order_by(JanCode.item_seq).all())
    return {
        "count": len(rows),
        "rows": [{"code": r.code, "sku": r.sku, "name": r.name,
                  "status": r.status, "is_test": r.status == "test",
                  "created_at": r.created_at.isoformat() if r.created_at else None}
                 for r in rows],
    }


@router.get("/jan/gs1-export")
def gs1_export(db: Session = Depends(get_db)):
    """未登録ぶんを、GS1の一括登録フォーム（Excel）にして返す。

    分類コードとカナは空のまま。入れてからGS1の画面へ上げる。
    """
    from fastapi.responses import StreamingResponse
    from openpyxl import load_workbook

    rows = (db.query(JanCode)
            .filter(JanCode.gs1_registered_at.is_(None),
                    JanCode.status != "void")
            .order_by(JanCode.item_seq).all())
    if not rows:
        raise HTTPException(400, "未登録のJANはありません")

    st = db.query(AmazonResearchSettings).first()
    brand = (st.brand_name or "").strip() if st else ""

    # このファイルは app/api/routes/ にあるので、app/ まで3つ上がる
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "templates", _GS1_FORM)
    wb = load_workbook(path)
    ws = wb["商品情報リスト"]

    # 1〜3行目は見出し・型・必須の説明。4行目から入れる
    for i, r in enumerate(rows):
        at = 4 + i
        # 商品名はGS1の辞書に全角でしか入らない。SKUを頭に付けたままだと
        # 「y127_」の部分が半角で残り、全件が「商品名は全角で入力して
        # ください」で弾かれる。接頭辞を外してから全角にする
        name = _gs1_zen(_strip_sku_prefix(r.name or r.sku or ""))
        zen_brand = _gs1_zen(brand)[:40]
        ws.cell(at, _GS1_COL["status"]).value = "02"
        ws.cell(at, _GS1_COL["gtin"]).value = r.code
        ws.cell(at, _GS1_COL["name"]).value = name[:100]
        ws.cell(at, _GS1_COL["brand"]).value = zen_brand
        # 商品名（詳細）はブランド名と商品名をそのまま含んでいないと
        # 「含まれていません」で弾かれる。並べただけのものを入れる
        ws.cell(at, _GS1_COL["detail"]).value = (
            (zen_brand + " " + name).strip())[:400]
        if r.sku:
            ws.cell(at, _GS1_COL["own_code"]).value = r.sku[:20]

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    today = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d")
    return StreamingResponse(
        buf,
        media_type=("application/vnd.openxmlformats-officedocument"
                    ".spreadsheetml.sheet"),
        # ファイル名に日本語は使えない（ヘッダはlatin-1のため）
        headers={"Content-Disposition":
                 f'attachment; filename="gs1_{today}_{len(rows)}items.xlsx"'})


class Gs1DoneIn(BaseModel):
    codes: Optional[list] = None   # 省略したら未登録ぶん全部


@router.post("/jan/gs1-done")
def gs1_done(body: Gs1DoneIn, db: Session = Depends(get_db)):
    """GS1へ届け出たものに印を付ける。"""
    q = db.query(JanCode).filter(JanCode.gs1_registered_at.is_(None),
                                 JanCode.status != "void")
    if body.codes:
        q = q.filter(JanCode.code.in_(body.codes))
    rows = q.all()
    now = datetime.now(timezone.utc)
    for r in rows:
        r.gs1_registered_at = now
    db.commit()
    return {"marked": len(rows)}


@router.get("/product-type/{product_type}/attr/{name}")
def product_type_attr(product_type: str, name: str):
    """1項目の定義をそのまま返す。選択肢がどこに入っているか調べる用。"""
    from app.services import amazon_api
    return amazon_api.fetch_attr_definition(product_type, name)


# ===================== クロコ（Claude）の精査 =====================
# シートの枠ごとに、マニュアルの合格ラインと社長の過去の判断で見た結果を置く。
# シートの画面はこれを読んで、枠の見出しの下に出す（書き換えはしない）。

class ReviewIn(BaseModel):
    asin: str = ""
    verdict: str                      # go / maybe / judge / no
    summary: str = ""
    checks: list = []
    keywords: list = []
    notes: list = []
    photos: Optional[dict] = None     # 省略したら前の写真をそのまま残す


def _review_out(r):
    def j(v):
        try:
            return json.loads(v or "[]")
        except ValueError:
            return []
    return {"research_key": r.research_key, "asin": r.asin, "verdict": r.verdict,
            "summary": r.summary, "checks": j(r.checks), "keywords": j(r.keywords),
            "notes": j(r.notes),
            "photos": (json.loads(r.photos) if getattr(r, "photos", None) else None),
            "reviewed_at": r.reviewed_at.isoformat() if r.reviewed_at else None}


@router.get("/reviews")
def list_reviews(db: Session = Depends(get_db)):
    from app.models.amazon_research import AmazonResearchReview
    return {r.research_key: _review_out(r) for r in db.query(AmazonResearchReview).all()}


def _too_many_without_proof(checks: list, photos: Optional[dict]) -> bool:
    """「公式の検索で同じ形が多すぎる」と落とすのに、数えた物が10ブランド分そろっていないか。

    2027-01-02：靴底の滑り止め（型抜き4枚）で、切って使うシートやロールまで同じ形に数えて
    「15ブランド」と落とした。社長が見たら2〜3人だった。数えた物を出させて、人も見直せるようにする。
    """
    hit = any(isinstance(c, dict) and "5セラー" in str(c.get("label") or "") and c.get("ok") is False
              and "公式の検索" in str(c.get("value") or "") and "社長が確認" not in str(c.get("value") or "")
              for c in checks)
    if not hit:
        return False
    same = {(i.get("brand") or i.get("asin") or "").strip().lower()
            for i in ((photos or {}).get("items") or [])
            if isinstance(i, dict) and i.get("kind") == "same"}
    return len(same - {""}) < 10


@router.put("/reviews/{research_key}")
def put_review(research_key: str, body: ReviewIn, db: Session = Depends(get_db)):
    from app.models.amazon_research import AmazonResearchReview
    if body.verdict not in ("go", "maybe", "judge", "no"):
        raise HTTPException(400, "verdict は go / maybe / judge / no のどれかです")
    r = (db.query(AmazonResearchReview)
         .filter(AmazonResearchReview.research_key == research_key).first())
    shown = body.photos if body.photos is not None else (json.loads(r.photos) if r and r.photos else None)
    if _too_many_without_proof(body.checks, shown):
        raise HTTPException(422, (
            "「同じ形が多すぎる」で落とすときは、数えた物を photos.items に kind=same で10ブランド以上入れてください。"
            "写真を見直し、ライバルと同じ形だけを数えます。自分で切るシート・ロールと、型抜き済みの物は別の形。"
            "形・使う場所・セットの中身が違う物も別。色違い・同じブランドは1つ。"
            "数え直して10未満なら、多すぎるとはせず、1ページ目を頼んで ok=null で待ちます。"))
    if not r:
        r = AmazonResearchReview(research_key=research_key)
        db.add(r)
    r.asin = body.asin
    r.verdict = body.verdict
    r.summary = body.summary[:500]
    r.checks = json.dumps(body.checks, ensure_ascii=False)
    r.keywords = json.dumps(body.keywords, ensure_ascii=False)
    r.notes = json.dumps(body.notes, ensure_ascii=False)
    if body.photos is not None:
        r.photos = json.dumps(body.photos, ensure_ascii=False)
    r.reviewed_at = datetime.now(timezone.utc)
    db.commit()
    return _review_out(r)


@router.get("/t4s-keywords")
def t4s_keywords(asin: str, limit: int = 30):
    """tool4seller の ASINキーワードリサーチを、サーバーから取る。

    クラウドのクロコ精査はブラウザが無く tool4seller を開けないため、
    ここから取ってキーワード表に入れる（形は精査欄の keywords と同じ）。
    """
    from app.services import tool4seller
    try:
        return tool4seller.asin_keywords(asin, limit=max(1, min(limit, 100)))
    except Exception as e:
        raise HTTPException(502, f"tool4sellerのキーワードを取れません：{e}")


@router.delete("/reviews/{research_key}")
def delete_review(research_key: str, db: Session = Depends(get_db)):
    from app.models.amazon_research import AmazonResearchReview
    db.query(AmazonResearchReview).filter(
        AmazonResearchReview.research_key == research_key).delete()
    db.commit()
    return {"ok": True}
