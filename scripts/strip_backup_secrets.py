"""控え（backups/日付/*.json）から、鍵・ログイン情報を外す。

このリポジトリは誰でも見られるので、控えに入れたまま保存すると公開される。
控えから戻すときは、外した項目だけ設定画面で入れ直す。

使い方: python scripts/strip_backup_secrets.py backups/2026-12-29
"""
import json
import re
import sys
from pathlib import Path

KEY = re.compile(r"secret|license|cookie|token|passw|api_?key", re.I)


def strip(o):
    if isinstance(o, dict):
        return {k: strip(v) for k, v in o.items() if not KEY.search(k)}
    if isinstance(o, list):
        return [strip(x) for x in o]
    return o


def main(folder: str) -> None:
    files = sorted(Path(folder).glob("*.json"))
    if not files:
        sys.exit("控えのファイルがありません")
    for f in files:
        raw = f.read_bytes()
        if not raw:
            continue            # 0バイトは次の確認で止める
        # JSONとして読めないものは中身を確かめられないので、ここで落として保存しない
        old = json.loads(raw)
        new = strip(old)
        if new != old:
            f.write_text(json.dumps(new, ensure_ascii=False, separators=(",", ":")),
                         encoding="utf-8")
            print("鍵・ログイン情報を外しました:", f.name)


if __name__ == "__main__":
    main(sys.argv[1])
