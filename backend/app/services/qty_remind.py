"""答えの無い「初回発注数とVINEの確認」を、答えるまで1日1回LINEで知らせる。

聞いたときの知らせは1回だけなので、流れると気づけない
（a036は6日間そのままだった）。答えないと発注が始まらないので、毎朝まとめて知らせる。
"""
from datetime import datetime, timedelta, timezone

from app.models.qty_ask import QtyAsk

JST = timezone(timedelta(hours=9))
HOUR = 9          # この時刻を過ぎた最初の見回りで送る
KEY = "qty_remind_day"


def step(db, now=None) -> int:
    """知らせた件数を返す。送るものが無い・今日はもう送ったなら0。"""
    from app.services import line_links, secretary_line
    from app.services.reconcile_watch import _aware, _get, _set
    now = (now or datetime.now(timezone.utc)).astimezone(JST)
    day = now.strftime("%Y-%m-%d")
    if now.hour < HOUR or _get(db, KEY) == day or not secretary_line.is_configured():
        return 0
    rows = (db.query(QtyAsk)
            .filter(QtyAsk.answered_at.is_(None), QtyAsk.is_cancelled == 0)
            .order_by(QtyAsk.id).all())
    # 聞いた知らせが届いたばかりのものは、くり返さない
    rows = [r for r in rows
            if r.asked_at and now - _aware(r.asked_at) > timedelta(hours=12)]
    if not rows:
        return 0
    lines = [f"⏰ 初回発注数の答え待ちが{len(rows)}件あります", ""]
    for r in rows[:10]:
        days = (now.date() - _aware(r.asked_at).astimezone(JST).date()).days
        lines.append("・" + ((r.sku + "　") if r.sku else "") + (r.name or "（商品名なし）")
                     + f"（{days}日前から）")
    lines += ["", "答えると、その数でそのまま初回発注します。",
              "要らないものは「取り下げ」を押すと、知らせが止まります。",
              "", "▼ここで答える", line_links.app("work-status")]
    # 先に印を付ける。送ったあとで印に失敗すると、10分おきに鳴り続けるため
    _set(db, KEY, day)
    secretary_line.push("\n".join(lines))
    return len(rows)
