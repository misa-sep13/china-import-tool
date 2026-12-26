"""Vineでレビューが付いた新商品に、オートの広告を始める。

流れ（1日1回）
  1. Vineで出荷された商品（daily_sales.vine_units > 0）を「レビュー待ち」に入れる
  2. tool4seller の評価欄を見る。評価が付いていれば（＝レビュー1件以上）「レビュー付き」
  3. 設定が auto なら、オート・1日200円・入札16円・ダウンのみ で作ってLINE
     propose（最初はこちら）なら、作らずにLINEで知らせるだけ。画面の「開始」で作る

同じ商品の広告がもうあれば（手で作ったものも）作らない。
レビュー0で広告を回すと、クリックされても買われず広告費だけ出ていくため、
最初のレビューを待つ。
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func

from app.models.ads_auto import AdsConnection, AdsLaunch

logger = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))


# LINEの文面の最後に付ける、画面への行き先。
# 通知だけ見ても「どこで直すのか」が分からないため
_WHERE = ("\n\n▼ 広告\nhttps://misa-sep13.github.io/china-import-tool/#/ads")


def _now():
    return datetime.now(JST).replace(tzinfo=None)


def get_conn(db) -> AdsConnection:
    row = db.query(AdsConnection).first()
    if row is None:
        row = AdsConnection(id=1)
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def collect_vine(db) -> int:
    """Vineで出荷された商品をレビュー待ちに入れる。戻り値は新しく入れた数。"""
    from app.models.daily_sales import DailySales
    from app.models.product import Product

    rows = (db.query(DailySales.sku, DailySales.asin, func.min(DailySales.day),
                     func.max(DailySales.vine_enrollment))
            .filter(DailySales.vine_units > 0)
            .group_by(DailySales.sku, DailySales.asin).all())
    existing = {r.asin: r for r in db.query(AdsLaunch).all()}
    have = set(existing)
    added = 0
    for sku, asin, first, enr in rows:
        if asin in existing and enr and not existing[asin].vine_enrollment:
            existing[asin].vine_enrollment = enr
        if not asin or asin in have:
            continue
        p = db.query(Product).filter(Product.sku == sku).first()
        db.add(AdsLaunch(asin=asin, sku=sku, name=(p.name if p else "") or "",
                         status="waiting", vine_enrollment=enr,
                         vine_since=datetime.combine(first, datetime.min.time())
                         if first else None))
        have.add(asin)
        added += 1
    db.commit()
    return added


def apply_vine_reviews(db, items: list) -> dict:
    """Vineの画面（セラーセントラル）のレビュー数を受け取り、付いた商品を「レビュー付き」にする。

    items: [{enrollment_id, asin(親ASINのことが多い), reviews, name}]
    登録IDで商品（子ASIN）に結び付ける。バリエーションの無い商品は ASIN でも合わせる。
    tool4seller から評価が取れないので、こちらが本筋。
    """
    from app.models.ads_auto import VineEnrollment
    now = _now()

    # 送られてきた一覧は、そのまま「Vineに出したもの」として残す。
    # レビューが付いたかに関わらず、出し忘れの見張りがここを見る
    for it in items or []:
        asin = str(it.get("asin") or "").strip()
        if not asin:
            continue
        row = db.get(VineEnrollment, asin) or VineEnrollment(asin=asin)
        row.enrollment_id = str(it.get("enrollment_id") or "")
        row.name = (it.get("name") or "")[:200]
        row.status = str(it.get("status") or "")
        try:
            row.reviews = int(it.get("reviews") or 0)
            row.enrolled = int(it.get("enrolled") or 0)
        except (TypeError, ValueError):
            pass
        row.seen_at = now
        db.add(row)

    rows = db.query(AdsLaunch).all()
    by_enr, by_asin = {}, {r.asin: r for r in rows}
    for r in rows:
        if r.vine_enrollment:
            by_enr.setdefault(r.vine_enrollment, []).append(r)
    matched, ready, unknown = 0, [], []
    for it in items or []:
        try:
            n = int(it.get("reviews") or 0)
        except (TypeError, ValueError):
            n = 0
        targets = list(by_enr.get(str(it.get("enrollment_id") or ""), []))
        if not targets and it.get("asin") in by_asin:
            targets = [by_asin[it["asin"]]]
        if not targets:
            unknown.append({"asin": it.get("asin"), "reviews": n,
                            "name": (it.get("name") or "")[:30]})
            continue
        for r in targets:
            matched += 1
            r.vine_reviews = n
            r.vine_reviews_at = now
            if n > 0 and r.status == "waiting":
                r.status = "ready"
                r.review_seen_at = now
                ready.append(r.sku)
    db.commit()
    return {"matched": matched, "ready": ready, "unknown": unknown}


def check_reviews(db) -> list:
    """レビュー待ちの商品に評価が付いたか見る。付いた商品の行を返す。"""
    waiting = db.query(AdsLaunch).filter(AdsLaunch.status == "waiting").all()
    if not waiting:
        return []
    from app.services import tool4seller
    data = tool4seller.fetch_product_data([w.asin for w in waiting], days=60)
    found = []
    for w in waiting:
        v = data.get(w.asin) or {}
        try:
            rating = float(v.get("rating") or 0)
        except (TypeError, ValueError):
            rating = 0
        if rating > 0:
            w.rating = rating
            w.status = "ready"
            w.review_seen_at = _now()
            found.append(w)
    db.commit()
    return found


DONE = ("launched", "existing", "skipped")


def listing_reason(sku: str) -> str:
    """広告に入れられなかったSKUの、本当の理由をAmazonの出品情報から探す。

    広告APIは「AD_INELIGIBLE（出せない）」としか言わない。検索対象外
    （メイン画像の文字など）や在庫切れは、出品の状態を見ないと分からない。
    """
    try:
        from app.services.amazon_api import fetch_listing
        d = fetch_listing(sku)
    except Exception as e:
        return f"出品の状態を確かめられませんでした（{type(e).__name__}）"
    if not d.get("found", True) and d.get("error"):
        return d["error"]
    st = d.get("status") or []
    errs = [i.get("message") or "" for i in d.get("issues") or []
            if i.get("severity") == "ERROR"]
    parts = []
    if "DISCOVERABLE" not in st:
        parts.append("検索対象外")
    if "BUYABLE" not in st:
        parts.append("購入できない状態（在庫切れ・出品停止など）")
    head = "・".join(parts)
    if errs:
        msg = errs[0].split("。")[0][:70]
        return (head + "：" if head else "") + msg
    return head or "出品の状態に問題は見当たりません（広告側の制限かもしれません）"


def group_of(db, row: AdsLaunch) -> list:
    """同じ商品の色・サイズ違い（同じVine登録）で、まだ広告の無いものを並べる。"""
    if not row.vine_enrollment:
        return [row]
    rows = (db.query(AdsLaunch)
            .filter(AdsLaunch.vine_enrollment == row.vine_enrollment).all())
    rows = [r for r in rows if r.status not in DONE] or [row]
    return sorted(rows, key=lambda r: r.sku or "")


def _label(rows: list) -> str:
    """キャンペーン名に使う呼び名。a019_230235 と a019_240245 なら a019。"""
    import os.path
    skus = [r.sku or "" for r in rows]
    if len(skus) == 1:
        return skus[0]
    head = os.path.commonprefix(skus)
    # 「_」の切れ目で切る（a019_230235 と a019_240245 が a019_2 にならないように）
    if any(s != head and not s[len(head):].startswith("_") for s in skus):
        head = head[:head.rfind("_")] if "_" in head else head
    head = head.rstrip("_")
    return head or skus[0]


def plan_for(conn: AdsConnection, row: AdsLaunch, group: list = None) -> dict:
    from app.services.amazon_ads import plan_auto_campaign
    group = group or [row]
    return plan_auto_campaign(row.sku, row.asin,
                              int(conn.daily_budget or 200),
                              int(conn.default_bid or 16),
                              skus=[r.sku for r in group], label=_label(group))


def launch(db, row: AdsLaunch, dry_run: bool = True) -> dict:
    """1商品ぶん（色・サイズ違いはまとめて）の広告を作る。dry_run なら送らずに中身だけ返す。"""
    from app.services import amazon_ads
    conn = get_conn(db)
    group = group_of(db, row)
    if dry_run:
        return {"dry_run": True, "plan": plan_for(conn, row, group),
                "skus": [r.sku for r in group]}
    if not (conn.refresh_token and conn.profile_id and amazon_ads.has_client()):
        raise amazon_ads.AdsError("広告APIがまだつながっていません")
    if row.status in ("launched", "existing"):
        raise amazon_ads.AdsError("この商品はもう広告があります")

    # 手で作った広告がもうあるSKUは外す
    left = []
    for r in group:
        ex = amazon_ads.existing_ads(conn.refresh_token, conn.profile_id,
                                     r.sku, r.asin)
        if ex:
            r.status = "existing"
            r.campaign_id = str(ex[0].get("campaignId") or "")
            r.note = "広告がもうあるので作りませんでした"
        else:
            left.append(r)
    db.commit()
    if not left:
        return {"existing": True, "campaign_id": group[0].campaign_id}

    # 同じ商品（同じVine登録）の広告をもう始めていれば、新しく作らずにそこへ足す
    live = None
    if row.vine_enrollment:
        live = (db.query(AdsLaunch)
                .filter(AdsLaunch.vine_enrollment == row.vine_enrollment,
                        AdsLaunch.status == "launched",
                        AdsLaunch.ad_group_id.isnot(None)).first())
    if live:
        got = amazon_ads.add_product_ads(conn.refresh_token, conn.profile_id,
                                         live.campaign_id, live.ad_group_id,
                                         [r.sku for r in left])
        for x in got["skipped"]:
            x["why"] = f"{x['why']}／{listing_reason(x['sku'])}"
        bad = {x["sku"]: x["why"] for x in got["skipped"]}
        for r in left:
            if r.sku in bad:
                r.status = "error"
                r.note = f"広告に入れられませんでした：{bad[r.sku]}"
                continue
            r.status = "launched"
            r.campaign_id = live.campaign_id
            r.ad_group_id = live.ad_group_id
            r.launched_at = _now()
            r.note = f"同じ商品の広告（{live.sku}）に足しました"
        db.commit()
        if not got["added"]:
            raise amazon_ads.AdsError("広告に入れられませんでした："
                                      + "、".join(f"{k}：{v}" for k, v in bad.items()))
        return {"launched": True, "added_to": live.campaign_id,
                "campaign_id": live.campaign_id, "skus": got["added"],
                "skipped": got["skipped"]}

    plan = plan_for(conn, left[0], left)
    try:
        got = amazon_ads.create_auto_campaign(conn.refresh_token,
                                              conn.profile_id, plan)
    except Exception as e:
        why = str(e)
        if "出せない" in why or "作れません" in why:
            why += "／" + "、".join(f"{r.sku}：{listing_reason(r.sku)}" for r in left[:4])
        for r in left:
            r.status = "error"
            r.note = why[:500]
        db.commit()
        raise amazon_ads.AdsError(why)
    for x in got.get("skipped") or []:
        x["why"] = f"{x['why']}／{listing_reason(x['sku'])}"
    bad = {x["sku"]: x["why"] for x in got.get("skipped") or []}
    for r in left:
        if r.sku in bad:
            r.status = "error"
            r.note = f"このSKUだけ広告に入れられませんでした：{bad[r.sku]}"
            continue
        r.status = "launched"
        r.campaign_id = got["campaign_id"]
        r.ad_group_id = got["ad_group_id"]
        r.launched_at = _now()
        r.note = (f"オート・1日{plan['campaign']['budget']['budget']}円・"
                  f"入札{plan['ad_group']['defaultBid']}円・ダウンのみ"
                  + (f"（{len(left) - len(bad)}SKUまとめて）" if len(left) - len(bad) > 1 else ""))
    db.commit()
    return {"launched": True, **got, "plan": plan,
            "skus": [r.sku for r in left if r.sku not in bad]}


def _already_has_ads(conn, row) -> bool:
    from app.services import amazon_ads
    if not (conn.refresh_token and conn.profile_id and amazon_ads.has_client()):
        return False
    try:
        ex = amazon_ads.existing_ads(conn.refresh_token, conn.profile_id,
                                     row.sku, row.asin)
    except Exception as e:
        logger.warning(f"[ads-auto] 既存の広告を確かめられません {row.sku}: {e}")
        return False
    if ex:
        row.campaign_id = str(ex[0].get("campaignId") or "")
    return bool(ex)


def _line(text: str):
    from app.services import secretary_line
    if not secretary_line.is_configured():
        return
    try:
        secretary_line.push(text + _WHERE)
    except Exception as e:
        logger.warning(f"[ads-auto] LINEに送れません: {e}")


def _lines(db, rows: list) -> str:
    """LINEに並べる行。色・サイズ違いは1行にまとめる（広告も1本にまとめるので）。"""
    seen, out = set(), []
    for r in rows:
        key = r.vine_enrollment or r.sku
        if key in seen:
            continue
        seen.add(key)
        g = ([x for x in db.query(AdsLaunch)
              .filter(AdsLaunch.vine_enrollment == r.vine_enrollment).all()
              if x.status != "skipped"]
             if r.vine_enrollment else [r])
        n = r.vine_reviews if r.vine_reviews is not None else r.rating
        more = f"（{len(g)}SKU）" if len(g) > 1 else ""
        try:
            from app.services.vine_watch import _short
            nm = _short(r.name or "")
        except Exception:
            nm = (r.name or "")[:20]
        out.append(f"・{_label(g)}{more} {nm}（レビュー{n}件）")
    return "\n".join(out)


# ── 「この日までにレビューが付かなければ始める」予約 ──────────
# Amazon広告の特典（新しい商品を広告に出すと○円分もらえる）のように、
# レビューを待っていると期限に間に合わない商品のためのもの。
# {ASIN: {"on": "2027-01-05", "until": "2027-01-08", "why": "…"}}
START_BY = "ads_start_by"


def reserve(db, row: AdsLaunch, on: str, until: str, why: str = "") -> dict:
    from app.services.reconcile_watch import _get, _set
    d = _get(db, START_BY, {}) or {}
    d[row.asin] = {"on": on, "until": until, "why": why}
    _set(db, START_BY, d)
    m, day = int(on[5:7]), int(on[8:10])
    row.note = f"{m}月{day}日までにレビューが付かなければ、広告を始めます" + (f"（{why}）" if why else "")
    db.commit()
    return d[row.asin]


def start_reserved(db, today: str) -> tuple:
    """予約の日が来た商品の広告を始める。（始めた行, 失敗の文）を返す。

    失敗したら、期限の日まで翌日の見回りでもう一度やる
    （launch が今ある広告を先に見るので、二重には作らない）。
    """
    from app.services.reconcile_watch import _get, _set
    d = _get(db, START_BY, {}) or {}
    started, errors = [], []
    for asin, v in list(d.items()):
        row = db.get(AdsLaunch, asin)
        if row is None or row.status in DONE or today > v["until"]:
            d.pop(asin)          # もう始まった・やめた・期限切れ
            continue
        if today < v["on"]:
            continue
        try:
            if launch(db, row, dry_run=False).get("launched"):
                started.append((row, v))
            d.pop(asin)
        except Exception as e:
            errors.append(f"・{row.sku}（{(row.name or '')[:15]}）：{e}")
    _set(db, START_BY, d)
    return started, errors


def daily_tick(db, force: bool = False) -> dict:
    """1日1回。前回から20時間たっていなければ何もしない。"""
    conn = get_conn(db)
    if (conn.mode or "propose") == "off" and not force:
        return {"skipped": "止めてあります"}
    now = _now()
    if (not force and conn.last_check_at
            and now - conn.last_check_at < timedelta(hours=20)):
        return {"skipped": "今日はもう見ました"}
    if not force and now.hour < 9:
        return {"skipped": "9時より前"}

    conn.last_check_at = now
    db.commit()
    added = collect_vine(db)
    found = check_reviews(db)

    launched, proposed, errors = [], [], []
    for row in db.query(AdsLaunch).filter(AdsLaunch.status == "ready").all():
        if row.status != "ready":
            continue   # 同じ商品の色違いと一緒に、もう作った
        if (conn.mode or "propose") == "auto":
            try:
                out = launch(db, row, dry_run=False)
                if out.get("launched"):
                    launched.append(row)
                for x in out.get("skipped") or []:
                    errors.append(f"・{x['sku']}：{x['why']}（同じ商品のほかのSKUは始めました）")
            except Exception as e:
                g = [x.sku for x in db.query(AdsLaunch).filter(
                    AdsLaunch.vine_enrollment == row.vine_enrollment).all()] \
                    if row.vine_enrollment else [row.sku]
                errors.append(f"・{_label([type('r', (), {'sku': s}) for s in g])}"
                              f"（{(row.name or '')[:15]}）：{e}")
        elif not row.notified_at:
            # つながっていれば、手で広告を始めた商品は知らせない
            if _already_has_ads(conn, row):
                row.status = "existing"
                row.note = "広告がもうあるので作りません"
                continue
            proposed.append(row)
            row.notified_at = now
    db.commit()

    reserved, errs = start_reserved(db, now.date().isoformat())
    errors += [e for e in errs if e.split("（")[0] not in "\n".join(errors)]
    if reserved:
        _line("📣 Amazon広告を始めました（予約の日になったため。レビューはまだ0件です）\n"
              + "\n".join(f"・{r.sku} {(r.name or '')[:25]}" + (f"\n　{v['why']}" if v.get("why") else "")
                          for r, v in reserved)
              + f"\n\nオート・1日{conn.daily_budget}円・入札{conn.default_bid}円・ダウンのみ")

    if launched:
        _line("📣 Amazon広告を始めました（レビューが付いたため）\n"
              + _lines(db, launched)
              + f"\n\nオート・1日{conn.daily_budget}円・入札{conn.default_bid}円・ダウンのみ")
    if proposed:
        _line("⭐ レビューが付きました。広告を始められます\n"
              + _lines(db, proposed)
              + "\n\n広告の画面の「Vineのあとの広告」で「開始」を押すと、"
                f"オート・1日{conn.daily_budget}円・入札{conn.default_bid}円で始まります。")
    if errors:
        _line("⚠️ Amazon広告を始められませんでした\n" + "\n".join(errors)
              + "\n\n広告の画面の「Vineのあとの広告」で「開始…」から、もう一度できます。")
    return {"added": added, "reviewed": len(found), "launched": len(launched), "reserved": len(reserved),
            "proposed": len(proposed), "errors": errors}
