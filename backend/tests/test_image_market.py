"""🖼見せ方で勝てる市場の候補は1日3件まで。ほかの候補は上限なし。

実行: cd backend && python tests/test_image_market.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
from test_scout_sift import S, c  # noqa: E402  同じ土台（メモリ上のDB）を使う
from app.models.amazon_candidate import AmazonCandidate  # noqa: E402

d = S()
d.query(AmazonCandidate).delete()
d.commit()
add = lambda src, n, h: c.post("/amazon-research/candidates", json={
    "items": [{"asin": f"B0{h}{i:07d}", "source": src} for i in range(n)]}).json()
r = add("image", 5, "I")
assert len(r["added"]) == 3 and r["over_limit"] == ["B0I0000003", "B0I0000004"], r
assert len(add("aba", 5, "A")["added"]) == 5           # いつもの候補は止めない
r = c.post("/amazon-research/candidates", json={"items": [{"asin": "B0I0000000", "source": "image", "notes": ["x"]}]}).json()
assert r["updated"] == ["B0I0000000"] and not r["over_limit"], r   # レビューの書き足しは数えない
print("image market OK")
