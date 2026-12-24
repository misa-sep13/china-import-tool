"""登録した画像が、実際の商品ページに出ているかを見張る。

セラーセントラルにエラーが出ていなくても、Amazonが画像を黙って
落とすことがある（9枚登録したのに6枚しか出ない、差し替えたのに
反映されない、など）。出品の中身（登録したぶん）と、カタログが
返す画像（実際にページに出ているぶん）を毎日つき合わせて、
減っている商品だけ知らせる。
"""
import logging
import urllib.parse

import io
import json

from sqlalchemy.orm import Session

from app.services import amazon_api

log = logging.getLogger("amazon_image_watch")

MP = "A1VC38T7YXB528"
STATE_KEY = "amazon_image_gaps_last"
RUN_KEY = "amazon_image_watch_last_run"
MIN_HOURS = 20
# 長い辺がこれより小さい画像は、Amazonで拡大できず粗く見える
# （a015・a017：小さいサイズのまま登録され、外注さんが目で見て気づいた）
SMALL_PX = 1000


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


def _hash(url: str):
    """画像の見た目を短い数字にする（大きさや圧縮が違っても同じ絵なら近い値）。

    Amazonは上げた画像を作り直して別のURLで配るので、URLでは比べられない。
    絵そのものを落として見比べる。
    """
    import urllib.request
    from PIL import Image
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "image-check"})
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
        im = Image.open(io.BytesIO(raw)).convert("L").resize((16, 16))
    except Exception as e:
        log.warning("画像が落とせません %s: %s", url[:60], e)
        return None
    px = list(im.getdata())
    avg = sum(px) / len(px)
    bits = 0
    for i, v in enumerate(px):
        if v > avg:
            bits |= 1 << i
    return bits


def _diff(a, b) -> int:
    """2つの絵がどれだけ違うか（0なら同じ絵）。"""
    return bin(a ^ b).count("1")


def _live_main_url(asin: str):
    """実際にページに出ているメイン画像のURL（いちばん大きいもの）。"""
    params = urllib.parse.urlencode({"marketplaceIds": MP, "includedData": "images"})
    try:
        data = amazon_api._call_sp_api(f"/catalog/2022-04-01/items/{asin}?{params}")
    except Exception:
        return None
    best = None
    for s in data.get("images", []):
        for img in s.get("images", []):
            if img.get("variant") != "MAIN":
                continue
            if best is None or (img.get("height") or 0) > (best.get("height") or 0):
                best = img
    return (best or {}).get("link")


def _live_images(asin: str, sizes: dict = None) -> list:
    """実際にページに出ている画像（MAIN＋サブ）。

    sizes を渡すと、画像ごとのいちばん大きい版の長い辺（px）をそこへ入れる。
    """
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
            if v and sizes is not None:
                side = max(int(img.get("height") or 0), int(img.get("width") or 0))
                sizes[v] = max(sizes.get(v, 0), side)
    return sorted({v for v, _ in out})


def check(db: Session, skus: list = None, deep: bool = True) -> dict:
    """登録した画像と、出ている画像を比べる。

    枚数が減っていないかに加えて、deep のときはメイン画像の絵そのものが
    すり替わっていないか（登録したのに前の絵のままなど）も見る。
    """
    from app.models.product import Product

    q = db.query(Product).filter(Product.is_active.is_(True))
    rows = [p for p in q.all() if (p.asin or "").strip()]
    if skus:
        rows = [p for p in rows if p.sku in skus]

    # 在庫が無い子は、Amazonのページが同じ親の別の色を出す。
    # 絵が違って当たり前なので、すり替わりとして数えない
    # （a022_gradation_black と a010_white で毎回知らせが飛んでいた）
    try:
        inv = amazon_api.fetch_inventory() or {}
    except Exception as e:
        log.warning("FBA在庫が取れません（在庫0の判定をしません）: %s", e)
        inv = {}
    # 数えるのは「いま買える数」だけ。納品中やFC作業中を足すと、
    # 棚に無くてページは別の色を出しているのに、在庫ありと見てしまう
    # （a022_gradation_black は在庫あり0・入出荷作業中3で知らせが飛んだ）
    in_stock = set()
    for v in inv.values():
        if (v.get("available") or 0) > 0 and v.get("fnsku"):
            in_stock.add(v["fnsku"])

    gaps = []
    small = []
    swapped = []
    skipped = []
    for p in rows:
        # 在庫が無い子は、ページが同じ親の別の色を出す。枚数も絵も
        # 違って当たり前なので、まるごと見ない
        if inv and (p.fnsku or "").strip() not in in_stock:
            skipped.append(p.sku)
            continue
        sizes = {}
        live = _live_images(p.asin, sizes)
        if live is None:
            continue
        tiny = sorted(v for v, px in sizes.items() if 0 < px < SMALL_PX)
        if tiny:
            small.append({"sku": p.sku, "name": (p.name or "")[:40], "asin": p.asin,
                          "variants": tiny, "px": min(sizes[v] for v in tiny)})
        try:
            listed = amazon_api.fetch_listing(p.sku) or {}
        except Exception as e:
            log.warning("出品が読めません %s: %s", p.sku, e)
            continue
        imgs = [x for x in (listed.get("image_urls") or [])
                if isinstance(x, dict) and x.get("url")]
        slots = [x.get("slot") for x in imgs]

        # メイン画像が、登録したものと違う絵になっていないか
        if deep:
            mine = next((x["url"] for x in imgs
                         if x.get("slot") == "main_product_image_locator"), None)
            shown = _live_main_url(p.asin)
            if mine and shown:
                h1, h2 = _hash(mine), _hash(shown)
                if h1 is not None and h2 is not None and _diff(h1, h2) > 24:
                    swapped.append({
                        "sku": p.sku,
                        "name": (p.name or "")[:40],
                        "asin": p.asin,
                        "listed_url": mine,
                        "shown_url": shown,
                        "diff": _diff(h1, h2),
                    })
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
    return {"checked": len(rows), "gaps": gaps, "swapped": swapped, "small": small,
            "在庫0で見なかった": skipped}


def notify(db: Session, force: bool = False) -> dict:
    """減っている商品があればLINEで知らせる。同じ内容は一度だけ。"""
    from app.services import secretary_line

    out = check(db)
    gaps = out["gaps"]
    swapped = out.get("swapped") or []
    small = out.get("small") or []
    sign = json.dumps([[g["sku"], g["listed"], g["live"]] for g in gaps]
                      + [[s["sku"], "main"] for s in swapped]
                      + [[s["sku"], "small"] + s["variants"] for s in small],
                      ensure_ascii=False)
    if not force and _get(db, STATE_KEY) == sign:
        return {"sent": False, "reason": "前と同じ", **out}

    if gaps or swapped or small:
        lines = ["⚠️ 登録した画像が商品ページで正しく出ていません", ""]
        for g in gaps:
            lines.append(f"{g['name']}（{g['sku']}）")
            lines.append(f"　登録 {g['listed']}枚 / 表示 {g['live']}枚"
                         f"（{g['listed'] - g['live']}枚ぶん消えています）")
            
        for s2 in swapped:
            lines.append(f"{s2['name']}（{s2['sku']}）")
            lines.append("　メイン画像が、登録したものと違う絵のままです")
        for s3 in small:
            lines.append(f"{s3['name']}（{s3['sku']}）")
            lines.append(f"　画像が小さく粗く出ています（{len(s3['variants'])}枚・"
                         f"いちばん小さいもので{s3['px']}px。{SMALL_PX}px以上が必要）")
        lines.append("")
        from app.services import line_links
        for x in {y["sku"]: y for y in gaps + swapped + small}.values():
            lines.append(f"▼{x['sku']}の画像を直す")
            lines.append(line_links.research_of_sku(db, x["sku"]) or line_links.seller(x["sku"]))
        lines.append("")
        lines.append("エラーは出ないまま落とされることがあります。"
                     "出品の画像URLを入れ直すと戻ることが多いです。")
        if small:
            lines.append("小さい画像は、デザイナーから元の大きさの画像をもらい直して入れ直してください。")
        secretary_line.push("\n".join(lines))

    _set(db, STATE_KEY, sign)
    return {"sent": bool(gaps or swapped or small), **out}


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
