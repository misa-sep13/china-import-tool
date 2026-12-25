"""FBA宛の便を、LINEから進める。

・支払い待ち（7）になったら、金額と残高をLINEで知らせる（支払いはゆなさんがする。
  取り消せないので、ツールからは払わない）
・支払いが済み（8）、インボイスもできたら、中身を確かめてLINEで知らせる
・リンクの画面（#/ship-go?sid=）で1回押すと、納品プランの作成から輸送箱ラベルまで進む
・終わったら、結果をLINEで知らせる。ラベルは画面から開く（URLはすぐ切れるので送らない）

どの便を知らせたかは AdsOpsState に持つ。LINEに送れなかった便は、次の回にまた送る。
"""
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.services import line_links, secretary_line, taotaro
from app.services.reconcile_watch import _get, _set

logger = logging.getLogger(__name__)

KEY = "ship_go"                  # {"pay": [sid], "ready": [sid], "run": {sid: {...}}}
SITE_URL = "https://www.yiwutaro.com/member/send-order"
JST = timezone(timedelta(hours=9))


def _state(db: Session) -> dict:
    s = _get(db, KEY, {}) or {}
    return {"pay": s.get("pay") or [], "ready": s.get("ready") or [], "run": s.get("run") or {}}


def _save_run(db: Session, sid: int, **kw) -> None:
    s = _state(db)
    s["run"][str(sid)] = {**kw, "at": datetime.now(JST).isoformat(timespec="seconds")}
    s["run"] = dict(list(s["run"].items())[-50:])
    _set(db, KEY, s)


def _tomorrow() -> str:
    return (datetime.now(JST) + timedelta(days=1)).strftime("%Y-%m-%d")


def link(sid) -> str:
    return line_links.app(f"ship-go?sid={sid}")


def contents(db: Session, sid: int, box_of: dict = None) -> dict:
    """何をいくつ・何箱で送るかと、見つかった問題。Amazonには何もしない。"""
    from app.api.routes import fba_plan as fp
    p = fp.ship_all_preview(fp.ShipAllIn(sid=sid, ready_date=_tomorrow(), box_of=box_of), db)
    problems = list(p["problems"])
    # 箱が2つあるのに片方が空＝OCSの便（729102）。タオタロウのシステムに箱分けが
    # 入らず、全部が箱1で来る。そのまま送ると、1箱ぶんが受領されない
    empty = [str(b["box_no"]) for b in p["boxes"] if not b["items"]]
    if empty:
        problems.append(f"箱{'・'.join(empty)}の中身が空です（OCSの便は、全部が箱1に入った形で"
                        "届きます）。インボイスの写真を見て、箱ごとの数を入れてください")
    notes = [f"{u.get('out_id') or u.get('name_cn') or '名前なし'}（{u.get('qty')}個）は"
             "どの箱に入っているか分かりません。この数はAmazonに送る数に入っていません"
             for u in p.get("unassigned") or []]
    # 「○○は30個にしてください」と頼んでも、タオタロウの数は注文のまま変わらない
    remark = taotaro._remark_of(taotaro.get_send_order(sid, raw=True))
    if remark:
        notes.append(f"備考：{str(remark).strip()}\n"
                     "数を変えてもらった商品があれば、実際に入っている数に直してください")
    return {"items": p["items"], "units": p["units"], "box_count": p["box_count"],
            "boxes": p["boxes"], "problems": problems, "notes": notes, "sent": p["sent_plan"]}


def _money() -> tuple:
    """(残高, 表示)。取れなければ (None, "")。"""
    try:
        b = taotaro.balance()
        return float(b["money"]), f"{float(b['money']):,.1f} 元"
    except Exception as e:
        logger.warning(f"[ship-go] 残高が取れません: {e}")
        return None, ""


def _short(total, money) -> bool:
    try:
        return money is not None and float(total) > money
    except (TypeError, ValueError):
        return False


def _item_lines(c: dict) -> list:
    out = []
    for x in c["items"][:25]:
        out.append(f"・{x['name'][:28]}（{x['our_sku']}）{x['qty']}個")
    if len(c["items"]) > 25:
        out.append(f"ほか{len(c['items']) - 25}商品")
    return out + [f"合計 {c['units']}個・{c['box_count']}箱"]


def pay_text(db: Session, n: dict) -> str:
    money, shown = _money()
    lines = ["💰 タオタロウの支払いをお願いします（FBA）", f"配送依頼 {n['sn']}"]
    if n.get("total"):
        lines.append(f"金額: {n['total']} 元")
    if n.get("weight"):
        lines.append(f"重量: {n['weight']} kg")
    if shown:
        lines.append(f"残高: {shown}")
    if _short(n.get("total"), money):
        lines.append("⚠️ 残高が足りません。先に入金してください")
    if n.get("boxes_ready"):
        try:
            c = contents(db, int(n["sid"]))
            if c["items"]:
                lines += [""] + _item_lines(c)
            lines += [f"⚠️ {x}" for x in c["problems"] + c["notes"]]
        except Exception as e:
            logger.warning(f"[ship-go] 中身が読めません {n['sid']}: {e}")
    return "\n".join(lines + ["", "▼支払う（タオタロウの配送依頼）", SITE_URL, "",
                              "支払いが済んだら、Amazonへ送るリンクをお知らせします。"])


def ready_text(sn: str, sid, c: dict) -> str:
    lines = ["📦 Amazonへ送る準備ができました", f"配送依頼 {sn}（支払い済み）", ""]
    if c is None:
        lines.append("中身を確かめられませんでした。画面で見てください。")
    else:
        lines += _item_lines(c)
        if c["problems"]:
            lines += ["", "⚠️ このままでは送れません"] + [f"・{x}" for x in c["problems"]]
        if c["notes"]:
            lines += [""] + [f"⚠️ {x}" for x in c["notes"]]
    return "\n".join(lines + ["", "▼中身を見て、Amazonへ送る", link(sid)])


def notify(db: Session, rows: list) -> dict:
    """支払い待ち・準備完了の便を1回ずつ知らせる。

    rows: [{sid, sn, state, total, weight, boxes_ready}]（FBA宛だけ）。
    """
    out = {"lined": 0}
    if not secretary_line.is_configured():
        return out
    s = _state(db)
    for n in rows:
        sid = str(n["sid"])
        kind = "pay" if n["state"] == 7 else "ready" if n["state"] == 8 and n.get("boxes_ready") else ""
        if not kind or sid in s[kind]:
            continue
        try:
            if kind == "pay":
                text = pay_text(db, n)
            else:
                try:
                    c = contents(db, int(sid))
                except Exception as e:
                    logger.warning(f"[ship-go] 中身を確かめられません {sid}: {e}")
                    c = None
                # もう送ってある便は、知らせずに済んだことにする
                text = "" if c and c["sent"] else ready_text(n["sn"], sid, c)
            if text:
                secretary_line.push(text)
                out["lined"] += 1
        except Exception as e:
            logger.warning(f"[ship-go] LINEに送れません {sid}: {e}")
            continue
        s = _state(db)
        s[kind] = (s[kind] + [sid])[-200:]
        _set(db, KEY, s)
    return out


# ---------------------------------------------------------------- 画面
def _labels(plan_id: str) -> list:
    """できた納品と、輸送箱ラベル（開くたびに取り直す。URLがすぐ切れるため）。"""
    from app.services import amazon_api as amz
    out = []
    for sh in amz.list_plan_shipments(plan_id):
        conf = sh.get("shipmentConfirmationId") or ""
        row = {"fba": conf, "to": (sh.get("destination") or {}).get("warehouseId") or "",
               "boxes": 0, "label": "", "error": ""}
        try:
            ids = [b.get("boxId") for b in amz.list_shipment_boxes(plan_id, sh.get("shipmentId") or "")
                   if b.get("boxId")]
            row["boxes"] = len(ids)
            row["label"] = amz.get_box_labels(conf, ids)
        except Exception as e:
            row["error"] = str(e)[:150]
        out.append(row)
    return out


def view(db: Session, sid: int, box_of: dict = None) -> dict:
    """box_of は画面で直した {SKU: {箱番号: 個数}}。無ければ、前に送ろうとしたときのもの。"""
    from app.api.routes import fba_plan as fp
    x = taotaro.get_send_order(sid, raw=True)
    if taotaro.destination(x) != "fba":
        raise ValueError("FBA宛の便ではありません")
    state = int(x.get("state") or 0)
    run = _state(db)["run"].get(str(sid)) or {}
    out = {"sid": sid, "sn": x.get("sn") or str(sid), "total": x.get("total_send_fee"),
           "weight": x.get("count_weight"), "pay_url": SITE_URL, "error": run.get("error") or ""}
    jid = fp._running_job_for(sid)
    if jid:
        return {**out, "phase": "running", "steps": fp.ship_all_status(jid)["steps"]}
    sent = run.get("plan_id") if run.get("done") else (fp._already_sent_plan(sid) or {}).get("plan_id")
    if sent:
        return {**out, "phase": "done", "error": "", "shipments": _labels(sent)}
    if state == 4:
        return {**out, "phase": "void"}
    ready = bool(taotaro.send_order_boxes(sid).get("boxes_ready"))
    if ready:
        box_of = run.get("box_of") if box_of is None else box_of
        out.update(contents(db, sid, box_of), box_of=box_of or {})
    if state == 7:
        money, shown = _money()
        return {**out, "phase": "pay", "balance": shown, "short": _short(out["total"], money)}
    if state not in (8, 2) or not ready:
        return {**out, "phase": "wait"}
    return {**out, "phase": "ready"}


def start(db: Session, sid: int, box_of: dict = None) -> str:
    """押されたら始める。始める直前に、支払いと中身をもう一度確かめる。"""
    from app.api.routes import fba_plan as fp
    v = view(db, sid, box_of)
    if v["phase"] == "running":
        return ""
    if v["phase"] != "ready":
        raise ValueError({"done": "この便はもうAmazonへ送ってあります",
                          "pay": "支払いがまだ済んでいません"}.get(v["phase"], "まだ送れる状態ではありません"))
    if v["problems"]:
        raise ValueError("問題が残っています：" + " ／ ".join(v["problems"]))
    fp._prune_jobs()
    jid = str(uuid.uuid4())
    with fp._jobs_lock:             # ほとんど同時に2回押されても、1つしか動かさない
        if any(j.get("status") == "running" and j.get("sid") == sid for j in fp._jobs.values()):
            return ""
        fp._jobs[jid] = {"status": "running", "result": None, "error": None, "steps": [],
                         "started_at": time.time(), "sid": sid}
    _save_run(db, sid, box_of=v["box_of"])
    return jid


def run(jid: str, sid: int, sn: str = "") -> None:
    from app.api.routes import fba_plan as fp
    from app.core.database import SessionLocal
    with SessionLocal() as db:
        box_of = (_state(db)["run"].get(str(sid)) or {}).get("box_of")
    fp._run_ship_all(jid, sid, _tomorrow(), None, box_of)
    j = fp.ship_all_status(jid)
    with SessionLocal() as db:
        if j["status"] == "done":
            _save_run(db, sid, done=True, plan_id=j["result"]["plan_id"])
            ships = j["result"]["shipments"]
            lines = ["✅ Amazonの納品プランができました", f"配送依頼 {sn or sid}"]
            for s in ships:
                lines.append(f"・{s['confirmation_id']}　{s['destination']}　{s.get('boxes', '?')}箱"
                             + (f"　納品予定 {s['window']}" if s.get("window") else ""))
            lines += ["", "輸送箱ラベルを開いて、WeChatでタオタロウへ送ってください。",
                      "", "▼輸送箱ラベルを開く", link(sid)]
        else:
            _save_run(db, sid, error=j["error"] or "途中で止まりました", box_of=box_of)
            lines = ["⚠️ Amazonへ送る途中で止まりました", f"配送依頼 {sn or sid}",
                     f"{j['error'] or '理由は分かりません'}"[:600]]
            if j["steps"]:
                lines += ["", "済んだところ"] + [f"・{x}" for x in j["steps"]]
            lines += ["", "▼続きから進める・確かめる", link(sid)]
    try:
        secretary_line.push("\n".join(lines))
    except Exception as e:
        logger.warning(f"[ship-go] 結果をLINEに送れません {sid}: {e}")
