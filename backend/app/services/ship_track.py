"""配送依頼が今どこにあるかを、依頼からAmazonの受領（楽天は入荷）まで1本で追う。

材料は3つ。
  1. タオタロウの配送依頼の追跡（中国出荷〜日本での配達完了まで）
  2. Amazonの納品（出荷数・受領数・状態）。便とは納品プランの名前
     「FBA納品 便726881 …」でつなぐ
  3. Amazonの在庫台帳（受領した日）。納品のAPIは受領の日付を返さないため
着く日の目安は、過去の便が同じ段階から配達までにかかった日数から出す。
勘の日数は使わない。実績が無ければ目安も出さない。

集めるのに時間がかかるので、結果を ads_ops_state に置いておき、
画面はそれを読む。1時間ごとと、画面の「今すぐ更新」で集め直す。
"""
import logging
import re
import threading
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.services.fba_receipt_watch import _get, _set

log = logging.getLogger("ship_track")

JST = timezone(timedelta(hours=9))
DATA_KEY = "ship_track_data"
LINK_KEY = "ship_track_links"        # {プランID: {fba番号: 便}}。確定した分だけ
RECEIPT_KEY = "ship_track_receipts"  # {at, rows: {FBA番号: [最初の受領日, 最後の受領日]}}
STALE_MIN = 60
PAGES, PAGE_SIZE = 2, 50
SHOW_DAYS = 90          # 終わった便を画面に残す日数
RECEIPT_DAYS = 120
NO_TRACE_DAYS = 30      # 追跡の出ない便（EMS）を「移動中」に置いておく日数
FBA_GIVEUP_DAYS = 60    # 配達から何日で「受領待ち」をやめるか
STUCK_DAYS = 45          # 追跡がこれだけ動かない便は、もう追わない
RK_WAIT_DAYS = 14       # 楽天の便を、配達後に「入荷待ち」に置いておく日数

STEPS_FBA = ["ordered", "shipped", "departed", "arrived", "cleared",
             "delivered", "receiving", "closed"]
STEPS_RK = ["ordered", "shipped", "departed", "arrived", "cleared",
            "delivered", "stocked"]
LABELS = {
    "ordered": "依頼", "shipped": "中国出荷", "departed": "中国を出発",
    "arrived": "日本到着", "cleared": "通関完了", "delivered": "配達完了",
    "receiving": "受領開始", "closed": "受領完了", "stocked": "入荷",
}
# 追跡の文言 → 段階。業者（船便・OCS・佐川・西濃系）で言い方が違う
_WORDS = [
    ("departed", re.compile(r"出港済み|発送手続き完了")),
    ("arrived", re.compile(r"港到着|AIRPORT / JAPAN")),
    ("cleared", re.compile(r"輸入許可|営業所|中継センター|お預かり|集荷|配達店"
                           r"|配送委託業者ステータス更新")),
]
_PLAN_CLEAR = re.compile(r"通関(?:手続)?(?:開始)?予定日\s*(\d{1,2})/(\d{1,2})")
_PLAN_SAIL = re.compile(r"(?:出港予定日|船期は)\s*(\d{1,2})/(\d{1,2})")
_JA = [("快件は出港済み", "船が出港しました"), ("输出许可", "輸出許可"),
       ("返港遅延、", "船の遅れ。"), ("义乌", "義烏"), (" Delivery Completed", " "),
       ("配送委託業者ステータス更新 ", "国内の配送業者：")]

_LOCK = threading.Lock()
_RUNNING = {"on": False, "error": ""}


def _day(s):
    try:
        return date.fromisoformat(str(s or "")[:10].replace("/", "-"))
    except ValueError:
        return None


def _jst_day(iso):
    try:
        return datetime.fromisoformat(iso).astimezone(JST).date()
    except (TypeError, ValueError):
        return None


def _ja(text: str) -> str:
    t = str(text or "").strip()
    for a, b in _JA:
        t = t.replace(a, b)
    t = re.sub(r"\d{9,}, Delivered", "", t)
    t = re.sub(r"\s+\)", ")", t).strip()
    # 場所が無く「(輸入許可)」だけのときは、かっこを外す
    return t[1:-1].strip() if t.startswith("(") and t.endswith(")") else t


def _events(x: dict) -> list:
    """追跡を古い順に。同じ内容の重複は1つにする。"""
    seen, out = set(), []
    for a in x.get("airbills") or []:
        for t in (a.get("trace_info") or a.get("trace_info_array") or []):
            if not isinstance(t, dict) or not t.get("time"):
                continue
            k = (str(t["time"]), str(t.get("location") or ""))
            if k not in seen:
                seen.add(k)
                out.append({"time": k[0], "text": k[1]})
    out.sort(key=lambda e: e["time"])
    return out


def step_dates(events: list, delivered: str) -> dict:
    """追跡から、段階ごとの日付を拾う。その段階に初めて当たった日。"""
    out = {}
    if events:
        out["shipped"] = _day(events[0]["time"])
    for e in events:
        for key, rx in _WORDS:
            if key not in out and rx.search(e["text"]):
                out[key] = _day(e["time"])
    if delivered:
        out["delivered"] = _day(delivered)
    return out


def _planned(events: list, rx, after: date):
    """「通関手続開始予定日 12/28」の日付。いちばん新しいもの。"""
    for e in reversed(events):
        m = rx.search(e["text"])
        if not m:
            continue
        base = _day(e["time"]) or after
        try:
            d = date(base.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
        if (base - d).days > 180:            # 年をまたぐ
            d = date(base.year + 1, d.month, d.day)
        return d
    return None


def _spread(v: list):
    """日数の [早め, 中央, 遅め]。1件だけ大きく遅れた便に引っ張られない。"""
    if not v:
        return None
    s = sorted(v)
    n = len(s) - 1
    return {"lo": s[int(n * 0.25)], "mid": s[len(s) // 2 if len(s) % 2 else n // 2],
            "hi": s[-(-n * 3 // 4)], "n": len(s)}


def make_stats(rows: list) -> dict:
    """段階 → 配達完了 の日数と、配達完了 → 受領 の日数。"""
    days: dict = {}
    for r in rows:
        d = r["dates"]
        end = d.get("delivered")
        if not end:
            continue
        if r["mode"]:
            for k in ("ordered", "shipped", "departed", "arrived", "cleared"):
                if d.get(k) and end >= d[k]:
                    days.setdefault(f"{r['mode']}:{k}", []).append((end - d[k]).days)
        for k in ("receiving", "closed"):
            if d.get(k) and d[k] >= end:
                days.setdefault(f"fba:{k}", []).append((d[k] - end).days)
    return {k: _spread(v) for k, v in days.items()}


def _shift(d: date, sp: dict) -> list:
    return [d + timedelta(days=sp[k]) for k in ("lo", "mid", "hi")]


def estimate(r: dict, stats: dict, today: date) -> dict:
    """配達と受領の目安。{"deliver": {...}, "receive": {...}}"""
    d, out = r["dates"], {}
    eta = None
    if d.get("delivered"):
        eta = [d["delivered"]] * 3
    elif not r["done"].get("delivered"):
        for k in ("cleared", "arrived", "departed", "shipped", "ordered"):
            sp = stats.get(f"{r['mode']}:{k}")
            if d.get(k) and sp:
                eta = _shift(d[k], sp)
                break
        if eta:
            clear, sail = r.get("plan_clear"), r.get("plan_sail")
            if clear and not d.get("cleared"):
                eta = [max(x, clear + timedelta(days=1)) for x in eta]
            sp = stats.get(f"{r['mode']}:departed")
            if sail and sp and not d.get("departed"):
                eta = [max(a, b) for a, b in zip(eta, _shift(sail, sp))]
            out["deliver"] = _eta(eta, today)
    sp = stats.get("fba:receiving")
    if r["dest"] == "fba" and eta and sp and not r["done"].get("receiving"):
        rec = [e + timedelta(days=sp[k]) for e, k in zip(eta, ("lo", "mid", "hi"))]
        out["receive"] = _eta(rec, today)
    return out


def _eta(v: list, today: date) -> dict:
    late = (today - v[2]).days
    return {"from": max(v[0], today).isoformat() if late <= 0 else v[0].isoformat(),
            "mid": v[1].isoformat(), "to": v[2].isoformat(),
            "late_days": max(0, late)}


# ---------- Amazon ----------

def _fba_shipments() -> dict:
    """FBA番号 → {name, status, shipped, received, skus}"""
    from app.services.amazon_api import fetch_inbound_shipments
    out: dict = {}
    for sku, rec in (fetch_inbound_shipments(RECEIPT_DAYS) or {}).items():
        for s in rec.get("shipments") or []:
            row = out.setdefault(s["shipment_id"], {
                "fba": s["shipment_id"], "name": s.get("name") or "",
                "status": s.get("status") or "", "created": s.get("shipped_at") or "",
                "shipped": 0, "received": 0, "skus": []})
            a, b = int(s.get("shipped") or 0), int(s.get("received") or 0)
            row["shipped"] += a
            row["received"] += b
            row["skus"].append({"sku": sku, "shipped": a, "received": b})
    return out


def _links(db: Session, ships: dict, sends: list) -> dict:
    """FBA番号 → 便。

    納品プランの名前に便の番号が入っているものはそれで決まる。
    入っていない昔のものは、作った日が近くて同じSKUを含む便が
    1つだけのときに限ってつなぐ（あやふやなら、つながない）。
    """
    from app.services import amazon_api as amz
    from app.services.fba_tracking_watch import _sid_of
    known = _get(db, LINK_KEY, {}) or {}
    for plan in amz.list_inbound_plans(30):
        pid, sid = plan.get("inboundPlanId") or "", _sid_of(plan.get("name") or "")
        if not pid or not sid or pid in known:
            continue
        got = {sh["shipmentConfirmationId"]: sid
               for sh in amz.list_plan_shipments(pid) if sh.get("shipmentConfirmationId")}
        if got:
            known[pid] = got
    _set(db, LINK_KEY, dict(list(known.items())[-100:]))
    out = {f: s for m in known.values() for f, s in m.items() if f in ships}

    used = set(out.values())
    for f, sh in ships.items():
        made = _day(sh["created"])
        if f in out or not made:
            continue
        mine = {k["sku"] for k in sh["skus"]}
        hits = [s["sid"] for s in sends
                if s["dest"] == "fba" and s["sid"] not in used and not s["bundle_with"]
                and s["dates"].get("shipped")
                and abs((s["dates"]["shipped"] - made).days) <= 4
                and mine & {i["sku"] for i in s["items"]}]
        if len(hits) == 1:
            out[f] = hits[0]
    return out


def _receipt_days(db: Session, today: date) -> tuple:
    """FBA番号 → [最初に受領した日, 最後に受領した日]。在庫台帳から1日1回。"""
    keep = _get(db, RECEIPT_KEY, {}) or {}
    if keep.get("at") == today.isoformat():
        return keep.get("rows") or {}, ""
    from app.services.amazon_reports import fetch_receipts
    try:
        rows = dict(keep.get("rows") or {})
        for r in fetch_receipts(today - timedelta(days=RECEIPT_DAYS), today):
            a = rows.get(r["ref"])
            rows[r["ref"]] = ([min(a[0], r["day"]), max(a[1], r["day"])]
                              if a else [r["day"], r["day"]])
        _set(db, RECEIPT_KEY, {"at": today.isoformat(), "rows": rows})
        return rows, ""
    except Exception as e:
        log.warning(f"受領日が取れません: {e}")
        return keep.get("rows") or {}, f"Amazonの受領日が取れませんでした（{str(e)[:80]}）"


# ---------- まとめ ----------

def _items(x: dict, idx, names: dict, rakuten: bool = False) -> list:
    """便の中身を自社の商品名で。

    同じSKUがAmazonと楽天の両方のマスタにあることがある（y27など）。
    楽天の便は楽天の名前を先に見る。
    """
    from app.api.routes.welfare import _match_product
    from app.services import taotaro
    rows: dict = {}
    lines = taotaro._summary(x)["lines"]
    for o, line in zip(x.get("orders") or [], lines):
        memo = line["customer_memo"]
        # URLからの推測は、どちらのマスタにもSKUが無いときだけ
        in_rakuten = rakuten and memo.lower() in idx[3]
        if memo in names and not in_rakuten:
            sku, name = memo, names[memo]
        else:
            p, _ = _match_product(line, *idx)
            sku = p.sku if p else memo
            name = (p.name if p else "") or line["name_cn"]
        r = rows.setdefault(sku or name, {"sku": sku, "name": name[:40], "qty": 0,
                                          "image": o.get("goods_img") or ""})
        try:
            r["qty"] += int(o.get("goods_num") or 0)
        except (TypeError, ValueError):
            pass
    return sorted(rows.values(), key=lambda r: -r["qty"])


def _send(x: dict, idx, names) -> dict:
    from app.services import taotaro
    from app.services.lead_time import _mode_of
    ev = _events(x)
    dates = step_dates(ev, taotaro.delivered_at(x))
    dates["ordered"] = _jst_day(taotaro._ts(x.get("created_at")))
    state = x.get("state")
    dest = "fba" if taotaro.destination(x) == "fba" else "rakuten"
    return {
        "sid": x.get("sid"), "sn": x.get("sn") or "", "state": state,
        "state_label": taotaro.SEND_ORDER_STATES.get(state, ""),
        "dest": dest,
        "consignee": x.get("consignee") or "",
        "mode": _mode_of(x.get("delivery_name")), "carrier": x.get("delivery_name") or "",
        "weight": x.get("count_weight"), "url": x.get("shipping_website_url") or "",
        # 「721710に同梱」は、備考でなく番号の欄に書かれていることもある
        "bundle_with": (taotaro.bundle_target(x)
                        or taotaro.bundle_target({"sid": x.get("sid"), "remark": x.get("sn")})),
        "bundled": [],
        "events": ev, "dates": dates, "items": _items(x, idx, names, dest == "rakuten"),
    }


def finish(r: dict, stats: dict, today: date) -> dict:
    """どこまで済んだか・今どこか・目安・分類を決めて、画面に出す形にする。"""
    steps = STEPS_FBA if r["dest"] == "fba" else STEPS_RK
    d = r["dates"]
    reached = max([i for i, k in enumerate(steps) if d.get(k)] or [0])
    if r["state"] in (2, 3):
        reached = max(reached, steps.index("shipped"))
    if r["state"] == 3:
        reached = max(reached, steps.index("delivered"))
    got = sum(f["received"] for f in r["fba"])
    want = sum(f["shipped"] for f in r["fba"])
    st = {f["status"] for f in r["fba"]}
    if r["fba"]:
        if st & {"RECEIVING", "CLOSED"} or got:
            reached = max(reached, steps.index("receiving"))
        elif st & {"DELIVERED", "CHECKED_IN"}:
            reached = max(reached, steps.index("delivered"))
        if st == {"CLOSED"} or (want and got >= want):
            reached = steps.index("closed")
        else:                      # まだ増える。最後に受領した日を完了日にしない
            d.pop("closed", None)
            reached = min(reached, steps.index("receiving"))
    r["done"] = {k: i <= reached for i, k in enumerate(steps)}

    since = (today - d["delivered"]).days if d.get("delivered") else None
    age = (today - d["ordered"]).days if d.get("ordered") else 0
    if reached == len(steps) - 1:
        group = "done"
    elif not r["events"] and r["state"] == 2 and age > NO_TRACE_DAYS:
        group = "done"
    elif since is not None and since > (FBA_GIVEUP_DAYS if r["dest"] == "fba" else RK_WAIT_DAYS):
        group = "done"
    elif not d.get("delivered") and r["events"] and (
            today - (_day(r["events"][-1]["time"]) or today)).days > STUCK_DAYS:
        group = "done"
    elif r["state"] == 3 and r["dest"] != "fba":
        group = "done"
    else:
        group = "moving"

    # 追跡の出ない便（EMS）は、届いていても分からない。目安を出すと「遅れ」に見える
    blind = r["state"] == 2 and not r["events"]
    eta = estimate(r, stats, today) if group == "moving" and not blind else {}
    last = r["events"][-1] if r["events"] else None
    if r["done"].get("closed"):
        now = "Amazonの受領が終わりました"
        if want and got < want:
            now += f"（{want - got}個足りません）"
    elif r["done"].get("receiving"):
        now = f"Amazonで受領中（{got}/{want}個）"
    elif r["done"].get("stocked"):
        now = "入荷の処理が終わりました"
    elif r["done"].get("delivered"):
        now = ("倉庫に届きました。Amazonの受領待ちです" if r["dest"] == "fba"
               else "配達が終わりました。入荷の処理がまだです")
    elif last:
        now = _ja(last["text"])
        if group == "done":
            now += "（ここで追跡が止まっています）"
    elif r["state"] == 2:
        now = "出荷済み（追跡の情報が出ない便です）"
    else:
        now = f"中国の倉庫：{r['state_label']}"
    out = {k: r[k] for k in ("sid", "sn", "dest", "mode", "carrier", "weight", "url",
                             "state_label", "bundled", "items", "fba")}
    out.update({
        "group": group, "now": now, "now_at": last["time"][:16] if last else "",
        "step": reached, "eta": eta, "received": got, "sent": want,
        "steps": [{"key": k, "label": LABELS[k], "done": r["done"][k],
                   "date": d[k].isoformat() if d.get(k) else ""} for k in steps],
        "events": [{"time": e["time"][:16], "text": _ja(e["text"])}
                   for e in reversed(r["events"])],
        "late": max([e["late_days"] for e in eta.values()] or [0]),
    })
    return out


def build(db: Session) -> dict:
    from app.api.routes.taotaro import _arrived_on
    from app.api.routes.welfare import _product_indexes
    from app.services import taotaro
    from app.services.fba_receipt_watch import _names_by_sku
    today = datetime.now(JST).date()
    names, idx = _names_by_sku(db), _product_indexes(db)
    raw = []
    for page in range(1, PAGES + 1):
        d = taotaro._request("/api/v1/send-orders", {"page": page, "limit": PAGE_SIZE})
        raw += d.get("items") or []
        if not d.get("has_more_pages"):
            break
    sends = [_send(x, idx, names) for x in raw if x.get("sid") and x.get("state") != 4]
    by_sid = {s["sid"]: s for s in sends}
    # 同梱の便は、行き先の便にまとめて1つで見せる
    for s in sends:
        main = by_sid.get(s["bundle_with"])
        if main and main is not s:
            main["bundled"].append(s["sid"])
            main["items"] += s["items"]
    sends = [s for s in sends if not (s["bundle_with"] in by_sid)]

    notes = []
    ships, links, days = {}, {}, {}
    try:
        ships = _fba_shipments()
        links = _links(db, ships, sends)
        days, err = _receipt_days(db, today)
        if err:
            notes.append(err)
    except Exception as e:
        log.warning(f"Amazonの納品が取れません: {e}")
        notes.append(f"Amazonの納品が取れませんでした（{str(e)[:80]}）")

    for s in sends:
        s["fba"] = []
        if s["dest"] == "fba":
            for f, sid in links.items():
                if sid != s["sid"] and sid not in s["bundled"]:
                    continue
                sh = ships[f]
                s["fba"].append({**sh, "fc": sh["name"].rsplit("-", 1)[-1][:5]
                                 if "-" in sh["name"] else "",
                                 "skus": [{**k, "name": names.get(k["sku"], "")}
                                          for k in sh["skus"]]})
                if f in days:
                    a, b = (_day(v) for v in days[f])
                    s["dates"]["receiving"] = min(a, s["dates"].get("receiving") or a)
                    s["dates"]["closed"] = max(b, s["dates"].get("closed") or b)
        else:
            on = _day(_arrived_on(db, s["sid"], s["sn"])[0])
            if on:
                s["dates"]["stocked"] = on
        s["plan_clear"] = _planned(s["events"], _PLAN_CLEAR, today)
        s["plan_sail"] = _planned(s["events"], _PLAN_SAIL, today)

    # 実績は、受領が締まった便だけで数える（途中の「最後の日」は完了日ではない）
    done_rows = []
    for s in sends:
        dd = dict(s["dates"])
        if any(f["status"] != "CLOSED" and f["received"] < f["shipped"] for f in s["fba"]):
            dd.pop("closed", None)
        done_rows.append({"mode": s["mode"], "dates": dd})
    stats = make_stats(done_rows)

    rows = [finish(s, stats, today) for s in sends]
    old = (today - timedelta(days=SHOW_DAYS)).isoformat()
    rows = [r for r in rows if r["group"] == "moving" or (r["steps"][0]["date"] or "9") >= old]
    rows.sort(key=lambda r: r["sid"], reverse=True)
    return {"at": datetime.now(JST).isoformat(timespec="minutes"),
            "items": rows, "stats": stats, "notes": notes}


def refresh() -> dict:
    """集め直して置いておく。同時には1つだけ。"""
    from app.core.database import SessionLocal
    with _LOCK:
        if _RUNNING["on"]:
            return {"running": True}
        _RUNNING.update(on=True, error="")
    db = SessionLocal()
    try:
        data = build(db)
        _set(db, DATA_KEY, data)
        return {"ok": True, "count": len(data["items"]), "notes": data["notes"]}
    except Exception as e:
        log.exception("便の追跡を集められませんでした")
        _RUNNING["error"] = str(e)[:200]
        return {"ok": False, "error": str(e)[:200]}
    finally:
        db.close()
        _RUNNING["on"] = False


def start() -> None:
    if not _RUNNING["on"]:
        threading.Thread(target=refresh, daemon=True).start()


def view(db: Session) -> dict:
    data = _get(db, DATA_KEY, None)
    stale = True
    if data:
        try:
            stale = (datetime.now(JST) - datetime.fromisoformat(data["at"])
                     > timedelta(minutes=STALE_MIN))
        except (KeyError, ValueError):
            pass
    # 失敗した直後に開くたび走らせ直さない（「今すぐ更新」は別）
    if stale and not _RUNNING["on"] and not _RUNNING["error"]:
        start()
        return {**(data or {"items": [], "stats": {}, "notes": [], "at": ""}),
                "refreshing": True, "error": ""}
    return {**(data or {"items": [], "stats": {}, "notes": [], "at": ""}),
            "refreshing": _RUNNING["on"], "error": _RUNNING["error"]}
