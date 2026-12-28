"""クロコが書いた出品原稿（STEP1〜3）を、サーバーでシートの欄に入れる。

以前は「開いているシートの画面」が入れていたので、誰もシートを開いていない
時間は止まっていた。ここで入れれば、採用からSTEP3まで人がいなくても進む。

振り分けは画面（frontend/public/research/sheet.html の applyAnswerPaste /
applyAllPaste）と同じ決まりにしてある。画面の振り分けを変えたら、ここも合わせること。

次のSTEPのプロンプトは画面でしか組み立てられない（競合の情報などが画面側にある）。
そこで画面は、STEP1を頼むときに「STEP2・STEP3のプロンプトの型」を一緒に送る。
型の中の ⟦…⟧ を、ここで入れた値に置き換えて次の頼みにする。
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timezone

from sqlalchemy import text as sa_text

from app.services import listing_text

# 画面と同じ置き場所の名前（sheet.html の型づくりと合わせる）
PH_KW_SEARCH = "⟦KW_SEARCH⟧"
PH_KW_MUST = "⟦KW_MUST⟧"
PH_T_PARENT = "⟦T_PARENT⟧"
PH_PERSONA = "⟦PERSONA⟧"
PH_TONE = "⟦TONE⟧"
PH_BULLETS = "⟦BULLETS⟧"


def ph_kid(i: int) -> str:
    return f"⟦TC{i}⟧"


PERSONA_EMPTY = "　ここにターゲットとする顧客層やペルソナ（年齢、性別、悩みなど）を入力してください　"


# ---- 答えの読み取り（画面と同じ） ---------------------------------------

def norm_answer_text(txt: str) -> str:
    out = []
    for line in str(txt or "").split("\n"):
        if re.match(r"^\s*[━─═＝=]{4,}\s*$", line):
            continue
        line = re.sub(r"^\s*\*\*(.*?)\*\*\s*$", r"\1", line)
        line = re.sub(r"^\s*(?:📋|📎|⚠\uFE0F?|#+|[▶►◆●★☆]|\*)*\s*(?=■)", "", line)
        out.append(line)
    return "\n".join(out)


def _first_line(body):
    if body is None:
        return None
    for l in body.split("\n"):
        if l.strip():
            return l.strip()
    return None


def _words(s: str) -> list[str]:
    return [w for w in re.split(r"\s+", str(s or "")) if w]


def _nk(w: str) -> str:
    return unicodedata.normalize("NFKC", w).lower()


RE_TCHILD = re.compile(r"■\s*商品タイトル\s*[（(]\s*子\s*[：:]\s*([^\n]*?)\s*[）)]\s*\n([\s\S]*?)(?=\n\s*■|$)")


def parse_answer(answer: str) -> dict:
    """答えから欄に入れる値を取り出す。見つからない見出しは入れない（None）。"""
    t = norm_answer_text(answer)
    out: dict = {}
    s = _first_line(_m(t, r"■\s*検索キーワード\s*\n([\s\S]*?)(?=\n\s*■|$)"))
    m_ = _first_line(_m(t, r"■\s*必須キーワード\s*\n([\s\S]*?)(?=\n\s*■|$)"))
    tp = _first_line(_m(t, r"■\s*商品タイトル\s*[（(]\s*親\s*[）)]\s*\n([\s\S]*?)(?=\n\s*■|$)"))
    tp2 = _first_line(_m(t, r"■\s*商品タイトル\s*[（(]\s*親\s*[・･]\s*キャッチコピーなし\s*[）)]\s*\n([\s\S]*?)(?=\n\s*■|$)"))
    kids = []
    for mm in RE_TCHILD.finditer(t):
        l = _first_line(mm.group(2))
        if l:
            kids.append({"name": mm.group(1).strip(), "title": l})
    if s is not None:
        out["search"] = s
    if m_ is not None:
        out["must"] = m_
    if tp is not None:
        out["title_parent"] = tp
    if tp2 is not None:
        out["title_parent2"] = tp2
    if kids:
        out["kids"] = kids
    b = _m(t, r"■\s*商品説明\s*\n([\s\S]*?)(?=\n\s*■|$)")
    if b is not None:
        out["bullets"] = "\n".join(x.strip() for x in b.split("\n") if x.strip())
    hl = _m(t, r"■\s*商品のハイライト[^\n]*\n([\s\S]*?)(?=\n\s*■|$)")
    if hl is not None:
        hv = re.sub(r"^[・•-]\s*", "", _first_line(hl) or "")
        if hv:
            out["highlight"] = listing_text.clip_highlight(hv)
    pe = _m(t, r"■\s*ターゲット顧客[^\n]*\n([\s\S]*?)(?=\n\s*■|$)")
    if pe is not None:
        out["persona"] = pe.strip()
    co = _m(t, r"■\s*(?:商品画像の)?色合い[^\n]*\n([\s\S]*?)(?=\n\s*■|$)")
    if co is not None:
        out["tone"] = co.strip()
    g = _m(t, r"■\s*画像作成指示書[^\n]*\n([\s\S]*?)(?=\n\s*■\s*(?:後半|仮置き|最終セルフチェック|登録前に確認)|$)")
    if g is not None:
        gb = g.strip()
        mm = re.search(r"【各画像のテキスト(・デザイン)?構成案】", gb)
        if mm:
            gb = gb[mm.start():]
        out["guide"] = gb
    return out


def _m(t: str, pattern: str):
    m = re.search(pattern, t)
    return m.group(1) if m else None


def _ensure_kids(r: dict) -> list:
    if not isinstance(r.get("titleChildren"), list):
        old = [x.strip() for x in str(r.get("listingTitle") or "").split("/")]
        r["titleParent"] = r.get("titleParent") or (old[0] if old else "")
        r["titleChildren"] = [{"name": "", "title": t} for t in old[1:] if t]
    if not r["titleChildren"]:
        r["titleChildren"].append({"name": "", "title": "", "suffix": ""})
    return r["titleChildren"]


def apply_to_research(r: dict, got: dict) -> list[str]:
    """取り出した値をリサーチ枠に入れる。何を入れたかの説明を返す。"""
    msgs = []
    clean = lambda s: _words(re.sub(r"[、,，]", " ", s))
    if "search" in got:
        seen, uniq = set(), []
        for w in clean(got["search"]):
            k = _nk(w)
            if k in seen:
                continue
            seen.add(k)
            uniq.append(w)
        r["kwDraft"] = " ".join(uniq)
        msgs.append(f"①に{len(uniq)}語")
    if "must" in got:
        have = {_nk(w) for w in _words(r.get("kwDraft") or "")}
        ins = [w for w in clean(got["must"]) if _nk(w) in have]
        if ins:
            r["kwSpec"] = " ".join(ins)
            msgs.append(f"②に{len(ins)}語")
    if "title_parent" in got or "title_parent2" in got or "kids" in got:
        n = 0
        if "title_parent" in got:
            r["titleParent"] = got["title_parent"]
            n += 1
        if "title_parent2" in got:
            r["titleParentNoCatch"] = got["title_parent2"]
        kids = _ensure_kids(r)
        nn = lambda w: re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(w or ""))).lower()
        used, rest = set(), []
        for k in got.get("kids", []):
            kn = nn(k["name"])
            hit = None
            for i, c in enumerate(kids):
                cn = nn(c.get("name"))
                if i in used or not kn:
                    continue
                if cn == kn or kn in cn or (cn and cn in kn):
                    hit = i
                    break
            if hit is not None:
                kids[hit]["title"] = k["title"]
                used.add(hit)
                n += 1
            else:
                rest.append(k)
        for k in rest:
            free = [i for i in range(len(kids)) if i not in used]
            if free:
                kids[free[0]]["title"] = k["title"]
                used.add(free[0])
                n += 1
        # 名前の無い子が1つだけ（単品）なら、親と同じ商品名を入れる。空だと子が無いように見える
        if (len(kids) == 1 and not used and not (kids[0].get("name") or "").strip()
                and (r.get("titleParent") or "").strip()):
            kids[0]["title"] = r["titleParent"]
            n += 1
        msgs.append(f"③に{n}本")
        # 74文字を超えていたら縮める（超えると商品ハイライトが載らない）
        tp, tk, cut = listing_text.fit_titles(
            r.get("titleParent") or "", [k.get("title") or "" for k in kids],
            r.get("kwSpec") or "", [k.get("name") or "" for k in kids])
        if cut:
            r["titleParent"] = tp
            for k, title in zip(kids, tk):
                k["title"] = title
                k.pop("titleBase", None)      # 画面が新しい商品名から作り直す
            msgs.append("商品名を縮めました（外した語：" + "・".join(cut) + "）")
    if "bullets" in got:
        r["listingBullets"] = got["bullets"]
        msgs.append(f"⑤に{len([x for x in got['bullets'].split(chr(10)) if x])}行")
    if "highlight" in got:
        r["listingHighlight"] = got["highlight"]
        msgs.append("⑥ハイライト")
    if "persona" in got:
        r["persona"] = got["persona"]
        msgs.append("ターゲット顧客")
    if "tone" in got:
        r["imageTone"] = got["tone"]
        msgs.append("色合い")
    if "guide" in got:
        r["imageGuide"] = got["guide"]
        msgs.append("画像作成指示書")
    return msgs


def can_auto(kind: str, r: dict, replace: bool = False) -> str | None:
    """自動で入れてよいか。だめなら理由を返す（画面の canAuto と同じ考え方）。

    replace は「全部書き直させる」で頼んだ答え。人が書き直しを頼んだので、
    もう書いてある欄も置き換える（鍵だけは守る）。"""
    if r.get("draftLocked"):
        return "🔒 書き換え防止が掛かっています"
    if replace:
        return None
    if kind == "step1" and ((r.get("kwDraft") or "").strip() or (r.get("titleParent") or "").strip()):
        return "①か③にもう書いてあります（上書きしないので、画面で「欄に入れる」を押してください）"
    if kind == "step2" and (r.get("listingBullets") or "").strip():
        return "⑤にもう書いてあります（上書きしないので、画面で「欄に入れる」を押してください）"
    if kind == "step3" and (r.get("imageGuide") or "").strip():
        return "画像作成指示書にもう書いてあります（上書きしないので、画面で「欄に入れる」を押してください）"
    return None


# ---- 次のSTEPのプロンプト（型の ⟦…⟧ を埋める） ---------------------------

def fill_titles(tpl: str, r: dict) -> str:
    parent = (r.get("titleParent") or "").strip()
    kids = r.get("titleChildren") if isinstance(r.get("titleChildren"), list) else []
    titles = [(c.get("title") or "").strip() for c in kids]
    # 画像の指示書の「［子/子］」の行：空の子を除き、無ければ親
    def fix_bracket(m):
        body = m.group(1)
        parts = []
        for p in body.split("/"):
            mm = re.fullmatch(r"⟦TC(\d+)⟧", p.strip())
            if mm:
                i = int(mm.group(1))
                v = titles[i] if i < len(titles) else ""
                if v:
                    parts.append(v)
            elif p.strip():
                parts.append(p.strip())
        return "［" + ("/".join(parts) if parts else parent) + "］"
    tpl = re.sub(r"［((?:[^］\n]*⟦TC\d+⟧[^］\n]*))］", fix_bracket, tpl)
    # 出品原稿の「【商品タイトル（子：名前）】」2行：空の子は2行とも消す
    def fix_kid(m):
        i = int(m.group(2))
        v = titles[i] if i < len(titles) else ""
        return (m.group(1) + v + "\n") if v else ""
    tpl = re.sub(r"(【商品タイトル（子：[^\n]*）】\n)⟦TC(\d+)⟧\n?", fix_kid, tpl)
    tpl = re.sub(r"⟦TC(\d+)⟧", lambda m: titles[int(m.group(1))] if int(m.group(1)) < len(titles) else "", tpl)
    return tpl.replace(PH_T_PARENT, parent or "（未入力）")


def has_title(r: dict) -> bool:
    if (r.get("titleParent") or "").strip():
        return True
    kids = r.get("titleChildren") if isinstance(r.get("titleChildren"), list) else []
    return any((c.get("title") or "").strip() for c in kids)


def fill_step2(tpl: str, r: dict) -> str:
    tpl = fill_titles(tpl, r)
    tpl = tpl.replace(PH_KW_SEARCH, " ".join(_words(r.get("kwDraft"))) or "（未入力）")
    return tpl.replace(PH_KW_MUST, " ".join(_words(r.get("kwSpec"))) or "（未入力）")


def fill_step3(tpl: str, r: dict) -> str:
    tpl = fill_titles(tpl, r)
    tpl = tpl.replace(PH_PERSONA, (r.get("persona") or "").strip() or PERSONA_EMPTY)
    tpl = tpl.replace(PH_TONE, (r.get("imageTone") or "").strip())
    return tpl.replace(PH_BULLETS, (r.get("listingBullets") or "").strip())


# ---- シートへの書き込み -------------------------------------------------

def update_research(db, research_id: str, fn, workspace: str = "default", tries: int = 4):
    """シートの1枠だけを書き換える。開いている画面の保存と取り合わないよう、
    読んだ版のときだけ書く（画面の上書き防止と同じ仕組み）。fn(research) の戻り値を返す。
    枠が無ければ (None, "枠が見つかりません")。"""
    for _ in range(tries):
        row = db.execute(sa_text(
            "SELECT data, updated_at FROM amazon_research_sheets WHERE workspace = :ws"),
            {"ws": workspace}).first()
        if row is None or not row[0]:
            return None, "シートがありません"
        sheet = json.loads(row[0])
        target = next((x for x in sheet.get("researches") or []
                       if isinstance(x, dict) and str(x.get("id")) == str(research_id)), None)
        if target is None:
            return None, "枠が見つかりません"
        res = fn(target)
        if res is None:
            return None, None
        raw = json.dumps(sheet, ensure_ascii=False)
        hit = db.execute(sa_text(
            "UPDATE amazon_research_sheets SET data = :d, size_bytes = :n, updated_at = :now"
            " WHERE workspace = :ws AND updated_at = :base"),
            {"d": raw, "n": len(raw.encode("utf-8")), "now": datetime.now(timezone.utc),
             "ws": workspace, "base": row[1]})
        if hit.rowcount:
            return res, None
        db.rollback()
    return None, "シートが混み合っていて書けませんでした"
