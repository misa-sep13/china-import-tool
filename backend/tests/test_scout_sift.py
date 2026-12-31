"""セラースカウトのふるい：見た物を二度出さないこと・待ちの扱い・読む順番。

実行: cd backend && python tests/test_scout_sift.py
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATABASE_URL", "sqlite://")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes import amazon_candidates, amazon_serp, scout_sift
from app.core.database import get_db
from app.models.amazon_candidate import AmazonCandidate, ScoutCheck
from app.models.amazon_research import AmazonResearchSheet
from app.models.amazon_serp import AmazonSerp
from app.models.scout import ScoutProduct, ScoutSeller

eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
for t in (AmazonCandidate, ScoutCheck, AmazonResearchSheet, AmazonSerp, ScoutProduct, ScoutSeller):
    t.__table__.create(eng)
S = sessionmaker(bind=eng)


def _db():
    d = S()
    try:
        yield d
    finally:
        d.close()


app = FastAPI()
for r in (scout_sift, amazon_candidates, amazon_serp):
    app.include_router(r.router)
app.dependency_overrides[get_db] = _db
c = TestClient(app)

now = datetime.now(timezone.utc)
db = S()
db.add(ScoutSeller(seller_id="S1", name="店A"))


def p(asin, sales=100, reviews=10, price=999, rating=4.2, title="収納ポーチ", seller="S1", days=0):
    db.add(ScoutProduct(seller_id=seller, asin=asin, title=title, price=price, sales_min=sales, reviews=reviews,
                        rating=rating, image="", last_seen=now - timedelta(days=days)))


p("B000000001", 200); p("B000000002", 50); p("B000000003", 300)
p("B000000003", 300, seller="S2", days=9)           # 同じ商品を2社が売っている
p("B000000004", 40); p("B000000005", reviews=51); p("B000000006", price=499); p("B000000007", rating=3.7)
p("B000000008", title="充電式ミニ掃除機"); p("B000000009"); p("B00000000A")
db.add(AmazonResearchSheet(data='{"researches":[{"rows":[{"asin": "b000000009"}]}]}'))
db.add(AmazonCandidate(asin="B00000000A", status="skip"))
db.commit()

get = lambda n=36: c.get(f"/amazon-research/scout-next?limit={n}").json()
d = get()
assert [x["asin"] for x in d["items"]] == ["B000000003", "B000000001", "B000000002"], d["items"]
assert d["left"] == 3 and d["left_100"] == 2 and d["items"][0]["seller"] == "店A"
assert len(get(1)["items"]) == 1

chk = lambda *x: c.post("/amazon-research/scout-check", json={"items": list(x)})
assert chk({"asin": "B000000003", "state": "wait"}).status_code == 400        # 語が無い
assert chk({"asin": "B000000003", "state": "x"}).status_code == 400
assert chk({"asin": "B000000003", "state": "wait", "keyword": "ポーチ"},
           {"asin": "B000000001", "state": "drop", "note": "大きい"}).json()["saved"] == 2
d = get()
assert [x["asin"] for x in d["items"]] == ["B000000002"]
assert d["waiting"][0]["keyword"] == "ポーチ" and d["waiting"][0]["bought"] == 300
assert d["checked"] == {"drop": 1, "wait": 1}
c.post("/amazon-research/candidates", json={"items": [{"asin": "B000000003", "source": "scout"}]})
d = get()
assert d["waiting"] == [] and d["checked"] == {"drop": 1, "done": 1}

# 読む順番：精査（front）→ スカウト（mid）→ 普通。mid で front を下げない
req = lambda **k: c.post("/amazon-serp/request", json=k).json()
q = lambda: c.get("/amazon-serp/queue").json()["keywords"]
req(keywords=["普通"]); req(keywords=["スカウト"], mid=True)
assert q() == ["スカウト"]
req(keywords=["精査"], front=True); req(keywords=["精査"], mid=True)
assert q() == ["精査"]
req(keywords=["普通"], mid=True)
db.query(AmazonSerp).filter(AmazonSerp.keyword == "精査").delete(); db.commit()
assert q() == ["普通"]

# 急がない語は40語まで。精査・スカウト・レビューは満杯でも入る
db.query(AmazonSerp).delete(); db.commit()
r = req(keywords=[f"語{i}" for i in range(45)])
assert len(r["added"]) == 40 and len(r["queue_full"]) == 5
assert req(keywords=["別"])["queue_full"] == ["別"]
assert req(keywords=["別"], mid=True)["added"] and req(keywords=["精"], front=True)["added"]
assert req(keywords=["dp:B000000001"])["added"]
# 値段の帯（1,000円未満／1,000〜1,799円／1,800〜2,999円／3,000円以上）から1件ずつ。無くなった帯は飛ばす
db.query(ScoutProduct).delete()
p("C000000001", 900, price=600); p("C000000002", 800, price=700); p("C000000003", 700, price=999)
p("C000000004", 60, price=1000); p("C000000005", 90, price=1999); p("C000000006", 50, price=2000)
db.commit()
assert [x["asin"][-1] for x in get()["items"]] == ["1", "4", "5", "2", "6", "3"]
# 500円台と5,000円超は出さない。2,000円以上だけレビュー100件まで
db.query(ScoutProduct).delete()
p("D000000001", price=599); p("D000000002", price=5001); p("D000000003", price=5000)
p("D000000004", price=1999, reviews=51); p("D000000005", price=2000, reviews=100)
p("D000000006", price=2000, reviews=101); p("D000000007", price=749)
db.commit()
assert sorted(x["asin"][-1] for x in get()["items"]) == ["3", "5", "7"]
its = [{"asin": f"E00000000{i}", "price": pr, "reviews": rv, "rating": 4.2, "bought": 100}
       for i, (pr, rv) in enumerate([("￥599", 9), ("￥749", 9), ("￥1,999", 60), ("￥2,480", 60), ("￥5,980", 9)])]
assert [x["asin"][-1] for x in amazon_serp._picks(its, set())] == ["1", "3"]
db.query(ScoutProduct).delete(); db.commit()
assert get()["items"] == []
print("すべてOK")
