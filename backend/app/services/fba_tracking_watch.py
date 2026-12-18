"""出荷済みになった便の追跡番号を、FBA納品の箱に自動で入れる。1日に何度か。

タオタロウの配送依頼が出荷済みになると、その配送依頼番号（sn）が
そのまま追跡番号になる。これまでは人が気づいて⑥の画面で入れていたが、
入れ忘れると受領が遅れる。出荷済みになったら自動で入れる。

入れるのは「まだ入っていない納品」だけ。入れたらLINEで知らせる。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

log = logging.getLogger("fba_tracking_watch")

JST = timezone(timedelta(hours=9))
# 1日に何度か見る（出荷の知らせは日中に来る）
MIN_HOURS = 4
RUN_KEY = "fba_tracking_last_run"
STATE_KEY = "fba_tracking_done"
# 新しい順に何件の納品プランを見るか
MAX_PLANS = 30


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


def _sid_of(name: str) -> int:
    """納品プランの名前「FBA納品 便726881 2026/12/18」から便の番号を取る。"""
    import re
    m = re.search(r"便(\d+)", name or "")
    return int(m.group(1)) if m else 0


def check(db: Session, dry: bool = False) -> dict:
    """出荷済みなのに追跡番号が入っていない納品を探し、入れる。"""
    from app.services import amazon_api as amz
    from app.services import taotaro

    done = set(_get(db, STATE_KEY, []) or [])
    put, skipped, errors = [], 0, []

    for plan in amz.list_inbound_plans(MAX_PLANS):
        pid = plan.get("inboundPlanId") or ""
        sid = _sid_of(plan.get("name") or "")
        if not pid or not sid:
            continue
        try:
            shipments = amz.list_plan_shipments(pid)
        except Exception:
            continue
        for sh in shipments:
            shid = sh.get("shipmentId") or ""
            fba = sh.get("shipmentConfirmationId") or ""
            st = (sh.get("status") or "").upper()
            if not shid or not fba or fba in done:
                continue
            # 受領まで進んだものは入れる意味がない
            if st in ("CLOSED", "CANCELLED", "DELETED", "RECEIVING", "CHECKED_IN"):
                done.add(fba)
                continue
            # もう入っているか
            try:
                boxes = amz.list_shipment_boxes(pid, shid)
            except Exception as e:
                errors.append(f"{fba}：箱が読めません（{str(e)[:80]}）")
                continue
            ids = [b.get("boxId") for b in boxes if b.get("boxId")]
            if not ids:
                continue
            if all((b.get("trackingId") or "").strip() for b in boxes):
                done.add(fba)
                continue
            # タオタロウ側が出荷済みか
            try:
                so = taotaro.get_send_order(sid)
            except Exception as e:
                errors.append(f"便{sid}：配送依頼が読めません（{str(e)[:80]}）")
                continue
            if so.get("state") not in (2, 3):
                skipped += 1
                continue
            num = (so.get("sn") or "").strip()
            if not num:
                skipped += 1
                continue
            if dry:
                put.append({"fba": fba, "sid": sid, "tracking": num,
                            "boxes": len(ids), "dry": True})
                continue
            try:
                amz.set_shipment_tracking(
                    pid, shid, [{"boxId": b, "trackingId": num} for b in ids])
            except Exception as e:
                errors.append(f"{fba}：入れられません（{str(e)[:120]}）")
                continue
            done.add(fba)
            put.append({"fba": fba, "sid": sid, "tracking": num,
                        "boxes": len(ids),
                        "carrier": so.get("delivery_name") or "",
                        "fc": (sh.get("destination") or {}).get("warehouseId") or ""})

    if not dry:
        # 増えすぎないよう、新しいほうから200件だけ残す
        _set(db, STATE_KEY, list(done)[-200:])
    return {"put": put, "skipped": skipped, "errors": errors}


def _text(rows: list) -> str:
    lines = ["🚚 追跡番号を入れました", ""]
    for r in rows:
        lines.append(f"{r['fba']}（{r.get('fc') or ''}）")
        lines.append(f"　便{r['sid']}／{r['tracking']}／{r['boxes']}箱")
        if r.get("carrier"):
            lines.append(f"　{r['carrier']}")
        lines.append("")
    lines.append("セラーセントラルの納品にも入っています。")
    return "\n".join(lines).strip()


def watch_tick(db: Session, min_hours: int = MIN_HOURS) -> dict:
    last = _get(db, RUN_KEY, "")
    if last:
        try:
            if datetime.now(JST) - datetime.fromisoformat(last) < timedelta(hours=min_hours):
                return {"skipped": True}
        except Exception:
            pass
    out = check(db)
    _set(db, RUN_KEY, datetime.now(JST).isoformat())
    if out["put"]:
        from app.services import secretary_line
        if secretary_line.is_configured():
            try:
                secretary_line.push(_text(out["put"]))
            except Exception as e:
                log.warning(f"LINEに送れません: {e}")
    if out["errors"]:
        log.warning(f"[fba_tracking] {out['errors']}")
    return {"new": len(out["put"]), **out}
