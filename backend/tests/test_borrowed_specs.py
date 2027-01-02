"""ライバルから借りた仕様：拾う行・確かめた印・出品を止めること。

実行: cd backend && python tests/test_borrowed_specs.py
"""
import os
import sys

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

from app.core import database
import app.main as main
from app.api.routes import amazon_listings as al
from app.models.amazon_listing import AmazonListing, AmazonListingChild
from app.models.draft_job import DraftJob
from app.services import borrowed_specs as bs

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
c = TestClient(main.app)
H = {"Authorization": "Bearer svc"}

BAR = "━━━━━━━━"
S1 = f"""{BAR}
⚠ ■登録前に確認する仕様
{BAR}
・サイズ：約10.5×6.5cm｜数字が一致するためcmとして暫定採用・自社未確認｜出所：商品1 https://x/1
・重量：1個あたりか不明のため未採用。要確認｜出所：自社
・全体の長さ：92mm｜競合のみの情報で暫定採用していない｜出所：商品1

■前半：要約
・素材は暫定採用した"""
S2 = f"""⚠ ■登録前に確認する仕様
{BAR}
・サイズ（5行目）：約10.5×6.5cm｜暫定採用・自社未確認｜出所：商品1
・素材（5行目）：プラスチック｜競合の商品仕様欄から暫定採用・自社未確認
{BAR}

{BAR}
📋 ■商品説明
【暫定採用】本文"""

# 1. 使ったものだけ拾い、見出しの外は見ない
assert [x["key"] for x in bs.parse(S1)] == ["サイズ：約10.5×6.5cm"]
assert [x["name"] for x in bs.parse(S2)] == ["サイズ", "素材"]
assert bs.parse("⚠ ■登録前に確認する仕様\nなし\n") == [] and bs.parse("") == []

db = S()
db.add_all([DraftJob(research_id="r1", kind="step1", status="applied", answer=S1),
            DraftJob(research_id="r1", kind="step2", status="applied", answer=S2),
            DraftJob(research_id="r1", kind="step2", status="waiting", answer=None)])
row = AmazonListing(research_id="r1", title="t", status="prepared")
db.add(row)
db.commit()
db.add(AmazonListingChild(listing_id=row.id, sku="a99_1", sort_order=0))
db.commit()
stop = lambda: [p for p in al._blocking(al._problems(row, db)) if "借りた仕様" in p]

# 2. STEPをまたいだ同じ仕様は1件。確かめるまで止まる
assert "2件" in stop()[0] and "サイズ・素材" in stop()[0], stop()
U = "/api/draft-jobs/specs/r1"
its = c.get(U, headers=H).json()["items"]
assert len(its) == 2 and not any(x["ok"] for x in its)
assert c.get(U).status_code == 401
assert c.put(U, headers=H, json={"key": "無い", "ok": True}).status_code == 409
for x in its:
    assert c.put(U, headers=H, json={"key": x["key"], "ok": True}).status_code == 200
db.expire_all()
assert not stop()
# 3. 印を外すと、また止まる
c.put(U, headers=H, json={"key": its[0]["key"], "ok": False})
db.expire_all()
assert "1件" in stop()[0]
# 4. 書き直しで値が変わったら、もう一度確かめる
db.add(DraftJob(research_id="r1", kind="step2", status="applied", answer=S2.replace("プラスチック", "ABS")))
db.commit()
assert "2件" in stop()[0]
# 5. もう出品した商品は止めない
row.status = "submitted"
db.commit()
assert not stop()
print("SPECS OK")
