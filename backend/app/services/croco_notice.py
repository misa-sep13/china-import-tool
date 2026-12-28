"""クロコのLINEに、商品名とSKUを入れる。

クロコは「📝出品原稿：1件書きました」のように件数だけを送ってくる。
どの商品のことか分からないので、送る直前にサーバーが記録から
商品ごとの行に置き換える（クロコの指示書は変えない）。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from app.services import line_links

log = logging.getLogger("croco_notice")

# クロコは1時間おき。前の回のぶんを混ぜないよう、それより短くする
WINDOW_MIN = 55


# クロコは夜中も1時間おきに動く（2026-12-29）。夜中の知らせは鳴らさず、朝にまとめて送る
JST = timezone(timedelta(hours=9))
NIGHT_FROM, NIGHT_TO = 23, 8
NIGHT_KEY = "croco_night_lines"


def _night(now=None) -> bool:
    h = (now or datetime.now(timezone.utc)).astimezone(JST).hour
    return h >= NIGHT_FROM or h < NIGHT_TO


def _held(db) -> list:
    from app.services.reconcile_watch import _get
    try:
        v = json.loads(_get(db, NIGHT_KEY) or "[]")
        return v if isinstance(v, list) else []
    except ValueError:
        return []


def push(db, text: str, now=None) -> bool:
    """クロコの知らせを送る。夜中はためておき False を返す。"""
    from app.services import secretary_line
    from app.services.reconcile_watch import _set
    if _night(now):
        _set(db, NIGHT_KEY, json.dumps(_held(db) + [text], ensure_ascii=False))
        return False
    secretary_line.push(text[:4900])
    return True


def flush(db, now=None) -> int:
    """朝になったら、夜中にためた知らせを1通にまとめて送る。"""
    from app.services import secretary_line
    from app.services.reconcile_watch import _set
    if _night(now) or not secretary_line.is_configured():
        return 0
    held = _held(db)
    if not held:
        return 0
    # 先に空にする。送ったあとで失敗すると、10分おきに鳴り続けるため
    _set(db, NIGHT_KEY, "[]")
    text = "🌙 夜のあいだにクロコが進めた分です\n\n" + "\n\n────────\n".join(held)
    secretary_line.push(text if len(text) <= 4900
                        else text[:4800] + "\n…（長いので省きました。シートで見られます）")
    return len(held)


def label(research: dict | None, fallback: str = "") -> str:
    """「石鹸ネット 泡立てネット（a036）」の形。SKUがまだ無ければそう書く。"""
    r = research or {}
    name = (r.get("shortName") or r.get("title") or r.get("titleParent")
            or fallback or "商品名なし").strip()
    sku = (r.get("parentSku") or "").strip()
    return f"{name[:32]}（{sku or 'SKUはまだ無し'}）"


def label_of(db, research_id: str, fallback: str = "") -> str:
    from app.api.routes.product_plans import _sheet
    from app.services import plan_builder
    try:
        return label(plan_builder.research_of(_sheet(db), research_id), fallback)
    except Exception as e:
        log.warning("商品名とSKUを引けませんでした: %s", e)
        return label(None, fallback)


def _drafts(db, sheet, since) -> list | None:
    """書いた原稿を商品ごとに1行。STEP3まで入ったものは「そろいました」を別に送っているので除く。"""
    from app.models.draft_job import DraftJob
    from app.services import plan_builder
    rows = (db.query(DraftJob).filter(DraftJob.answered_at >= since)
            .order_by(DraftJob.id).all())
    if not rows:
        return None
    by = {}
    for j in rows:
        by.setdefault(j.research_id, []).append(j)
    out = []
    for rid, jobs in by.items():
        if any(j.kind == "step3" and j.status == "applied" for j in jobs):
            continue
        r = plan_builder.research_of(sheet, rid)
        steps = "・".join(sorted({j.kind.replace("step", "STEP") for j in jobs}))
        # 自動で欄に入らなかったものだけ、人の手が要る
        stuck = [j for j in jobs if j.status == "ready"]
        tail = f"⚠欄に入っていません：{stuck[-1].note or '理由不明'}" if stuck else "続きは自動で書きます"
        out.append(f"・{label(r, jobs[0].title or '')}\n　{steps}まで書きました。{tail}"
                   + ("\n" + line_links.research(rid, line_links.DRAFT) if stuck else ""))
    return (["📝 出品原稿"] + out) if out else []


def _plans(db, sheet, since) -> list | None:
    from app.models.product_plan import ProductPlan
    from app.services import plan_builder
    rows = (db.query(ProductPlan)
            .filter(ProductPlan.updated_at >= since,
                    ProductPlan.status.in_(("ready", "applied")))
            .order_by(ProductPlan.id).all())
    if not rows:
        return None
    out = ["🐊 商品構成を組みました"]
    for p in {x.research_id: x for x in rows}.values():
        try:
            plan = json.loads(p.plan or "{}") or {}
        except ValueError:
            plan = {}
        kids = [str(v.get("label") or "") for v in plan.get("variants") or []]
        out.append(f"・{label(plan_builder.research_of(sheet, p.research_id))}\n　"
                   + ("／".join(kids) if kids else "単品1種類")
                   + (f"　❓確認{len(plan['questions'])}件\n"
                      + line_links.research(p.research_id, line_links.DRAFT)
                      if plan.get("questions") else ""))
    return out


_MARK = {"go": "◎", "maybe": "○", "judge": "△", "no": "×"}


def _reviews(db, sheet, since) -> list:
    """精査した商品の名前。リサーチ中でSKUがまだ無いものが多いので、あるときだけ添える。"""
    from app.models.amazon_research import AmazonResearchReview as R
    from app.services import plan_builder
    rows = (db.query(R).filter(R.reviewed_at >= since)
            .order_by(R.reviewed_at.desc()).all())
    out = [f"・{_MARK.get(x.verdict, '')}"
           + label(plan_builder.research_of(sheet, x.research_key)).replace("（SKUはまだ無し）", "")
           for x in rows[:10]]
    return out + ([f"　ほか{len(rows) - 10}件"] if len(rows) > 10 else [])


def enrich(db, text: str) -> str:
    """件数だけの行を、商品名とSKUの行に置き換える。引けなければ元の文のまま。"""
    if not any(w in text for w in ("出品原稿", "商品構成", "クロコ精査")):
        return text
    try:
        from app.api.routes.product_plans import _sheet
        since = datetime.now(timezone.utc) - timedelta(minutes=WINDOW_MIN)
        sheet = _sheet(db)
        out = []
        for line in text.split("\n"):
            head = line.lstrip()
            new = None
            if head.startswith("📝") and "出品原稿" in head:
                new = _drafts(db, sheet, since)
            elif head.startswith("🐊") and "商品構成" in head:
                new = _plans(db, sheet, since)
            out += [line] if new is None else new
            if head.startswith("🤖") and "クロコ精査" in head:
                out += _reviews(db, sheet, since)
        return "\n".join(out).strip()
    except Exception as e:
        log.warning("LINEに商品名を入れられませんでした: %s", e)
        return text
