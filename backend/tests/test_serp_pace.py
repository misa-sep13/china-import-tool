"""1ページ目を読む間隔：弾かれていないときは短く、弾かれたら広げて休む。

実行: cd backend && python tests/test_serp_pace.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.api.routes import amazon_serp as m

OK = ("done", None)
ROBOT = ("error", "Amazonに確認画面（ロボット確認）を出されました。しばらく待ってからやり直します")
NOSERP = ("error", "検索結果が読めませんでした（画面の形が変わったかもしれません）")
NOREV = ("error", "レビューが読めませんでした（レビューが無いか、画面の形が変わったかもしれません）")

MIN = 60

# 弾かれていなければ短く読む（これまでは読めていても16分空けていた）
assert m._pace([]) == (m.SERP_GAP_OK_MIN * MIN, False)
assert m._pace([OK] * 63) == (8 * MIN, False)

# ロボット確認を出されたら、解けるのを待つ。出た回数だけ広げる
assert m._pace([OK, ROBOT] + [OK] * 20) == (16 * MIN, False)
assert m._pace([OK, ROBOT, OK, ROBOT]) == (30 * MIN, False)
assert m._pace([OK, ROBOT, OK, ROBOT, OK, ROBOT]) == (60 * MIN, False)
assert m._pace([OK] + [ROBOT] * 9) == (60 * MIN, False)

# 検索結果が丸ごと読めないのも、止められている時に出る（2026-12-16）
assert m._pace([OK, NOSERP]) == (16 * MIN, False)

# レビューが読めないのは画面の都合なので、間隔を広げない
assert m._pace([NOREV] * 5) == (8 * MIN, False)
assert m._blocked(*NOREV) is False
assert m._blocked(*ROBOT) is True and m._blocked(*NOSERP) is True
assert m._blocked(*OK) is False

# 3回続けて弾かれたら休む。間にひとつでも読めていれば休まない
assert m._pace([ROBOT, ROBOT, ROBOT]) == (m.BLOCK_REST_SEC, True)
assert m._pace([ROBOT, ROBOT, OK, ROBOT]) == (60 * MIN, False)
# レビューが読めなかっただけでは、続けて弾かれた扱いにしない
assert m._pace([NOREV, NOREV, NOREV]) == (8 * MIN, False)

# 5分おきで弾かれた頃より遅く、16分の実績より速い
assert 5 < m.SERP_GAP_OK_MIN < 16

print("SERP PACE OK")
