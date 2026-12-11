"""購入者からの問い合わせを「やること」に立てる。

Amazonは返信を24時間以内に求める。メールは1日何十通も来るので
埋もれる（実際、インボイスの質問に気づいたのは丸1日近くたってから）。

SP-APIのMessaging APIは注文に紐づく決まった用途しか送れず、問い合わせを
読む口も返信する口も無い。なので拡張機能がセラーセントラルの画面と同じ
口（/messaging/api/global/cases）を読んで、ここへ送ってくる。

読むだけ。返信はしない。
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

AREA = "resale"
SOURCE = "inbox"
# 期限は24時間後（＝たいてい明日）。その日に出しても遅いので、
# 立った日からやることに出す
LEAD_DAYS = 2


def _jst_today():
    return (datetime.now(timezone.utc) + timedelta(hours=9)).date()


def _due(ms) -> "datetime.date":
    """Amazonの返信期限（ミリ秒）を日付にする。無ければ今日。"""
    today = _jst_today()
    try:
        if ms:
            return (datetime.fromtimestamp(int(ms) / 1000, timezone.utc)
                    + timedelta(hours=9)).date()
    except Exception:
        pass
    return today


# 答えが1つに決まる質問は、返信の下書きまで出す。
# 文面は本人が決めたもの。変えるときはここを直す
TEMPLATES = [
    (("適格請求書", "インボイス", "登録番号", "適格請求"),
     "インボイス（適格請求書）について",
     "お問い合わせありがとうございます。\n"
     "\n"
     "申し訳ございませんが、当店は適格請求書発行事業者\n"
     "ではないため、登録番号を記載したインボイスの発行は\n"
     "できかねます。\n"
     "\n"
     "ご期待に沿えず申し訳ございませんが、\n"
     "何卒よろしくお願いいたします。"),
]


def _draft(body: str):
    """本文に当てはまる定型文があれば返す。無ければ None。"""
    t = (body or "")
    for words, name, text in TEMPLATES:
        if any(w in t for w in words):
            return name, text
    return None


def _title(c: dict) -> str:
    who = (c.get("buyer_name") or "購入者").strip()
    topic = (c.get("topic") or "問い合わせ").strip()
    return f"{who} からの{topic}に返信する"


def _checklist(c: dict) -> str:
    out = []
    body = (c.get("body") or "").strip()
    if body:
        out.append(body[:600])
    asin = c.get("asin") or ""
    if asin:
        out.append(f"ASIN: {asin}")
    sla = (c.get("sla") or "").strip()
    if sla:
        out.append(f"返信期限: {sla}")
    d = _draft(c.get("body") or "")
    if d:
        out.append(f"--- 返信の下書き（{d[0]}）そのまま貼れます ---")
        out.append(d[1])
    out.append("セラーセントラルで返信する")
    return "\n".join(out)


def apply_cases(db: Session, items: list) -> dict:
    """拡張機能が送ってきた「要返信」の一覧を、やることに映す。

    一覧に無くなったもの＝返信した（または向こうが閉じた）ので済みにする。
    """
    from app.models.secretary import SecretaryRun

    today = _jst_today()
    this_month = today.strftime("%Y-%m")

    runs = {r.source_key: r for r in db.query(SecretaryRun)
            .filter(SecretaryRun.source == SOURCE).all() if r.source_key}

    opened = updated = closed = 0
    seen = set()
    for c in (items or []):
        case_id = str(c.get("case_id") or "").strip()
        if not case_id:
            continue
        key = f"{SOURCE}:{case_id}"
        seen.add(key)
        title = _title(c)
        check = _checklist(c)
        due = _due(c.get("action_needed_at"))

        r = runs.get(key)
        if r is not None:
            if r.status != "open":
                # 済みにしたものは立て直さない（自分で閉じた判断を尊重する）
                continue
            if (r.title != title or r.checklist != check
                    or r.due_date != due or r.lead_days != LEAD_DAYS):
                r.title, r.checklist, r.due_date = title, check, due
                # 決まりを変えたときに、すでに立っているものにも効かせる
                r.lead_days = LEAD_DAYS
                updated += 1
            # 画面は「期限が属する月」で絞るので、終わるまで今月に置く
            r.period = this_month
            continue

        db.add(SecretaryRun(
            title=title, area=AREA, period=this_month, target_period=this_month,
            due_date=due, lead_days=LEAD_DAYS,
            status="open", source=SOURCE, source_key=key,
            ref_url="https://sellercentral.amazon.co.jp/messaging/inbox",
            checklist=check,
        ))
        opened += 1

    # 一覧から消えたもの＝返信済み
    for key, r in runs.items():
        if key in seen or r.status != "open":
            continue
        r.status = "done"
        r.done_at = datetime.now(timezone.utc).replace(tzinfo=None)
        r.done_note = "返信したので済みにしました"
        closed += 1

    db.commit()
    return {"opened": opened, "updated": updated, "closed": closed,
            "received": len(items or [])}
