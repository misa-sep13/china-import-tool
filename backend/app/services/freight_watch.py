"""便ごとの費用を自動で取り込み、未取込の便をやることへ立てる。

これまで「便ごとの送料」の画面のボタンからしか取り込めなかった。
押し忘れると、月次サマリーの送料・通関手数料がそこで止まる
（損益表の仕入は taotaro_send_orders から積んでいるため）。
実際に2026-11-18で止まり、11月下旬と12月が抜けた。

やっていることは2つ。

1. 取り込み（sync_tick）… 1日1回、タオタロウから便の費用を取り直す。
   何度流しても同じ便は増えない（sid が主キー）ので、毎日呼んでよい。

2. 見張り（watch_tick）… 商品ごとの原価に配れていない便を数えて、
   「仕入管理に入れる」をやることへ立てる。インボイスのどの行が
   どのSKUかは人が見るしかないので、ここは忘れないようにするだけ。

航空便（EMS・OCS など）は立てない。一時的な穴埋めの便なので商品原価に
配らないと決めてある（配ると、その商品が恒常的に高いように見える）。
関税と送料は会社全体の原価には入っているので、落ちているわけではない。
"""
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

SYNC_KIND = "freight"

# 費用が確定している状態（出荷待ち・出荷済み・受け取り済み）。
# お支払い待ち(7)より前は金額が動くので数えない
_BILLED_STATES = (8, 2, 3)
# これ以上は変わらない状態。保存済みなら詳細を取り直さない
_FINAL_STATES = (2, 3)


class FreightError(RuntimeError):
    """取り込めなかった。画面には理由をそのまま出す。"""


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------- 取り込み
def sync_send_orders(db: Session, pages: int = 10, full: bool = False) -> dict:
    """配送依頼ごとの費用をタオタロウから取り込む。

    何度やっても同じ便は増えない（sid が主キー）。受け取り済みなど
    もう変わらない便は、保存済みなら詳細を取り直さない（full=True で全部）。
    """
    from app.models.taotaro_send_order import TaotaroSendOrder
    from app.services import taotaro

    if not taotaro.is_configured():
        raise FreightError("タオタロウの設定がありません")

    added = updated = skipped = 0
    errors = []
    for page in range(1, max(1, min(pages, 50)) + 1):
        try:
            d = taotaro.list_send_orders(page=page, limit=100)
        except Exception as e:
            raise FreightError(
                f"タオタロウから取れませんでした（{type(e).__name__}: {str(e)[:120]}）")
        for x in d.get("items") or []:
            sid = x.get("sid")
            if sid is None or x.get("state") not in _BILLED_STATES:
                continue
            row = (db.query(TaotaroSendOrder)
                   .filter(TaotaroSendOrder.sid == int(sid)).first())
            if (row and not full and row.state in _FINAL_STATES
                    and row.state == x.get("state") and row.shipped_date):
                skipped += 1
                continue
            try:
                det = taotaro.get_send_order(int(sid))
            except Exception as e:
                errors.append(f"{x.get('sn') or sid}: {type(e).__name__}")
                continue
            new = row is None
            if new:
                row = TaotaroSendOrder(sid=int(sid))
                db.add(row)
            shipped = taotaro._shipped_date(det)
            row.sn = str(det.get("sn") or x.get("sn") or "").strip() or None
            row.state = det.get("state")
            row.state_label = det.get("state_label") or ""
            row.delivery_name = det.get("delivery_name") or ""
            row.count_weight = _num(det.get("count_weight"))
            row.shipped_date = shipped or None
            row.ym = shipped[:7] if shipped else None
            for k in ("send_price", "server_fee", "freight", "customs_fee",
                      "remote_fee", "total_send_fee"):
                setattr(row, k, _num(det.get(k)))
            if new:
                added += 1
            else:
                updated += 1
        db.commit()
        if not d.get("has_more_pages"):
            break
    return {"ok": True, "added": added, "updated": updated,
            "skipped": skipped, "errors": errors[:20]}


def _sync_row(db: Session):
    """最後に取り込めた時刻を置く行。日別実績・MF取込と同じ表を使う。"""
    from app.models.daily_sales import DailySalesSync
    row = (db.query(DailySalesSync)
           .filter(DailySalesSync.kind == SYNC_KIND).first())
    if not row:
        row = DailySalesSync(kind=SYNC_KIND)
        db.add(row)
        db.flush()
    return row


def sync_tick(db: Session, min_hours: int = 20) -> dict:
    """1日1回、便の費用を取り直す。

    スケジューラは再起動でカウンタが戻るので、時刻ではなく
    「前回から何時間経ったか」で決める（MFの取り込みと同じ）。
    取り込みが何日か止まっても、次に動いたときに追いつく。
    """
    row = _sync_row(db)
    now = datetime.now(timezone.utc)
    if row.last_run_at and (now - row.last_run_at) < timedelta(hours=min_hours):
        return {"skipped": True, "reason": "まだ時期ではありません"}

    try:
        out = sync_send_orders(db)
    except Exception as ex:
        row = _sync_row(db)
        row.last_error = str(ex)[:500]
        row.last_run_at = now
        db.commit()
        raise

    row = _sync_row(db)
    row.last_error = None
    row.last_run_at = now
    row.last_day = date.today()
    db.commit()
    return out


# ---------------------------------------------------------------- 見張り
# 航空便は商品原価に配らないと決めてある（一時的な穴埋めなので、配ると
# その商品が恒常的に高いように見える）。立てると消えないやることになる
_AIR_WORDS = ("EMS", "OCS", "航空", "DHL", "FedEx", "UPS")

# 何日前までの便を見るか。これより古い未取込は、月ごとのやることにしても
# 動かないまま残るだけなので立てない（画面の「便ごとの送料」で見られる）
WATCH_DAYS = 92

AREA = "resale"
# まだ着いていない便は立てない。原価は、許可書が届けば自動で出る
# （2時間ごとの permit_cost）。着く前から並べても、やることが増える
# だけで何もできない。着いたのに原価が出ていない便だけを立てる
GRACE_DAYS = 30
# 期限の何日前から出すか。月の半ばが締めなので、月初から出しておく
LEAD_DAYS = 14


def _is_air(name: str) -> bool:
    n = str(name or "")
    return any(w in n for w in _AIR_WORDS)


def _received_sns(db, sns: list) -> set:
    """在庫に入れた便。これが「配達完了」の印。

    便そのものに配達完了の欄は無い。配達完了を見つけて在庫に入れる
    のは delivery_watch で、そのとき入荷の記録に配送依頼番号が残る
    ので、それを見る。
    """
    from app.models.inventory_reflection_log import InventoryReflectionLog
    if not sns:
        return set()
    rows = (db.query(InventoryReflectionLog.source_ref)
            .filter(InventoryReflectionLog.source_ref.in_(sns)).all())
    return {v for (v,) in rows if v}


def _cost_of(r) -> float:
    """配る対象の費用。0円の便は立てない。

    「〇〇に同梱でお願いします」のような依頼も1便として残るが、費用は
    別の便に乗っている。配るものが無いので、立てると消えないやることになる。
    """
    return ((r.send_price or 0) + (r.freight or 0)
            + (r.customs_fee or 0) + (r.remote_fee or 0))


def _due_of(ym: str) -> date:
    """その月の便の期限。翌月15日（2か月前の締めと同じ呼吸）。"""
    y, m = int(ym[:4]), int(ym[5:7])
    y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return date(y, m, 15)


def watch_tick(db: Session) -> dict:
    """商品ごとの原価に配れていない便を、やることへ立てる。"""
    from app.models.cost_history import CostHistory
    from app.models.material_cost import MaterialCost
    from app.models.secretary import SecretaryRun
    from app.models.taotaro_send_order import TaotaroSendOrder

    today = (datetime.now(timezone.utc) + timedelta(hours=9)).date()
    since = (today - timedelta(days=WATCH_DAYS)).isoformat()
    this_month = today.strftime("%Y-%m")

    rows = [r for r in (db.query(TaotaroSendOrder)
                        .filter(TaotaroSendOrder.shipped_date >= since).all())
            if r.sn and r.ym and not _is_air(r.delivery_name)
            and _cost_of(r) > 0]

    sns = [r.sn for r in rows]
    # 着いた便だけを見る。入荷の記録に配送依頼番号が残っているものが
    # 「配達完了」。FBA宛の便は楽天の在庫に入らず記録も残らないので、
    # 出荷から GRACE_DAYS 過ぎたものは着いたものとして扱う
    received = _received_sns(db, sns)
    late = (today - timedelta(days=GRACE_DAYS)).isoformat()
    rows = [r for r in rows
            if r.sn in received or (r.shipped_date or "9999") <= late]
    sns = [r.sn for r in rows]

    done = set()
    if sns:
        for q in (db.query(CostHistory.invoice_no)
                  .filter(CostHistory.invoice_no.in_(sns)),
                  db.query(MaterialCost.invoice_no)
                  .filter(MaterialCost.invoice_no.in_(sns))):
            done |= {v for (v,) in q.all() if v}

    missing: dict = {}
    for r in rows:
        if r.sn not in done:
            missing.setdefault(r.ym, []).append(r)

    runs = {r.source_key: r for r in db.query(SecretaryRun)
            .filter(SecretaryRun.source == "freight").all() if r.source_key}

    opened = closed = 0
    for ym, ships in sorted(missing.items()):
        key = f"freight:{ym}"
        ships.sort(key=lambda x: x.shipped_date or "")
        title = f"{int(ym[5:7])}月の便 {len(ships)}件を仕入管理に入れる"
        check = "\n".join(
            [f"{s.shipped_date or ''} {s.sn}"
             f"（{s.delivery_name or '便'}・{int(round(s.count_weight or 0))}kg）"
             for s in ships]
            + ["インボイス（Excel）と輸入許可書を突き合わせる",
               "商品ごとの原価を保存する"])
        r = runs.pop(key, None)
        if r is not None:
            # 済みにしてあるもの（配らないと決めた）は立て直さない
            if r.status == "open":
                r.title = title
                r.checklist = check
                # 画面は「期限が属する月」で絞るので、終わるまで今月に置く。
                # 置かないと、先月の便のやることが先月のタブに隠れる
                r.period = this_month
            continue
        db.add(SecretaryRun(
            title=title, area=AREA, period=this_month, target_period=ym,
            due_date=_due_of(ym), lead_days=LEAD_DAYS,
            status="open", source="freight", source_key=key,
            ref_url="#/accounting?tab=freight", checklist=check,
        ))
        opened += 1

    # 全部取り込めた月・古くなって見なくなった月は、開いていれば済みにする
    for r in runs.values():
        if r.status == "open":
            r.status = "done"
            r.done_at = datetime.now(timezone.utc).replace(tzinfo=None)
            r.done_note = "便が全部取り込まれたので済みにしました"
            closed += 1

    db.commit()
    return {"opened": opened, "closed": closed,
            "months": {k: len(v) for k, v in sorted(missing.items())}}
