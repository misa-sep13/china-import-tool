"""読み終わったのに見ていない語：条件のふるい・担当の分け方・見終わった印。

実行: cd backend && python tests/test_serp_unseen.py
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(__file__))
from test_scout_sift import S, c          # 同じ土台（メモリ上のDB）を使う
from app.api.routes import amazon_serp as m
from app.models.amazon_candidate import AmazonCandidate, ScoutCheck
from app.models.amazon_serp import AmazonSerp

m.UNSEEN_FROM = datetime(2020, 1, 1, tzinfo=timezone.utc)
now = datetime.now(timezone.utc)
d = S()
for t in (AmazonSerp, AmazonCandidate, ScoutCheck):
    d.query(t).delete()


def it(asin, **k):
    return {"pos": 1, "asin": asin, "title": "t", "image": "", "sponsored": False, "price": "￥1,280",
            "rating": 4.1, "reviews": 20, "bought": 100, "delivery": "", **k}


def add(kw, items, mins, asked=None, status="done"):
    d.add(AmazonSerp(keyword=kw, status=status, items=json.dumps(items), requested_at=asked or now,
                     fetched_at=now - timedelta(minutes=mins) if status == "done" else None))


add("新しい語", [it("B0NEW00001")], 5)
add("古い語", [it("B0OK000001"), it("B0OK000001"), it("B0AD000001", sponsored=True), it("B0REV00001", reviews=51),
             it("B0STAR0001", rating=3.7), it("B0CHEAP001", price="￥499"), it("B0FEW00001", bought=49),
             it("B0NULL0001", bought=None), it("B0KNOWN001"), it("B0NONE0001", reviews=None)], 60)
add("全部外れる語", [it("B0REV00002", reviews=300)], 90)
add("精査の語", [it("B0FRONT001")], 80, m.FRONT_AT)
add("スカウトの語", [it("B0MID00001")], 80, m.MID_AT)
add("スカウト済みの語", [it("B0MID00002")], 3, m.MID_AT)
d.add(ScoutCheck(asin="B0MID00001", state="wait", keyword="スカウトの語"))
add("dp:B0OK000001", [{"body": "x"}], 80)
add("待ちの語", [], 0, status="pending")
d.add(AmazonCandidate(asin="B0KNOWN001", status="skip"))
d.commit()

r = c.get("/amazon-serp/unseen").json()
assert [x["keyword"] for x in r["items"]] == ["古い語", "新しい語", "スカウト済みの語"], r
assert [p["asin"] for p in r["items"][0]["picks"]] == ["B0OK000001"], r["items"][0]
assert r["empty"] == ["全部外れる語"] and r["left"] == 3 and r["waiting"] == 1 and r["room"] == 39, r
assert c.get("/amazon-serp/unseen?limit=1").json()["left"] == 3
assert c.post("/amazon-serp/seen", json={"keywords": ["古い語", "待ちの語"]}).json() == {"seen": 1}
r = c.get("/amazon-serp/unseen").json()
assert [x["keyword"] for x in r["items"]] == ["新しい語", "スカウト済みの語"] and r["empty"] == [], r
print("UNSEEN OK")
