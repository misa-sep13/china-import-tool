"""前のAmazonアカウントのブランド名（ThreeSky+）を、どこにも出さないための部品。

旧アカウントの商品は非表示にしてあるが、商品マスタの行は残っている。
非表示の行まで引く画面・LINEがあり、名前がそのまま出ていた（便728041のy27）。
出す場所ごとに直すと必ず漏れるので、商品名をDBから読むところで落とす。
DBの中身は書き換えない。
"""
import re

from sqlalchemy import String
from sqlalchemy.types import TypeDecorator

_NAME = r"three[\s\-_]*sky(?:[\s\-_]*plus\b|\s*[+＋])?"
_RX = re.compile(rf"[\[【(（]\s*{_NAME}\s*[\]】)）]\s*|{_NAME}\s*", re.I)


def strip(text):
    if not isinstance(text, str) or not _RX.search(text):
        return text
    return _RX.sub("", text).strip()


class CleanName(TypeDecorator):
    """読むときに旧ブランド名を落とす文字列の列。"""
    impl = String
    cache_ok = True

    def process_result_value(self, value, dialect):
        return strip(value)
