"""公式の検索（カタログAPI）で先に数える口：2ページ分をまとめ、重なりを除き、値段が取れなくても返す。"""
import asyncio
import os
import sys

os.environ.setdefault("DATABASE_URL", "sqlite:///./t_official.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi import HTTPException  # noqa: E402
from app.api.routes import amazon_serp as m  # noqa: E402
from app.services import amazon_api  # noqa: E402

MP = amazon_api._RESEARCH_MP
calls = []


def item(a):
    return {"asin": a, "summaries": [{"marketplaceId": MP, "itemName": "名前" + a, "brand": "B"}],
            "images": [{"marketplaceId": MP, "images": [{"variant": "PT01", "link": "x"},
                                                        {"variant": "MAIN", "link": "main-" + a}]}]}


def fake(path, price_ok=True):
    calls.append(path)
    if "competitivePrice" in path:
        if not price_ok:
            raise Exception("HTTP 403")
        return {"payload": [{"ASIN": "A1", "Product": {"CompetitivePricing": {"CompetitivePrices": [
            {"Price": {"ListingPrice": {"Amount": 1980.0}}}]}}}]}
    if "pageToken=T2" in path:
        return {"items": [item("A2"), item("A3")], "pagination": {}}
    return {"items": [item("A1"), item("A2")], "pagination": {"nextToken": "T2"}}


amazon_api._call_sp_api = fake
r = m.official("ポーチ")
assert [x["asin"] for x in r["items"]] == ["A1", "A2", "A3"] and [x["pos"] for x in r["items"]] == [1, 2, 3]
assert r["items"][0]["price"] == "1980" and r["items"][1]["price"] == ""
assert r["items"][0]["image"] == "main-A1"
n = len(calls)
assert m.official(" ポーチ ")["count"] == 3 and len(calls) == n   # 2回目は引き直さない
png = asyncio.run(m.official_sheet("ポーチ", mark="A2"))
assert png.body[:4] == b"\x89PNG"
amazon_api._call_sp_api = lambda p: fake(p, price_ok=False)
assert m.official("別の語")["count"] == 3   # 値段が取れなくても数えられる


def boom(p):
    raise Exception("HTTP 500")


amazon_api._call_sp_api = boom
for kw, code in (("壊れた語", 502), ("  ", 400)):
    try:
        m.official(kw)
        assert 0
    except HTTPException as e:
        assert e.status_code == code
assert m._small("https://m.media-amazon.com/images/I/71a+b-C.jpg") == "https://m.media-amazon.com/images/I/71a+b-C._AC_UL200_.jpg"
assert m._small("main-A1") == "main-A1"
print("OFFICIAL OK")
