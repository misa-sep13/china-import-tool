"""Amazonの出品に付いた「検索対象外」や差し止めを見張る。1日1回。

セラーセントラルを開かないと気づけない。検索対象外になると検索に
出ず、広告も出せないので、売れているのに止まったままになる
（a015_silver が11/14から検索対象外のまま、12/18まで気づけなかった）。

売れる状態（BUYABLE）なのに検索に出ない（DISCOVERABLE でない）ものを
いちばん重く見る。出品前の親SKUや作りかけは毎日鳴っても仕方がないので外す。
ただし、画像の中身などをAmazonに断られたものは、在庫が無くても知らせる。
在庫が届いてから気づくと、直るまで売れない（a026 がこれで漏れていた 2026-12-24）。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

log = logging.getLogger("listing_health_watch")

JST = timezone(timedelta(hours=9))
MIN_HOURS = 20
RUN_KEY = "listing_health_last_run"
STATE_KEY = "listing_health_seen"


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


def _name_of(db: Session, sku: str, fallback: str = "") -> str:
    """商品マスタの名前。無ければAmazonの題名の頭だけ。"""
    from app.models.product import Product
    p = db.query(Product).filter(Product.sku == sku).first()
    if p and (p.name or "").strip():
        return (p.name or "").strip()[:24]
    return (fallback or "")[:24]


def _refused(errs: list) -> bool:
    """直さないと検索に出ない指摘か。画像がまだ無いだけのものは含めない。"""
    return any("差し止めを解除" in (i.get("message") or "")
               and "不足している" not in (i.get("message") or "") for i in errs)


def find_problems(db: Session) -> list:
    """知らせる値打ちのある出品だけ返す。

    売れる状態なのに検索に出ないもの（いちばん困る）と、
    Amazonが差し止めているもの。
    """
    from app.services.amazon_api import listings_health

    out = []
    for x in listings_health():
        sku = (x.get("sku") or "").strip()
        status = x.get("status") or []
        errs = [i for i in (x.get("issues") or []) if i.get("severity") == "ERROR"]
        if not sku:
            continue
        buyable = "BUYABLE" in status
        found = "DISCOVERABLE" in status
        # 売れる状態なのに検索に出ない＝検索対象外。売上に直に響く
        if buyable and not found:
            kind = "検索対象外"
        # 売れる状態で、Amazonが問題として挙げているもの
        elif buyable and errs:
            kind = "出品に問題"
        # 在庫が無くても、断られた画像は直さないと届いてからも検索に出ない
        elif not buyable and _refused(errs):
            kind = "検索に出せません（在庫なし）"
            errs = [i for i in errs if _refused([i])]
        else:
            # 出品前・作りかけ・親SKUは毎日鳴らさない
            continue
        out.append({
            "sku": sku,
            "name": _name_of(db, sku, x.get("name") or ""),
            "kind": kind,
            "codes": sorted({str(i.get("code")) for i in errs}),
            "why": (errs[0].get("message") if errs else "")[:120],
        })
    # 色ごとに出ていれば、親は同じことなので省く
    kids = {r["sku"].split("_")[0] for r in out if "_" in r["sku"]}
    out = [r for r in out if r["sku"] not in kids]
    for r in out:
        if _is_image(r["why"]):
            r["fix"] = _box_link(db, r["sku"])
    return out


# LINEでの見せ方。kind は「知らせ済み」の控えに使うので、変えると全部鳴り直す
SHOW = {"検索対象外": "検索に出ていません",
        "出品に問題": "Amazonから指摘あり",
        "検索に出せません（在庫なし）": "このままだと検索に出ません（在庫はまだなし）"}


def _is_image(why: str) -> bool:
    return "メイン画像" in why and "テキスト" in why


def _box_link(db: Session, sku: str) -> str:
    """箱型を頼む画面。ツールに出品の記録が無い商品は空。"""
    from app.models.amazon_listing import AmazonListing, AmazonListingChild
    from app.services import line_links
    hit = (db.query(AmazonListing.id)
           .outerjoin(AmazonListingChild, AmazonListingChild.listing_id == AmazonListing.id)
           .filter((AmazonListingChild.sku == sku) | (AmazonListing.parent_sku == sku))
           .order_by(AmazonListing.id.desc()).first())
    return line_links.app(f"image-box?l={hit[0]}") if hit else ""


def _text(rows: list) -> str:
    # 「出品が止まっています」「差し止め」は、アカウントが止まったように読めて
    # 心臓に悪いので使わない（2026-12-25）。何を直すのかを見出しに書く
    from app.services import line_links
    img = all(_is_image(r["why"]) for r in rows)
    head = "メイン画像の直しが必要な商品" if img else "Amazonで直しが必要な商品"
    lines = [f"🔧 {head}（{len(rows)}件）",
             "商品ごとの指摘です。アカウント停止のお知らせではありません。", ""]
    for r in rows[:8]:
        lines.append(f"・{r['name']}（{r['sku']}）　{SHOW.get(r['kind'], r['kind'])}")
        if _is_image(r["why"]):
            lines.append("　メイン画像に文字やロゴがある、という指摘です")
        elif r["why"]:
            lines.append(f"　{r['why'].replace('差し止め', '検索対象外')[:70]}")
        lines.append("　" + line_links.seller(r["sku"]))
        if r.get("fix"):
            lines.append("　▼画像の作り直しを頼む　" + r["fix"])
    if len(rows) > 8:
        lines.append(f"・ほか{len(rows) - 8}件")
    lines += ["", "直るまで、この商品は検索に出ず、広告も出せないことがあります。",
              "セラーセントラルの「出品情報の検索対象外に関する問題を修正する」"
              "から直してください。"]
    return "\n".join(lines)


def watch_tick(db: Session, force: bool = False) -> dict:
    """止まっている出品だけLINEで知らせる。同じものは1回だけ。"""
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

    rows = find_problems(db)
    # 直った出品の提案を閉じる。人が「やった」を押さなくても消える
    close_fixed(db, rows)
    seen = _get(db, STATE_KEY, {}) or {}
    fresh = [r for r in rows if force or seen.get(r["sku"]) != r["kind"]]
    if not fresh:
        # 直ったものは控えから消す。また起きたらもう一度知らせる
        now_skus = {r["sku"] for r in rows}
        if set(seen) - now_skus:
            _set(db, STATE_KEY, {k: v for k, v in seen.items() if k in now_skus})
        return {"problems": len(rows), "new": 0, "sent": False}

    sent = False
    err = None
    if secretary_line.is_configured():
        try:
            secretary_line.push(_text(fresh))
            sent = True
        except secretary_line.LineError as e:
            err = e.message

    if sent:
        now_skus = {r["sku"] for r in rows}
        seen = {k: v for k, v in seen.items() if k in now_skus}
        for r in fresh:
            seen[r["sku"]] = r["kind"]
        _set(db, STATE_KEY, seen)

    return {"problems": len(rows), "new": len(fresh), "sent": sent,
            "error": err, "items": fresh}


def close_fixed(db: Session, problems: list) -> list:
    """Amazonのエラーが消えた出品の提案を、自分で閉じる。

    画像の差し止めは「売上を伸ばす案」ではなく、直さないと売れない
    必須事項。直ったら用が済むので、人が「やった」を押さなくても
    消えるようにする。押し忘れた提案がいつまでも残り、朝の見回りが
    直った商品を毎日「検索に出ない」と言い続けていた。

    problems は find_problems の結果。Amazonから読めなかったときに
    空リストを渡すと全部閉じてしまうので、呼ぶ側で必ず確かめること。

    「やった（done）」ではなく resolved にする。done は7日後・14日後に
    効き目を数え始めるが、これは売上施策ではないので数える意味がない。
    """
    from app.models.amazon_action import AmazonAction

    # 親SKUと色違いは同じ商品として扱う。a026_4040 が止まっていれば
    # a026 の提案もまだ用がある（親を直さないと子は戻らない）
    bad = set()
    for r in problems:
        sku = (r.get("sku") or "").strip()
        if sku:
            bad.add(sku)
            bad.add(sku.split("_")[0])

    today = datetime.now(JST).date().isoformat()
    closed = []
    rows = (db.query(AmazonAction)
            .filter(AmazonAction.kind == "listing",
                    AmazonAction.status.in_(["proposed", "approved"])).all())
    for a in rows:
        sku = (a.sku or "").strip()
        if not sku or sku in bad or sku.split("_")[0] in bad:
            continue
        a.status = "resolved"
        a.note = ((a.note or "")
                  + f"\n【自動】{today} Amazonのエラーが消えたので閉じました").strip()
        closed.append(sku)
    if closed:
        db.commit()
    return closed
