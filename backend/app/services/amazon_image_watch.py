"""登録した画像が、実際の商品ページに出ているかを見張る。

セラーセントラルにエラーが出ていなくても、Amazonが画像を黙って
落とすことがある（9枚登録したのに6枚しか出ない、差し替えたのに
反映されない、など）。出品の中身（登録したぶん）と、カタログが
返す画像（実際にページに出ているぶん）を毎日つき合わせて、
減っている商品だけ知らせる。
"""
import logging
import urllib.parse

import json

from sqlalchemy.orm import Session

from app.services import amazon_api

log = logging.getLogger("amazon_image_watch")

MP = "A1VC38T7YXB528"
STATE_KEY = "amazon_image_gaps_last"
RUN_KEY = "amazon_image_watch_last_run"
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


def _live_images(asin: str) -> list:
    """実際にページに出ている画像（MAIN＋サブ）。"""
    params = urllib.parse.urlencode({"marketplaceIds": MP, "includedData": "images"})
    try:
        data = amazon_api._call_sp_api(f"/catalog/2022-04-01/items/{asin}?{params}")
    except Exception as e:
        log.warning("カタログが読めません %s: %s", asin, e)
        return None
    out = []
    for s in data.get("images", []):
        if s.get("marketplaceId") and s["marketplaceId"] != MP:
            continue
        for img in s.get("images", []):
            v = img.get("variant")
            # 同じ画像の大小が何枚も返るので、いちばん大きいものだけ数える
            if v and (v, img.get("height")) not in out:
                out.append((v, img.get("height")))
    return sorted({v for v, _ in out})


def check(db: Session, skus: list = None) -> dict:
    """登録した枚数と、出ている枚数を比べる。"""
    from app.models.product import Product

    q = db.query(Product).filter(Product.is_active.is_(True))
    rows = [p for p in q.all() if (p.asin or "").strip()]
    if skus:
        rows = [p for p in rows if p.sku in skus]

    gaps = []
    for p in rows:
        live = _live_images(p.asin)
        if live is None:
            continue
        try:
            listed = amazon_api.fetch_listing(p.sku) or {}
        except Exception as e:
            log.warning("出品が読めません %s: %s", p.sku, e)
            continue
        slots = [x.get("slot") for x in (listed.get("image_urls") or [])
                 if isinstance(x, dict) and x.get("url")]
        n_listed = len(slots)
        n_live = len(live)
        if n_listed and n_live < n_listed:
            gaps.append({
                "sku": p.sku,
                "name": (p.name or "")[:40],
                "asin": p.asin,
                "listed": n_listed,
                "live": n_live,
                "slots": slots,
                "live_variants": live,
            })
    return {"checked": len(rows), "gaps": gaps}


def notify(db: Session, force: bool = False) -> dict:
    """減っている商品があればLINEで知らせる。同じ内容は一度だけ。"""
    from app.services import secretary_line

    out = check(db)
    gaps = out["gaps"]
    sign = json.dumps([[g["sku"], g["listed"], g["live"]] for g in gaps],
                      ensure_ascii=False)
    if not force and _get(db, STATE_KEY) == sign:
        return {"sent": False, "reason": "前と同じ", **out}

    if gaps:
        lines = ["⚠️ 登録した画像が商品ページに出ていません", ""]
        for g in gaps:
            lines.append(f"{g['name']}（{g['sku']}）")
            lines.append(f"　登録 {g['listed']}枚 / 表示 {g['live']}枚"
                         f"（{g['listed'] - g['live']}枚ぶん消えています）")
            
        lines.append("")
        lines.append("エラーは出ないまま落とされることがあります。"
                     "出品の画像URLを入れ直すと戻ることが多いです。")
        secretary_line.push("\n".join(lines))

    _set(db, STATE_KEY, sign)
    return {"sent": bool(gaps), **out}


def tick(db: Session, min_hours: int = MIN_HOURS) -> dict:
    """1日1回だけ走らせる。"""
    from datetime import datetime, timezone
    last = _get(db, RUN_KEY)
    now = datetime.now(timezone.utc)
    if last:
        try:
            prev = datetime.fromisoformat(last)
            if (now - prev).total_seconds() < min_hours * 3600:
                return {"skipped": True}
        except Exception:
            pass
    out = notify(db)
    _set(db, RUN_KEY, now.isoformat())
    return out
