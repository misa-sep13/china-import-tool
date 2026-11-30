"""マネーフォワード クラウド会計API（読み取り専用）。

アプリポータルで発行したAPIキー（mf_api_pro_...）を1時間有効のJWTに
交換して、会計のデータを読む。OAuthのコールバックは要らない。

  APIキー  →  POST https://api.biz.moneyforward.com/auth/exchange
           →  JWT（1時間・ES256）
           →  GET  https://api-accounting.moneyforward.com/api/v3/...

ここに書き込みの口は置かない。
APIキーの権限は発行者のクラウド会計の権限そのもので、いまはオーナー。
つまり仕訳の作成・更新・削除まで通ってしまう。事故で帳簿を書き換える
ことがないように、このモジュールは GET しか出さない。

対象事業者は office_code クエリで指定する（APIキー認証では必須）。
これだけは GET /accessible_offices で引けて、そこでは office_code が要らない。
"""
import time
import threading
from typing import Optional

import httpx

from app.core.config import settings

EXCHANGE_URL = "https://api.biz.moneyforward.com/auth/exchange"
API_BASE = "https://api-accounting.moneyforward.com/api/v3"

# JWTは1時間。期限ぎりぎりで使うと、呼んでいる最中に切れる。
# 55分で取り直す
_TOKEN_TTL = 55 * 60
_OFFICE_TTL = 6 * 60 * 60

_lock = threading.Lock()
_token_cache = {"jwt": None, "until": 0.0}
_office_cache = {"code": None, "until": 0.0}


class MFError(Exception):
    """MF側の都合で読めなかった。画面にそのまま出せる文にする。"""


def configured() -> bool:
    return bool((settings.MF_API_KEY or "").strip())


def _api_key() -> str:
    key = (settings.MF_API_KEY or "").strip()
    if not key:
        raise MFError("MF_API_KEY が設定されていません")
    return key


def _token() -> str:
    """JWTを取る。使い回して、切れる前に取り直す。

    交換エンドポイントにはレート制限があるので、毎回は呼ばない。
    """
    with _lock:
        now = time.time()
        if _token_cache["jwt"] and now < _token_cache["until"]:
            return _token_cache["jwt"]
        try:
            r = httpx.post(EXCHANGE_URL, timeout=20, headers={
                "Accept": "application/json",
                "Authorization": "Bearer " + _api_key(),
            })
        except Exception as e:
            raise MFError(f"マネーフォワードにつながりませんでした（{e}）")
        if r.status_code == 401:
            raise MFError("APIキーが無効です。アプリポータルで作り直してください")
        if r.status_code == 429:
            raise MFError("マネーフォワードの呼び出し制限に当たりました。少し待ってください")
        if r.status_code >= 400:
            raise MFError(f"APIキーの交換に失敗しました（{r.status_code}）")
        data = r.json()
        jwt = data.get("access_token")
        if not jwt:
            raise MFError("APIキーの交換でトークンが返りませんでした")
        ttl = int(data.get("expires_in") or 3600)
        _token_cache["jwt"] = jwt
        _token_cache["until"] = now + min(ttl - 300, _TOKEN_TTL)
        return jwt


def _get(path: str, params: Optional[dict] = None,
         with_office: bool = True) -> dict:
    """/api/v3 配下を読む。GET しか出さない。"""
    q = dict(params or {})
    if with_office:
        q.setdefault("office_code", office_code())
    # None は送らない。空文字で送ると弾かれる項目がある
    q = {k: v for k, v in q.items() if v is not None}
    try:
        r = httpx.get(f"{API_BASE}{path}", params=q, timeout=60, headers={
            "Accept": "application/json",
            "Authorization": "Bearer " + _token(),
        })
    except Exception as e:
        raise MFError(f"マネーフォワードにつながりませんでした（{e}）")
    if r.status_code == 401:
        # 期限切れを拾って1回だけ取り直す
        with _lock:
            _token_cache["jwt"] = None
            _token_cache["until"] = 0.0
        raise MFError("マネーフォワードの認証が切れました。もう一度試してください")
    if r.status_code == 403:
        raise MFError("この操作をする権限がAPIキーにありません")
    if r.status_code == 429:
        raise MFError("マネーフォワードの呼び出し制限に当たりました。少し待ってください")
    if r.status_code >= 400:
        msg = ""
        try:
            errs = (r.json() or {}).get("errors") or []
            msg = "／".join(str(e.get("message") or "") for e in errs)[:200]
        except Exception:
            pass
        raise MFError(f"マネーフォワードが{r.status_code}を返しました{('：' + msg) if msg else ''}")
    return r.json() or {}


# ---------- 事業者 ----------

def accessible_offices() -> list:
    """このAPIキーで見られる事業者。ここだけ office_code が要らない。"""
    data = _get("/accessible_offices", with_office=False)
    return data.get("accessible_offices") or []


def office_code() -> str:
    """対象事業者の事業者番号（XXXX-XXXX）。

    事業者は1つしかないので、一覧の先頭を使う。増えたらここで選ぶ。
    """
    now = time.time()
    if _office_cache["code"] and now < _office_cache["until"]:
        return _office_cache["code"]
    rows = accessible_offices()
    if not rows:
        raise MFError("このAPIキーで見られる事業者がありません")
    code = (rows[0].get("code") or "").strip()
    if not code:
        raise MFError("事業者番号が取れませんでした")
    _office_cache["code"] = code
    _office_cache["until"] = now + _OFFICE_TTL
    return code


def office() -> dict:
    """事業者情報と会計期間（7月〜翌6月）。"""
    return _get("/offices")


def term_settings() -> list:
    return _get("/term_settings").get("term_settings") or []


# ---------- 連携サービスと明細 ----------

def connected_accounts() -> list:
    """登録済みの連携サービス（楽天銀行・UPSIDER・三井住友など）。"""
    return _get("/connected_accounts").get("connected_accounts") or []


def transactions(start_date: str, end_date: str,
                 connected_account_id: Optional[str] = None,
                 connected_sub_account_id: Optional[str] = None,
                 side: Optional[str] = None,
                 per_page: int = 500, max_pages: int = 40) -> list:
    """連携サービスが集めた入出金明細を、期間でまとめて取る。

    start_date と end_date の差は366日まで（MFの決まり）。
    またがるときは呼ぶ側で年ごとに分ける。

    side は "INCOME"（入金）か "EXPENSE"（出金）。省くと両方。
    """
    out, page = [], 1
    while page <= max_pages:
        data = _get("/transactions", {
            "start_date": start_date, "end_date": end_date,
            "connected_account_id": connected_account_id,
            "connected_sub_account_id": connected_sub_account_id,
            "side": side, "page": page, "per_page": per_page,
            "order": "asc",
        })
        rows = data.get("transactions") or []
        out.extend(rows)
        total_pages = int(((data.get("metadata") or {})
                           .get("total_pages")) or 1)
        if page >= total_pages or not rows:
            break
        page += 1
    return out


# ---------- 帳簿 ----------

def transition_pl(fiscal_year: Optional[int] = None,
                  include_tax: bool = False) -> dict:
    """月次推移の損益計算書。ツールの損益表の答え合わせに使う。"""
    return _get("/reports/transition_pl", {
        "type": "monthly", "fiscal_year": fiscal_year,
        "include_tax": "true" if include_tax else "false",
    })


def trial_balance_pl(fiscal_year: Optional[int] = None,
                     start_date: Optional[str] = None,
                     end_date: Optional[str] = None,
                     include_tax: bool = False) -> dict:
    return _get("/reports/trial_balance_pl", {
        "fiscal_year": fiscal_year,
        "start_date": start_date, "end_date": end_date,
        "include_tax": "true" if include_tax else "false",
    })


def trial_balance_bs(fiscal_year: Optional[int] = None,
                     start_date: Optional[str] = None,
                     end_date: Optional[str] = None,
                     include_tax: bool = False) -> dict:
    return _get("/reports/trial_balance_bs", {
        "fiscal_year": fiscal_year,
        "start_date": start_date, "end_date": end_date,
        "include_tax": "true" if include_tax else "false",
    })


def accounts() -> list:
    return _get("/accounts").get("accounts") or []


def trade_partners() -> list:
    return _get("/trade_partners").get("trade_partners") or []


def find_account(name_contains: str) -> Optional[dict]:
    """名前の一部で連携サービスを1つ探す。

    「楽天銀行」のように画面に出ている名前で引く。IDは環境ごとに
    変わる長い文字列なので、コードに書かずに毎回引く。
    """
    want = (name_contains or "").strip()
    if not want:
        return None
    for a in connected_accounts():
        if want in (a.get("name") or ""):
            return a
    return None


def account_id_set(account: dict) -> set:
    """その連携サービスの明細かどうかを見分けるためのIDの集まり。

    明細は connected_account_id か connected_sub_account_id のどちらかに
    入ってくるので、親と口座の両方を集めておく。
    """
    ids = set()
    for key in ("id", "account_id", "sub_account_id"):
        v = (account or {}).get(key)
        if v:
            ids.add(v)
    for s in (account or {}).get("connected_sub_accounts") or []:
        for key in ("id", "account_id", "sub_account_id"):
            v = s.get(key)
            if v:
                ids.add(v)
    return ids


def belongs_to(tx: dict, ids: set) -> bool:
    return bool(ids and (tx.get("connected_account_id") in ids
                         or tx.get("connected_sub_account_id") in ids))
