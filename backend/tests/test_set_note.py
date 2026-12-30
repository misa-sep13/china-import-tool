"""セット商品の備考。python backend/tests/test_set_note.py で動く。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app.services.set_note import join, line, pick  # noqa: E402

mix = [{"supplier_spec": c, "qty": 1} for c in ("绿色", "红色", "粉红色")]
four = line("4色セット", "灰色", 1, mix)
assert four == "【4色セット用】灰色×1＋绿色×1＋红色×1＋粉红色×1 で1セット", four
assert line("グレー4本セット", "灰色", 4, []) == "【グレー4本セット用】灰色×4 で1セット"
assert line("ブラック", "黑色", 2, []) == "【ブラック 2個セット用】黑色×2 で1セット"
assert line("ブラック", "黑色", 1, []) == ""          # 1個売りには付けない
assert line("", "", None, None) == ""
assert join(four, "2センチ以下") == four + " / 2センチ以下"
assert join(four, four + " / あ") == four + " / あ"     # 二重に足さない
assert join("", "2センチ以下") == "2センチ以下"
assert pick(join(four, "2センチ以下")) == four
assert pick("メモ / " + four) == four
assert pick(line("A/B", "黑/白", 2, [])) == line("A/B", "黑/白", 2, [])
assert pick("2センチ以下") == "" and pick(None) == ""
print("すべてOK")
