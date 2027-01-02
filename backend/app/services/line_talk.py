"""LINEで話しかけられたことに答える。

・決まった形の言葉（状況・売価・やること）は、ここでその場で答える（AIは使わない）
・それ以外はクロコ（クラウドの定期タスク）を起こして渡す。料金は別にかからず、
  Claudeのプランの利用枠を使う
・返事は「応答メッセージ」で返すので、LINEの月の通数に数えられない
・ものを変えるとき（売価）は、必ず聞き返して「OK」を待つ。支払いと削除はしない
"""
import base64
import hashlib
import hmac
import logging
import re
import threading
import unicodedata
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.models.line_talk import LineTalk

logger = logging.getLogger("line_talk")

REPLY_URL = "https://api.line.me/v2/bot/message/reply"
FIRE_URL = "https://api.anthropic.com/v1/claude_code/routines/{}/fire"
PENDING_KEY = "line_talk_pending"   # OK待ちの売価変更
PENDING_MIN = 10                    # これを過ぎた「OK」では動かさない
RETRY_MIN = 15                      # クロコの返事が無いとき、次に起こすまで
MAX_TRIES = 3
MAX_KIDS = 10
_lock = threading.Lock()

HELP = ("こう送ると、すぐ答えます。\n"
        "・今日やること\n"
        "・a037 状況\n"
        "・a037 売価 1480（聞き返すので、OKと送ると変わります）\n\n"
        "ほかの文章は、クロコが読んで数分で返事します。")


def _now():
    return datetime.now(timezone.utc)


def _aware(t):
    return t if t is None or t.tzinfo else t.replace(tzinfo=timezone.utc)


# ── 受け取り ────────────────────────────────────────
def signature_ok(body: bytes, signature: str) -> bool:
    """本当にLINEから届いたものか。届いたままの本文で計算する。"""
    secret = (settings.LINE_CHANNEL_SECRET or "").strip()
    if not secret or not signature:
        return False
    want = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest())
    return hmac.compare_digest(want, signature.encode("utf-8", "replace"))


def check_webhook() -> list:
    """各アカウントのWebhookの設定と、LINEから試しに届けた結果。鍵は返さない。"""
    from app.services.secretary_line import _accounts
    base = "https://api.line.me/v2/bot/"
    out = []
    for n, token, _ in _accounts():
        if not token:
            continue
        h = {"Authorization": f"Bearer {token}"}
        row = {"no": n}
        try:
            who = httpx.get(base + "info", headers=h, timeout=10).json()
            row.update(name=who.get("displayName"), basic_id=who.get("basicId"),
                       chat_mode=who.get("chatMode"))
            r = httpx.get(base + "channel/webhook/endpoint", headers=h, timeout=10)
            d = r.json()
            row.update(url=d.get("endpoint"), active=d.get("active"))
            if d.get("endpoint"):
                # 返ってくる番号が401なら、入れた鍵が別のアカウントのもの
                t = httpx.post(base + "channel/webhook/test", headers=h, json={}, timeout=20).json()
                row.update(test_ok=t.get("success"), test_status=t.get("statusCode"),
                           test_reason=t.get("reason"))
        except Exception as e:
            row["error"] = type(e).__name__
        out.append(row)
    return out


def accepts(ev: dict) -> bool:
    """ゆなさん本人が、1対1の画面で送ったメッセージだけ受ける。"""
    src = ev.get("source") or {}
    return bool(ev.get("type") == "message" and src.get("type") == "user"
                and settings.LINE_TO and src.get("userId") == settings.LINE_TO.strip())


def handle(ev: dict) -> None:
    """1つの言葉に答える。webhook を待たせないよう、裏で呼ぶ。"""
    from app.core.database import SessionLocal
    db = SessionLocal()
    try:
        msg = ev.get("message") or {}
        text = (msg.get("text") or "").strip() if msg.get("type") == "text" else ""
        t = LineTalk(event_id=ev.get("webhookEventId") or msg.get("id"), text=text[:4000])
        db.add(t)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return                      # 同じものが2回届いた
        try:
            out = answer(db, t) if text else "文字だけ読めます。文章で送ってください。"
        except Exception as e:
            db.rollback()
            logger.exception("[line_talk] 答えられませんでした")
            out = f"うまく動きませんでした（{type(e).__name__}）。もう一度送ってみてください。"
        t.reply = out
        db.commit()
        _reply(ev.get("replyToken"), out)
    finally:
        db.close()


def _reply(token: str, text: str) -> None:
    from app.services import line_links, secretary_line
    body = line_links.external(text)[:secretary_line.LIMIT]
    try:
        r = httpx.post(REPLY_URL, timeout=20,
                       headers={"Authorization": f"Bearer {settings.LINE_CHANNEL_TOKEN}"},
                       json={"replyToken": token, "messages": [{"type": "text", "text": body}]})
        if r.status_code < 400:
            return
        logger.warning("[line_talk] 応答で返せません: %s", r.status_code)
    except Exception as e:
        # 届いているかもしれないので、二重に送らない
        logger.warning("[line_talk] 応答の結果が分かりません: %s", type(e).__name__)
        return
    try:                                # 時間切れなどで断られたら、ふつうの知らせで送る
        secretary_line.push(text)
    except Exception as e:
        logger.warning("[line_talk] 知らせでも送れません: %s", e)


# ── 言葉の見分け ────────────────────────────────────
_SKU = r"([a-z]{1,3}\d{1,4}(?:[_-][a-z0-9_-]+)?)"
_PRICE = re.compile(
    r"^" + _SKU + r"\s*(?:の|を)?\s*(?:売価|価格|値段)\s*(?:を|は|:)?\s*"
    r"[¥\\]?\s*(\d{1,3}(?:,\d{3})+|\d{2,6})\s*円?\s*(?:に|へ)?\s*"
    r"(?:して(?:ください|下さい|ね)?|変更(?:して(?:ください|下さい)?)?|変えて(?:ください|下さい)?|する)?[。!]*$", re.I)
_STATUS = re.compile(
    r"^" + _SKU + r"\s*(?:の|は|って)?\s*(?:状況|状態|どう|どうなってる|どうなった)?\s*(?:を?教えて)?[?。!]*$", re.I)
_TODO = re.compile(r"^(?:今日の?)?(?:やること|タスク|予定)(?:は|を?教えて)?[?。!]*$")
_OK = re.compile(r"^(?:ok|okです|おけ|おっけー?|オッケー|オーケー|はい|お願いします)[。!]*$", re.I)
_NO = re.compile(r"^(?:やめる|やめて|やめ|キャンセル|いいえ|ng|なし)[。!]*$", re.I)
_HELP = re.compile(r"^(?:使い方|ヘルプ|help|何ができる)[?。!]*$", re.I)


def answer(db, t: LineTalk) -> str:
    s = unicodedata.normalize("NFKC", t.text or "").strip()
    if _HELP.match(s):
        return HELP
    if _NO.match(s):
        return "やめました。何も変えていません。" if _pop(db) else to_croco(db, t)
    if _OK.match(s):
        p = _pop(db)
        if p and p["late"]:
            return f"{PENDING_MIN}分を過ぎたので、変えていません。もう一度、売価から送ってください。"
        return apply_price(db, p) if p else to_croco(db, t)
    if _TODO.match(s):
        return todo(db)
    m = _PRICE.match(s)
    if m:
        return propose_price(db, m.group(1), int(m.group(2).replace(",", "")))
    m = _STATUS.match(s)
    if m:
        out = status(db, m.group(1))
        if out:
            return out
    return to_croco(db, t)


def todo(db) -> str:
    from app.services import secretary_line
    text = secretary_line.build_message(db)
    return text.replace("おはようございます。", "", 1) if text else "今日やることはありません。"


# ── 商品 ──────────────────────────────────────────
def _products(db, code: str) -> list:
    """a037 なら a037 とその子（a037_1 など）。a037_1 なら1つだけ。"""
    from app.models.product import Product
    c = code.lower()
    rows = [p for p in db.query(Product).filter(Product.sku.ilike(c[:2] + "%"),
                                                Product.is_active == True)  # noqa: E712
            if (p.sku or "").lower() == c or (p.sku or "").lower().startswith(c + "_")]
    exact = [p for p in rows if p.sku.lower() == c]
    return exact or sorted(rows, key=lambda p: p.sku)


def _name(p) -> str:
    return (p.name or "商品名なし").strip()[:28]


def _yen(n) -> str:
    return f"{int(round(n)):,}円"


def status(db, code: str) -> str:
    """売価・在庫・売れた数。商品マスタに無ければ空（クロコに任せる）。"""
    from sqlalchemy import func
    from app.models.daily_sales import DailySales
    from app.services import line_links
    items = _products(db, code)
    if not items:
        return ""
    last = db.query(func.max(DailySales.day)).scalar()
    out = [f"📦 {_name(items[0])}（{code.lower()}）"]
    for p in items[:MAX_KIDS]:
        out.append(f"\n■ {p.sku}" + (f"　{p.color}" if p.color and len(items) > 1 else ""))
        out.append(f"売価 {_yen(p.selling_price)}" if p.selling_price else "売価はまだ入っていません")
        rows = ([] if not last else db.query(DailySales).filter(
            DailySales.sku == p.sku, DailySales.day > last - timedelta(days=30)).all())
        if not rows:
            out.append("売れた記録はまだありません")
            continue

        def sold(days):
            return sum(max(0, (r.units or 0) - (r.vine_units or 0))
                       for r in rows if r.day > last - timedelta(days=days))
        out.append(f"売れた数 7日で{sold(7)}個・30日で{sold(30)}個")
        stock = max((r for r in rows if r.sellable_end is not None),
                    key=lambda r: r.day, default=None)
        if stock:
            out.append(f"FBA在庫 {stock.sellable_end}個（{stock.day.month}/{stock.day.day}時点）")
    if len(items) > MAX_KIDS:
        out.append(f"\nほか{len(items) - MAX_KIDS}件")
    if last:
        out.append(f"\n売れた数は{last.month}/{last.day}までの分です（Vineは除く）")
    link = line_links.research_of_sku(db, items[0].sku)
    return "\n".join(out + ([link] if link else []))


# ── 売価 ──────────────────────────────────────────
def _live_offer(sku: str) -> dict:
    """Amazonにいま出ている売価と、セール価格が入っているか。"""
    from app.services.amazon_api import fetch_listing
    cur = fetch_listing(sku)
    if not cur.get("found"):
        return {"error": cur.get("error") or "Amazonにありません"}
    offers = ((cur.get("raw") or {}).get("attributes") or {}).get("purchasable_offer") or []

    def first(o, key):
        return (((o.get(key) or [{}])[0].get("schedule") or [{}])[0]).get("value_with_tax")
    o = next((x for x in offers if x.get("audience") in (None, "ALL")), {})
    return {"price": first(o, "our_price"),
            "sale": any(x.get("discounted_price") for x in offers)}


def _profit(p, price: int):
    from app.services.amazon_fees import fba_only_fee, unit_fees
    if not p.cost_jpy or fba_only_fee(p) is None:
        return None
    f = unit_fees(p, price)
    return price - p.cost_jpy - f["referral"] - f["fba"]


def propose_price(db, code: str, price: int) -> str:
    """変える前の聞き返し。ここでは何も変えない。"""
    from app.services.reconcile_watch import _set
    items = _products(db, code)
    if not items:
        return f"{code} は商品マスタに見つかりませんでした。何も変えていません。"
    if len(items) > MAX_KIDS:
        return f"{code} は{len(items)}種類あります。{items[0].sku} のように1つずつ送ってください。"
    rows = []
    for p in items:
        live = _live_offer(p.sku)
        if live.get("error"):
            return f"{p.sku} の今の売価を読めませんでした（{live['error'][:80]}）。何も変えていません。"
        if live["sale"]:
            return (f"{p.sku} にはセール価格が入っています。売価を変えるとセールが消えるおそれがあるので、"
                    "LINEからは変えません。セラーセントラルで変えてください。")
        if not live["price"]:
            return f"{p.sku} の今の売価がAmazonで分かりませんでした。何も変えていません。"
        rows.append((p, int(live["price"])))
    if len({old for _, old in rows}) > 1:
        return ("種類ごとに売価が違います。1つずつ送ってください。\n"
                + "\n".join(f"・{p.sku}　{_yen(old)}" for p, old in rows))
    if all(old == price for _, old in rows):
        return f"{code.lower()} は、もう{_yen(price)}です。"
    for p, old in rows:
        if not old * 0.5 <= price <= old * 2:
            return (f"{p.sku} は今{_yen(old)}です。{_yen(price)}は離れすぎているので止めました。"
                    "数字を確かめて、半額〜2倍の間で送ってください。")
    _set(db, PENDING_KEY, {"at": _now().isoformat(), "price": price,
                           "items": [[p.sku, old] for p, old in rows]})
    out = [f"💰 {_name(rows[0][0])}"]
    for p, old in rows:
        gain = _profit(p, price)
        out.append(f"・{p.sku}　{_yen(old)} → {_yen(price)}"
                   + (f"（1個の利益 約{_yen(gain)}・広告費は別）" if gain is not None else ""))
    return "\n".join(out) + f"\n\n変えるなら「OK」、やめるなら「やめる」と送ってください（{PENDING_MIN}分以内）。"


def _pop(db):
    """OK待ちを取り出して消す。2回続けてOKが来ても、1回しか動かさない。"""
    from app.services.reconcile_watch import _get, _set
    with _lock:
        db.expire_all()
        p = _get(db, PENDING_KEY)
        if not p:
            return None
        _set(db, PENDING_KEY, None)
    p["late"] = _now() - datetime.fromisoformat(p["at"]) > timedelta(minutes=PENDING_MIN)
    return p


def apply_price(db, pend: dict) -> str:
    from app.models.product import Product
    from app.services.amazon_api import patch_listing_price
    out, bad = [], False
    for sku, old in pend["items"]:
        r = patch_listing_price(sku, pend["price"])
        if r.get("ok"):
            p = db.query(Product).filter(Product.sku == sku).first()
            if p:
                p.selling_price = float(pend["price"])
                db.commit()
            out.append(f"✅ {sku}　{_yen(old)} → {_yen(pend['price'])}")
        else:
            bad = True
            why = r.get("error") or next((i.get("message") for i in r.get("issues") or []), "理由不明")
            out.append(f"⚠️ {sku} は変わっていません（{str(why)[:120]}）")
    return ("売価の変更をAmazonへ送りました。" + ("一部は止まりました。" if bad else "反映まで少しかかります。")
            + "\n" + "\n".join(out))


# ── クロコ ─────────────────────────────────────────
def croco_ready() -> bool:
    return bool((settings.CROCO_TALK_TRIGGER or "").strip() and (settings.CROCO_TALK_TOKEN or "").strip())


def fire() -> bool:
    """クロコを起こす。言葉は渡さず、クロコが take() で取りに来る。"""
    try:
        r = httpx.post(FIRE_URL.format(settings.CROCO_TALK_TRIGGER.strip()), timeout=20,
                       headers={"Authorization": f"Bearer {settings.CROCO_TALK_TOKEN.strip()}",
                                "anthropic-beta": "experimental-cc-routine-2026-04-01",
                                "anthropic-version": "2023-06-01"},
                       json={"text": "LINEの言葉が届いています"})
        if r.status_code < 300:
            return True
        logger.warning("[line_talk] クロコを起こせません: %s %s", r.status_code, r.text[:200])
    except Exception as e:
        logger.warning("[line_talk] クロコを起こせません: %s", type(e).__name__)
    return False


def to_croco(db, t: LineTalk) -> str:
    if not croco_ready():
        return "文章の指示は、まだ準備中です。\n\n" + HELP
    t.status, t.tries, t.fired_at = "waiting", 1, _now()
    db.commit()
    if fire():
        return "🐊 クロコに渡しました。数分で返事します。"
    return f"🐊 受け取りました。クロコが今すぐ動けないので、{RETRY_MIN}分ほどでもう一度起こします。"


def take(db) -> dict:
    """クロコが受け取る。同時に2つ起きても、同じ言葉を二重に渡さない。"""
    with _lock:
        rows = (db.query(LineTalk).filter(LineTalk.status == "waiting")
                .order_by(LineTalk.id).with_for_update().all())
        limit = _now() - timedelta(minutes=RETRY_MIN)
        rows = [r for r in rows if r.taken_at is None or _aware(r.taken_at) < limit]
        for r in rows:
            r.taken_at = _now()
        out = [{"id": r.id, "text": r.text} for r in rows]
        db.commit()
    ids = {r["id"] for r in out}
    past = db.query(LineTalk).order_by(LineTalk.id.desc()).limit(12).all()
    return {"items": out,
            "history": [{"yuna": p.text, "reply": (p.reply or "")[:600]}
                        for p in reversed(past) if p.id not in ids]}


def finish(db, talk_id: int, text: str, price: dict = None) -> dict:
    """クロコの返事をLINEへ。売価を変えたいという話なら、聞き返しを付ける。"""
    from app.services import secretary_line
    with _lock:
        t = db.query(LineTalk).filter(LineTalk.id == talk_id).with_for_update().first()
        if not t:
            return {"ok": False, "error": "見つかりません"}
        if t.status != "waiting":
            db.rollback()
            return {"ok": False, "error": "もう返事を送ってあります"}
        t.status, t.answered_at = "done", _now()
        db.commit()
    body = text.strip()
    try:
        if price:
            body += "\n\n" + propose_price(db, str(price["sku"]), int(price["yen"]))
        secretary_line.push("🐊 " + body)
    except Exception as e:
        db.rollback()
        t.status = "waiting"            # 送れていないので、次の回でもう一度
        db.commit()
        return {"ok": False, "error": f"LINEに送れませんでした（{e}）"}
    t.reply = body
    db.commit()
    return {"ok": True}


def tick(db) -> int:
    """返事が無いままの言葉があれば、もう一度クロコを起こす。だめなら知らせる。"""
    from app.services import secretary_line
    limit = _now() - timedelta(minutes=RETRY_MIN)
    late = [t for t in db.query(LineTalk).filter(LineTalk.status == "waiting").all()
            if _aware(t.fired_at) < limit and (t.taken_at is None or _aware(t.taken_at) < limit)]
    dead = [t for t in late if t.tries >= MAX_TRIES]
    for t in dead:
        t.status = "failed"
    again = [t for t in late if t.tries < MAX_TRIES]
    for t in again:
        t.tries, t.fired_at = t.tries + 1, _now()
    db.commit()
    if again:
        fire()
    if dead:
        secretary_line.push("🐊 クロコが返事できませんでした。もう一度送ってください。\n"
                            + "\n".join("・" + (t.text or "")[:60] for t in dead))
    return len(late)
