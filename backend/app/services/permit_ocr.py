"""画像だけのPDF（EMSの国際郵便物課税通知書など）を、画像として読む。

輸入許可書はふつうPDFの中に文字が埋まっているので、正規表現で読める。
ところが郵便（EMS）で届くぶんの「国際郵便物課税通知書」は紙をスキャン
したものなので、中に文字が1つも無い。これまでは届くたびに人が見て
手で打ち込んでいた（2026年の9月〜12月で6件）。

そこで1ページ目を画像に起こしてClaudeに見てもらう。tesseractのような
普通のOCRは、Renderにバイナリを置けないうえ、日本語まじりの表から
「どの欄の数字か」までは取れない。欲しいのは欄の意味まで込みの読み方
なので、画像をそのまま見てもらうほうが確か。

読んだ値を信じきらない。メモに「画像から読んだ」と残し、画面から
直せるようにしてある（PATCH /import-permits/{id}/fields）。
"""
import base64
import io
import json
import os
import re

import httpx

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
# 5.6は既定の考える深さが medium。5は high だったので、
# 黙って上げ替えると読み落としが増えかねない。high を明示する
DEFAULT_MODEL = "claude-sonnet-5-6"
EFFORT = "high"

# 画像の長辺の目安。これ以上大きくしても読みは良くならず、送る量と
# Renderのメモリ（512MB）だけが増える
MAX_PX = 1500


def is_enabled() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _model() -> str:
    return (os.environ.get("PERMIT_OCR_MODEL")
            or os.environ.get("ANTHROPIC_MODEL") or DEFAULT_MODEL)


def page_image(pdf: bytes, page_no: int = 0) -> bytes:
    """PDFの1ページ目を画像（JPEG）にする。

    pypdfium2 は pdfplumber が中で使っているものなので、新しく入れる
    ものは無い。色は要らないので白黒にして軽くする。
    """
    import pypdfium2 as pdfium
    from PIL import Image  # noqa: F401  （pypdfium2 の to_pil が使う）

    doc = pdfium.PdfDocument(io.BytesIO(pdf))
    try:
        page = doc[page_no]
        long_side = max(page.get_width(), page.get_height()) or 1
        scale = max(0.5, min(4.0, MAX_PX / long_side))
        img = page.render(scale=scale, grayscale=True).to_pil().convert("L")
    finally:
        doc.close()
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80, optimize=True)
    return buf.getvalue()


# 様式が2通りある。郵便（EMS）で来るものと、通関業者から来るもの。
# どちらが来ても同じ形で返してもらう。
PROMPT = """この画像は、日本の輸入にかかる税金が書かれた書類です。次のどちらかです。

A) 国際郵便物課税通知書（税関様式C第5060号）… EMSなど郵便で届いたぶん
B) 輸入許可通知書・輸入申告控 … 通関業者が出すもの

次の形のJSONだけを出力してください。前置きや説明は書かないでください。

{
  "form": "postal" または "customs" または "unknown",
  "permit_date": "YYYY-MM-DD",
  "permit_no": "数字だけの文字列",
  "customs_duty": 整数,
  "consumption_tax": 整数,
  "local_consumption_tax": 整数,
  "total_tax": 整数,
  "unreadable": ["読めなかった項目名"]
}

読み方の決まり

- 日付：Aなら「法令適用日」。無ければ右上の Date。Bなら「輸入許可日」
  または「許可年月日」。和暦は西暦に直す（令和8年＝2026年）。
- 番号：Aなら「課税通知番号」。Bなら「申告番号」。空白は詰めて数字だけにする。
- 金額（A）：下のほうにある「納付すべき税額の合計」の表から取る。
  「関税」の行 → customs_duty、「消費税・地方消費税」の行 → consumption_tax、
  local_consumption_tax は 0。「税額合計 Duty&Tax Total」→ total_tax。
  上の段の税額欄（100円未満の端数が付いている数字）ではなく、
  実際に納める下の表の数字を使うこと。
- 金額（B）：「関税」「消費税」「地方消費税」「納税額合計」をそのまま入れる。
- 数字はカンマを外した整数にする。欄が空・FREE・ハイフンなら 0。
- 読めない項目は null にして、その名前を unreadable に入れる。
  推測やつじつま合わせで埋めないこと。"""


def _int(v) -> int:
    """数字らしきものを整数にする。読めなければ0。"""
    if v is None or v is True or v is False:
        return 0
    try:
        return int(round(float(str(v).replace(",", "").strip())))
    except (TypeError, ValueError):
        return 0


def _date(v) -> str:
    """YYYY-MM-DD だけ通す。それ以外は空にする（でたらめを入れない）。"""
    s = str(v or "").strip()
    return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else ""


def _json_block(text: str) -> dict:
    """返事からJSONを取り出す。前後に文がついていても拾う。"""
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", s)
    try:
        return json.loads(s)
    except ValueError:
        pass
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        raise RuntimeError(f"読み取り結果がJSONではありません: {s[:200]}")
    return json.loads(m.group(0))


async def read_permit(pdf: bytes) -> dict:
    """画像として読んだ結果を、許可書のレコードに入れられる形で返す。

    戻り値の fields はそのまま ImportPermit に入れられる。raw は
    AIが返したそのままで、何を読み違えたか後から見るためのもの。
    """
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY が未設定です。"
                           "Renderの環境変数に入れてください。")

    jpeg = page_image(pdf)
    payload = {
        "model": _model(),
        "output_config": {"effort": EFFORT},
        # 考えたぶんも枠を食う。1000だと数字を書き出す前に切れることがある
        "max_tokens": 3000,
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {
                "type": "base64", "media_type": "image/jpeg",
                "data": base64.b64encode(jpeg).decode()}},
            {"type": "text", "text": PROMPT},
        ]}],
    }
    async with httpx.AsyncClient(timeout=120) as client:
        res = await client.post(ANTHROPIC_URL, json=payload, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01",
            "content-type": "application/json"})
    if res.status_code != 200:
        raise RuntimeError(f"読み取りに失敗しました（{res.status_code}）: "
                           f"{res.text[:300]}")

    body = res.json()
    # 枠を使い切って切れたものを読めたことにしない。
    # 途中で切れたJSONを読むと、税額が0のまま通ってしまう
    if body.get("stop_reason") == "max_tokens":
        raise RuntimeError("読み取りが途中で終わりました。もう一度お試しください")
    text = "".join(b.get("text", "") for b in body.get("content", [])
                   if b.get("type") == "text")
    raw = _json_block(text)

    form = str(raw.get("form") or "unknown")
    duty = _int(raw.get("customs_duty"))
    ctax = _int(raw.get("consumption_tax"))
    ltax = _int(raw.get("local_consumption_tax"))
    total = _int(raw.get("total_tax")) or (duty + ctax + ltax)
    fields = {
        "permit_date": _date(raw.get("permit_date")),
        "permit_no": re.sub(r"\D", "", str(raw.get("permit_no") or "")),
        "customs_duty": duty,
        "consumption_tax": ctax,
        "local_consumption_tax": ltax,
        "total_tax": total,
    }
    # 郵便で来たものは便の種別を ems にしておく。あとで「どの便か」を
    # 突き合わせるときに、通関業者ぶんと混ざらない
    if form == "postal":
        fields["transport"] = "ems"
    return {"fields": fields, "form": form, "raw": raw,
            "unreadable": [str(x) for x in (raw.get("unreadable") or [])],
            "model": payload["model"], "image_bytes": len(jpeg)}


# メモに残す文。人が確かめる前提であることを書いておく
NOTE = "画像から自動で読みました。数字を確かめてください"
