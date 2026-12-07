"""楽天の月次売上をRMS受注APIから取り込む（GitHub Actions実行用）。

毎月、RMSから受注CSVを手で落として「売上取込」に入れていた。
落とし忘れるとその月の売上がまるごと0になり、月次管理が成立しない。

受注APIから同じ形のデータを作る道はツール側にあるが（use_api=1）、
受注の一括取得はメモリを食い、Render(512MB)ではOOMする。
そこでGitHubランナー（7GB）で取って、明細行だけをRenderへ送る。

## 広告のCSVは置き換えない

RPPの広告費はChrome拡張がRMSから毎日取り込んでいるので、ツール側が
自動でそれを使う。一方クーポン広告とアフィリエイトは手でCSVを入れる
しかない。手で入れた月を受注だけで上書きすると、その広告費が消える。
keep_manual_ads=1 を付けて送り、ツール側でその月を避けている。

環境変数:
  BACKEND_URL        例: https://china-import-tool.onrender.com
  AUTH_SERVICE_TOKEN APIの認証トークン
  PERIOD             取り込む月（YYYY-MM）。既定は前月
"""
import asyncio
import json
import os
import sys
from datetime import date

import httpx

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO_ROOT, "backend"))

from app.services.rakuten_rms import fetch_order_rows  # noqa: E402


def _prev_month() -> str:
    t = date.today()
    y, m = (t.year - 1, 12) if t.month == 1 else (t.year, t.month - 1)
    return f"{y}-{m:02d}"


def main() -> int:
    backend = os.environ.get("BACKEND_URL", "").rstrip("/")
    if not backend:
        print("ERROR: BACKEND_URL が未設定です")
        return 1
    token = os.environ.get("AUTH_SERVICE_TOKEN") or ""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    period = (os.environ.get("PERIOD") or "").strip() or _prev_month()
    print(f"対象の月: {period}")

    with httpx.Client(timeout=60, headers=headers) as c:
        res = c.get(f"{backend}/api/rakuten/settings")
        res.raise_for_status()
        st = res.json()
    secret = st.get("rms_service_secret")
    license_key = st.get("rms_license_key")
    if not secret or not license_key:
        print("ERROR: RMS APIキーが未設定です（楽天設定で登録してください）")
        return 1

    print("受注データ取得中（このランナーのメモリで実行）...")
    try:
        out = asyncio.run(fetch_order_rows(
            secret, license_key, int(period[:4]), int(period[5:7])))
    except Exception as e:
        # 楽天RMSは定期メンテナンスで止まる。こちらに直すところは無く、
        # 次の実行で通る。失敗にすると通知が飛んで本当の異常に気づけない
        msg = str(e)
        if "ES01-02" in msg or "In Maintenance" in msg or "503" in msg:
            print("楽天RMSがメンテナンス中のため、今回は何もせず終わります。")
            print(f"（楽天からの応答: {msg[:200]}）")
            return 0
        print(f"ERROR: 受注データの取得に失敗しました: {e}")
        return 1

    rows = out["rows"]
    print(f"{out['orders']}注文 / {len(rows)}行")
    if not rows:
        print("注文が1件もありませんでした。何もせず終わります。")
        return 0
    missing = [k for k, v in (out.get("fields") or {}).items() if not v]
    if missing:
        print(f"※APIで取れなかった列: {'、'.join(missing)}")

    with httpx.Client(timeout=300, headers=headers) as c:
        res = c.post(
            f"{backend}/api/rakuten/sales/import",
            data={"period": period,
                  "order_rows_json": json.dumps(rows, ensure_ascii=False),
                  "keep_manual_ads": "1"},
        )
    if res.status_code >= 400:
        print(f"ERROR: 取り込みに失敗しました（HTTP {res.status_code}）")
        print(res.text[:1000])
        return 1
    data = res.json()
    if data.get("skipped"):
        print(f"この月は触りませんでした：{data.get('reason')}")
        return 0
    t = data.get("totals") or {}
    print(f"取り込みました：売上 {round(t.get('sales') or 0):,}円 / "
          f"{round(t.get('units') or 0):,}個")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
