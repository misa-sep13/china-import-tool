"""LINEで話しかける口：署名・本人だけ・売価は聞き返してから・クロコへの受け渡し。

実行: cd backend && python tests/test_line_talk.py
"""
import base64
import hashlib
import hmac
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["AUTH_OWNER_PASSWORD"] = "pw"
os.environ["AUTH_CONTRACTOR_PASSWORD"] = "pw2"
os.environ["AUTH_SERVICE_TOKEN"] = "svc"
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import auth, database
import app.main as main
from app.models.daily_sales import DailySales
from app.models.line_talk import LineTalk
from app.models.product import Product
from app.services import amazon_api, line_talk as lt, secretary_line as sl

eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
database.Base.metadata.create_all(eng)
S = database.SessionLocal = sessionmaker(bind=eng)


def _db():
    s = S()
    try:
        yield s
    finally:
        s.close()


main.app.dependency_overrides[database.get_db] = _db
st = lt.settings
st.LINE_CHANNEL_TOKEN, st.LINE_TO, st.LINE_CHANNEL_SECRET = "t", "Ume", "sec"
st.CROCO_TALK_TRIGGER = st.CROCO_TALK_TOKEN = None

replies, pushes, fires, patched = [], [], [], []
live = {"a037_red": 1280, "a037_blue": 1280, "a038_1": 999, "a039_1": 1500}
sale = {"a039_1"}
reply_code, fire_code = [200], [200]


class R:
    text = ""

    def __init__(self, c):
        self.status_code = c


def post(url, headers=None, json=None, **k):
    if url == lt.REPLY_URL:
        if reply_code[0] == 200:
            replies.append(json["messages"][0]["text"])
        return R(reply_code[0])
    assert "/trig_x/fire" in url and headers["Authorization"] == "Bearer ct", url
    fires.append(json["text"])
    return R(fire_code[0])


class H:
    post = staticmethod(post)


lt.httpx = H
sl.push = lambda text, key=None: pushes.append(text) or {"ok": True}


def listing(sku):
    o = {"our_price": [{"schedule": [{"value_with_tax": live[sku]}]}]}
    if sku in sale:
        o["discounted_price"] = [{"schedule": [{"value_with_tax": 1}]}]
    return {"found": True, "raw": {"attributes": {"purchasable_offer": [o]}}}


def patch(sku, price, validate_only=False):
    patched.append((sku, price))
    return {"ok": True}


amazon_api.fetch_listing, amazon_api.patch_listing_price = listing, patch

s = S()
for sku, c in (("a037_red", "赤"), ("a037_blue", "青"), ("a038_1", ""), ("a039_1", "")):
    s.add(Product(sku=sku, name="タグ" + sku[:4], color=c, selling_price=live[sku],
                  cost_jpy=300, fba_ship_fee=300, is_active=True))
for i in range(10):
    s.add(DailySales(sku="a037_red", day=date(2027, 1, 1) - timedelta(days=i), units=3,
                     vine_units=1, sellable_end=50 - i))
s.commit()

c = TestClient(main.app)
n = [0]


def send(text, user="Ume", kind="user", eid=None, sec="sec"):
    n[0] += 1
    body = json.dumps({"events": [{"type": "message", "webhookEventId": eid or f"e{n[0]}",
                                   "replyToken": "r", "source": {"type": kind, "userId": user},
                                   "message": {"type": "text", "id": "1", "text": text}}]},
                      ensure_ascii=False).encode()
    sig = base64.b64encode(hmac.new(sec.encode(), body, hashlib.sha256).digest()).decode()
    k = len(replies)
    r = c.post("/api/line-talk/webhook", content=body, headers={"x-line-signature": sig})
    return r.status_code, (replies[-1] if len(replies) > k else None)


# 署名が合わない・本人でない・グループは、答えない
assert send("a037 状況", sec="ちがう") == (401, None)
assert c.post("/api/line-talk/webhook", content=b"{}").status_code == 401
assert send("a037 状況", user="Uother") == (200, None)
assert send("a037 状況", kind="group") == (200, None)
# ほかの口は、ログインが要る。外注さんも使えない
assert c.post("/api/line-talk/take").status_code == 401
con = {"Authorization": "Bearer " + auth.issue_token("contractor")}
assert c.post("/api/line-talk/take", headers=con).status_code == 403
svc = {"Authorization": "Bearer svc"}
assert c.get("/api/line-talk/state", headers=svc).json() == {"secret": True, "croco": False}

# 状況
out = send("A037　状況")[1]
assert "a037_red" in out and "a037_blue" in out and "7日で14個・30日で20個" in out and "50個（1/1時点）" in out, out
assert "a037_red" in send("a037_red")[1] and "a037_blue" not in send("a037_redの状況は？")[1]
# 同じものが2回届いても1回だけ
assert send("a038", eid="same")[1] and send("a038", eid="same")[1] is None
# やること・使い方
assert "やること" in send("今日やること")[1]
assert "こう送る" in send("使い方")[1]

# 売価：聞き返すだけで変えない → OKで変わる → 2回目のOKでは動かない
for w in ("a037 売価 1480", "a037の売価を1,480円にして", "a037 売価１４８０円", "a037の値段を1480円に変更してください"):
    out = send(w)[1]
    assert "1,280円 → 1,480円" in out and not patched, (w, out)
assert "変わって" not in out and "利益 約732円" in out, out
assert send("OK")[1].count("✅") == 2 and patched == [("a037_blue", 1480), ("a037_red", 1480)]
assert S().query(Product).filter_by(sku="a037_red").first().selling_price == 1480
assert "準備中" in send("ok")[1] and len(patched) == 2
# やめる・時間切れ・離れすぎ・セール中・知らない商品
send("a038 売価 1080"); assert "やめました" in send("やめる")[1]
send("a038 売価 1080")
d = S(); from app.services.reconcile_watch import _get, _set
p = _get(d, lt.PENDING_KEY); p["at"] = (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat()
_set(d, lt.PENDING_KEY, p)
assert "過ぎた" in send("おけ")[1]
assert "離れすぎ" in send("a038 売価 108")[1]
assert "セール" in send("a039 売価 1400")[1]
assert "見つかりません" in send("a999 売価 1400")[1]
live["a037_red"] = 1480
assert "1つずつ" in send("a037 売価 1300")[1]
assert len(patched) == 2

# クロコへ
st.CROCO_TALK_TRIGGER, st.CROCO_TALK_TOKEN = "trig_x", "ct"
assert "渡しました" in send("a037の売れ行きが悪い理由を調べて")[1] and len(fires) == 1
got = c.post("/api/line-talk/take", headers=svc).json()
assert [i["text"] for i in got["items"]] == ["a037の売れ行きが悪い理由を調べて"] and got["history"]
assert c.post("/api/line-talk/take", headers=svc).json()["items"] == []      # 二重に渡さない
i = got["items"][0]["id"]
url = f"/api/line-talk/{i}/answer"
assert c.post(url, headers=svc, json={"text": "広告が少ないです", "price": {"sku": "a038", "yen": 1080}}).status_code == 200
assert "広告が少ない" in pushes[-1] and "999円 → 1,080円" in pushes[-1] and len(patched) == 2
assert c.post(url, headers=svc, json={"text": "もう一度"}).status_code == 409 and len(pushes) == 1
assert "✅ a038_1" in send("OK")[1]

# LINEに送れなければ、待ちに戻して次の回で送る
send("別の質問です"); i = c.post("/api/line-talk/take", headers=svc).json()["items"][0]["id"]
ok_push = sl.push


def boom(*a, **k):
    raise sl.LineError("x")


sl.push = boom
assert c.post(f"/api/line-talk/{i}/answer", headers=svc, json={"text": "a"}).status_code == 409
sl.push = ok_push
assert S().get(LineTalk, i).status == "waiting"
# 返事が無ければ3回まで起こし、だめなら1回だけ知らせる
k, q = len(fires), len(pushes)
for _ in range(5):
    d = S()
    for t in d.query(LineTalk).filter_by(status="waiting"):
        t.fired_at = t.taken_at = datetime.now(timezone.utc) - timedelta(minutes=16)
    d.commit(); lt.tick(d)
assert len(fires) == k + 2 and len(pushes) == q + 1 and "別の質問" in pushes[-1]
# 起こせなくても受け取りは残る
fire_code[0] = 429
assert "もう一度起こします" in send("あとで見てほしいこと")[1]
# 応答で返せないときは、ふつうの知らせで送る
reply_code[0] = 400
q = len(pushes); send("使い方"); assert len(pushes) == q + 1
print("LINE TALK OK")
