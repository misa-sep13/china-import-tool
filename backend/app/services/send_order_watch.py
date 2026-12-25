"""配送依頼の状態が変わったらChatworkへ知らせる。

支払いのお願いはメールで来るので、すぐに気づけず出荷が遅れていた。
メールを読まなくても、タオタロウのAPIに状態（7=お支払い待ち）が出ている
ので、そちらを見に行って変わった瞬間に流す。

前に見たときの状態は order_settings に JSON で持つ。テーブルを増やす
ほどのものではないし、消えても次の巡回で入り直る（初回は知らせない）。
"""
import json
import logging
from typing import Optional

from app.models.settings import OrderSettings
from app.services import chatwork, ship_go, taotaro

logger = logging.getLogger(__name__)

# 知らせる状態。全部流すと「梱包作業中」まで毎回来て埋もれる。
# 残高から自動で支払われる便は、7（お支払い待ち）に止まらず8（出荷待ち）に飛ぶ
NOTIFY_STATES = {
    8: "出荷待ち",
    7: "お支払い待ち",
    2: "出荷済み",
}

SITE_URL = "https://www.yiwutaro.com/member/send-order"


def _load(row: Optional[OrderSettings]) -> dict:
    try:
        return json.loads(getattr(row, "send_order_states", "") or "{}")
    except Exception:
        return {}


def check_once(db) -> dict:
    """1回だけ見に行く。戻り値は知らせた件数（動作確認用）。"""
    if not taotaro.is_configured():
        return {"skipped": "タオタロウのトークンが未設定"}

    row = db.query(OrderSettings).first()
    if row is None:
        row = OrderSettings()
        db.add(row)
        db.commit()
        db.refresh(row)

    before = _load(row)
    # インボイスを知らせ済みの配送依頼。状態が 7→8 と進んだり、
    # 箱の確認が一度失敗して「できていない」に見えたりすると、
    # 同じインボイスを2回知らせていた（2026-12-01 26028325934）
    told = [str(v) for v in (before.pop("_inv", None) or [])]
    first_time = not before

    now, notices, fba = {}, [], []
    try:
        d = taotaro.list_send_orders(page=1, limit=50)
    except Exception as e:
        logger.warning(f"[send-order-watch] 一覧が取れません: {e}")
        return {"error": str(e)}

    for x in d.get("items") or []:
        sid = str(x.get("sid") or "")
        if not sid:
            continue
        state = int(x.get("state") or 0)
        label = NOTIFY_STATES.get(state)
        if state == 4:                    # 無効な配送依頼。使った分を倉庫に戻す
            from app.services import warehouse_left
            warehouse_left.undo(db, int(sid))

        # インボイスができたか。これが true なら箱の中身まで取れるので、
        # そのまま④へ進める。状態から推測せず、直接確かめる。
        # 出荷待ちになった後でインボイスができることがあるので、
        # 状態だけでなく、できたかどうかも覚えて見分ける
        ready = None
        if label and state in (7, 8):
            try:
                ready = bool(taotaro.send_order_boxes(int(sid)).get(
                    "boxes_ready"))
            except Exception as e:
                logger.warning(f"[send-order-watch] 箱の確認に失敗 {sid}: {e}")
            # 確かめられなかったときは前回の結果を引き継ぐ。
            # 「できていない」扱いにすると、次に取れたとき2回目が鳴る
            if ready is None and str(before.get(sid, "")).endswith("R"):
                ready = True
            # 一度できたインボイスは消えない
            if sid in told:
                ready = True

        if state in (7, 8) and taotaro.destination(x) == "fba":
            fba.append({"sid": sid, "sn": x.get("sn") or sid, "state": state,
                        "total": x.get("total_send_fee"), "weight": x.get("count_weight"),
                        "boxes_ready": ready})

        key = f"{state}R" if ready else str(state)
        now[sid] = key
        if first_time:
            if ready:
                told.append(sid)
            continue                      # 初回は今の状態を覚えるだけ
        if str(before.get(sid)) == key:
            continue
        if not label:
            continue
        # インボイスはもう知らせた。7→8（支払い済み）になっただけなら黙る
        if ready and sid in told and state in (7, 8):
            continue
        if ready:
            told.append(sid)
        notices.append({
            "sid": sid,
            "sn": x.get("sn") or sid,
            "state": state,
            "label": label,
            "weight": x.get("count_weight"),
            "total": x.get("total_send_fee"),
            "boxes_ready": ready,
            # 出荷済みになると sn がそのまま追跡番号になる
            "carrier": x.get("delivery_name") or "",
            "tracking_url": x.get("tracking_url") or "",
            # 納品プランの作業が要るのはFBA宛だけ。楽天の便にタスクを
            # 立てても「④（箱の中身）」は存在せず、消すだけの手間になる
            "dest": taotaro.destination(x),
            "consignee": x.get("consignee") or "",
        })

    for n in notices:
        _send(n)

    now["_inv"] = told[-200:]
    row.send_order_states = json.dumps(now, ensure_ascii=False)
    db.commit()
    # LINE（支払いのお願い・Amazonへ送る準備ができた）。送れなかった便は次の回にまた送る
    lined = ship_go.notify(db, fba)["lined"]
    return {"watched": len(now), "notified": len(notices),
            "lined": lined, "first_time": first_time}


def _send(n: dict) -> None:
    """チャットワークへ。FBA宛だけ。

    楽天の便（作業所あて）まで流していたので、「納品プランの④まで
    進められます」が存在しない便にも出て、どれが自分の番か分からなく
    なっていた（2026-12-17 VIP6004091377）。楽天の便は作業所に届いて
    自動で入荷するので、こちらが動くことは無い。
    """
    if n.get("dest") != "fba":
        return
    if not chatwork.is_configured():
        return
    try:
        room = chatwork.alert_room()
        if not room:
            return
        head = ("インボイスができました" if n.get("boxes_ready")
                else f"「{n['label']}」になりました")
        lines = [f"配送依頼 {n['sn']}　{head}"]
        if n["state"] in (7, 8):
            if n.get("total"):
                lines.append(f"金額: {n['total']} 元")
            if n.get("weight"):
                lines.append(f"重量: {n['weight']} kg")
        if n["state"] == 2:
            # 追跡番号は配送依頼番号（sn）そのもの
            if n.get("carrier"):
                lines.append(f"業者: {n['carrier']}")
            lines.append(f"追跡番号: {n['sn']}")
            lines.append("追跡番号はツールが自動でAmazonへ入れます。")
        if n.get("boxes_ready"):
            lines.append("インボイスができています。")
        elif n["state"] == 8:
            lines.append("インボイスはまだできていません。")
        elif n["state"] == 7:
            lines.append("支払いをお願いします。")
        lines.append(SITE_URL)
        title = "インボイス作成" if n.get("boxes_ready") else n["label"]
        body = "\n".join([f"[info][title]タオタロウ {title}[/title]"]
                         + lines + ["[/info]"])
        chatwork.send_message(room, body)
    except Exception as e:
        # 知らせはおまけ。落ちても巡回そのものは止めない
        logger.warning(f"[send-order-watch] 送れませんでした: {e}")
