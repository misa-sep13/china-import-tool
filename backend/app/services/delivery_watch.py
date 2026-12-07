"""配達が終わった便を見つけて、取り込み・入荷まで進める。

楽天の荷物は就労支援の作業所に届く。先方から「届きました」と言われる
まで配送依頼を取り込んでいなかったので、在庫に立つのが遅れたり、
そのまま抜け落ちたりしていた。

見張るのはタオタロウの配送依頼そのもの。こちらの shipment_orders は
「取り込み＝入荷」で同時に作られるため、入荷待ちの行が残らず、
そこを見ていても何も見つからない（最初そう作って気づいた）。

判定は追跡の文言。状態（state）は配達されても「出荷済み」のままで、
こちらが受領を押すまで「受け取り済み」にならないので使えない。
  「さいたま営業所(配達完了)」      → 配達済
  「(配達は終了致しました。)」       → 配達済（日本郵便の言い方）
  「(配送委託業者ステータス更新 配達中)」→ まだ
  「本日、配達にお伺いする予定です」  → まだ

やること
  1. 配達完了を見つけたらLINEで知らせる
  2. 明細がすべて商品マスタと照合できたら、取り込んで入荷まで進める。
     できなかったときは理由もLINEで知らせ、画面にも残す
  2b. 船便なら就労支援の荷受け・在庫反映を忘れないよう知らせる（取り込みは人がやる）
  3. 配達済のまま取り込まれない便は、既定2日で催促を1回だけ送る

自動入荷は order_settings.auto_receive_on_delivery で止められる。
覚えた状態は order_settings.delivery_watch にJSONで持つ（テーブルを
増やすほどのものではない。消えても次の巡回で入り直る）。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models.settings import OrderSettings
from app.models.shipment_order import ShipmentOrder, ShipmentOrderItem
from app.services import secretary_line, taotaro

logger = logging.getLogger("delivery_watch")

JST = timezone(timedelta(hours=9))
# 何ページぶん見るか。1ページ50件
PAGES = 3
PAGE_SIZE = 50
# これより古い配達は相手にしない。Excelで取り込んでいた時代の便が
# 70件ほど残っていて、入れた初日にまとめて鳴ってしまうため
WINDOW_DAYS = 60
# 一覧に追跡が付かない便は詳細を取り直す。全部に行くと便の数だけ
# APIを叩くので、1回の巡回で見る数を区切る
DETAIL_MAX = 15


# LINEの文面の最後に付ける、画面への行き先。
# 通知だけ見ても「どこで直すのか」が分からないため
_WHERE = ("\n\n▼ 便ごとの送料\nhttps://misa-sep13.github.io/china-import-tool/#/import-permits")


def _parse_jst(text: str):
    """「2026-11-17 11:31:00」を日本時間として読む。"""
    t = (text or "").strip().replace("T", " ").replace("Z", "")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S",
                "%Y/%m/%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(t[:len(fmt) + 4], fmt).replace(tzinfo=JST)
        except ValueError:
            continue
    return None


def _imported_keys(db: Session) -> set:
    """取り込み済みの便の見分け。

    配送依頼Noは、昔の取り込みでは sid（709053）、いまは sn（VIP…）が
    入っている。どちらでも当たるよう、両方を鍵にする。
    """
    keys = set()
    for a, b in db.query(ShipmentOrder.order_no,
                         ShipmentOrder.tracking_no).all():
        for v in (a, b):
            s = str(v or "").strip()
            if s:
                keys.add(s)
    return keys


def _items_text(db: Session, order_id: int, limit: int = 30) -> str:
    """入荷した商品と個数を、LINEに載せる形で。

    配送依頼の数は仕入れ単位なので、販売の単位（set_size で割った数）に直す。
    色ごとに行が分かれる詰め合わせもあるので、商品ごとに足してから割る。
    """
    from app.models.rakuten_product import RakutenProduct
    units: dict = {}
    for it in db.query(ShipmentOrderItem).filter(
            ShipmentOrderItem.shipment_order_id == order_id,
            ShipmentOrderItem.is_reflected == True):
        if it.product_id:
            units[it.product_id] = units.get(it.product_id, 0) + (it.qty or 0)
    if not units:
        return ""
    rows = []
    for p in db.query(RakutenProduct).filter(RakutenProduct.id.in_(list(units))):
        n = units[p.id] // (p.set_size or 1) if (p.set_size or 1) > 1 else units[p.id]
        rows.append((p.sku or "", p.name or p.sku or "", n))
    rows.sort()
    out = [f"・{name} ×{n}" for _, name, n in rows[:limit]]
    if len(rows) > limit:
        out.append(f"ほか{len(rows) - limit}商品")
    return "\n".join(out)


def _received_on(db: Session, sn: str, sid: str) -> tuple:
    """手で入荷した日（「11/28」）と、その配送依頼のID。分からなければ ("", None)。"""
    for v in (sn, sid):
        if not v:
            continue
        o = (db.query(ShipmentOrder)
             .filter((ShipmentOrder.order_no == v) | (ShipmentOrder.tracking_no == v))
             .first())
        if o is not None:
            t = getattr(o, "received_at", None) or getattr(o, "created_at", None)
            if t:
                if t.tzinfo is None:
                    t = t.replace(tzinfo=timezone.utc)
                return t.astimezone(JST).strftime("%m/%d"), o.id
            return "", o.id
    return "", None


def _notify(text: str) -> None:
    """LINEへ1通。送れなくても巡回は止めない。"""
    if not secretary_line.is_configured():
        logger.info(f"[delivery-watch] LINE未設定のため送れません: {text}")
        return
    try:
        secretary_line.push(text + _WHERE)
    except Exception as e:
        logger.warning(f"[delivery-watch] LINEに送れませんでした: {e}")
        # 送れなかったことが分からないと、知らせが来ないまま気づけない。画面に残す
        try:
            from app.services.automation_log import record_new_session
            record_new_session("delivery_watch", "rakuten",
                               f"LINEに送れませんでした（{str(e)[:80]}）：{text.splitlines()[0][:40]}",
                               "stopped")
        except Exception:
            pass


def _delivered_at(x: dict, allow_detail: list) -> str:
    """この便の配達完了日時。一覧に無ければ詳細を取り直す。"""
    got = x.get("delivered_at") or ""
    if got:
        return got
    # 出荷より手前の便は、まだ配達されようがない
    if int(x.get("state") or 0) not in (2, 3):
        return ""
    if not allow_detail:
        return ""
    allow_detail.pop()
    try:
        return taotaro.get_send_order(int(x.get("sid"))).get("delivered_at") or ""
    except Exception as e:
        logger.warning(f"[delivery-watch] 追跡が取れません {x.get('sid')}: {e}")
        return ""


async def _import_and_receive(db: Session, sid: int) -> tuple:
    """配送依頼を取り込んで入荷まで進める。

    戻り値は (知らせる文章, 止まった理由)。理由が入っていれば在庫は
    動かしていない。
    """
    from app.api.routes.shipment_orders import (_apply_receive, match_products)

    d = taotaro.send_order_shipment(sid)
    items = d.get("items") or []
    if not items:
        return "", "この配送依頼に明細がありません"

    m = match_products(items, db)
    unmatched = m.get("unmatched") or []
    if unmatched:
        # 未照合のまま入れると、その行だけ落ちて数が合わなくなる。
        # どの行か分からないと直せないので、中国語名を添える
        names = "／".join((u.get("name_cn") or "名前なし")[:18]
                          for u in unmatched[:3])
        more = f" ほか{len(unmatched) - 3}行" if len(unmatched) > 3 else ""
        return "", f"商品マスタと照合できない行が{len(unmatched)}件あります（{names}{more}）"

    order = ShipmentOrder(
        tracking_no=d.get("tracking_no") or "",
        order_no=d.get("order_no") or str(sid),
        shipped_date=d.get("shipped_date") or "",
        box_count=d.get("box_count") or 0,
        total_weight_kg=d.get("total_weight_kg") or 0,
        note="配達完了を見つけて自動で取り込みました",
        status="pending",
    )
    db.add(order)
    db.flush()
    rows = []
    for it in m.get("matched") or []:
        row = ShipmentOrderItem(
            shipment_order_id=order.id,
            product_id=it.get("product_id"),
            name_cn=it.get("name_cn", ""),
            color=it.get("color", ""),
            size=it.get("size", ""),
            buy_url=it.get("buy_url", ""),
            unit_price_cny=it.get("unit_price_cny", 0),
            qty=it.get("qty", 0),
            is_matched=True,
        )
        db.add(row)
        rows.append(row)
    db.commit()

    r = await _apply_receive(db, order, rows, mark_received=True)
    lines = [f"在庫に入れました：{r.get('updated', 0)}件"]
    detail = _items_text(db, order.id)
    if detail:
        lines.append(detail)
    if r.get("skipped"):
        why = "／".join(f"{x.get('name_cn') or '名前なし'}（{x.get('reason')}）"
                        for x in (r.get("skipped_rows") or [])[:3])
        lines.append(f"⚠ 入らなかった行が{r['skipped']}件：{why}")
    if r.get("rms_push_fail"):
        lines.append(f"⚠ 楽天への在庫反映が{r['rms_push_fail']}件失敗しています")
    return "\n".join(lines), ""


def _is_sea(x: dict) -> bool:
    """船便か。配送方法の表示名（TW快速船便）で見る。"""
    return "船" in str(x.get("delivery_name") or "")


def _welfare_reminder(sn: str) -> str:
    """船便が入荷したら、就労支援の荷受け・在庫反映を忘れないよう知らせる一言。

    荷受けは指示が細かく変わるので自動では取り込まない（人がやる）。
    """
    return (f"📝 就労支援：{sn} の荷受けを取り込んで、"
            "指示と残を決めたら在庫反映してください")


async def tick(db: Session) -> dict:
    """1回ぶんの巡回。"""
    if not taotaro.is_configured():
        return {"skipped": "タオタロウのトークンが未設定"}

    st = db.query(OrderSettings).first()
    if st is None:
        st = OrderSettings()
        db.add(st)
        db.commit()
        db.refresh(st)
    auto_on = bool(getattr(st, "auto_receive_on_delivery", True))
    remind_days = getattr(st, "receive_remind_days", 2) or 2
    try:
        state = json.loads(getattr(st, "delivery_watch", "") or "{}")
    except Exception:
        state = {}

    try:
        items = []
        for page in range(1, PAGES + 1):
            d = taotaro.list_send_orders(page=page, limit=PAGE_SIZE)
            items.extend(d.get("items") or [])
            if not d.get("has_more_pages"):
                break
    except Exception as e:
        logger.warning(f"[delivery-watch] 配送依頼の一覧が取れません: {e}")
        return {"error": str(e)}

    keys = _imported_keys(db)
    now = datetime.now(JST)
    budget = [None] * DETAIL_MAX
    found = received = failed = reminded = 0
    waiting = {}
    # 先に手で入荷した便が配達されたことを知らせ済みの sid。
    # 知らせないと、配達されたのか分からないまま終わる（2026-11-30 の 722480）
    done = [str(v) for v in (state.pop("_done", None) or [])]

    for x in items:
        sid = str(x.get("sid") or "").strip()
        sn = str(x.get("sn") or "").strip()
        if not sid:
            continue
        # 取り込み済み＝入荷済み。覚えていたものは落とす。
        # 配達が終わったことだけは1回知らせる（古い便まで一度に送らないよう3日以内だけ）
        if sn in keys or sid in keys:
            state.pop(sid, None)
            if sid not in done and taotaro.destination(x) != "fba":
                # 一覧に出ている配達日だけで見る（取り込み済みの便のために詳細を取りに行かない）
                when = _parse_jst(x.get("delivered_at") or "")
                if when and when >= now - timedelta(days=3):
                    got, oid = _received_on(db, sn, sid)
                    msg = (f"📦 配達が終わりました\n{sn or sid}（{x.get('order_count') or 0}注文）\n"
                           f"{when.strftime('%m/%d %H:%M')} 配達完了\n\n"
                           f"✅ 在庫は{got or '先に'}入れてあるので、今回は追加していません（二重にはなりません）")
                    items_txt = _items_text(db, oid) if oid else ""
                    if items_txt:
                        msg += "\n入荷した商品：\n" + items_txt
                    if _is_sea(x):
                        msg += "\n\n" + _welfare_reminder(sn or sid)
                    _notify(msg)
                    done.append(sid)
            continue
        # FBA宛はAmazonの荷物。楽天の在庫に入れてはいけないので触らない
        dest = taotaro.destination(x)
        if dest == "fba":
            state.pop(sid, None)
            continue
        when = _parse_jst(_delivered_at(x, budget))
        if not when or when < now - timedelta(days=WINDOW_DAYS):
            continue

        label = f"{sn or sid}（{x.get('order_count') or 0}注文）"
        head = (f"📦 配達が終わりました\n{label}\n"
                f"{when.strftime('%m/%d %H:%M')} 配達完了")
        prev = state.get(sid) or {}
        first = not prev

        if first:
            found += 1
            reason = ""
            if dest == "unknown":
                # 知らない受取人。楽天の荷物とはかぎらないので入れない
                reason = (f"受取人が見慣れません（{(x.get('consignee') or '空欄')[:30]}）。"
                          "楽天の荷物か確かめてから取り込んでください")
            elif not auto_on:
                reason = "自動入荷を切ってあります"
            body = ""
            if not reason and auto_on:
                try:
                    body, reason = await _import_and_receive(db, int(sid))
                except Exception as e:
                    db.rollback()
                    reason = f"取り込みでエラー：{str(e)[:160]}"
                    logger.warning(f"[delivery-watch] 自動入荷に失敗 {sid}: {e}")
            if reason:
                failed += 1
                state[sid] = {"sn": sn, "at": when.isoformat(),
                              "n": x.get("order_count") or 0, "why": reason,
                              "to": (x.get("consignee") or "")[:40]}
                _notify(head + f"\n\n⚠ 自動で入荷できませんでした\n{reason}\n"
                               "配送依頼タブから取り込んでください")
            else:
                received += 1
                state.pop(sid, None)
                # 船便は作業所で保管／戻しを決める。荷受けは人が取り込むので知らせだけ
                if _is_sea(x):
                    body += "\n\n" + _welfare_reminder(sn or sid)
                _notify(head + "\n\n" + body)
                continue
        # --- 配達済のまま取り込まれていない便の催促。1便に1回だけ ---
        cur = state.get(sid)
        if not cur:
            continue
        waiting[sid] = cur
        if cur.get("remind"):
            continue
        if when > now - timedelta(days=remind_days):
            continue
        cur["remind"] = now.isoformat()
        reminded += 1
        _notify(f"⏰ まだ入荷が立っていません\n{label}\n"
                f"{when.strftime('%m/%d %H:%M')} 配達完了"
                f"（{(now - when).days}日経過）\n{cur.get('why') or ''}")

    waiting["_done"] = done[-100:]
    st.delivery_watch = json.dumps(waiting, ensure_ascii=False)
    db.commit()
    return {"checked": len(items), "found": found, "received": received,
            "failed": failed, "reminded": reminded, "waiting": len(waiting)}


def waiting_list(db: Session) -> list:
    """配達済なのに取り込まれていない便。画面に出す。"""
    try:
        state = json.loads(
            getattr(db.query(OrderSettings).first(), "delivery_watch", "")
            or "{}")
    except Exception:
        return []
    out = []
    for sid, v in state.items():
        if sid.startswith("_"):      # 知らせ済みの控えなど。待ちの便ではない
            continue
        out.append({"sid": sid, "sn": v.get("sn") or sid,
                    "delivered_at": v.get("at"), "order_count": v.get("n"),
                    "consignee": v.get("to") or "",
                    "reason": v.get("why") or "", "reminded": v.get("remind")})
    out.sort(key=lambda r: r.get("delivered_at") or "", reverse=True)
    return out
