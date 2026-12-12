"""楽天の売上を伸ばす、の自動でやるところ。

1) SSクーポンを作る（ボタンから・または SS開始の数日前に自動で）
   RMSのクーポンAPIで、率ごとに1枚ずつ「複数商品・定率・1人1回」のクーポンを作り、
   「やったこと」に商品ごとに記録する。
2) RPPの見張り（1時間ごと）
   楽天のRPPは日予算が無い。在庫が0なのに広告が当たり続けるのが一番こわいので、
   ・在庫0になった商品は広告を止める（除外に入れる予約。拡張機能が実行）
   ・自動で止めたものは、在庫が戻ったら再開する
   ・クリックの暴走、在庫0での消化はLINEで知らせる（同じものは1回だけ）
   ・広告の数字が入ってこなくなったら知らせる（Chromeが閉じていると入らない）
"""
import json
import logging
import re
from datetime import date, datetime, time, timedelta, timezone

logger = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))


# LINEの文面の最後に付ける、画面への行き先。
# 通知だけ見ても「どこで直すのか」が分からないため
_WHERE = ("\n\n▼ 売上を伸ばす\nhttps://misa-sep13.github.io/china-import-tool/#/rakuten/growth")


def _now() -> datetime:
    return datetime.now(JST).replace(tzinfo=None)


def get_settings(db):
    from app.models.rakuten_item_analysis import RakutenGrowthSettings
    row = db.query(RakutenGrowthSettings).first()
    if row is None:
        row = RakutenGrowthSettings(id=1)
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def _line(text: str):
    from app.services import secretary_line
    if not secretary_line.is_configured():
        return
    try:
        secretary_line.push(text + _WHERE)
    except Exception as e:
        logger.warning(f"[rakuten-growth] LINEに送れません: {e}")


def _keys(db):
    from app.models.rakuten_settings import RakutenSettings
    st = db.query(RakutenSettings).first()
    if not st or not st.rms_service_secret or not st.rms_license_key:
        return None
    return st.rms_service_secret, st.rms_license_key


# ===================== クーポン =====================

def ss_times(ss: dict) -> tuple:
    """SSの開始と終わり。

    ふだんは「開始日の20時」から「終了日の1時59分」まで。
    時刻まで渡されたとき（2026-12-04T20:00:00）はそれをそのまま使う。
    クーポンをSS全期間ではなく、初日の4時間だけ・5日だけ・10日だけ、と
    細かく割って出したいことがあるため。
    """
    if "T" in str(ss["start"]):
        return (datetime.fromisoformat(ss["start"]),
                datetime.fromisoformat(ss["end"]))
    start = datetime.combine(date.fromisoformat(ss["start"]), time(20, 0))
    end = datetime.combine(date.fromisoformat(ss["end"]), time(1, 59))
    return start, end


def issued_for(db, ss_key: str) -> list:
    from app.models.rakuten_item_analysis import RakutenCoupon
    return (db.query(RakutenCoupon)
            .filter(RakutenCoupon.ss_key == ss_key, RakutenCoupon.status == "issued")
            .order_by(RakutenCoupon.rate.desc()).all())


def issue_ss_coupons(db, groups: dict, ss: dict, source: str = "manual",
                     title_now: bool = False, skip_titles: bool = False) -> dict:
    """{率: [商品管理番号]} を、率ごとに1枚ずつ作る。同じSSで作り済みの率は飛ばす。"""
    from app.models.rakuten_item_analysis import RakutenAction, RakutenCoupon
    from app.services import rakuten_coupon as rc

    keys = _keys(db)
    if not keys:
        raise rc.CouponError("RMSの鍵が設定されていません")
    start, end = ss_times(ss)
    now = _now()
    if end <= now:
        raise rc.CouponError("このSSはもう終わっています")
    # 始まってから作るときは、少し先から使えるようにする
    use_from = max(start, now + timedelta(minutes=10))
    done_rates = {c.rate for c in issued_for(db, ss["key"])}

    made, skipped, errors = [], [], []
    for rate, mns in sorted(groups.items(), key=lambda x: -int(x[0])):
        rate = int(rate)
        mns = sorted({str(m).strip() for m in mns if str(m).strip()})
        if not rate or not mns:
            continue
        if rate in done_rates:
            skipped.append(rate)
            continue
        name = f"スーパーセール限定 {rate}%OFFクーポン"
        caption = (f"スーパーセール期間限定の{rate}%OFFクーポンです。"
                   "対象商品にお使いいただけます（お一人様1回限り）。")
        row = RakutenCoupon(ss_key=ss["key"], rate=rate, name=name,
                            start_at=use_from, end_at=end, items=",".join(mns),
                            source=source)
        try:
            res = rc.issue(keys[0], keys[1], name, caption, use_from, end, rate, mns)
            row.coupon_code = res["coupon_code"]
            row.get_url = res["get_url"]
            row.status = "issued"
            for mn in mns:
                db.add(RakutenAction(
                    manage_number=mn, kind="coupon",
                    detail=f"{rate}%OFFクーポン（SS {ss['key']}）",
                    start_date=use_from.date(), end_date=end.date(), status="done",
                    source="proposal", note=f"クーポン {res['coupon_code']}"))
            made.append({"rate": rate, "items": len(mns), "code": res["coupon_code"],
                         "url": res["get_url"]})
            db.add(row)
            db.flush()
            if not skip_titles:
                _queue_titles(db, row, mns, title_now=title_now)
        except rc.CouponError as e:
            row.status = "error"
            row.error = str(e)[:1000]
            errors.append({"rate": rate, "error": str(e)})
        db.add(row)
        db.commit()
    return {"made": made, "skipped": skipped, "errors": errors}


def title_prefix(rate: int, start) -> str:
    """商品名の頭に付ける印。

    「SS限定」だけだと、いつ使えるのかが買う人に伝わらない。
    クーポンが始まる日と時刻を入れる（例：【4日20時〜20%OFFクーポン】）。
    """
    return f"【{start.day}日{start.hour}時〜{int(rate)}%OFFクーポン】"


def _queue_titles(db, coupon, mns, title_now: bool = False):
    """クーポンの対象商品の商品名に、期間中だけ頭に付ける予約を入れる。

    title_now を立てると、SSを待たずに今から付ける。先に知らせておきたい
    ときのため。クーポンが使えるのはSSが始まってからなので、早く付けすぎると
    「印はあるのにクーポンが取れない」時間ができる。
    """
    from app.models.rakuten_item_analysis import RakutenTitleJob
    if not getattr(get_settings(db), "title_link", True):
        return
    # 拡張は1時間ごとに動くので、始まる1時間前から付けてよい
    at = coupon.start_at - timedelta(hours=1)
    if title_now:
        at = min(at, _now())
    for mn in mns:
        db.add(RakutenTitleJob(manage_number=mn, coupon_id=coupon.id,
                               prefix=title_prefix(coupon.rate, coupon.start_at),
                               apply_at=at,
                               revert_at=coupon.end_at, status="waiting"))


def queue_title(db, mn: str, prefix: str, apply_at: datetime,
                revert_at: datetime) -> int:
    """商品名の印を、文言と期間を決めて自分で入れる。

    クーポンを初日・5日・10日に割ると、クーポン1枚ごとに印を付け替えると
    拡張機能（1時間ごと）の間に合わず、終わった印が残ってしまう。
    そこで「【4日20時・5日・10日20%OFFクーポン】」のように3日まとめて
    書いた印を1つだけ、最初から最後まで付けておく。
    """
    from app.models.rakuten_item_analysis import RakutenTitleJob
    row = RakutenTitleJob(manage_number=mn, prefix=prefix, apply_at=apply_at,
                          revert_at=revert_at, status="waiting")
    db.add(row)
    db.commit()
    db.refresh(row)
    return row.id


def cancel_titles(db, coupon_id: int):
    """クーポンを消したら、まだ付けていない予約は取り消し、付けたものは今すぐ戻す。"""
    from app.models.rakuten_item_analysis import RakutenTitleJob
    now = _now()
    for j in db.query(RakutenTitleJob).filter(RakutenTitleJob.coupon_id == coupon_id).all():
        if j.status == "waiting":
            j.status = "canceled"
        elif j.status == "applied":
            j.revert_at = now


def title_queue(db) -> list:
    """拡張機能が今やるべき、付ける・戻すの一覧。"""
    from app.models.rakuten_item_analysis import RakutenTitleJob
    now = _now()
    out = []
    for j in (db.query(RakutenTitleJob)
              .filter(RakutenTitleJob.status.in_(["waiting", "applied"])).all()):
        if j.status == "waiting" and j.revert_at and j.revert_at <= now:
            j.status = "canceled"          # 付ける前に終わってしまった
            continue
        if j.status == "waiting" and j.apply_at and j.apply_at <= now:
            out.append({"id": j.id, "action": "apply", "manage_number": j.manage_number,
                        "prefix": j.prefix})
        elif j.status == "applied" and j.revert_at and j.revert_at <= now:
            out.append({"id": j.id, "action": "revert", "manage_number": j.manage_number,
                        "prefix": j.prefix, "original": j.original_title or "",
                        "applied": j.applied_title or ""})
    db.commit()
    return out


def title_done(db, results: list) -> dict:
    from app.models.rakuten_item_analysis import RakutenTitleJob
    ok = ng = 0
    for r in results or []:
        j = db.get(RakutenTitleJob, int(r.get("id") or 0))
        if not j:
            continue
        if not r.get("ok"):
            j.error = str(r.get("error") or "理由不明")[:500]
            ng += 1
            continue
        j.error = ""
        if r.get("action") == "apply":
            j.status = "applied"
            j.original_title = r.get("original") or ""
            j.applied_title = r.get("applied") or ""
        else:
            j.status = "reverted"
        ok += 1
    db.commit()
    if ng:
        _line(f"⚠ 商品名の付け外しが{ng}件できませんでした。「売上を伸ばす → SS準備」で理由を見られます")
    return {"ok": ok, "ng": ng}


def delete_coupon(db, cid: int) -> dict:
    from app.models.rakuten_item_analysis import RakutenAction, RakutenCoupon
    from app.services import rakuten_coupon as rc
    row = db.get(RakutenCoupon, cid)
    if not row:
        raise rc.CouponError("見つかりません")
    if row.status == "issued" and row.coupon_code:
        keys = _keys(db)
        if not keys:
            raise rc.CouponError("RMSの鍵が設定されていません")
        rc.delete(keys[0], keys[1], row.coupon_code)
        cancel_titles(db, row.id)
        (db.query(RakutenAction)
         .filter(RakutenAction.note == f"クーポン {row.coupon_code}")
         .delete(synchronize_session=False))
    row.status = "deleted"
    db.commit()
    return {"ok": True}


def plan_groups(db, min_margin: float) -> tuple:
    from app.api.routes.rakuten_growth import ss_plan
    plan = ss_plan(min_margin=min_margin, db=db)
    groups: dict = {}
    for x in plan["items"]:
        if x["coupon"]:
            groups.setdefault(int(x["coupon"]), []).append(x["manage_number"])
    return plan, groups


def coupon_tick(db, st) -> dict:
    """自動：SS開始の coupon_days 日前になったら、案のとおりにクーポンを作る。"""
    if not st.coupon_auto:
        return {}
    plan, groups = plan_groups(db, st.coupon_min_margin or 15)
    ss = plan["ss"]
    start, end = ss_times(ss)
    now = _now()
    days = int(st.coupon_days or 3)
    if not (start - timedelta(days=days) <= now < end - timedelta(hours=12)):
        return {}
    from app.models.rakuten_item_analysis import RakutenCoupon
    # 作り済み、または自動で一度試した（失敗も含む）SSには二度と手を出さない。
    # 失敗のたびに毎時LINEが飛ぶのを避けるため
    tried = (db.query(RakutenCoupon)
             .filter(RakutenCoupon.ss_key == ss["key"], RakutenCoupon.source == "auto")
             .first())
    if issued_for(db, ss["key"]) or tried or not groups:
        return {}
    out = issue_ss_coupons(db, groups, ss, source="auto")
    lines = [f"🎟 SS（{ss['start']} 20:00〜）のクーポンを楽天に作りました"]
    for m in out["made"]:
        lines.append(f"・{m['rate']}%OFF：{m['items']}商品")
    for e in out["errors"]:
        lines.append(f"⚠ {e['rate']}%OFF は作れませんでした：{e['error'][:120]}")
    lines.append("中身は「売上を伸ばす → SS準備」で見られます。要らなければそこから消せます。")
    _line("\n".join(lines))
    return out


# ===================== RPPの見張り =====================

def _stock_by_mn(db) -> dict:
    """商品管理番号ごとの実在庫。セット商品は在庫の持ち方が違うので外す（None）。"""
    from app.models.rakuten_product import RakutenProduct
    out: dict = {}
    sets = set()
    for p in db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all():  # noqa: E712
        if p.is_component or p.is_material:
            continue
        mn = (p.rakuten_item_url or "").strip() or str(p.sku or "").split("_")[0]
        if not mn:
            continue
        if (p.set_components or "").strip() not in ("", "[]"):
            sets.add(mn)
        out[mn] = out.get(mn, 0) + int(p.stock or 0)
    for mn in sets:
        out[mn] = None
    return out


def _names_by_mn(db) -> dict:
    """商品管理番号 → 短い商品名。お知らせに出す。

    s01・y48 のような管理番号だけだと、どの商品のことか分からない。
    """
    from app.models.rakuten_product import RakutenProduct
    out: dict = {}
    for p in db.query(RakutenProduct).filter(RakutenProduct.is_active == True).all():  # noqa: E712
        mn = (p.rakuten_item_url or "").strip() or str(p.sku or "").split("_")[0]
        if not mn or mn in out:
            continue
        name = re.sub(r"^[【\[][^】\]]*[】\]]\s*", "", (p.name or "").strip())
        name = " ".join(name.split()[:4])[:24]
        if name:
            out[mn] = name
    return out


def _mn_list(names: dict, mns: list, limit: int = 8) -> str:
    """管理番号の並びを「s01 チェックアップ シトラス」の形にする。"""
    out = []
    for mn in mns[:limit]:
        nm = names.get(mn)
        out.append(f"{mn} {nm}" if nm else mn)
    if len(mns) > limit:
        out.append(f"ほか{len(mns) - limit}件")
    return "／".join(out)


def rpp_tick(db, st) -> dict:
    from app.api.routes import rakuten_ads
    from app.models.rakuten_ad import (RakutenAdExcluded, RakutenAdExcludeRequest,
                                       RakutenAdItemDaily)
    mode = st.rpp_mode or "auto"
    if mode == "off":
        return {}
    state = json.loads(st.rpp_state or "{}")
    told = set(state.get("told") or [])
    auto_ex = set(state.get("auto_excluded") or [])
    now = _now()
    today = now.date()
    msgs = []

    stock = _stock_by_mn(db)
    names = _names_by_mn(db)
    excluded = {r.manage_number: r for r in db.query(RakutenAdExcluded).all()}
    asked = {r.manage_number for r in db.query(RakutenAdExcludeRequest).all()}

    # 直近7日に広告費が出ていた商品（＝広告が当たっている）
    recent = {}
    for r in (db.query(RakutenAdItemDaily)
              .filter(RakutenAdItemDaily.day >= today - timedelta(days=7)).all()):
        if (r.cost or 0) > 0:
            recent[r.manage_number] = recent.get(r.manage_number, 0) + (r.cost or 0)

    # 1) 在庫0で広告が当たっているもの → 止める
    stop = [mn for mn in recent
            if stock.get(mn) is not None and stock.get(mn) <= 0
            and mn not in excluded and mn not in asked]
    if stop:
        if mode == "auto":
            for mn in stop:
                db.add(RakutenAdExcludeRequest(manage_number=mn,
                                               reason="在庫0（自動）"))
                auto_ex.add(mn)
            msgs.append(f"⛔ 在庫0の{len(stop)}商品の広告を止めます：{_mn_list(names, stop)}"
                        "（Chromeで楽天の広告画面が開いたときに止まります）")
        else:
            key = f"stop:{today}:{','.join(sorted(stop))}"
            if key not in told:
                told.add(key)
                msgs.append(f"⛔ 在庫0なのに広告が当たっています：{_mn_list(names, stop)}")

    # 2) 自動で止めたもので、在庫が戻ったもの → 再開
    back = [mn for mn in auto_ex
            if mn in excluded and (stock.get(mn) or 0) > 0
            and not excluded[mn].resume_requested]
    for mn in back:
        if mode == "auto":
            excluded[mn].resume_requested = True
            excluded[mn].resume_error = ""
            auto_ex.discard(mn)
    if back and mode == "auto":
        msgs.append(f"▶ 在庫が戻った{len(back)}商品の広告を再開します：{_mn_list(names, back)}")
    # RMSで手で外したものは控えから消す
    auto_ex = {mn for mn in auto_ex if mn in excluded or mn in asked or mn in stop}

    # 3) クリックの暴走など（いつもの見張りの、危ないものだけ）
    try:
        w = rakuten_ads.watch(db=db)
        for a in w.get("alerts", []):
            if a.get("level") != "danger" or a.get("kind") != "spike":
                continue
            key = f"spike:{a['manage_number']}:{a.get('detail', '')[:10]}"
            if key in told:
                continue
            told.add(key)
            mn = a['manage_number']
            nm = names.get(mn)
            msgs.append(f"🔥 {mn}{' ' + nm if nm else ''} {a['headline']}："
                        f"{a['detail']}。{a['action']}")
        ov = w.get("overall") or {}
        if ov.get("spike"):
            key = f"overall:{ov.get('day')}"
            if key not in told:
                told.add(key)
                msgs.append(f"🔥 RPP全体：{ov['day']} に {ov['cost']:,}円"
                            f"（いつもは{ov['usual_cost']:,}円）")
    except Exception as e:
        logger.warning(f"[rpp-guard] 見張りの計算でエラー: {e}")

    # 4) 数字が入ってこない（昼を過ぎても昨日ぶんが無い）
    last = db.query(RakutenAdItemDaily.day).order_by(RakutenAdItemDaily.day.desc()).first()
    last_day = last[0] if last else None
    if now.hour >= 12 and (last_day is None or last_day < today - timedelta(days=2)):
        key = f"stale:{today}"
        if key not in told:
            told.add(key)
            msgs.append(f"📭 RPPの数字が{last_day or 'まだ'}で止まっています。"
                        "Chromeを開いて楽天RMSにログインしたままにしてください"
                        "（拡張機能が1時間ごとに取りに行きます）")

    state = {"told": sorted(told)[-300:], "auto_excluded": sorted(auto_ex)}
    st.rpp_state = json.dumps(state, ensure_ascii=False)
    st.last_rpp_check = now
    db.commit()
    if msgs:
        _line("📣 楽天RPPの見張り\n" + "\n".join(msgs))
    return {"stop": len(stop), "resume": len(back), "messages": len(msgs)}


def hourly_tick(db) -> dict:
    st = get_settings(db)
    out = {}
    try:
        out["coupon"] = coupon_tick(db, st)
    except Exception as e:
        logger.warning(f"[rakuten-growth] クーポンの自動作成でエラー: {e}")
        out["coupon_error"] = str(e)
        _line(f"⚠ SSクーポンを自動で作れませんでした：{str(e)[:200]}")
    try:
        out["rpp"] = rpp_tick(db, st)
    except Exception as e:
        logger.warning(f"[rakuten-growth] RPPの見張りでエラー: {e}")
        out["rpp_error"] = str(e)
    return out
