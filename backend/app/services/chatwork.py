"""Chatworkへの送信。

画像作成指示書のWordを、外注さんのルームへそのまま送るために使う。
これまでは書き出したファイルを手でチャットに貼っていた。

トークンはそのアカウントとして書き込める権限そのものなので、
ブラウザには渡さずここで持つ（タオタロウのトークンと同じ扱い）。

仕様上の注意点:
  ・認証はヘッダー X-ChatWorkToken
  ・ファイルは multipart/form-data の file。1ファイル5MBまで
  ・レート制限は5分300回
  ・送ったメッセージは取り消せる（相手が読む前なら）が、
    通知は飛ぶ。押す前に画面で確認させる
"""
import os
from typing import Optional

import httpx

from app.core.config import settings

TIMEOUT = 60
MAX_FILE_BYTES = 5 * 1024 * 1024


class ChatworkError(Exception):
    """業務エラー。message はそのまま画面に出せる日本語。"""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.message = message
        self.status = status


def is_configured() -> bool:
    return bool(settings.CHATWORK_API_TOKEN)


def _headers() -> dict:
    if not is_configured():
        raise ChatworkError("Chatworkのトークンが未設定です（CHATWORK_API_TOKEN）")
    return {"X-ChatWorkToken": settings.CHATWORK_API_TOKEN,
            "Accept": "application/json"}


def _check(r: httpx.Response) -> dict:
    if r.status_code == 401:
        raise ChatworkError("Chatworkのトークンが通りませんでした", status=401)
    if r.status_code == 403:
        raise ChatworkError(
            "このトークンでは書き込めません（ルームの権限か、"
            "トークンの発行元アカウントをご確認ください）", status=403)
    if r.status_code == 429:
        raise ChatworkError("Chatworkの回数制限に当たりました。少し待ってください",
                            status=429)
    if r.status_code >= 300:
        detail = ""
        try:
            errs = r.json().get("errors") or []
            detail = "／".join(str(x) for x in errs)
        except Exception:
            detail = r.text[:200]
        raise ChatworkError(
            f"Chatworkがエラーを返しました（{r.status_code}）{detail}",
            status=r.status_code)
    try:
        return r.json()
    except Exception:
        return {}


# 実際に送るのはこの2つだけ。入っている部屋を全部並べると、
# 選ぶのが面倒なうえ送り先を間違える。名前の一部で見る（部屋名が
# 多少変わっても拾えるように）。増やしたいときはここに足すか、
# 環境変数 CHATWORK_ROOMS に部屋名かroom_idをカンマ区切りで入れる。
_ROOM_ALLOW = ("画像制作依頼", "北田しずく", "HAMU-ha")


def _allow_list() -> tuple:
    raw = os.environ.get("CHATWORK_ROOMS", "")
    items = tuple(x.strip() for x in raw.split(",") if x.strip())
    return items or _ROOM_ALLOW


def _wanted(room: dict, allow: tuple) -> bool:
    # マイチャットは常に出す。自分の控え・下書き置き場として使うので、
    # 部屋名（自分の名前）では拾えない。種別で判断する
    if room.get("type") == "my":
        return True
    name = str(room.get("name") or "")
    rid = str(room.get("room_id") or "")
    return any(a == rid or a in name for a in allow)


def list_rooms(all_rooms: bool = False) -> list:
    """送り先の一覧。既定では実際に使う部屋だけ返す。"""
    try:
        r = httpx.get(f"{settings.CHATWORK_API_BASE}/rooms",
                      headers=_headers(), timeout=TIMEOUT)
    except ChatworkError:
        raise
    except Exception as e:
        raise ChatworkError(f"Chatworkに繋がりませんでした（{type(e).__name__}）")
    rooms = _check(r) or []
    allow = _allow_list()
    out = []
    for x in rooms:
        # マイチャットは部屋名が自分の名前になっていて、一覧に並んでも
        # それと分からない。送り先として選べるように名前を付け替える
        is_my = x.get("type") == "my"
        out.append({
            "room_id": x.get("room_id"),
            "name": "マイチャット（自分用）" if is_my else x.get("name"),
            "type": x.get("type"),
            # マイチャットは自分しかいないので必ず書き込める。
            # roleが想定と違う値で返っても選べなくならないようにする
            "can_post": is_my or (x.get("role") in ("admin", "member")),
        })
    # マイチャットは最後に置く。ふだん送るのは相手のいる部屋のほう
    out.sort(key=lambda x: (x.get("type") == "my", str(x.get("name") or "")))
    if all_rooms:
        return out
    # 絞った結果が空なら、部屋名が変わったということ。黙って0件にすると
    # 送れなくなるので、そのときは全部返す
    picked = [x for x in out if _wanted(x, allow)]
    return picked or out


# 送るときに付ける種類。決め打ちにすると、動画を送ったときに
# Wordファイル扱いになって相手の画面で開けない
_TYPES = {
    "docx": ("application/vnd.openxmlformats-officedocument"
             ".wordprocessingml.document"),
    "pdf": "application/pdf",
    "mp4": "video/mp4", "mov": "video/quicktime", "m4v": "video/x-m4v",
    "avi": "video/x-msvideo", "wmv": "video/x-ms-wmv",
    "mkv": "video/x-matroska", "webm": "video/webm",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "xlsx": ("application/vnd.openxmlformats-officedocument"
             ".spreadsheetml.sheet"),
    "zip": "application/zip", "csv": "text/csv",
}


def content_type_of(filename: str) -> str:
    ext = str(filename or "").rsplit(".", 1)[-1].lower()
    return _TYPES.get(ext, "application/octet-stream")


def send_file(room_id: str, filename: str, content: bytes,
              message: str = "") -> dict:
    """ファイルを1つ送る。メッセージを付けると本文になる。"""
    if not room_id:
        raise ChatworkError("送り先のルームが選ばれていません")
    if not content:
        raise ChatworkError("送るファイルが空です")
    if len(content) > MAX_FILE_BYTES:
        raise ChatworkError(
            f"ファイルが大きすぎます（{len(content) // 1024}KB／上限5MB）")

    files = {"file": (filename, content, content_type_of(filename))}
    data = {"message": message} if message else None
    try:
        r = httpx.post(f"{settings.CHATWORK_API_BASE}/rooms/{room_id}/files",
                       headers=_headers(), files=files, data=data,
                       timeout=TIMEOUT)
    except ChatworkError:
        raise
    except Exception as e:
        raise ChatworkError(f"Chatworkに繋がりませんでした（{type(e).__name__}）")
    d = _check(r)
    return {"file_id": d.get("file_id"), "room_id": room_id}


def send_message(room_id: str, body: str) -> dict:
    if not body.strip():
        raise ChatworkError("送る本文が空です")
    try:
        r = httpx.post(f"{settings.CHATWORK_API_BASE}/rooms/{room_id}/messages",
                       headers=_headers(), data={"body": body}, timeout=TIMEOUT)
    except ChatworkError:
        raise
    except Exception as e:
        raise ChatworkError(f"Chatworkに繋がりませんでした（{type(e).__name__}）")
    d = _check(r)
    return {"message_id": d.get("message_id"), "room_id": room_id}


def default_room() -> Optional[str]:
    return settings.CHATWORK_DEFAULT_ROOM_ID or None


# ============================================================
# 状況確認シートの知らせ
# ============================================================
# シートに書き込んでも、相手が見に来るまで気づかれない。
# 書き込んだときだけチャットワークへ1行流して、見に行く合図にする。
# 送り先は「北田しずく(HAMU-ha)」。二人の部屋なので、どちらが
# 書いてももう一方に通知が飛ぶ。

_WORK_ROOM_HINTS = ("北田しずく", "HAMU-ha")
_work_room_cache: Optional[str] = None


def work_room() -> Optional[str]:
    """知らせを送る部屋。環境変数 CHATWORK_WORK_ROOM があればそれを使う。"""
    global _work_room_cache
    rid = os.environ.get("CHATWORK_WORK_ROOM", "").strip()
    if rid:
        return rid
    if _work_room_cache:
        return _work_room_cache
    try:
        for r in list_rooms(all_rooms=True):
            name = str(r.get("name") or "")
            if any(h in name for h in _WORK_ROOM_HINTS):
                _work_room_cache = str(r.get("room_id"))
                return _work_room_cache
    except Exception:
        return default_room()
    return default_room()


def my_room() -> Optional[str]:
    """自分のマイチャット。自分あての知らせはここが邪魔にならない。"""
    try:
        r = httpx.get(f"{settings.CHATWORK_API_BASE}/rooms",
                      headers=_headers(), timeout=TIMEOUT)
        for x in (_check(r) or []):
            if x.get("type") == "my":
                return str(x.get("room_id"))
    except Exception:
        pass
    return None


def alert_room() -> Optional[str]:
    """運用の知らせ（タオタロウの出荷待ちなど）を送る部屋。

    既定は状況確認シートの知らせと同じ部屋（北田しずくさん）。
    二人で見るので、どちらが先に気づいても動ける。
    別の部屋にしたいときは CHATWORK_ALERT_ROOM で変えられる。
    """
    rid = os.environ.get("CHATWORK_ALERT_ROOM", "").strip()
    if rid:
        return rid
    return work_room() or my_room() or default_room()


def work_sheet_url() -> str:
    """外注さんが開くシートのURL。"""
    url = os.environ.get("WORK_SHARE_URL", "").strip()
    if url:
        return url
    base = os.environ.get(
        "PUBLIC_SITE_URL",
        "https://misa-sep13.github.io/china-import-tool").rstrip("/")
    token = os.environ.get("KEEP_SHARE_TOKEN", "").strip()
    return f"{base}/work-public" + (f"?share={token}" if token else "")


# 送り主は「トークンの持ち主」になる。自分が送ったものは自分に通知が
# 来ないので、ゆなのトークンで送っていると、外注さんが書いた連絡に
# ゆなが気づけない。宛先（To）を付けると、送り主以外には確実に通知が飛ぶ。
#
# 両方に通知を飛ばしたいなら、ツール専用のチャットワークアカウントを
# 作ってそのトークンを使う（CHATWORK_API_TOKEN を差し替えるだけ）。
# そうすれば送り主が「ツール」になり、ゆなにも外注さんにも通知が行く。
_me_cache: Optional[int] = None
_members_cache: dict = {}


def _me_id() -> Optional[int]:
    global _me_cache
    if _me_cache is not None:
        return _me_cache
    try:
        r = httpx.get(f"{settings.CHATWORK_API_BASE}/me",
                      headers=_headers(), timeout=TIMEOUT)
        _me_cache = (_check(r) or {}).get("account_id")
    except Exception:
        _me_cache = None
    return _me_cache


def _to_tags(room_id: str) -> str:
    """その部屋の、自分以外の全員への宛先。"""
    try:
        if room_id not in _members_cache:
            r = httpx.get(
                f"{settings.CHATWORK_API_BASE}/rooms/{room_id}/members",
                headers=_headers(), timeout=TIMEOUT)
            _members_cache[room_id] = _check(r) or []
        me = _me_id()
        ids = [m.get("account_id") for m in _members_cache[room_id]
               if m.get("account_id") and m.get("account_id") != me]
        return "".join(f"[To:{i}]" for i in ids)
    except Exception:
        return ""


def _task_to_ids(room_id: str) -> list:
    """タスクを割り当てる相手。既定はトークンの持ち主ひとり。

    チャットワークのタスクは**宛先ひとりにつき1行**作られる。
    ここで部屋の全員を既定にしていたため、1件の仕事が二人ぶん
    並び、未完了が実際の倍に見えていた（2026-12-17 時点で18件の
    うち、ほとんどが同じ配送依頼の2行）。

    やるのは一人なので、既定はトークンの持ち主だけにする。
    別の人に持たせたいとき（外注さんへ渡すとき、トークンを
    ツール専用アカウントに差し替えたとき）は、環境変数
    CHATWORK_TASK_TO にチャットワークのアカウントIDを入れる。
    カンマ区切りで複数も指定できるが、そのぶん行は増える。
    """
    raw = os.environ.get("CHATWORK_TASK_TO", "")
    ids = [x.strip() for x in raw.split(",") if x.strip()]
    if ids:
        return ids
    me = _me_id()
    return [me] if me else []


def create_task(room_id: str, body: str, to_ids: Optional[list] = None,
                limit_at: Optional[int] = None) -> dict:
    """タスクを作る。

    メッセージと違い、自分あてのタスクは自分にも通知が出る。
    トークンが自分のアカウントのものだと、自分の発言は自分に
    通知されないため、気づいてほしい知らせはタスクにする。

    宛先を渡さなければ、やる人ひとりに割り当てる（_task_to_ids）。
    """
    ids = to_ids if to_ids else _task_to_ids(room_id)
    if not ids:
        raise ChatworkError("タスクの宛先が取れませんでした")
    data = {"body": body, "to_ids": ",".join(str(i) for i in ids)}
    if limit_at:
        data["limit"] = str(limit_at)
        data["limit_type"] = "date"
    try:
        r = httpx.post(f"{settings.CHATWORK_API_BASE}/rooms/{room_id}/tasks",
                       headers=_headers(), data=data, timeout=TIMEOUT)
    except ChatworkError:
        raise
    except Exception as e:
        raise ChatworkError(f"Chatworkに繋がりませんでした（{type(e).__name__}）")
    return _check(r) or {}


def notify_work(title: str, lines: list) -> None:
    """状況確認シートの動きを知らせる。

    送れなくても画面の操作は止めない（知らせはおまけで、
    書き込みそのものは保存できているため）。
    """
    if not is_configured():
        return
    try:
        room = work_room()
        if not room:
            return
        # 宛先を付けて、送り主以外に通知が飛ぶようにする
        to = _to_tags(room)
        body = "\n".join(([to] if to else [])
                         + [f"[info][title]{title}[/title]"]
                         + [str(x) for x in lines if str(x).strip()]
                         + [work_sheet_url(), "[/info]"])
        send_message(room, body)
    except Exception:
        pass
