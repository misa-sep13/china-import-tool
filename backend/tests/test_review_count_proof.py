"""「同じ形が多すぎる」は、数えた物が10ブランド分そろっていないと書けない。

実行: cd backend && python tests/test_review_count_proof.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
from test_scout_sift import app, c, eng  # noqa: E402
from app.api.routes import amazon_research  # noqa: E402
from app.models.amazon_research import AmazonResearchReview  # noqa: E402

AmazonResearchReview.__table__.create(eng, checkfirst=True)
app.include_router(amazon_research.router)
L = "1ページ目の同じ商品5セラー以下"


def put(key, value, ok, photos=None):
    b = {"verdict": "no", "checks": [{"label": L, "value": value, "ok": ok}]}
    if photos is not None:
        b["photos"] = {"keyword": "x", "items": photos}
    return c.put(f"/amazon-research/reviews/{key}", json=b)


ten = [{"asin": f"A{i}", "brand": f"b{i}", "kind": "same"} for i in range(10)]
V = "公式の検索「x」で同じ形が15ブランド"
r = put("a", V, False)
assert r.status_code == 422 and len(r.text) < 500, r.text          # 道具は500文字までしか表示しない
assert put("a", V, False, ten[:9] + [dict(ten[0], asin="Z")]).status_code == 422   # 同じブランドは1つ
assert put("a", V, False, ten).status_code == 200
assert put("a", V, False).status_code == 200                       # 前の写真が残っていればよい
assert put("b", "未確認（公式の検索では同じ形が3ブランド）", None).status_code == 200
assert put("c", "社長が確認：公式の検索で多い", False).status_code == 200
assert put("d", "「x」で写真で同じ形は9件", False).status_code == 200
print("count proof OK")
