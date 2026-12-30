"""LINEの予備アカウント：上限での切り替え・ためて後で送る・二重に送らない。

実行: cd backend && python tests/test_line_accounts.py
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["DATABASE_URL"] = "sqlite://"
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import database
from app.models.ads_ops import AdsOpsState
from app.services import secretary_line as sl
from app.services.reconcile_watch import _get

eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
AdsOpsState.__table__.create(eng)
S = database.SessionLocal = sessionmaker(bind=eng)
st = sl.settings
for n in ("", "_2", "_3", "_4", "_5"):
    setattr(st, "LINE_CHANNEL_TOKEN" + n, None)
    setattr(st, "LINE_TO" + n, None)
st.LINE_CHANNEL_TOKEN, st.LINE_TO = "t1", "U1"

codes, got, tried = {}, [], []


class R:
    text = ""

    def __init__(self, c):
        self.status_code = c

    def json(self):
        return {"message": "x"}


def post(url, headers=None, json=None, **k):
    t = headers["Authorization"][7:]
    c = codes.get(t, 200)
    tried.append(t)
    if c == "切断":
        raise OSError("x")
    if c == 200:
        got.append((t, json["to"], json["messages"][0]["text"]))
    return R(c)


sl.httpx.post = post
held = lambda: _get(S(), sl.HELD_KEY, []) or []
day = lambda h: datetime(2027, 1, 1, h, 5)

# 予備なし・いつもどおり
assert sl.push("a")["account"] == 1 and got == [("t1", "U1", "a")]
# 上限なら予備へ。送り先が空なら1つ目と同じ
st.LINE_CHANNEL_TOKEN_2, st.LINE_CHANNEL_TOKEN_4, st.LINE_TO_4 = "t2", "t4", "U4"
codes.update(t1=429)
got.clear()
assert sl.push("b")["account"] == 2 and got == [("t2", "U1", "b")]
# 予備の設定違いは飛ばして次へ
codes.update(t2=403)
assert sl.push("c")["account"] == 4 and got[-1] == ("t4", "U4", "c")
# つながらないときは次へ移らない・ためない（届いている場合がある）
codes.update(t1="切断")
tried.clear()
try:
    sl.push("d"); assert 0
except sl.LineError:
    assert tried == ["t1"] and held() == []
# 1つ目の設定違いは、これまでどおりエラー
codes.update(t1=401)
try:
    sl.push("d"); assert 0
except sl.LineError as e:
    assert e.status == 401
# 全部だめならためる。毎朝の知らせは新しいものだけ残す
codes.update(t1=429, t4=429)
got.clear()
assert sl.push("朝1", key="daily") == {"ok": True, "held": True}
sl.push("い"); sl.push("朝2", key="daily"); sl.push("長" * 4480)
assert [h["t"][:2] for h in held()] == ["い", "朝2", "長長"], held()
# 夜中は試さない。まだ上限なら1時間に1回だけ試す
tried.clear()
assert sl.flush_held(S(), day(3)) == 0 and tried == []
assert sl.flush_held(S(), day(9)) == 0 and len(held()) == 3
n = len(tried)
assert sl.flush_held(S(), day(9)) == 0 and len(tried) == n
# 戻ったら、いつものアカウントからまとめて送り、空にする
codes.clear()
assert sl.flush_held(S(), day(10)) == 3 and held() == []
assert [g[0] for g in got] == ["t1", "t1"] and "い" in got[0][2] and "朝2" in got[0][2]
assert all(len(g[2]) <= sl.LIMIT for g in got) and got[1][2].count("長") == 4480
assert sl.flush_held(S(), day(11)) == 0 and len(got) == 2
print("LINE OK")
