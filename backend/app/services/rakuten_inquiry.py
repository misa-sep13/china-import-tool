"""楽天の問い合わせ（R-Messe）から、ヤマトへの請求に使う情報を読む。読むだけ。"""
import re
from datetime import datetime, timedelta, timezone

import httpx

from app.services.rakuten_rms import RMS_BASE, _auth_header

JST = timezone(timedelta(hours=9))
_API = f"{RMS_BASE}/1.0/inquirymng-api"

_ORDER = re.compile(r"\d{6}-\d{8}-\d{6,}")
_PATH = re.compile(r"[0-9A-Za-z/_.\-]{10,200}")
_LOST = re.compile(r"届(いて|か)(い|お|は)*(な|ま|ず|り)|届きません|未着|紛失|行方不明|不在票")
_DAMAGE = re.compile(r"破損|破れ|割れ|壊れ|こわれ|欠け|凹|へこ|つぶれ|潰れ|漏れ|折れ|不良|不具合|ひび|傷")
_REVIEW = re.compile(r"レビュー|れびゅ|プレゼント|特典")


class PhotoNotAllowed(Exception):
    """APIキーに、添付を読む許可が付いていない。"""


def guess(text: str):
    """破損か未着か。どちらとも言えなければ None。"""
    if _DAMAGE.search(text or ""):
        return "damage"
    if _LOST.search(text or ""):
        return "lost"
    return None


def _messages(inq: dict) -> list:
    out = [{"from": "user", "date": inq.get("regDate"), "text": inq.get("message") or "",
            "attachments": inq.get("attachments") or []}]
    for r in inq.get("replies") or []:
        out.append({"from": r.get("replyFrom") or "", "date": r.get("regDate"),
                    "text": r.get("message") or "", "attachments": r.get("attachments") or []})
    return out


def summarize(inq: dict) -> dict:
    ms = _messages(inq)
    mine = [m for m in ms if m["from"] != "merchant"]      # 店の返信の写真や言葉は使わない
    text = "\n".join(m["text"] for m in mine)
    photos, seen = [], set()
    for m in mine:
        for a in m["attachments"]:
            p = a.get("path") or ""
            if p and p not in seen:
                seen.add(p)
                photos.append({"path": p, "label": a.get("label") or ""})
    hit = _ORDER.search(text)
    return {
        "number": inq.get("inquiryNumber"),
        "order_number": inq.get("orderNumber") or (hit.group(0) if hit else ""),
        "user_name": inq.get("userName") or "",
        "category": inq.get("category") or "",
        "date": (inq.get("regDate") or "")[:16],
        "completed": bool(inq.get("isCompleted")),
        "message": (inq.get("message") or "")[:200],
        "guess": guess(text),
        "photos": photos,
        "review": bool(_REVIEW.search(text)),
        "messages": [{"from": m["from"], "date": (m["date"] or "")[:16], "text": m["text"]} for m in ms],
    }


async def fetch_list(secret: str, key: str, days: int) -> list:
    now = datetime.now(JST)
    start = (now - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00")
    end = now.strftime("%Y-%m-%dT%H:%M:%S")
    out, page = [], 1
    async with httpx.AsyncClient(timeout=30) as client:
        while page <= 10:
            r = await client.get(f"{_API}/inquiries", headers=_auth_header(secret, key), params={
                "fromDate": start, "toDate": end, "limit": 100, "page": page})
            r.raise_for_status()
            d = r.json()
            rows = d.get("list") or []
            out += rows
            if not rows or page >= (d.get("totalPageCount") or 1):
                break
            page += 1
    return out


async def fetch_one(secret: str, key: str, number: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{_API}/inquiry/{number}", headers=_auth_header(secret, key))
    if r.status_code == 404:
        return {}
    r.raise_for_status()
    return (r.json() or {}).get("result") or {}


async def fetch_photo(secret: str, key: str, path: str) -> bytes:
    if not _PATH.fullmatch(path) or ".." in path:
        raise ValueError("写真の場所が正しくありません")
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.get(f"{_API}/attachment", headers=_auth_header(secret, key),
                             params={"path": path})
    if r.status_code in (401, 403):
        raise PhotoNotAllowed()
    r.raise_for_status()
    return r.content
