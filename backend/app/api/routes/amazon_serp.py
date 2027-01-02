"""Amazonの検索1ページ目を、社長のChromeの拡張機能に読んでもらう。

  1. 精査する側（クロコ）が POST /amazon-serp/request でキーワードを頼む
  2. 拡張機能が数分おきに GET /amazon-serp/queue を見て、あれば裏で
     Amazonの検索ページを読み、POST /amazon-serp/result で送る
  3. 精査する側が GET /amazon-serp?keyword=... で受け取る

キーワードを「dp:ASIN」にすると、検索ではなくその商品ページのレビュー
（上位レビュー・低評価レビュー・お客様のご意見・星の割合）を読む。
受け取りは GET /amazon-serp/reviews?asin=...
"""
import json
from datetime import datetime, timezone, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.amazon_serp import AmazonSerp

router = APIRouter(prefix="/amazon-serp", tags=["amazon-serp"])

STALE_HOURS = 24      # これより新しい結果があれば頼み直さない
STALE_HOURS_DP = 24 * 7   # レビューはそう変わらないので1週間

# 続けて読むとAmazonが検索結果を返さなくなる（2026-12-16に20語を1分ほどで
# 読ませて、後半10語が丸ごと「検索結果が読めませんでした」になった）。
# 拡張は5分ごとに queue を見に来るので、直前に読んでからこの秒数が経つまでは
# 空で返し、1回につき1語だけ読ませる。
#
# 待つのは「弾かれたのを解いてもらう」ため。Amazonに「人間ですか？」の確認画面を
# 出されたらBOTと見なされているので、間を空けてから試すと解けていることがある。
# なので弾かれていないあいだは短く読み、弾かれたときだけ間を広げる。
#   2026-12-28：5分おきに夜通し（19時間で191回）読ませたらロボット確認を出された
#   2026-12-28〜2027-01-02：16分おき（1日63回）では一度も出ていない
# 5分は速すぎて16分は空きすぎなので、平常は間を取って8分にする（2027-01-02）。
# 拡張は5分ごとに見に来るので、8分は実際には10分前後になる。
SERP_GAP_OK_MIN = 8           # 弾かれていないときの間隔

# 弾かれた回数（直近24時間）ごとに空ける分数。1回目→16分、2回目→30分、3回目以降→60分
SERP_GAPS_MIN = (16, 30, 60)

# 広げても3回続けて弾かれれば、Amazonに止められているとみて休む時間。
# 頼みは残しておき、休みが明けたら1語だけ試す（また弾かれれば、また休む）。
BLOCK_ERRORS = 3
BLOCK_REST_SEC = 6 * 3600

# これより前の失敗は5分おきに読んでいた頃のものなので数えない
PACE_FROM = datetime(2026, 12, 27, 23, 30, tzinfo=timezone.utc)

# 「弾かれた」と見なすエラー。ロボット確認はもちろん、検索結果が丸ごと読めないのも
# 止められている時に出る（2026-12-16）。
# レビュー（dp:）が読めないのは、レビューが無い／画面の形が変わっただけなので数えない。
BLOCKED_SIGNS = ("ロボット確認", "検索結果が読めません")


def _blocked(status: Optional[str], error: Optional[str]) -> bool:
    """この1件は、Amazonに弾かれたものか。"""
    return status == "error" and any(s in (error or "") for s in BLOCKED_SIGNS)


def _pace(results: list) -> tuple:
    """直近24時間の結果（新しい順の (status, error)）から（空ける秒数, 休み中か）を決める。

    弾かれていないあいだは SERP_GAP_OK_MIN で読む。弾かれていたら、その回数だけ
    間を広げて、解けるのを待つ。
    """
    blocked = [_blocked(st, er) for st, er in results]
    streak = 0
    for b in blocked:
        if not b:
            break
        streak += 1
    if streak >= BLOCK_ERRORS:
        return BLOCK_REST_SEC, True
    times = sum(1 for b in blocked if b)
    if not times:
        return SERP_GAP_OK_MIN * 60, False
    return SERP_GAPS_MIN[min(times - 1, len(SERP_GAPS_MIN) - 1)] * 60, False


PRIME_DAYS = 4   # 読んだ日からこの日数以内に届く案内があれば「早く届く」（FBA＝primeと同じ扱い）


def _prime_like(delivery: str, base) -> Optional[bool]:
    """お届けの案内の文から、primeと同じように早く届くかを決める。

    検索画面の商品カードにはprimeの印が出ないので、文で判断する。
      「最も早い 配送 12月11日」「12月9日 水曜日にお届け」→ 一番早い日で見る
      「2026年12月18日-2027年1月8日にお届け」（海外から）→ 早くない
      案内が無い → 分からない（None）
    """
    import re
    from datetime import date
    t = delivery or ""
    if not t:
        return None
    if re.search(r"\d{4}年\d{1,2}月\d{1,2}日\s*-", t):
        return False
    days = []
    for m in re.finditer(r"(\d{1,2})月(\d{1,2})日", t):
        mo, d = int(m.group(1)), int(m.group(2))
        y = base.year + (1 if mo < base.month else 0)
        try:
            days.append(date(y, mo, d))
        except ValueError:
            pass
    if not days:
        return None
    return (min(days) - base).days <= PRIME_DAYS


def _out(r: AmazonSerp) -> dict:
    items = json.loads(r.items) if r.items else None
    if items and r.fetched_at:
        from datetime import timedelta as _td
        base = (r.fetched_at + _td(hours=9)).date()   # 日本の日付
        for it in items:
            it["fast"] = _prime_like(it.get("delivery") or "", base)
    return {
        "id": r.id, "keyword": r.keyword, "status": r.status,
        "items": items,
        "total": r.total, "error": r.error,
        "debug": json.loads(r.debug) if r.debug else None,
        "requested_at": r.requested_at.isoformat() if r.requested_at else None,
        "fetched_at": r.fetched_at.isoformat() if r.fetched_at else None,
    }


def _bad_dp(r: AmazonSerp) -> bool:
    """レビュー依頼（dp:）なのに、古い拡張が検索結果を入れてしまった行。"""
    if not (r.keyword or "").startswith("dp:") or not r.items:
        return False
    try:
        items = json.loads(r.items)
    except ValueError:
        return False
    return any("pos" in (x or {}) and "body" not in (x or {}) for x in items)


class RequestIn(BaseModel):
    keywords: list[str]
    force: bool = False
    front: bool = False         # 候補探しの長い列を飛ばして先に読む（精査で使う）
    mid: bool = False           # 精査の次に読む（セラースカウトで残った物。有望と分かっている）


# 先に読む印。列を足さず、頼んだ日時を昔の日付にして見分ける
FRONT_AT = datetime(2000, 1, 1, tzinfo=timezone.utc)
MID_AT = datetime(2000, 1, 2, tzinfo=timezone.utc)

# 急がない検索語をためておく上限。1時間に6語ほどしか読めないので、これ以上足しても
# 読む頃には古くなる。精査・セラースカウト・レビュー（dp:）は数えない
WAIT_MAX = 40


@router.post("/request")
def request_serp(req: RequestIn, db: Session = Depends(get_db)):
    """キーワードの1ページ目を頼む。24時間以内に読めたものは頼み直さない。"""
    now = datetime.now(timezone.utc)
    added, fresh, full = [], [], []
    room = WAIT_MAX - (db.query(AmazonSerp).filter(
        AmazonSerp.status == "pending", ~AmazonSerp.keyword.startswith("dp:"),
        AmazonSerp.requested_at > MID_AT).count())
    early = FRONT_AT if req.front else MID_AT if req.mid else None
    kws = [k.strip() for k in req.keywords if k and k.strip()]
    kws = ["dp:" + k[3:].strip().upper() if k.lower().startswith("dp:") else k for k in kws]
    for kw in kws:
        last = (db.query(AmazonSerp).filter(AmazonSerp.keyword == kw)
                .order_by(AmazonSerp.id.desc()).first())
        if last and not req.force:
            if last.status == "pending":
                # 精査で頼んだ語（front）を、あとから mid で後ろへ下げない
                if req.front or (req.mid and not (last.requested_at and last.requested_at.year <= 2000)):
                    last.requested_at = early
                    added.append(kw)
                continue
            if (last.status == "done" and last.fetched_at and not _bad_dp(last)
                    and now - last.fetched_at.replace(tzinfo=last.fetched_at.tzinfo or timezone.utc)
                    < timedelta(hours=STALE_HOURS_DP if kw.startswith("dp:") else STALE_HOURS)):
                fresh.append(kw)
                continue
        if not early and not req.force and not kw.startswith("dp:"):
            if room <= 0:
                full.append(kw)
                continue
            room -= 1
        db.add(AmazonSerp(keyword=kw, status="pending",
                          requested_at=early or now))
        added.append(kw)
    db.commit()
    return {"added": added, "already_fresh": fresh, "queue_full": full}


@router.get("/queue")
def queue(db: Session = Depends(get_db)):
    """拡張機能が見る。次に読む1語だけ。

    拡張は1語読むたびにここを見て、返ってきたら続けて読む作りなので、
    間を空けるのはここでやる（拡張を入れ直さなくてよい）。
    空ける長さは _pace が決め、経っていなければ空で返す。
    """
    now = datetime.now(timezone.utc)
    pending = db.query(AmazonSerp).filter(AmazonSerp.status == "pending").count()
    last = (db.query(AmazonSerp.fetched_at)
            .filter(AmazonSerp.fetched_at.isnot(None))
            .order_by(AmazonSerp.fetched_at.desc()).limit(1).scalar())
    if last is not None:
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        waited = (now - last).total_seconds()
        since = max(now - timedelta(hours=24), PACE_FROM)
        recent_rs = [(x[0], x[1]) for x in db.query(AmazonSerp.status, AmazonSerp.error)
                     .filter(AmazonSerp.fetched_at >= since)
                     .order_by(AmazonSerp.fetched_at.desc()).all()]
        gap, resting = _pace(recent_rs)
        if waited < gap:
            # 間が空いてからの見回りで読む
            out = {"keywords": [], "pending": pending, "wait_sec": int(gap - waited),
                   "gap_min": gap // 60}
            if resting:
                out["blocked"] = True
            return out
    # レビュー（dp:）は候補の最後の確認なので、検索語の列に並ばせず先に読む
    row = (db.query(AmazonSerp).filter(AmazonSerp.status == "pending")
           .order_by(AmazonSerp.keyword.startswith("dp:").desc(),
                     (AmazonSerp.requested_at == FRONT_AT).desc(),
                     (AmazonSerp.requested_at == MID_AT).desc(), AmazonSerp.id).first())
    return {"keywords": [row.keyword] if row else [], "pending": pending}


@router.get("/recent")
def recent(minutes: int = 70, db: Session = Depends(get_db)):
    """最近読めた（読めなかった）言葉と、まだ待っている言葉。中身は返さない。"""
    since = datetime.now(timezone.utc) - timedelta(minutes=max(1, min(minutes, 4320)))
    cols = (AmazonSerp.keyword, AmazonSerp.status, AmazonSerp.error, AmazonSerp.fetched_at)
    rows = (db.query(*cols).filter(AmazonSerp.fetched_at >= since)
            .order_by(AmazonSerp.fetched_at).all())
    wait = (db.query(AmazonSerp.keyword).filter(AmazonSerp.status == "pending")
            .order_by(AmazonSerp.id).all())
    return {"items": [{"keyword": r[0], "status": r[1], "error": r[2],
                       "fetched_at": r[3].isoformat() if r[3] else None} for r in rows],
            "pending": [r[0] for r in wait]}


class ResultIn(BaseModel):
    keyword: str
    items: list = []
    total: Optional[str] = None
    error: Optional[str] = None
    debug: Optional[list] = None


@router.post("/result")
def result(req: ResultIn, db: Session = Depends(get_db)):
    """拡張機能が読んだ1ページ目を受け取る。"""
    if req.keyword.startswith("dp:") and any("pos" in (x or {}) and "body" not in (x or {})
                                            for x in req.items):
        # 古い拡張（1.10以前）は dp:ASIN をただの検索語として検索してしまう
        req.items, req.debug = [], None
        req.error = "拡張機能が古いままです（1.11に再読み込みしてください）"
    r = (db.query(AmazonSerp).filter(AmazonSerp.keyword == req.keyword,
                                     AmazonSerp.status == "pending")
         .order_by(AmazonSerp.id.desc()).first())
    if not r:
        r = AmazonSerp(keyword=req.keyword)
        db.add(r)
    r.status = "error" if req.error else "done"
    r.items = json.dumps(req.items, ensure_ascii=False)
    r.total = req.total
    r.error = req.error
    r.debug = json.dumps(req.debug, ensure_ascii=False) if req.debug else None
    r.fetched_at = datetime.now(timezone.utc)
    db.commit()
    return {"ok": True, "count": len(req.items)}


def _bought_of(db: Session, asin: str, now: datetime) -> dict:
    """そのASINの「過去1か月で○点以上購入」。今まで読んだ検索ページと商品ページから探す。

    state: found（数が分かった）/ none（商品ページを見たが、Amazonが数を出していない）
           / waiting（読むのを待っている）/ unknown（まだ商品ページを見ていない）
    """
    since = now - timedelta(days=BOUGHT_DAYS)
    dps = (db.query(AmazonSerp).filter(AmazonSerp.keyword == "dp:" + asin)
           .order_by(AmazonSerp.id.desc()).limit(5).all())
    aware = lambda t: t.replace(tzinfo=t.tzinfo or timezone.utc) if t else None
    checked = None
    for r in dps:
        if not r.debug or not r.fetched_at or aware(r.fetched_at) < since:
            continue
        meta = (json.loads(r.debug) or [{}])[0] or {}
        if meta.get("bought_checked"):
            checked = r
            if meta.get("bought"):
                return {"state": "found", "bought": meta["bought"], "from": "商品ページ"}
            break
    rows = (db.query(AmazonSerp.items).filter(
                AmazonSerp.status == "done", AmazonSerp.fetched_at >= since,
                AmazonSerp.items.contains(asin), ~AmazonSerp.keyword.startswith("dp:"))
            .order_by(AmazonSerp.id.desc()).limit(5).all())
    for (items,) in rows:
        for it in json.loads(items):
            if (it or {}).get("asin") == asin and it.get("bought"):
                return {"state": "found", "bought": it["bought"], "from": "検索ページ"}
    if checked:
        return {"state": "none", "bought": None}
    if any(r.status == "pending" for r in dps):
        return {"state": "waiting", "bought": None}
    # 読めなかった・古い拡張だったときも、1日は頼み直さない（続けて読むと弾かれるため）
    last = aware(dps[0].fetched_at) if dps else None
    return {"state": "unknown", "bought": None,
            "ask": not last or now - last > timedelta(hours=24)}


BOUGHT_DAYS = 30
BOUGHT_ASK_MAX = 5    # 1回に頼む数


class BoughtIn(BaseModel):
    asins: list[str]


@router.post("/bought")
def bought(req: BoughtIn, db: Session = Depends(get_db)):
    """月間販売個数の空欄を埋める用。分からない商品は、商品ページを読むよう頼んでおく。"""
    import re
    now = datetime.now(timezone.utc)
    asins = list(dict.fromkeys(a.strip().upper() for a in req.asins if a))
    out, asked = {}, 0
    for a in [x for x in asins if re.fullmatch(r"[A-Z0-9]{10}", x)][:50]:
        d = _bought_of(db, a, now)
        if d.pop("ask", False) and asked < BOUGHT_ASK_MAX:
            db.add(AmazonSerp(keyword="dp:" + a, status="pending"))
            asked += 1
            d["state"] = "waiting"
        out[a] = d
    if asked:
        db.commit()
    return {"items": out}


@router.get("/reviews")
def get_reviews(asin: str, db: Session = Depends(get_db)):
    """ライバル品のレビュー（拡張機能が商品ページから読んだもの）。

    頼むときは POST /amazon-serp/request {"keywords": ["dp:<ASIN>"]}。
    """
    key = "dp:" + asin.strip().upper()
    r = (db.query(AmazonSerp).filter(AmazonSerp.keyword == key)
         .order_by(AmazonSerp.id.desc()).first())
    if not r:
        raise HTTPException(404, "まだ頼んでいません")
    if _bad_dp(r):
        return {"asin": asin.strip().upper(), "status": "error",
                "error": "拡張機能が古いままでした（1.11に再読み込みが要ります）。頼み直してください",
                "reviews": [], "histogram": {}, "amazon_summary": "", "critical_note": "",
                "fetched_at": r.fetched_at.isoformat() if r.fetched_at else None}
    meta = (json.loads(r.debug)[0] if r.debug else {}) or {}
    items = json.loads(r.items) if r.items else []
    return {
        "asin": asin.strip().upper(), "status": r.status, "error": r.error,
        "title": meta.get("title"), "rating": meta.get("rating"),
        "count": meta.get("count") or r.total, "histogram": meta.get("histogram") or {},
        "amazon_summary": meta.get("summary") or "",
        "critical_note": meta.get("critical_note") or "",
        "reviews": items,
        "requested_at": r.requested_at.isoformat() if r.requested_at else None,
        "fetched_at": r.fetched_at.isoformat() if r.fetched_at else None,
    }


# ── 読み終わったのに、クロコがまだ候補を選んでいない語 ──────────────
# クロコは毎回まっさらな状態で走るので、前に頼んだ語を覚えていない。頼んだ語が読まれるのは
# 半日ほど先なので、覚えておくのはこちらの役目（2026-12-30、夜に読めた31語が全部見られていなかった）
UNSEEN_FROM = datetime(2026, 12, 29, 14, 30, tzinfo=timezone.utc)   # これより前の語は見終わっている
UNSEEN_DAYS = 7


def _num(v) -> Optional[float]:
    import re
    m = re.search(r"\d+(?:\.\d+)?", str(v if v is not None else "").replace(",", ""))
    return float(m.group()) if m else None


# ── 🌱伸び始めの市場（2027-01-01 社長と決めた） ──────────────
# 検索が伸びていて、まだ強い商品が並んでいない市場。混む前に入るために、
# ここだけは月50個未満の商品も残す。値段・星・レビュー数の条件は同じ。
TOP_N = 10          # 広告を除いた上位何件で見るか
WEAK_REV = 50       # レビューがこの件数以下なら弱い商品とみる
RISE_LOOKUPS = 6    # 1回の呼び出しで検索の伸びを調べる語の上限（外部に聞くため）


def _market(items: list) -> dict:
    """上位の商品のうち、レビューの少ない物がどれだけあるか。半分以上なら弱い市場。"""
    top, got = [], set()
    for it in items or []:
        a = (it.get("asin") or "").upper()
        if not a or a in got or it.get("sponsored"):
            continue
        got.add(a)
        top.append(_num(it.get("reviews")) or 0)
        if len(top) >= TOP_N:
            break
    weak = sum(1 for n in top if n <= WEAK_REV)
    # レビュー数が1件も読めていないページは、読み損ないなので弱いとみなさない
    return {"top": len(top), "few_reviews": weak,
            "weak": len(top) >= 6 and any(top) and weak * 2 >= len(top)}


def _rise(keyword: str) -> dict:
    """検索順位が先月・3か月前より上がっているか（数字は小さいほど検索が多い）。

    rising: True / False。調べられなかったときは None。
    """
    from app.services import tool4seller
    key = "".join(keyword.split()).lower()
    rows = []
    try:
        # 似た言葉も検索の多い順に混ざって返る。同じ言葉が埋もれていたら次のページまで見る
        for page in (1, 2):
            got = tool4seller.aba_terms(keyword, page, 100).get("result") or []
            rows += got
            if len(got) < 100 or any("".join(str(x.get("searchTerm") or "").split()).lower() == key
                                     for x in got):
                break
    except Exception:
        return {"rising": None}
    for x in rows:
        if "".join(str(x.get("searchTerm") or "").split()).lower() != key:
            continue
        now, mon, qua = (_num(x.get(k)) for k in (
            "searchFrequencyRank", "prevMonthSearchFrequencyRank", "prevQuarterSearchFrequencyRank"))
        prev = [p for p in (mon, qua) if p]
        # 週ごとの小さな揺れを伸びと見ないよう、1割以上の上昇を条件にする
        return {"rank": now, "prev_month": mon, "prev_quarter": qua,
                "rising": bool(now and prev and all(now <= p * 0.9 for p in prev))}
    return {"rising": False}


def _picks(items: list, known: set, few_sales: bool = False) -> list:
    """1ページ目から、数字の条件に合う物だけ残す（写真と中身を見て決めるのはクロコ）。

    few_sales=True なら、販売数が足りない物も few_sales の印を付けて残す（🌱用）。
    """
    from app.api.routes.scout_sift import PRICE_MAX, PRICE_MIN, rev_max
    out, got = [], set()
    for it in items or []:
        a = (it.get("asin") or "").upper()
        if not a or a in got or a in known or it.get("sponsored"):
            continue
        rev, star, price, b = (_num(it.get(k)) for k in ("reviews", "rating", "price", "bought"))
        if (not rev or rev > rev_max(price) or (star or 0) < 3.8
                or not PRICE_MIN <= (price or 0) <= PRICE_MAX):
            continue
        # 販売数が出ていない物は、早く届いてレビュー5件以上なら残す
        few = (b < 50) if b is not None else not (it.get("fast") and rev >= 5)
        if few and (not few_sales or it.get("fast") is False):
            continue
        got.add(a)
        p = {k: it.get(k) for k in ("pos", "asin", "title", "image", "price", "rating",
                                    "reviews", "bought", "fast")}
        if few:
            p["few_sales"] = True
        out.append(p)
    return out


@router.get("/unseen")
def unseen(limit: int = 4, db: Session = Depends(get_db)):
    """読み終わったのに、まだ候補を選んでいない語を古い順に返す。

    精査（front）で頼んだ語は出さない。セラースカウト（mid）は目当ての1商品しか見ないので、
    そちらが見終わったら（wait が無くなったら）、同じページのほかの商品のために出す。
    条件に合う物が1つも無い語は、ここで見終わったことにする。
    market.sprout=True は🌱伸び始めの市場（検索が伸びていて、上位の半分以上がレビュー50件以下）。
    """
    from app.api.routes.scout_sift import _known
    from app.models.amazon_candidate import ScoutCheck
    now = datetime.now(timezone.utc)
    scouting = {(k or "").strip() for (k,) in
                db.query(ScoutCheck.keyword).filter(ScoutCheck.state == "wait").all()}
    rows = (db.query(AmazonSerp)
            .filter(AmazonSerp.status == "done", AmazonSerp.seen_at.is_(None),
                    ~AmazonSerp.keyword.startswith("dp:"),
                    AmazonSerp.requested_at > FRONT_AT,
                    AmazonSerp.fetched_at >= max(UNSEEN_FROM, now - timedelta(days=UNSEEN_DAYS)))
            .order_by(AmazonSerp.fetched_at))
    limit = max(1, min(limit, 10))
    known, out, empty, lookups, down = _known(db), [], [], 0, False
    ids = [i for i, k in rows.with_entities(AmazonSerp.id, AmazonSerp.keyword).all() if k not in scouting]
    for i in ids:
        if len(out) >= limit:
            break
        r = db.get(AmazonSerp, i)
        items = _out(r)["items"]
        mk = _market(items)
        p = _picks(items, known, few_sales=mk["weak"])
        if p and mk["weak"]:
            if lookups >= RISE_LOOKUPS:
                break                       # 残りは次の回
            if down:
                mk["rising"] = None         # 相手が落ちている間は聞き続けない
            else:
                lookups += 1
                mk.update(_rise(r.keyword))
                down = mk["rising"] is None
            if not mk["rising"]:
                p = [x for x in p if not x.get("few_sales")]
                if not p and mk["rising"] is None:
                    continue                # 伸びを調べられなかっただけ。次の回に見直す
        mk["sprout"] = bool(mk["weak"] and mk.get("rising"))
        if p:
            out.append({"keyword": r.keyword, "fetched_at": r.fetched_at.isoformat(),
                        "market": mk, "picks": p})
        else:
            r.seen_at = now
            empty.append(r.keyword)
    if empty:
        db.commit()
    waiting = (db.query(AmazonSerp).filter(
        AmazonSerp.status == "pending", ~AmazonSerp.keyword.startswith("dp:"),
        AmazonSerp.requested_at > MID_AT).count())
    return {"items": out, "left": len(ids) - len(empty), "empty": empty,
            "waiting": waiting, "room": max(0, WAIT_MAX - waiting)}


class SeenIn(BaseModel):
    keywords: list[str]


@router.post("/seen")
def seen(req: SeenIn, db: Session = Depends(get_db)):
    """候補を選び終えた語に印を付ける（次から unseen に出ない）。"""
    kws = [k.strip() for k in req.keywords if k and k.strip()]
    n = (db.query(AmazonSerp)
         .filter(AmazonSerp.keyword.in_(kws), AmazonSerp.status == "done", AmazonSerp.seen_at.is_(None))
         .update({AmazonSerp.seen_at: datetime.now(timezone.utc)}, synchronize_session=False))
    db.commit()
    return {"seen": n}


@router.get("")
def get_serp(keyword: str, db: Session = Depends(get_db)):
    """いちばん新しい結果。"""
    r = (db.query(AmazonSerp).filter(AmazonSerp.keyword == keyword.strip())
         .order_by(AmazonSerp.id.desc()).first())
    if not r:
        raise HTTPException(404, "まだ頼んでいません")
    return _out(r)


# ── 写真の一覧（精査で「似た形か」を写真で見るため） ──────────────
_IMG_HOSTS = ("https://m.media-amazon.com/", "https://images-fe.ssl-images-amazon.com/",
              "https://images-na.ssl-images-amazon.com/")


def _thumb_url(u: str) -> str:
    """商品写真のURLを小さい版にする（._AC_..._. の部分を差し替える）。"""
    import re
    u = (u or "").split("?")[0]
    return re.sub(r"\._[^/]*_\.(jpg|jpeg|png|webp)$", r"._AC_UL200_.\1", u)


@router.get("/sheet")
async def sheet(keyword: str, mark: str = "", organic: int = 0, cols: int = 6,
                db: Session = Depends(get_db)):
    """1ページ目の写真を1枚の画像（PNG）に並べて返す。

    各写真の下に「順位 AD(広告) 値段 r(レビュー数) 届き方」を書く。
      届き方：P＝早く届く（primeと同じ扱い）／x＝海外発送など遅い／?＝案内なし
    mark にASINを入れるとその枠を赤で囲む（ライバル品）。organic=1 で広告を外す。
    """
    r = (db.query(AmazonSerp).filter(AmazonSerp.keyword == keyword.strip())
         .order_by(AmazonSerp.id.desc()).first())
    if not r or not r.items:
        raise HTTPException(404, "まだ読めていません")
    items = _out(r)["items"]
    if organic:
        items = [it for it in items if not it.get("sponsored")]
    items = items[:80]
    return await photo_sheet(items, {m.strip() for m in mark.split(",") if m.strip()}, cols)


# ── 公式の検索（カタログAPI）で先に数える ──────────────────────
# 1ページ目は拡張が1時間に1〜3語しか読めないので、まず公式の検索で同じ形の物を数え、
# 明らかに多い商品は待たずに落とす（2027-01-01に社長と決めた）。
# レビュー数・販売数・届く早さ・広告かどうかは公式では分からない。
OFFICIAL_PAGES = 2   # 1回20件なので40件


def _small(u: str) -> str:
    """公式の写真は元の大きさ（2,000px前後）で来るので、小さい版のURLにする。"""
    import re
    return re.sub(r"(/images/I/[^/.]+)\.(jpg|jpeg|png)$", r"\1._AC_UL200_.\2", u)


def _official_items(keyword: str, pages: int = OFFICIAL_PAGES) -> list:
    """公式の検索で出た商品（最大 pages×20件）。値段が取れなければ空のまま返す。"""
    import urllib.parse
    from app.services.amazon_api import _call_sp_api, _RESEARCH_MP as mp

    out, token = [], None
    for _ in range(pages):
        q = {"marketplaceIds": mp, "keywords": keyword, "includedData": "summaries,images",
             "pageSize": 20}
        if token:
            q["pageToken"] = token
        data = _call_sp_api("/catalog/2022-04-01/items?" + urllib.parse.urlencode(q))
        for it in data.get("items") or []:
            asin = it.get("asin") or ""
            if not asin or any(x["asin"] == asin for x in out):
                continue
            s = next((x for x in it.get("summaries") or [] if x.get("marketplaceId") == mp), {})
            ims = next((x.get("images") or [] for x in it.get("images") or []
                        if x.get("marketplaceId") == mp), [])
            im = next((x for x in ims if x.get("variant") == "MAIN"), ims[0] if ims else {})
            out.append({"pos": len(out) + 1, "asin": asin, "title": (s.get("itemName") or "")[:120],
                        "brand": s.get("brand") or "", "image": _small(im.get("link") or ""), "price": ""})
        token = (data.get("pagination") or {}).get("nextToken")
        if not token:
            break

    by = {x["asin"]: x for x in out}
    asins = list(by)
    for i in range(0, len(asins), 20):
        p = urllib.parse.urlencode({"MarketplaceId": mp, "Asins": ",".join(asins[i:i + 20])})
        try:
            pr = _call_sp_api("/products/pricing/v0/competitivePrice?ItemType=Asin&" + p)
        except Exception:
            continue   # 値段は参考なので、取れなくても写真で数えられる
        for row in pr.get("payload") or []:
            tgt = by.get(row.get("ASIN") or "")
            cps = (((row.get("Product") or {}).get("CompetitivePricing") or {})
                   .get("CompetitivePrices") or [])
            amt = next((a for a in ((((c.get("Price") or {}).get("ListingPrice") or {}).get("Amount"))
                                    for c in cps) if a), None)
            if tgt and amt:
                tgt["price"] = str(round(float(amt)))
    return out


_official_cache: dict = {}   # 語 → (読んだ時刻, 結果)。一覧と写真で2回引かないため


def _official(keyword: str) -> list:
    now = datetime.now(timezone.utc)
    kw = keyword.strip()
    if not kw:
        raise HTTPException(400, "検索する言葉がありません")
    for k in [k for k, v in _official_cache.items() if now - v[0] > timedelta(hours=1)]:
        _official_cache.pop(k, None)
    if kw not in _official_cache:
        try:
            _official_cache[kw] = (now, _official_items(kw))
        except Exception as e:
            raise HTTPException(502, f"公式の検索が読めませんでした: {str(e)[:200]}")
    return _official_cache[kw][1]


@router.get("/official")
def official(keyword: str):
    """公式の検索で出た商品の一覧。広告・レビュー数・届く早さは分からない。"""
    items = _official(keyword)
    return {"keyword": keyword.strip(), "count": len(items), "items": items}


@router.get("/official/sheet")
async def official_sheet(keyword: str, mark: str = "", cols: int = 6):
    """公式の検索で出た商品の写真を1枚に並べる。"""
    from starlette.concurrency import run_in_threadpool
    items = await run_in_threadpool(_official, keyword)
    if not items:
        raise HTTPException(404, "公式の検索で1件も出ませんでした")
    return await photo_sheet(items, {m.strip() for m in mark.split(",") if m.strip()}, cols,
                             brief=True)


async def photo_sheet(items: list, marks: set, cols: int = 6, brief: bool = False):
    """商品の写真を1枚のPNGに並べる（セラースカウトのふるいでも使う）。"""
    import asyncio
    import io
    import httpx
    from fastapi.responses import Response
    from PIL import Image, ImageDraw, ImageFont

    async def fetch(client, url):
        url = _thumb_url(url)
        if not url.startswith(_IMG_HOSTS):
            return None
        try:
            resp = await client.get(url, timeout=15)
            if resp.status_code != 200:
                return None
            im = Image.open(io.BytesIO(resp.content)).convert("RGB")
            im.thumbnail((200, 200))
            return im
        except Exception:
            return None

    async with httpx.AsyncClient(headers={"User-Agent": "Mozilla/5.0"}) as client:
        imgs = await asyncio.gather(*[fetch(client, it.get("image") or "") for it in items])

    cols = max(1, min(cols, 10))
    tw, th, lab = 200, 200, 22
    rows = (len(items) + cols - 1) // cols or 1
    out = Image.new("RGB", (cols * tw, rows * (th + lab)), "white")
    d = ImageDraw.Draw(out)
    try:
        font = ImageFont.load_default(size=15)
    except TypeError:
        font = ImageFont.load_default()
    for i, (it, im) in enumerate(zip(items, imgs)):
        x, y = (i % cols) * tw, (i // cols) * (th + lab)
        if im:
            out.paste(im, (x + (tw - im.width) // 2, y + (th - im.height) // 2))
        else:
            d.text((x + 70, y + 90), "no image", fill="gray", font=font)
        price = "".join(ch for ch in (it.get("price") or "") if ch.isdigit())
        fast = {True: "P", False: "x"}.get(it.get("fast"), "?")
        label = f"#{it.get('pos')}{' AD' if it.get('sponsored') else ''} {price} r{it.get('reviews') or 0} {fast}"
        if brief:   # 公式の検索にはレビュー数・届く早さ・広告が無い
            label = f"#{it.get('pos')} {price}"
        d.rectangle([x, y + th, x + tw - 1, y + th + lab - 1],
                    fill="#ffe0b2" if it.get("sponsored") else "#eeeeee")
        d.text((x + 4, y + th + 3), label, fill="black", font=font)
        d.rectangle([x, y, x + tw - 1, y + th + lab - 1],
                    outline="red" if it.get("asin") in marks else "#cccccc",
                    width=5 if it.get("asin") in marks else 1)
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return Response(buf.getvalue(), media_type="image/png")
