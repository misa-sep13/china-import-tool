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

# 納品の経過（届いた→受領中→受領完了）を知らせるための覚え書き。
# 納品ごとに「どこまで知らせたか」を持ち、進んだときだけ出す。
# 受領中の数が増えるたびに送ると毎日うるさいので、段が変わったときだけ。
STAGE_KEY = "fba_receipt_stage"
# 経過を見る日数。差異（120日）より短くてよい。古い納品はもう動かない
STAGE_DAYS = 45
# 手で送り直すときに出す件数の上限（全部出すと1通が長すぎる）
FORCE_MAX = 10
# Amazonのステータスを3つの段にまとめる。これ以外（作成中・発送前）は
# こちらの手元の話なので知らせない
STAGE_OF = {
    "DELIVERED": "arrived",
    "CHECKED_IN": "arrived",
    "RECEIVING": "receiving",
    "CLOSED": "closed",
}
STAGE_ORDER = {"arrived": 1, "receiving": 2, "closed": 3}
STAGE_LABEL = {
    "arrived": ("🚚", "Amazonに届きました"),
    "receiving": ("📥", "受領が始まりました"),
    "closed": ("✅", "受領が終わりました"),
}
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


def find_stages(days: int = STAGE_DAYS) -> list:
    """納品ごとに、いまどの段にいるかを返す。

    fetch_inbound_shipments はSKU単位で返ってくるが、知らせたいのは
    「この便が受領された」なので、納品ごとにまとめ直す。
    同じSP-APIの結果を使うので、呼び出しは増えない。
    """
    from app.services.amazon_api import fetch_inbound_shipments

    since = ((datetime.now(timezone.utc) + timedelta(hours=9)).date()
             - timedelta(days=days)).isoformat()
    by_sid = {}
    for sku, rec in (fetch_inbound_shipments(days) or {}).items():
        for s in rec.get("shipments") or []:
            stage = STAGE_OF.get(s.get("status") or "")
            if not stage:
                continue
            at = s.get("shipped_at") or ""
            if at and at < since:
                continue
            sid = s.get("shipment_id") or ""
            if not sid:
                continue
            row = by_sid.setdefault(sid, {
                "shipment_id": sid, "name": s.get("name") or "",
                "status": s.get("status") or "", "stage": stage,
                "shipped_at": at, "shipped": 0, "received": 0, "skus": [],
            })
            shipped = int(s.get("shipped") or 0)
            received = int(s.get("received") or 0)
            row["shipped"] += shipped
            row["received"] += received
            row["skus"].append({"sku": sku, "shipped": shipped, "received": received})
    out = list(by_sid.values())
    out.sort(key=lambda x: (x["shipped_at"], x["shipment_id"]), reverse=True)
    return out


def _short_date(iso: str) -> str:
    """2026-12-18 → 12/18。知らせの中では年はいらない。"""
    if not iso or len(iso) < 10:
        return "日付不明"
    return f"{iso[5:7]}/{iso[8:10]}"


def _stage_text(rows: list, names: dict = None) -> str:
    """進んだ納品を、段ごとにまとめて1通にする。"""
    names = names or {}
    lines = ["📦 Amazon納品の経過", ""]
    for stage in ("closed", "receiving", "arrived"):
        part = [r for r in rows if r["stage"] == stage]
        if not part:
            continue
        mark, label = STAGE_LABEL[stage]
        lines.append(f"{mark} {label}")
        for r in part:
            lines.append(f"　{_short_date(r['shipped_at'])} の納品"
                         f"（{r['shipment_id']}）")
            rest = r["shipped"] - r["received"]
            if stage == "arrived":
                # まだ数えてもらう前。受領数は0で当たり前なので出さない
                lines.append(f"　　{r['shipped']}個")
            elif stage == "receiving":
                # 途中なので「足りない」ではない。残りとして書く
                lines.append(f"　　{r['received']}/{r['shipped']}個"
                             + (f"　残り{rest}個" if rest > 0 else ""))
            else:
                lines.append(f"　　{r['received']}/{r['shipped']}個"
                             + ("　ぴったり" if rest == 0 else f"　−{rest}個"))
            # 何が入っていたかが分かるように、商品名を少しだけ添える
            tops = sorted(r["skus"], key=lambda x: -x["shipped"])[:3]
            for t in tops:
                nm = names.get(t["sku"]) or t["sku"]
                if stage == "arrived":
                    lines.append(f"　　・{nm} {t['shipped']}個")
                else:
                    lines.append(f"　　・{nm} {t['received']}/{t['shipped']}")
            if len(r["skus"]) > 3:
                lines.append(f"　　・ほか{len(r['skus']) - 3}商品")
        lines.append("")
    return "\n".join(lines).rstrip()


def _stage_moves(db, rows: list, force: bool = False):
    """前に知らせたときより段が進んだ納品だけを返す。

    初めて動かすときは、いまある納品すべてが「新しく進んだ」ことに
    なってしまう。過去の納品が一度に何十件も届いても困るので、
    最初の1回は覚えるだけで送らない。
    """
    seen = _get(db, STAGE_KEY, None)
    first = seen is None
    seen = seen or {}
    moves = []
    for r in rows:
        before = STAGE_ORDER.get(seen.get(r["shipment_id"], ""), 0)
        now = STAGE_ORDER.get(r["stage"], 0)
        if force or now > before:
            moves.append(r)
    if first and not force:
        # 今の状態を覚えるだけ。次に進んだぶんから知らせる
        _set(db, STAGE_KEY, {r["shipment_id"]: r["stage"] for r in rows})
        return []
    if force:
        # 手で送り直すとき。45日ぶん全部だと長すぎるので直近だけにする
        return moves[:FORCE_MAX]
    return moves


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
    """納品の経過と、新しく出た差異をLINEで知らせる。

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

    names = _names_by_sku(db)

    # ① 受領差異（期限があるので最優先）
    rows = find_gaps()
    seen = _get(db, STATE_KEY, {}) or {}
    fresh = [r for r in rows
             if force or int(seen.get(f"{r['shipment_id']}:{r['sku']}", -1)) != r["gap"]]

    # ② 納品の経過（届いた→受領中→受領完了）
    stages = find_stages()
    moves = _stage_moves(db, stages, force=force)

    if not fresh and not moves:
        return {"gaps": len(rows), "new": 0, "moves": 0, "sent": False}

    # 差異と経過は同じ便の話なので、1通にまとめて送る。
    # 別々に送ると、同じ納品の知らせが2通続いて読みにくい
    parts = []
    if fresh:
        parts.append(_text(fresh, names))
    if moves:
        parts.append(_stage_text(moves, names))

    sent = False
    err = None
    if secretary_line.is_configured():
        try:
            secretary_line.push("\n\n".join(parts))
            sent = True
        except secretary_line.LineError as e:
            err = e.message

    if sent:
        # 送れたものだけ覚える。送れなかったら次の回にもう一度出す
        for r in fresh:
            seen[f"{r['shipment_id']}:{r['sku']}"] = r["gap"]
        _set(db, STATE_KEY, seen)
        if moves:
            keep = _get(db, STAGE_KEY, {}) or {}
            for r in moves:
                keep[r["shipment_id"]] = r["stage"]
            _set(db, STAGE_KEY, keep)

    return {"gaps": len(rows), "new": len(fresh), "moves": len(moves),
            "sent": sent, "error": err, "items": fresh, "stage_items": moves}
