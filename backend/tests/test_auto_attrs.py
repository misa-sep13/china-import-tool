"""必須項目の自動入力：「4本セット」のような色名でも、入数と同じなら数を入れる。

実行: cd backend && python tests/test_auto_attrs.py
"""
import os
import sys
from types import SimpleNamespace as N
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATABASE_URL", "sqlite://")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from app.api.routes import amazon_listings as al
from app.services import auto_attrs as aa, plan_builder

for name, size, want in [("グレー4本セット", 4, False), ("4色セット", 4, False), ("ブラック", 1, False),
                         ("ブラック 2冊セット", 1, True), ("14本セット", 4, True), ("3個セット", 1, True),
                         ("本体+替えロール2個付き", 1, True), ("替えロール10個のみ", 10, True),
                         ("ケース付き4本セット", 4, True), ("お得セット", 4, True)]:
    assert aa.is_mixed(name, size) is want, name


def run(*kids):
    ks = [N(id=i, axis1=n, axis2="", set_size=s) for i, (n, s) in enumerate(kids)]
    need = [{"name": "unit_count"}, {"name": "warranty_description"}]
    with patch.object(al, "_sheet", lambda db: {}), patch.object(al, "_src_of", lambda db, r: {}), \
            patch.object(plan_builder, "research_of", lambda s, r: {}), patch.object(aa, "facts", lambda db, r: {}):
        return aa.values(None, N(research_id="x"), ks, need)


same, each, src, note = run(("グレー4本セット", 4), ("4色セット", 4))
assert same == {"unit_count": "4", "warranty_description": "30日間保証"} and not each and not note
same, each, src, note = run(("2本セット", 2), ("4本セット", 4))
assert each["unit_count"] == {0: "2", 1: "4"}
same, each, src, note = run(("本体+ロール付き", 1), ("ロールのみ", 10))
assert "unit_count" not in same and note["unit_count"]
print("すべてOK")
