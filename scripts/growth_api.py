"""輸入管理ツールのAPIを、サービス用トークンで呼ぶ（毎朝の楽天見回りの定期タスクが使う）。

  python scripts/growth_api.py get  rakuten/growth/brief
  python scripts/growth_api.py post rakuten/growth/proposals  file.json   # 本文はJSONファイルで渡す
  python scripts/growth_api.py post rakuten/growth/line       -          # 本文を標準入力から
  python scripts/growth_api.py get  "amazon-serp/sheet?keyword=..." --out a.png  # 画像などはファイルに保存

トークンは環境変数 AUTH_SERVICE_TOKEN か backend/.env から読む。画面には出さない。
"""
import json
import os
import sys
import urllib.error
import urllib.request

BACKEND = os.environ.get("BACKEND_URL", "https://china-import-tool.onrender.com")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _token() -> str:
    t = os.environ.get("AUTH_SERVICE_TOKEN")
    if t:
        return t
    with open(os.path.join(ROOT, "backend", ".env"), encoding="utf-8") as f:
        for line in f:
            if line.startswith("AUTH_SERVICE_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    sys.exit("AUTH_SERVICE_TOKEN が見つかりません")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    out = None
    if "--out" in sys.argv:
        i = sys.argv.index("--out")
        out = sys.argv[i + 1]
        del sys.argv[i:i + 2]
    method, path = sys.argv[1].upper(), sys.argv[2]
    body = None
    if method in ("POST", "PATCH", "PUT"):
        src = sys.argv[3] if len(sys.argv) > 3 else "-"
        raw = sys.stdin.buffer.read().decode("utf-8") if src == "-" else open(src, encoding="utf-8").read()
        body = json.dumps(json.loads(raw), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        BACKEND + "/api/" + path.lstrip("/"), data=body, method=method,
        headers={"Authorization": "Bearer " + _token(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            data = r.read()
            if out:
                with open(out, "wb") as f:
                    f.write(data)
                print(f"保存しました: {out}（{len(data)} バイト）")
            else:
                print(data.decode("utf-8"))
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:500]}")
        sys.exit(1)


if __name__ == "__main__":
    main()
