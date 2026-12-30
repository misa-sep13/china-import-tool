"""毎朝のLINE。今日やることと、遅れているものを1通にまとめて送る。

何通も送らない。鳴りすぎると見なくなって、結局いつもの忘れ方に戻るため、
1日1通だけにしてある。やることが無い日は既定では送らない。

トークンはそのアカウントとして送れる権限そのものなので、ブラウザには
渡さずここで持つ（Chatworkと同じ扱い）。
"""
import logging
import threading
from datetime import date

import httpx

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.secretary import SecretaryNotify
from app.services import secretary as svc

logger = logging.getLogger("secretary_line")

PUSH_URL = "https://api.line.me/v2/bot/message/push"
TIMEOUT = 30
# LINEの1通の上限は5000字。超えると丸ごと弾かれるので手前で切る
MAX_CHARS = 4500
LIMIT = 5000


class LineError(Exception):
    """画面にそのまま出せる日本語のエラー。"""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.message = message
        self.status = status


def is_configured() -> bool:
    return bool(settings.LINE_CHANNEL_TOKEN and settings.LINE_TO)


def _accounts() -> list:
    """送る順の (番号, トークン, 送り先)。番号は設定名の末尾と同じ。1つ目がいつものアカウントで、残りは予備。

    毎回1つ目から試すので、月が変わって無料枠が戻れば、自動でいつものアカウントに戻る。
    """
    out = [(1, settings.LINE_CHANNEL_TOKEN, settings.LINE_TO)]
    for n in range(2, 6):
        token = (getattr(settings, f"LINE_CHANNEL_TOKEN_{n}", None) or "").strip()
        if token:
            out.append((n, token, (getattr(settings, f"LINE_TO_{n}", None) or "").strip()
                        or settings.LINE_TO))
    return out


def check_accounts() -> list:
    """各アカウントで送れる状態かを、知らせを送らずに確かめる。トークンは返さない。"""
    def get(path, token):
        try:
            r = httpx.get("https://api.line.me/v2/bot/" + path, timeout=10,
                          headers={"Authorization": f"Bearer {token}"})
            return r.status_code, (r.json() if r.status_code == 200 else {})
        except Exception as e:
            return type(e).__name__, {}

    out = []
    for n, token, target in _accounts():
        if not token:
            continue
        info, who = get("info", token)
        friend, _ = get(f"profile/{target}", token)
        _, quota = get("message/quota", token)
        _, used = get("message/quota/consumption", token)
        out.append({"no": n, "token_ok": info == 200, "name": who.get("displayName"),
                    "friend_ok": friend == 200, "status": [info, friend],
                    "limit": quota.get("value"), "used": used.get("totalUsage")})
    return out


def _post(token: str, target: str, body: str) -> None:
    try:
        r = httpx.post(
            PUSH_URL, timeout=TIMEOUT,
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"},
            json={"to": target, "messages": [{"type": "text", "text": body}]},
        )
    except Exception as e:
        raise LineError(f"LINEに繋がりませんでした（{type(e).__name__}）")

    if r.status_code == 401:
        raise LineError("LINEのトークンが通りませんでした", status=401)
    if r.status_code == 403:
        raise LineError("このトークンでは送れません（送り先がお友だちか確認してください）",
                        status=403)
    if r.status_code == 429:
        raise LineError("LINEの送信数の上限に達しました（無料枠を使い切っています）",
                        status=429)
    if r.status_code >= 400:
        detail = ""
        try:
            detail = r.json().get("message") or ""
        except Exception:
            detail = (r.text or "")[:120]
        raise LineError(f"LINEが受け付けませんでした（{r.status_code} {detail}）",
                        status=r.status_code)


def _send(body: str) -> int:
    """1つ目から順に試し、送れたアカウントの番号を返す。

    次へ移るのは、1つ目が上限（429）のときと、予備がLINEに断られたとき。
    つながらなかったときは届いている場合があるので、二重に送らないよう次へ移らない。
    """
    full = None
    for n, token, target in _accounts():
        try:
            _post(token, target, body)
            return n
        except LineError as e:
            if e.status == 429:
                full = full or e
            elif n == 1 or not e.status:
                raise
            logger.warning(f"[line] {n}つ目のアカウントで送れません: {e.message}")
    raise full


def push(text: str, key: str = None) -> dict:
    """1通送る。どのアカウントも上限なら、ためておいて送れるようになってから送る。

    key を付けた知らせは、ためるときに同じ key の古いものと入れ替える（毎朝の知らせなど）。
    """
    if not settings.LINE_CHANNEL_TOKEN:
        raise LineError("LINEのトークンが未設定です（LINE_CHANNEL_TOKEN）")
    if not settings.LINE_TO:
        raise LineError("LINEの送り先が未設定です（LINE_TO）")

    from app.services import line_links
    text = line_links.external(text)
    body = text if len(text) <= MAX_CHARS else text[:MAX_CHARS - 20] + "\n…（長いので省略）"
    try:
        return {"ok": True, "account": _send(body)}
    except LineError as e:
        if e.status != 429 or not _hold(body, key):
            raise
        return {"ok": True, "held": True}


# ── 上限で送れなかった知らせをためて、あとで送る ──────────────
HELD_KEY = "line_held"
HELD_TRY_KEY = "line_held_try"
HELD_MAX = 200
HELD_HEAD = "📮 LINEの上限で送れなかった知らせです\n\n"
HELD_SEP = "\n\n────────\n"
_held_lock = threading.Lock()


def _hold(body: str, key: str = None) -> bool:
    """ためられたら True。呼び出し元の保存と混ざらないよう、別の接続で書く。"""
    from app.core.database import SessionLocal
    from app.services.reconcile_watch import _get, _set
    db = None
    try:
        with _held_lock:
            db = SessionLocal()
            held = [h for h in _get(db, HELD_KEY, []) or [] if not (key and h.get("k") == key)]
            _set(db, HELD_KEY, (held + [{"t": body, "k": key}])[-HELD_MAX:])
        return True
    except Exception as e:
        logger.warning(f"[line] 知らせをためられませんでした: {e}")
        return False
    finally:
        if db:
            db.close()


def flush_held(db: Session, now=None) -> int:
    """ためた知らせを、なるべく少ない通数にまとめて送る。送れた件数を返す。

    夜中は鳴らさない。まだ上限のままなら、次は1時間後に試す。
    """
    from app.services.reconcile_watch import _get, _set
    now = now or svc.now_jst()
    if not is_configured() or not 8 <= now.hour < 23:
        return 0
    hour = now.strftime("%Y-%m-%d %H")
    sent = 0
    while True:
        with _held_lock:
            db.expire_all()
            held = _get(db, HELD_KEY, []) or []
            if not held or (not sent and _get(db, HELD_TRY_KEY) == hour):
                return sent
            body, n = HELD_HEAD + held[0]["t"], 1
            while n < len(held) and len(body) + len(HELD_SEP) + len(held[n]["t"]) <= MAX_CHARS:
                body += HELD_SEP + held[n]["t"]
                n += 1
            try:
                _send(body[:LIMIT])
            except LineError as e:
                logger.warning(f"[line] ためた知らせをまだ送れません: {e.message}")
                _set(db, HELD_TRY_KEY, hour)
                return sent
            _set(db, HELD_KEY, held[n:])
            sent += n


def _yen(n) -> str:
    return f"¥{int(round(n)):,}" if n is not None else ""


def build_message(db: Session, today: date = None, ahead_days: int = 0) -> str:
    """送る文面を組み立てる。無ければ空で返す。

    並びは画面と同じで、遅れているものが先。電話の画面で縦に読むので、
    1件1行を崩さない。
    """
    today = today or svc.today_jst()
    svc.ensure_runs(db, today)

    from app.models.secretary import SecretaryRun
    rows = (db.query(SecretaryRun)
            .filter(SecretaryRun.status == "open")
            .order_by(SecretaryRun.due_date.asc(), SecretaryRun.id.asc())
            .all())
    limit = today.toordinal() + max(0, ahead_days)
    rows = [r for r in rows if svc.visible_from(r).toordinal() <= limit]
    # OK待ち・開始待ち。やることが無い日でも、これが残っていれば知らせる
    # （LINEで一度流れたきり、画面のどこにあるか分からなくなるため）
    pending = svc.pending_decisions(db)
    if not rows and not pending:
        return ""

    late = [r for r in rows if r.due_date < today]
    rest = [r for r in rows if r.due_date >= today]

    def line(r):
        head = f"・{r.title}"
        bits = []
        if r.target_period:
            bits.append(f"{int(r.target_period[5:7])}月分")
        if r.amount is not None:
            bits.append(_yen(r.amount))
        gap = (r.due_date - today).days
        if gap < 0:
            bits.append(f"{-gap}日 過ぎています")
        elif gap == 0:
            bits.append("今日まで")
        elif gap == 1:
            bits.append("明日まで")
        else:
            bits.append(f"あと{gap}日")
        return head + "（" + "・".join(bits) + "）"

    out = [f"おはようございます。{today.month}月{today.day}日のやることです。", ""]
    if late:
        out.append(f"■ 期限を過ぎています（{len(late)}件）")
        out += [line(r) for r in late]
        out.append("")
    if rest:
        out.append(f"■ これから（{len(rest)}件）")
        out += [line(r) for r in rest]
        out.append("")
    if pending:
        out.append("■ 判断を待っています")
        for p in pending:
            out.append(f"・{p['label']} {p['count']}件")
            out.append(f"　{p['url']}")
        out.append("")
    out.append("▼ やること")
    out.append(svc.app_link("/secretary"))
    return "\n".join(out).strip()


def get_or_create_settings(db: Session) -> SecretaryNotify:
    row = db.query(SecretaryNotify).filter(SecretaryNotify.id == 1).first()
    if not row:
        row = SecretaryNotify(id=1)
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def send_now(db: Session, force: bool = False) -> dict:
    """今の内容で1通送る。force なら、やることが無くても送る（試し送り用）。"""
    conf = get_or_create_settings(db)
    text = build_message(db, ahead_days=conf.ahead_days or 0)
    if not text:
        if not force:
            return {"sent": False, "reason": "やることがありません"}
        text = "おはようございます。今日やることはありません。"

    push(text)
    now = svc.now_jst()
    conf.last_sent_on = now.date().isoformat()
    conf.last_sent_at = now
    conf.last_error = None
    db.commit()
    return {"sent": True, "text": text}


def daily_tick(db: Session) -> dict:
    """スケジューラから1分ごとに呼ばれる。送る時刻になっていれば1通だけ送る。

    送ったかどうかは日本時間の日付で覚えるので、再起動しても二度送らない。
    """
    conf = get_or_create_settings(db)
    if not conf.enabled:
        return {"skipped": "止めています"}
    # 画面を一度も開いていなくても動くように、ここでも初期登録を見る。
    # スケジューラは人の操作を待たずに走るため
    svc.seed_if_empty(db)
    from app.services import secretary_mail as _sm
    _sm.seed_senders_if_empty(db)
    if not is_configured():
        return {"skipped": "LINEが未設定です"}

    now = svc.now_jst()
    if now.hour < (conf.hour or 7):
        return {"skipped": "まだ時刻前です"}
    if conf.last_sent_on == now.date().isoformat():
        return {"skipped": "今日はもう送りました"}

    # 先に請求メールを見る。届いた請求をその朝の知らせに間に合わせるため
    fetched = None
    if conf.fetch_mail:
        try:
            from app.services import secretary_mail
            fetched = secretary_mail.fetch(db, days=45)
        except Exception as e:
            # メールが取れなくても知らせは出す。取れなかったことは控えに残す
            logger.warning(f"[secretary] 請求メールの取り込みでエラー: {e}")
            conf.last_error = f"請求メール: {e}"[:300]
            db.commit()

    text = build_message(db, today=now.date(), ahead_days=conf.ahead_days or 0)
    if not text and not conf.send_when_empty:
        # 何も無い日は送らないが、今日はもう見たことにしておく
        conf.last_sent_on = now.date().isoformat()
        db.commit()
        return {"skipped": "やることがありません"}
    if not text:
        text = "おはようございます。今日やることはありません。"

    try:
        push(text, key="daily")
    except LineError as e:
        conf.last_error = e.message[:300]
        db.commit()
        return {"error": e.message}

    conf.last_sent_on = now.date().isoformat()
    conf.last_sent_at = now
    conf.last_error = None
    db.commit()
    return {"sent": True, "fetched": (fetched or {}).get("added", 0),
            "chars": len(text)}
