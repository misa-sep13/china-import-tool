"""FBAの受領差異を見張って、LINEで知らせる。

Amazonは納品を受け取ると「予定の数」と「受け取った数」を出す。合わない
ぶんは調査を依頼できるが、**期限がある**（納品から一定の日数で締め切られ、
過ぎると補填されない）。画面を見に行かないと気づけないので、ここで見張る。

資料の提出はやらない。気づかせるところまで。

見るのは SP-API の /fba/inbound/v0/shipments。CLOSED（受領完了）の納品で
出荷数と受領数が合わないものを拾う。RECEIVING（受領中）はまだ増えるので
数えない。
"""
import json
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

# 受け取り途中はまだ増えるので、締まったものだけ見る
WATCH_STATUS = ("CLOSED",)
# 何日前の納品まで見るか。古いものは調査の期限が過ぎている
WATCH_DAYS = 120
# これ以下の差は知らせない（1〜2個は検品や梱包の誤差で出る）
MIN_GAP = 1
STATE_KEY = "fba_receipt_seen"
RUN_KEY = "fba_receipt_last_run"
# 1日1回でよい。納品の受領は日単位で進む
MIN_HOURS = 20


def _get(db: Session, key: str, default=None):
    from app.models.ads_ops import AdsOpsState
    row = db.query(AdsOpsState).filter(AdsOpsState.key == key).first()
    if not row or row.value is None:
        return default
    try:
        return json.loads(row.value)
    except Exception:
        return default


def _set(db: Session, key: str, value) -> None:
    from app.models.ads_ops import AdsOpsState
    row = db.query(AdsOpsState).filter(AdsOpsState.key == key).first()
    if row is None:
        row = AdsOpsState(key=key)
        db.add(row)
    row.value = json.dumps(value, ensure_ascii=False)
    db.commit()


def find_gaps(days: int = WATCH_DAYS) -> list:
    """受領数が出荷数に足りない納品を拾う。"""
    from app.services.amazon_api import fetch_inbound_shipments

    since = ((datetime.now(timezone.utc) + timedelta(hours=9)).date()
             - timedelta(days=days)).isoformat()
    out = []
    for sku, rec in (fetch_inbound_shipments(days) or {}).items():
        for s in rec.get("shipments") or []:
            if (s.get("status") or "") not in WATCH_STATUS:
                continue
            at = s.get("shipped_at") or ""
            if at and at < since:
                continue
            shipped = int(s.get("shipped") or 0)
            received = int(s.get("received") or 0)
            gap = shipped - received
            if gap < MIN_GAP:
                continue
            out.append({
                "sku": sku,
                "shipment_id": s.get("shipment_id") or "",
                "name": s.get("name") or "",
                "shipped_at": at,
                "shipped": shipped,
                "received": received,
                "gap": gap,
            })
    out.sort(key=lambda x: (x["shipped_at"], x["sku"]), reverse=True)
    return out


def _names_by_sku(db) -> dict:
    """SKU → 短い商品名。SKUだけだとどの商品か分からないため。"""
    from app.models.product import Product
    out = {}
    for p in db.query(Product).all():
        if not p.sku:
            continue
        name = re.sub(r"^[【\[][^】\]]*[】\]]\s*", "", (p.name or "").strip())
        name = " ".join(name.split()[:4])[:24]
        if name:
            out[p.sku] = name
    return out


def _text(rows: list, names: dict = None) -> str:
    from app.services import line_links
    names = names or {}
    lines = ["⚠️ FBAの受領差異があります", ""]
    for r in rows:
        nm = names.get(r["sku"])
        lines.append((f"{nm}（{r['sku']}）" if nm else r["sku"])
                     + f"　{r['received']}/{r['shipped']}個（−{r['gap']}）")
        if r["shipped_at"]:
            lines.append(f"　{r['shipped_at']} の納品")
        if r["shipment_id"]:
            lines.append(f"　{r['shipment_id']}")
    lines += ["", "調査には期限があります。",
              "セラーセントラルの「納品の内容」から資料を出してください。",
              "", "▼納品の一覧", line_links.SELLER_SHIPMENTS]
    return "\n".join(lines)


def watch_tick(db: Session, force: bool = False) -> dict:
    """新しく出た差異だけをLINEで知らせる。

    同じ差異を毎時間送らないよう、一度知らせたものは覚えておく。
    数が増えた（さらに足りなくなった）ときは、もう一度知らせる。

    1時間ごとに呼ばれるが、動くのは前回から20時間経ってから。
    納品の受領は日単位で進むので、それより細かく見ても意味がない
    （SP-APIを無駄に叩くだけ）。
    """
    from app.services import secretary_line

    now = datetime.now(timezone.utc)
    if not force:
        last = _get(db, RUN_KEY)
        if last:
            try:
                if (now - datetime.fromisoformat(last)).total_seconds() < MIN_HOURS * 3600:
                    return {"skipped": "まだ時間が経っていません"}
            except Exception:
                pass
    _set(db, RUN_KEY, now.isoformat())

    rows = find_gaps()
    seen = _get(db, STATE_KEY, {}) or {}
    fresh = [r for r in rows
             if force or int(seen.get(f"{r['shipment_id']}:{r['sku']}", -1)) != r["gap"]]
    if not fresh:
        return {"gaps": len(rows), "new": 0, "sent": False}

    sent = False
    err = None
    if secretary_line.is_configured():
        try:
            secretary_line.push(_text(fresh, _names_by_sku(db)))
            sent = True
        except secretary_line.LineError as e:
            err = e.message

    if sent:
        # 送れたものだけ覚える。送れなかったら次の回にもう一度出す
        for r in fresh:
            seen[f"{r['shipment_id']}:{r['sku']}"] = r["gap"]
        _set(db, STATE_KEY, seen)

    return {"gaps": len(rows), "new": len(fresh), "sent": sent, "error": err,
            "items": fresh}
