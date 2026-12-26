"""画像依頼：実物の情報がそろい、見比べが終わるまで完成にできないこと。

実行: cd backend && python tests/test_image_facts.py
"""
import io
import os
import sys
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATABASE_URL", "sqlite://")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes import image_requests as R
from app.core.config import settings
from app.core.database import get_db
from app.models import image_request as M
from app.models.amazon_research import AmazonResearchSheet
from app.services import image_facts as F
from app.services import taotaro

eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
for t in (M.ImageRequest, M.ImageRequestPhoto, M.ImageRequestFile, AmazonResearchSheet):
    t.__table__.create(eng)
S = sessionmaker(bind=eng)


def _db():
    d = S()
    try:
        yield d
    finally:
        d.close()


app = FastAPI()
app.include_router(R.router)
app.dependency_overrides[get_db] = _db
c = TestClient(app)
settings.KEEP_SHARE_TOKEN = "aikotoba"
G = {"x-image-share": "aikotoba"}

# 寸法の読み取りと食い違い
assert F.dims("幅22×奥行42×高さ17cm") == [(17.0, 22.0, 42.0)]
assert F.dims("30.3×21cm と 100×200mm") == [(21.0, 30.3), (10.0, 20.0)]
assert F.dims("12枚×2個") == []
assert F.size_hint("帽子盒黑色【42*22*17cm】") == "42×22×17cm"
f = {"items": [{"size": "42×22×17cm"}]}
assert not F.size_conflict(f, "1個あたり 幅22×奥行42×高さ17cm の2個セット")
assert "24" in F.size_conflict(f, "約24×18×41 cm")
assert not F.size_conflict(f, "寸法の記載なし") and not F.size_conflict({}, "24×18×41cm")

# 仕入先の型：1つに決まるときだけ写真を入れる
taotaro.goods_detail = lambda url: {"skus": [
    {"label": "颜色：帽子盒黑色【42*22*17cm】；", "label_raw": "颜色:帽子盒黑色【42*22*17cm】", "image": "https://cbu01.alicdn.com/k.jpg"},
    {"label": "颜色：透明盖帽子盒；", "label_raw": "颜色:透明盖帽子盒", "image": "https://cbu01.alicdn.com/t.jpg"}]}
d = c.post("/image-requests/facts-draft", json={"items": [
    {"color": "ブラック", "cn": "帽子盒黑色【42*22*17cm】", "url": "https://detail.1688.com/offer/1.html"},
    {"color": "赤", "cn": "红色", "url": "https://detail.1688.com/offer/1.html"}]}).json()
assert d["items"][0]["image"].endswith("k.jpg") and d["items"][0]["size"] == "42×22×17cm"
assert d["items"][1]["image"] == "" and not d["items"][1]["matched"]
assert len(d["candidates"]["https://detail.1688.com/offer/1.html"]["items"]) == 2
assert c.get("/image-requests/facts-image", params={"url": "https://169.254.169.254/x"}).status_code == 400
assert c.get("/image-requests/facts-image", params={"url": "https://evilalicdn.com/x"}).status_code == 400

rid = c.post("/image-requests", json={"sku": "a07"}).json()["id"]
p = lambda st, h=None: c.patch(f"/image-requests/{rid}", json={"status": st}, headers=h or {})  # noqa: E731
assert p("review").status_code == 200
assert "実物の情報" in p("image_done").json()["detail"]
for st in ("listing_wait", "done"):
    assert p(st).status_code == 400
facts = {"items": [{"color": "ブラック", "sku": "a07_black", "cn": "帽子盒黑色", "image": "https://cbu01.alicdn.com/k.jpg",
                    "size": "42×22×17cm", "set": "2個", "url": "javascript:alert(1)"}], "has": "前の窓", "hasnot": ""}
r = c.put(f"/image-requests/{rid}/facts", json={"facts": facts}).json()
assert r["facts_missing"] == ["ないもの"] and r["facts"]["items"][0]["url"] == ""
facts["hasnot"] = "上の窓"
assert c.put(f"/image-requests/{rid}/facts", json={"facts": facts}).json()["facts_missing"] == []
assert "見比べ" in p("image_done").json()["detail"]
ok = {"checks": {k: True for k in F.CHECK_KEYS}}
# 外注さんは、実物も印も変えられず、完成にもできない
assert c.put(f"/image-requests/{rid}/facts", json={"facts": facts}, headers=G).status_code == 403
assert c.put(f"/image-requests/{rid}/checks", json=ok, headers=G).status_code == 403
assert c.get(f"/image-requests/{rid}/delivered", headers=G).status_code == 403
assert "確認待ち" in p("image_done", G).json()["detail"]


def jpg():
    b = io.BytesIO()
    Image.new("RGB", (1500, 1500), "red").save(b, "JPEG")
    return b.getvalue()


z = io.BytesIO()
with zipfile.ZipFile(z, "w") as zz:
    zz.writestr("黒/2.jpg", jpg())
    zz.writestr("黒/1.png", jpg())
    zz.writestr("__MACOSX/1.jpg", b"x")
    zz.writestr("壊れ.jpg", b"x")
up = lambda: c.post(f"/image-requests/{rid}/files", files=[  # noqa: E731
    ("files", ("a.zip", z.getvalue())), ("files", ("b.jpg", jpg())), ("files", ("c.mp4", b"v"))])
assert up().status_code == 200
d = c.get(f"/image-requests/{rid}/delivered").json()
assert len(d["items"]) == 3 and d["skipped"] == 1, d["skipped"]
part = {"checks": {F.CHECK_KEYS[0]: True}}
c.put(f"/image-requests/{rid}/checks", json=part)
assert p("image_done").status_code == 400
c.put(f"/image-requests/{rid}/checks", json=ok)
up()                                     # 差し替えたら印は消える
assert p("image_done").status_code == 400
c.put(f"/image-requests/{rid}/checks", json=ok)
assert p("image_done").status_code == 200
assert p("listing_wait").status_code == 200
assert c.get("/image-requests").json()["checks"][0]["key"] == "shape"

# 前からある「画像制作完了」は、実物の情報が無くても今までどおり進められる
with S() as s:
    s.add(M.ImageRequest(id=900, sku="old", status="image_done"))
    s.commit()
assert c.patch("/image-requests/900", json={"status": "done"}).status_code == 200
print("すべてOK")
