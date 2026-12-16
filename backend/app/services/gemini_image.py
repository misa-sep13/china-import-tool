"""Geminiで画像を作る。

A+やサムネの画像づくりに使う。文字は画像モデルに描かせず、
ここでは「写真・イラストだけ」を作らせて、文字はあとから
本物のフォントで載せる（そうしないと書体が毎回変わり、
日本語が崩れて「AIっぽい」仕上がりになる）。
"""
import base64
import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from app.core.config import settings

log = logging.getLogger("gemini_image")

BASE = "https://generativelanguage.googleapis.com/v1beta"


def _key() -> str:
    k = settings.GEMINI_API_KEY
    if not k:
        raise RuntimeError("GEMINI_API_KEY が入っていません")
    return k


def _post(path: str, body: dict, timeout: int = 180) -> dict:
    url = f"{BASE}{path}"
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json",
                 "x-goog-api-key": _key()})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return {"ok": True, "data": json.loads(res.read())}
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode()[:800]
        except Exception:
            pass
        return {"ok": False, "status": e.code, "error": detail}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}


def list_models() -> dict:
    """使えるモデルの一覧。画像を作れるものを選ぶのに使う。"""
    req = urllib.request.Request(f"{BASE}/models",
                                 headers={"x-goog-api-key": _key()})
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            d = json.loads(res.read())
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "error": e.read().decode()[:500]}
    return {"ok": True, "models": [
        {"name": m.get("name"),
         "display": m.get("displayName"),
         "methods": m.get("supportedGenerationMethods")}
        for m in (d.get("models") or [])]}


def generate(prompt: str, images: list = None,
             model: str = "gemini-3-pro-image-preview",
             aspect_ratio: str = None) -> dict:
    """画像を1枚作る。images は参考写真の (bytes, mime) の並び。

    戻り値の data は PNG/JPEG のバイト列。
    """
    parts = [{"text": prompt}]
    for raw, mime in (images or []):
        parts.append({"inline_data": {
            "mime_type": mime,
            "data": base64.b64encode(raw).decode(),
        }})
    body = {"contents": [{"parts": parts}]}
    if aspect_ratio:
        body["generationConfig"] = {
            "imageConfig": {"aspectRatio": aspect_ratio}}

    out = _post(f"/models/{model}:generateContent", body)
    if not out.get("ok"):
        return out
    cands = (out["data"].get("candidates") or [])
    for c in cands:
        for p in ((c.get("content") or {}).get("parts") or []):
            inline = p.get("inlineData") or p.get("inline_data")
            if inline and inline.get("data"):
                return {"ok": True,
                        "mime": inline.get("mimeType") or inline.get("mime_type"),
                        "bytes": base64.b64decode(inline["data"])}
    # 画像が返らなかったときは、理由（安全フィルタなど）をそのまま返す
    return {"ok": False, "error": "画像が返りませんでした",
            "detail": json.dumps(out["data"], ensure_ascii=False)[:800]}
