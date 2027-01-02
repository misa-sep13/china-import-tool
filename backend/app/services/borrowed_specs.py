"""ライバルから借りた仕様（自社では未確認）を拾い、確認が済むまで出品を止める。

原稿のSTEP1〜3は、自社の情報に無い仕様をライバルのページから仮に使うことがあり、
そのときは答えの「■登録前に確認する仕様」に「暫定採用」と書く決まりになっている。
答えの中にしか出ないので読み飛ばせて、誤りがそのまま載るおそれがあった。

・拾うのは「暫定採用」と書かれた行だけ。「未採用」や自社で確定したものは止めない
・確かめた印は、仕様の名前と値で覚える。書き直しで値が変わったら、もう一度確かめる
"""
import re
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.draft_job import DraftJob

STATE = "spec_ok:"      # AdsOpsState の鍵。後ろに枠のID
_HEAD = re.compile(r"■\s*登録前に確認する仕様[^\n]*\n([\s\S]*?)(?=\n\s*[^\w\s・]*\s*■|$)")
_USED = re.compile(r"暫定(?:採用|利用)(?!して(?:い)?(?:ない|ません)|しない|しません|せず)")


def parse(answer: str) -> list:
    """[{key, name, value, text}]。無ければ空。"""
    m = _HEAD.search(str(answer or "").replace("\r\n", "\n"))
    out, seen = [], set()
    for line in (m.group(1).split("\n") if m else []):
        line = re.sub(r"^\s*[・•\-*]\s*", "", line).strip()
        if not _USED.search(line):
            continue
        spec = re.split(r"[｜|]", line)[0].strip()
        name, _, value = spec.partition("：")
        name = re.sub(r"[（(][^）)]*[）)]", "", name).strip()
        key = re.sub(r"\s+", "", f"{name}：{value}")[:120]
        if key in seen:
            continue
        seen.add(key)
        out.append({"key": key, "name": name[:60], "value": value.strip()[:200],
                    "text": line[:600]})
    return out


def confirmed(db: Session, research_id) -> dict:
    from app.services.reconcile_watch import _get
    return _get(db, STATE + str(research_id), {}) or {}


def confirm(db: Session, research_id, key: str, ok: bool) -> dict:
    from app.services.reconcile_watch import _set
    cur = confirmed(db, research_id)
    if ok:
        cur[key] = datetime.now(timezone.utc).isoformat()
    else:
        cur.pop(key, None)
    _set(db, STATE + str(research_id), cur)
    return cur


def items(db: Session, research_id) -> list:
    """欄に入っている原稿（STEPごとの最新）が借りている仕様。ok は確かめたか。"""
    if not research_id:
        return []
    done = confirmed(db, research_id)
    out = {}
    for kind in ("step1", "step2", "step3"):
        j = (db.query(DraftJob)
             .filter(DraftJob.workspace == "default",
                     DraftJob.research_id == str(research_id),
                     DraftJob.kind == kind, DraftJob.status == "applied")
             .order_by(DraftJob.id.desc()).first())
        for x in parse(j.answer if j else ""):
            out.setdefault(x["key"], {**x, "ok": x["key"] in done})
    return list(out.values())


def problem(db: Session, research_id) -> str:
    """出品を止める理由。確かめ終わっていれば空。"""
    left = [x for x in items(db, research_id) if not x["ok"]]
    if not left:
        return ""
    names = "・".join(dict.fromkeys(x["name"] or x["text"][:20] for x in left))
    return (f"ライバルのページから借りた仕様が{len(left)}件、実物で未確認です（{names[:120]}）。"
            "出品原稿の「ライバルから借りた仕様」で確かめてください")
