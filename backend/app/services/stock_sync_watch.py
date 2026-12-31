"""楽天の在庫同期が止まったら、LINEで知らせる。

2026-12-30の13:10に定時の処理が固まり、在庫同期が22時間止まったのに、
誰にも知らせが行かなかった。同じ列で見張ると一緒に止まってしまうので、
ここは別の糸で1分ごとに「最後に同期できた時刻」だけを見る。
夜中でも送る（売り越しは待ってくれないため）。知らせるのは止まったときと
動き出したときの1回ずつ。
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("stock_sync_watch")
JST = timezone(timedelta(hours=9))

LIMIT_MIN = 10
CHECK_SEC = 60

_state = {"beat": None, "running": "", "alerted": False}
_started = False


def beat() -> None:
    """在庫同期が楽天の注文を見に行けた、という印。"""
    _state["beat"] = time.time()


def gap_min() -> float:
    """最後に在庫同期ができてから何分たったか。"""
    return (time.time() - _state["beat"]) / 60 if _state["beat"] else 0.0


def running(name: str) -> None:
    """いま動いている処理の名前。止まったときに、何で止まったかを書くため。"""
    _state["running"] = name


def _hm(t: float) -> str:
    return datetime.fromtimestamp(t, JST).strftime("%m/%d %H:%M")


def check(now: float = None, send=None) -> str:
    """1回ぶん。送った知らせの種類（stopped / back）を返す。何もなければ空。"""
    now = now or time.time()
    last = _state["beat"]
    if last is None:
        return ""
    if send is None:
        from app.services.secretary_line import push as send
    late = now - last > LIMIT_MIN * 60
    if late and not _state["alerted"]:
        send("🚨 楽天の在庫同期が止まっています\n"
             f"最後に動いたのは {_hm(last)} です（{int((now - last) // 60)}分前）。\n"
             + (f"止まっている処理：{_state['running']}\n" if _state["running"] else "")
             + "\nセット商品の在庫が減らず、売り越しになるおそれがあります。\n"
               "残りの少ないセットに気をつけて、クロコに「在庫同期が止まった」と伝えてください。\n"
               "動き出したら、もう一度お知らせします。", key="stock_sync")
        _state["alerted"] = True      # 送れなかったときは次の1分でもう一度試す
        return "stopped"
    if not late and _state["alerted"]:
        send(f"✅ 楽天の在庫同期が動き出しました（{_hm(last)}）", key="stock_sync")
        _state["alerted"] = False
        return "back"
    return ""


def _loop() -> None:
    while True:
        time.sleep(CHECK_SEC)
        try:
            check()
        except Exception as e:
            log.warning(f"[stock_sync_watch] 知らせを送れませんでした: {e}")


def start() -> None:
    global _started
    if _started:
        return
    _started = True
    beat()      # 起動直後から数える（一度も動けないまま固まったときも気づくため）
    threading.Thread(target=_loop, name="stock_sync_watch", daemon=True).start()
