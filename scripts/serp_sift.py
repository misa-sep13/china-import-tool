"""最近読めた検索1ページ目から、条件に合う物だけを出す（候補探しの最初のふるい）。

  python scripts/serp_sift.py [何分前まで]    # 省くと70分

条件：広告でない／レビュー1〜50件／星3.8以上／月50個以上（表示が無ければ、早く届いてレビュー5件以上）
／500円以上／海外発送でない／シートにも候補の一覧にもまだ無い。
形の数・大きさ・扱えない物かどうかは、このあと写真で人（クロコ）が見る。
"""
import json
import os
import re
import subprocess
import sys
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))


def api(path):
    r = subprocess.run([sys.executable, os.path.join(HERE, "growth_api.py"), "get", path],
                       capture_output=True, timeout=200,
                       env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    out = r.stdout.decode("utf-8")
    if r.returncode:
        sys.exit(f"読めませんでした：{path} {out[:200]}")
    return json.loads(out)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    minutes = int(sys.argv[1]) if len(sys.argv) > 1 else 70
    rec = api(f"amazon-serp/recent?minutes={minutes}")
    words = [x for x in rec["items"] if not x["keyword"].startswith("dp:")]
    print(f"読めた言葉 {sum(x['status'] == 'done' for x in words)}・読めなかった言葉 "
          f"{sum(x['status'] == 'error' for x in words)}・待ち {len(rec['pending'])}")
    if not words:
        return
    s = api("amazon-research/sheet")
    known = {str((x or {}).get("asin") or "").strip().upper()
             for r in (s.get("data") or s)["researches"] for x in r.get("rows") or []}
    known |= {x["asin"] for x in api("amazon-research/candidates?status=all&limit=2000")["items"]}
    for kw in dict.fromkeys(x["keyword"] for x in words if x["status"] == "done"):
        items = api("amazon-serp?keyword=" + urllib.parse.quote(kw)).get("items") or []
        print(f"## {kw}（{len(items)}件）")
        for i in items:
            price = int(re.sub(r"\D", "", str(i.get("price") or "")) or 0)
            rev, bought = i.get("reviews") or 0, i.get("bought")
            if i.get("sponsored") or i.get("asin") in known or i.get("fast") is False:
                continue
            if not 1 <= rev <= 50 or (i.get("rating") or 0) < 3.8 or price < 500:
                continue
            if not ((bought or 0) >= 50 or (bought is None and i.get("fast") and rev >= 5)):
                continue
            print(f"  {i.get('pos')}位 {i['asin']} {price}円 ★{i.get('rating')} "
                  f"レビュー{rev} 月{bought} {(i.get('title') or '')[:80]}")


if __name__ == "__main__":
    main()
