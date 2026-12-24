"""商品名と商品ハイライトの長さをAmazonの決まりに合わせる。

・ハイライトは「商品名が75文字未満のときだけ」商品ページに出る。
  商品名が75文字を超えたまま付けて送ると、その1件が丸ごと弾かれる
・ハイライトは125文字まで

原稿はAIが書くので、字数の指示を守れないことがある。ここで数えて確実に収める。
"""
from __future__ import annotations

import re
import unicodedata

TITLE_FIT = 74          # 書くときに収める長さ（75文字未満で表示されるため）
TITLE_SEND_MAX = 75     # これを超えると、ハイライト付きでは弾かれる
HIGHLIGHT_MAX = 125


def _nk(w) -> str:
    return unicodedata.normalize("NFKC", str(w or "")).lower()


def clip_highlight(s) -> str:
    """125文字を超えるハイライトを、文の切れ目で短くする。"""
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    if len(s) <= HIGHLIGHT_MAX:
        return s
    head = s[:HIGHLIGHT_MAX]
    for marks in ("。！!", "、, "):
        cut = max(head.rfind(m) for m in marks)
        if cut >= 20:
            return head[:cut + (1 if marks[0] == "。" else 0)].strip()
    return head.strip()


def fit_titles(parent: str, kids: list[str], must: str = "",
               names: list[str] | None = None) -> tuple[str, list[str], list[str]]:
    """親と子の商品名を74文字以内にそろえる。(親, 子, 外した語) を返す。

    親と子で本文を変えないため、両方に入っている語だけを、後ろ（弱い語）から
    同じように外す。必須キーワード・色などの名前・数字の入った語（サイズや個数）・
    【キャッチコピー】は外さない。外せる語が尽きたら、超えたまま返す。
    """
    names_nk = _nk(" ".join(str(n or "") for n in (names or [])))
    must_nk = [_nk(w) for w in re.split(r"[\s、,，]+", str(must or "")) if w]
    # 【】の中の空白では切らない
    split = lambda t: re.findall(r"(?:【[^】]*】|\S)+", str(t or ""))
    all_t = [split(parent)] + [split(k) for k in kids]
    live = [t for t in all_t if t]
    dropped: list[str] = []

    def locked(w):
        n = _nk(w)
        return ("【" in w or re.search(r"\d", n) or (names_nk and n in names_nk)
                or any(m in n for m in must_nk))

    while live and max(len(" ".join(t)) for t in live) > TITLE_FIT:
        # 前後の飾りを除いた、全部の商品名に共通する語のうち最後のもの
        cand = [w for i, w in enumerate(live[0])
                if i > 0 and not locked(w) and all(w in t for t in live)]
        if not cand:
            break
        w = cand[-1]
        for t in live:
            del t[len(t) - 1 - t[::-1].index(w)]
        dropped.append(w)
    if not dropped:
        return parent, list(kids), []
    out = [" ".join(t) for t in all_t]
    return out[0], out[1:], dropped


def highlight_note(titles: list[str], highlight: str) -> str:
    """ハイライトが商品ページに出ないときの理由。出るなら空。"""
    if not str(highlight or "").strip():
        return "商品ハイライトがまだ入っていません"
    n = max([len(str(t or "").strip()) for t in titles] or [0])
    if n > TITLE_SEND_MAX:
        return f"商品名が{n}文字あるため、商品ハイライトは載りません（{TITLE_FIT}文字までに直してください）"
    if n > TITLE_FIT:
        return f"商品名が{n}文字あるため、商品ハイライトが表示されないことがあります（{TITLE_FIT}文字までに直してください）"
    return ""
