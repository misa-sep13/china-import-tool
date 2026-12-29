"""チャットワークに届いた商品画像を取り込み、並びの案を作って、Amazonへ送る。

・どの商品か：ファイル名の頭がSKU（a025_歯ブラシホルダー_images.zip）
・どこに入れるか：a025_1〜 は全色共通の説明画像（番号順）。a025_a などの英字は
  メインや色ごとの画像だが、どの色かは商品ごとに違うので、画像を見て当てる
・SPEC（サイズ・素材）の画像は2枚目に置く（ゆなさんの指定 2026-12-24）。
  番号は商品ごとに違うので、これも画像を見て見つける
・白抜き（文字の無い商品だけの写真）はいちばん最後に置く（同上）
・a026_a-2.jpg のような直し版は、同じ名前の今の画像と差し替える
・Amazonへは画像だけを送る。まるごと送り直すと、出したあとに変えた売価や
  商品名が古い中身に戻ってしまう
"""
import base64
import io
import json
import logging
import os
import re
import secrets
import threading
import zipfile
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.amazon_listing import (AmazonListing, AmazonListingChild,
                                       AmazonListingImage)
from app.models.image_delivery import ImageDelivery, ImageDeliveryFile

logger = logging.getLogger("image_intake")

ROOM_NAME = "画像制作依頼"
# 画像外注さんとの個別チャット。直し版がこちらに届くことがある（a07）。名指しの取り込みだけで見る
DIRECT_NAME = "KANATA"
# これより前に届いたものは、もう手で登録してある（2026-12-24 0:00 日本時間）
START = 1798038000
MODEL = "claude-haiku-5-5"
MAX_FILES = 40
MAX_ONE = 15 * 1024 * 1024
_SKU = re.compile(r"^(a\d+)_", re.I)
_PIC = re.compile(r"\.(jpe?g|png)$", re.I)
_lock = threading.Lock()


def norm(sku: str) -> tuple:
    """a15 と a015 を同じ商品とみる。"""
    m = re.match(r"^([a-z]+)0*(\d+)", (sku or "").strip().lower())
    return (m.group(1), int(m.group(2))) if m else ("", 0)


def base_of(name: str) -> str:
    """a026_a-2.jpg → (a,26)_a。直し版と元の画像を結びつける。"""
    stem = _PIC.sub("", name.rsplit("/", 1)[-1]).lower()
    m = re.match(r"^([a-z]+\d+)_(?:\d{3,8}_)?(.+?)(-\d+)?$", stem)
    return f"{norm(m.group(1))}_{m.group(2)}" if m else stem


def mark_of(name: str) -> str:
    """a025_1.jpg → 1、a025_a.jpg → a。a07_1229_1.jpg のような日付は飛ばす。外れた名前は空。"""
    m = re.match(r"^[a-z]+\d+_(?:\d{3,8}_)?([a-z]|\d{1,2})(-\d+)?\.", name.lower())
    return m.group(1) if m else ""


def _is_fix(name: str) -> bool:
    return bool(re.match(r"^a\d+_[a-z0-9_]+-\d+\.(jpe?g|png)$", name, re.I))


# ---------------------------------------------------------------- 受け取る
def _get(path: str, **kw):
    from app.services import chatwork
    return chatwork._check(httpx.get(f"{settings.CHATWORK_API_BASE}{path}",
                                     headers=chatwork._headers(), timeout=60, **kw))


_DL = re.compile(r"\[download:(\d+)\](.+?)\s*\([\d.,]+\s*[KMG]?B\)\[/download\]", re.I)


def _files_in_messages(room: str) -> list:
    """最新100件のメッセージに付いたファイル。

    ファイルの一覧は100件までなので、やり取りの多い部屋では新しい物が漏れることがある。
    """
    return [{"file_id": i, "filename": n, "upload_time": m.get("send_time")}
            for m in _get(f"/rooms/{room}/messages", params={"force": 1}) or []
            for i, n in _DL.findall(m.get("body") or "")]


def _download(room: str, file_id) -> bytes:
    url = _get(f"/rooms/{room}/files/{file_id}",
               params={"create_download_url": 1}).get("download_url")
    r = httpx.get(url, timeout=120, follow_redirects=True)
    r.raise_for_status()
    return r.content


def unzip(blob: bytes) -> list:
    """[(名前, 中身)]。画像だけ。"""
    out = []
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for i in z.infolist():
            n = i.filename
            if not i.flag_bits & 0x800:     # Windowsで作ったzipの日本語名
                try:
                    n = n.encode("cp437").decode("cp932")
                except Exception:
                    pass
            n = n.replace("\\", "/")
            if ("__MACOSX" in n or n.rsplit("/", 1)[-1].startswith(".")
                    or not _PIC.search(n) or i.file_size > MAX_ONE):
                continue
            out.append((n.rsplit("/", 1)[-1], z.read(i)))
            if len(out) >= MAX_FILES:
                break
    return out


def find_listing(db: Session, sku: str):
    want = norm(sku)
    hit = [r for r in db.query(AmazonListing).order_by(AmazonListing.id.desc()).all()
           if norm(r.parent_sku) == want]
    return hit[0] if hit else None


def _kids(db: Session, lid: int) -> list:
    return [c for c in db.query(AmazonListingChild)
            .filter(AmazonListingChild.listing_id == lid)
            .order_by(AmazonListingChild.sort_order).all() if (c.sku or "").strip()]


def label(c) -> str:
    return " ".join(x for x in (c.axis1, c.axis2) if x) or c.sku


# ---------------------------------------------------------------- 見分ける
ASK = """Amazonで売る商品「{title}」の画像です。それぞれの前にファイル名を書きました。
色・サイズなどの種類：{kinds}

1枚ずつ、次のどれかに分けてください。
- main：検索結果に出すメイン画像。白い背景に商品が大きく写る（小さな説明が重なっていることもある）
- variation：種類を選ぶための画像、または種類の違いを並べて見せる画像
- plain：白い背景に商品だけで、文字の無い画像（mainがほかにあるとき）
- spec：寸法・素材などの仕様をまとめた画像（SPEC、サイズ表など）
- other：そのほかの説明画像

main と variation は、どの種類の画像かを kinds に書きます（上の種類の名前をそのまま。
複数の種類で同じ画像を使うなら全部）。見分けられなければ kinds は空にします。推測で書かないでください。

次の形のJSONだけを返してください。
[{{"file":"ファイル名","type":"main","kinds":["種類の名前"]}}]"""


def _small(blob: bytes, px: int = 640) -> str:
    from PIL import Image
    im = Image.open(io.BytesIO(blob)).convert("RGB")
    im.thumbnail((px, px))
    b = io.BytesIO()
    im.save(b, format="JPEG", quality=80)
    return base64.b64encode(b.getvalue()).decode()


def look(title: str, kinds: list, files: list) -> dict:
    """画像を見て {ファイル名: {type, kinds}}。読めなければ空（案は名前だけで作る）。"""
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        return {}
    try:
        body = []
        for n, b in files:
            body += [{"type": "text", "text": n},
                     {"type": "image", "source": {"type": "base64",
                      "media_type": "image/jpeg", "data": _small(b)}}]
        body.append({"type": "text", "text": ASK.format(
            title=title, kinds="、".join(kinds) or "1種類だけ")})
        r = httpx.post("https://api.anthropic.com/v1/messages", timeout=120, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01"}, json={
            "model": MODEL, "max_tokens": 6000,
            "messages": [{"role": "user", "content": body}]})
        r.raise_for_status()
        t = "".join(x.get("text", "") for x in r.json().get("content") or []
                    if x.get("type") == "text")
        names = {n for n, _ in files}
        out = {}
        for x in json.loads(t[t.index("["):t.rindex("]") + 1]):
            if x.get("file") in names:
                out[x["file"]] = {"type": str(x.get("type") or "other"),
                                  "kinds": [k for k in x.get("kinds") or [] if k in kinds]}
        return out
    except Exception as e:
        logger.warning(f"[image-intake] 画像を見分けられません: {e}")
        return {}


def make_plan(files: list, kids: list, seen: dict) -> dict:
    """並びの案。files は [(id, 名前)]、kids は [(id, 種類の名前)]。

    {common: [ファイルid…], main: {種類id: ファイルid}, variation: {…}, warn: […]}
    種類が1つの商品は、これまでの登録と同じく common だけで持つ（1枚目がメイン）。
    """
    def typ(n):
        return (seen.get(n) or {}).get("type") or ""

    def order(f):
        m = mark_of(f[1])
        return (0, int(m), f[1]) if m.isdigit() else (1, 0, f[1].lower())

    files = sorted(files, key=order)
    letters = [f for f in files if mark_of(f[1]).isalpha() and mark_of(f[1])]
    rest = [f for f in files if f not in letters]
    warn = []
    # 番号の画像を先に探す。英字の画像はメインか種類の画像なので最後の手段
    spec = next((f for f in rest if typ(f[1]) == "spec"), None)
    if spec is None:
        warn.append("サイズ・素材（SPEC）の画像を見分けられませんでした。2枚目を選んでください")
    mid = ([spec] if spec else []) + [f for f in rest if f is not spec]
    main, var = {}, {}

    if len(kids) <= 1:
        first = next((f for f in letters if typ(f[1]) == "main"),
                     letters[0] if letters else None)
        if first is None:
            first = next((f for f in mid if typ(f[1]) == "main"), None)
            mid = [f for f in mid if f is not first]
        if first is None:
            warn.append("メイン画像を見分けられませんでした。1枚目を選んでください")
        common = ([first] if first else []) + mid + [f for f in letters if f is not first]
        cap = 9
    else:
        by = {name: kid for kid, name in kids}
        for f in letters:
            got = seen.get(f[1]) or {}
            box = {"main": main, "variation": var}.get(got.get("type"))
            for k in got.get("kinds") or []:
                if box is not None and k in by:
                    box.setdefault(by[k], f[0])
        for kid, name in kids:
            if kid not in main:
                warn.append(f"「{name}」のメイン画像が決まっていません")
        used = set(main.values()) | set(var.values())
        left = [f for f in letters if f[0] not in used]
        if left:
            warn.append("使っていない画像があります：" + "、".join(f[1] for f in left))
        # 全色のメインが決まっているなら、番号つきのメイン風の画像は共通に混ぜない（a07）
        common = [f for f in mid if typ(f[1]) != "main"] if len(main) == len(kids) else mid
        cap = 7
    # 白抜きは最後。枚数が溢れたときは、その手前の説明画像から外す
    white = [f for f in common[1:] if f is not spec
             and (typ(f[1]) == "plain" or (f in letters and len(kids) <= 1))]
    common = [f for f in common if f not in white]
    if len(common) + len(white) > cap:
        warn.append(f"共通の画像が{cap}枚を超えたので、後ろの"
                    f"{len(common) + len(white) - cap}枚を外しました（Amazonは1商品9枚まで）")
        white = white[:cap - 1]
        common = common[:cap - len(white)]
    common += white
    return {"common": [f[0] for f in common],
            "main": {str(k): v for k, v in main.items()},
            "variation": {str(k): v for k, v in var.items()}, "warn": warn}


# ---------------------------------------------------------------- 取り込む
def _title(db: Session, row, fallback: str) -> str:
    return (row.research_title or row.title or "") if row else fallback


def take(db: Session, sku: str, name: str, file_ids: list, files: list,
         kind: str) -> ImageDelivery:
    """届いた画像を預かり、案を作る。"""
    from app.api.routes import amazon_listings as al
    row = find_listing(db, sku)
    d = ImageDelivery(file_ids=",".join(str(x) for x in file_ids), file_name=name,
                      sku=(row.parent_sku if row else sku), kind=kind,
                      listing_id=row.id if row else None,
                      status="proposed" if row else "nolisting", plan="{}")
    db.add(d)
    db.flush()
    keep = []
    for n, b in files:
        mime = "image/png" if n.lower().endswith(".png") else "image/jpeg"
        out, mime = al._shrink_for_amazon(b, mime)
        f = ImageDeliveryFile(delivery_id=d.id, name=n, mime=mime, size=len(out),
                              data=base64.b64encode(out).decode(),
                              token=secrets.token_urlsafe(24))
        db.add(f)
        db.flush()
        keep.append((f.id, n))
    if row and kind == "full":
        kids = _kids(db, row.id)
        seen = look(_title(db, row, name), [label(c) for c in kids], files)
        plan = make_plan(keep, [(c.id, label(c)) for c in kids], seen)
        if not seen:
            plan["warn"].insert(0, "画像を自動で見分けられませんでした。並びを確かめてください")
        d.plan = json.dumps(plan, ensure_ascii=False)
    db.commit()
    return d


def _notify(d: ImageDelivery, n: int, name: str, warn: list) -> None:
    from app.services import line_links, secretary_line
    if not secretary_line.is_configured():
        return
    head = f"{d.sku}　{name}"[:80]
    if d.status == "nolisting":
        t = (f"🖼 画像が届きましたが、入れ先がありません\n{head}\n{d.file_name}\n\n"
             "ツールに出品の記録が無い商品です。Amazonの画面で入れてください。")
    else:
        what = "直し版の画像" if d.kind == "fix" else "画像"
        t = (f"🖼 {what}が届きました\n{head}\n{n}枚"
             + "".join("\n⚠️ " + w for w in warn)
             + "\n\n▼並びを見て、Amazonに送る\n" + line_links.app(f"image-in?id={d.id}"))
    secretary_line.push(t)


def scan(db: Session) -> int:
    """新しく届いたものを取り込む。取り込んだ件数を返す。"""
    from app.services import box_image, chatwork
    if not chatwork.is_configured():
        return 0
    known = set()
    for (x,) in db.query(ImageDelivery.file_ids).all():
        known.update((x or "").split(","))
    n = 0
    for room in chatwork.list_rooms():
        if ROOM_NAME not in str(room.get("name") or ""):
            continue
        rid = str(room["room_id"])
        new = [f for f in _get(f"/rooms/{rid}/files") or []
               if int(f.get("upload_time") or 0) >= START
               and str(f.get("file_id")) not in known
               and _SKU.match(f.get("filename") or "")]
        jobs, fixes = [], {}
        for f in new:
            name = f["filename"]
            sku = _SKU.match(name).group(1)
            if name.lower().endswith(".zip"):
                jobs.append((sku, name, [f], "full"))
            elif _is_fix(name) or box_image.is_reply(db, f):
                fixes.setdefault(norm(sku), (sku, []))[1].append(f)
        jobs += [(sku, "、".join(f["filename"] for f in fs), fs, "fix")
                 for sku, fs in fixes.values()]
        for sku, name, fs, kind in jobs:
            ids = [f["file_id"] for f in fs]
            try:
                files = []
                for f in fs:
                    b = _download(rid, f["file_id"])
                    files += unzip(b) if kind == "full" else [(f["filename"], b)]
                if not files:
                    raise ValueError("画像が入っていません")
                if kind == "fix":
                    files = box_image.as_main(db, sku, files)
                d = take(db, sku, name, ids, files, kind)
                n += 1
                try:
                    if box_image.auto(db, d):
                        continue
                except Exception as e:      # 自動がだめなら、人に見てもらう
                    db.rollback()
                    logger.warning(f"[image-intake] 箱型を自動で送れません: {e}")
                row = db.get(AmazonListing, d.listing_id) if d.listing_id else None
                _notify(d, len(files), _title(db, row, ""),
                        json.loads(d.plan or "{}").get("warn") or [])
            except (zipfile.BadZipFile, ValueError) as e:
                # 何度やっても同じなので控えて、1度だけ知らせる
                db.rollback()
                db.add(ImageDelivery(file_ids=",".join(map(str, ids)), file_name=name,
                                     sku=sku, kind=kind, status="error", error=str(e)[:300]))
                db.commit()
                from app.services import secretary_line
                if secretary_line.is_configured():
                    secretary_line.push(f"⚠️ 届いた画像を開けませんでした\n{name}\n{str(e)[:100]}")
            except Exception as e:      # 通信の失敗など。次の回にもう一度
                db.rollback()
                logger.warning(f"[image-intake] {name} を取り込めません: {e}")
    return n


def pull(db: Session, sku: str) -> ImageDelivery:
    """START より前に届いて取り込まれなかったzipを、名指しで取り込む（a030）。

    送るのは人。ここでは案を作ってLINEで知らせるところまで。
    """
    from app.services import chatwork
    want = norm(sku)
    if not want[0]:
        raise ValueError("SKUが正しくありません")
    hits = []
    for room in chatwork.list_rooms(all_rooms=True):
        name = str(room.get("name") or "")
        if ROOM_NAME not in name and not (room.get("type") == "direct" and name == DIRECT_NAME):
            continue
        rid = str(room["room_id"])
        found = _get(f"/rooms/{rid}/files") or []
        if name == DIRECT_NAME:
            found += _files_in_messages(rid)
        for f in found:
            m = _SKU.match(f.get("filename") or "")
            if m and norm(m.group(1)) == want and f["filename"].lower().endswith(".zip"):
                hits.append((int(f.get("upload_time") or 0), rid, f))
    if not hits:
        raise ValueError("チャットワークの部屋に、この商品のzipが見つかりません")
    _, rid, f = max(hits, key=lambda h: h[0])
    fid = str(f["file_id"])
    for d in db.query(ImageDelivery).filter(ImageDelivery.file_ids.contains(fid)).all():
        if fid in (d.file_ids or "").split(",") and d.status != "error":
            raise ValueError(f"もう取り込んであります（{d.status}）")
    files = unzip(_download(rid, fid))
    if not files:
        raise ValueError("画像が入っていません")
    d = take(db, _SKU.match(f["filename"]).group(1), f["filename"], [fid], files, "full")
    if d.status == "nolisting":     # 名指しで取り込んだ本人が send_live で送る
        return d
    row = db.get(AmazonListing, d.listing_id) if d.listing_id else None
    _notify(d, len(files), _title(db, row, ""),
            json.loads(d.plan or "{}").get("warn") or [])
    return d


def reopen(db: Session, d: ImageDelivery, plan: dict) -> None:
    """済みにした画像を、もう一度並べ替えて送れるようにして、LINEで知らせる。"""
    files = [i for (i,) in db.query(ImageDeliveryFile.id)
             .filter(ImageDeliveryFile.delivery_id == d.id).all()]
    if d.status not in ("done", "proposed") or not d.listing_id or not files:
        raise ValueError("画像がもう残っていないので、開き直せません")
    d.status, d.error = "proposed", None
    d.plan = json.dumps({**plan, "warn": []}, ensure_ascii=False)
    db.commit()
    _notify(d, len(files), _title(db, db.get(AmazonListing, d.listing_id), ""), [])


def send_live(db: Session, d: ImageDelivery, slots: dict) -> dict:
    """ツールから出品していない商品（Excelで登録した a07 など）の画像を差し替える。

    記録が無いか、下書きのままのもの。ふつうの apply だと下書きに入るだけで送られない。

    slots は {子のSKU: [画像のid, …]}。先頭がメイン、残りがサブの1枚目から。
    Amazonは後から画像を取りに来るので、預かった画像はここでは消さない。
    """
    from app.api.routes import amazon_listings as al
    from app.services import amazon_api, ready_notice
    if (d.status not in ("nolisting", "proposed", "done")
            or (d.listing_id and ready_notice._listed(_kids(db, d.listing_id)))):
        raise ValueError("この画像は、ここからは送れません")
    base = al._public_base()
    if not base:
        raise ValueError("画像の公開URLが設定されていません")
    tok = {i: t for i, t in db.query(ImageDeliveryFile.id, ImageDeliveryFile.token)
           .filter(ImageDeliveryFile.delivery_id == d.id).all()}
    if not slots:
        raise ValueError("送り先がありません")
    for sku, ids in slots.items():
        if norm(sku) != norm(d.sku):
            raise ValueError(f"{sku} は別の商品です")
        if not 1 <= len(ids) <= 9 or len(set(ids)) != len(ids) or any(i not in tok for i in ids):
            raise ValueError(f"{sku} の並びが正しくありません")
    out = {}
    for sku, ids in slots.items():
        out[sku] = amazon_api.patch_listing_images(
            sku, {n: f"{base}/api/amazon-listings/public-image/in/{tok[i]}"
                  for n, i in enumerate(ids)}, clear=True)
    if all(x.get("ok") for x in out.values()):
        d.status = "done"
        db.commit()
    return out


# ---------------------------------------------------------------- 画面に出す
def view(db: Session, d: ImageDelivery) -> dict:
    row = db.get(AmazonListing, d.listing_id) if d.listing_id else None
    url = "/api/amazon-listings/public-image/"
    files = [{"id": i, "name": n, "url": f"{url}in/{t}"} for i, n, t in
             db.query(ImageDeliveryFile.id, ImageDeliveryFile.name, ImageDeliveryFile.token)
             .filter(ImageDeliveryFile.delivery_id == d.id)
             .order_by(ImageDeliveryFile.id).all()]
    from app.services import ready_notice
    kids = _kids(db, row.id) if row else []
    now = (db.query(AmazonListingImage.id, AmazonListingImage.file_name,
                    AmazonListingImage.public_token, AmazonListingImage.child_id,
                    AmazonListingImage.role)
           .filter(AmazonListingImage.listing_id == row.id).all()) if row else []
    names = {c.id: label(c) for c in kids}
    swaps = []
    if d.kind == "fix":
        for f in files:
            hit = [i for i in now if base_of(i.file_name or "") == base_of(f["name"])]
            swaps.append({**f, "old": [{
                "id": i.id, "url": url + i.public_token,
                "where": (names.get(i.child_id, "") + " " if i.child_id else "")
                + {"main": "メイン", "variation": "カラバリ"}.get(i.role or "", "説明画像")}
                for i in hit]})
    plan = json.loads(d.plan or "{}")
    if len(kids) <= 1 and plan.get("common"):
        # 決まりを変える前に作った案も、白抜きを最後に回して見せる
        nm = {f["id"]: f["name"] for f in files}
        c = plan["common"]
        plan["common"] = c[:1] + sorted(c[1:], key=lambda x: mark_of(nm.get(x, "")).isalpha())
    return {"id": d.id, "sku": d.sku, "name": _title(db, row, ""), "kind": d.kind,
            "status": d.status, "error": d.error or "", "file_name": d.file_name,
            "research_id": row.research_id if row else "",
            "files": files, "plan": plan, "swaps": swaps,
            "kids": [{"id": c.id, "name": label(c)} for c in kids],
            "now": len(now), "listed": ready_notice._listed(kids)}


# ---------------------------------------------------------------- 入れて送る
def apply(db: Session, d: ImageDelivery, plan: dict) -> dict:
    """登録に入れる。{"send": Amazonへ送るか}。だめなら ValueError。"""
    from app.services import ready_notice
    with _lock:
        db.refresh(d)
        if d.status != "proposed":
            raise ValueError("もう送ってあります" if d.status in ("done", "sending")
                             else "この画像は送れません")
        row = db.get(AmazonListing, d.listing_id)
        kids = _kids(db, row.id)
        files = {f.id: f for f in db.query(ImageDeliveryFile)
                 .filter(ImageDeliveryFile.delivery_id == d.id).all()}

        if d.kind == "fix":
            slots = 0
            for f in files.values():
                for im in db.query(AmazonListingImage).filter(
                        AmazonListingImage.listing_id == row.id).all():
                    if base_of(im.file_name or "") == base_of(f.name):
                        im.file_name, im.mime, im.size = f.name, f.mime, f.size
                        im.data, im.archived = f.data, False
                        # URLが同じだと、Amazonは前の画像のままにする
                        im.public_token = secrets.token_urlsafe(24)
                        im.created_at = datetime.now(timezone.utc)
                        slots += 1
            if not slots:
                raise ValueError("差し替える先が見つかりません。リサーチシートで入れてください")
        else:
            many = len(kids) > 1
            common = [int(x) for x in plan.get("common") or []]
            roles = [(r, int(k), int(v)) for r in ("main", "variation")
                     for k, v in (plan.get(r) or {}).items() if v] if many else []
            ids = {c.id for c in kids}
            if (any(x not in files for x in common) or len(set(common)) != len(common)
                    or any(k not in ids or v not in files for _, k, v in roles)):
                raise ValueError("並びの中身が正しくありません。開き直してください")
            if not common and not roles:
                raise ValueError("画像が1枚も選ばれていません")
            miss = [label(c) for c in kids
                    if ("main", c.id) not in {(r, k) for r, k, _ in roles}] if many else []
            if miss:
                raise ValueError("メイン画像が決まっていません：" + "、".join(miss))
            if len(common) > (7 if many else 9):
                raise ValueError(f"共通の画像は{7 if many else 9}枚までです")
            db.query(AmazonListingImage).filter(
                AmazonListingImage.listing_id == row.id).delete()
            for n, (fid, kid, role) in enumerate(
                    [(x, None, None) for x in common] + [(v, k, r) for r, k, v in roles]):
                f = files[fid]
                db.add(AmazonListingImage(
                    listing_id=row.id, child_id=kid, role=role, file_name=f.name,
                    mime=f.mime, size=f.size, data=f.data, sort_order=n,
                    public_token=secrets.token_urlsafe(24)))
        send = ready_notice._listed(kids)
        d.status = "sending" if send else "done"
        if not send:
            db.query(ImageDeliveryFile).filter(
                ImageDeliveryFile.delivery_id == d.id).delete()
        db.commit()
        return {"send": send}


def send_images(db: Session, row: AmazonListing, whole: bool = True) -> list:
    """Amazonへ画像だけを送る。だめだったものの理由を返す（空なら全部通った）。"""
    from app.api.routes import amazon_listings as al
    from app.services import amazon_api
    base = al._public_base()
    if not base:
        return ["画像の公開URLが設定されていません"]
    kids = _kids(db, row.id)
    jobs = [(c.sku, al.child_images(db, row, c)) for c in kids]
    if len(kids) > 1 and (row.parent_sku or "").strip():
        jobs.insert(0, (row.parent_sku.strip(), al.parent_images(db, row)))
    elif kids:
        # 色が1つでも、Amazonに親がある商品がある（a025）。親のメイン画像に指摘が
        # 残っていると、子を直しても検索に出ない
        parent = (amazon_api.fetch_listing(kids[0].sku).get("parent_sku") or "").strip()
        if parent and parent != kids[0].sku:
            jobs.insert(0, (parent, al.parent_images(db, row)))
    old = {i for (i,) in db.query(AmazonListingImage.id)
           .filter(AmazonListingImage.listing_id == row.id,
                   AmazonListingImage.archived.is_(True)).all()}
    why, now = [], datetime.now(timezone.utc)
    for sku, imgs in jobs:
        # 登録のあとに縮めた画像は送らない（粗い画像で上書きしてしまう）
        urls = {n: f"{base}/api/amazon-listings/public-image/{i.public_token}"
                for n, i in enumerate(imgs) if i.id not in old}
        if not urls:
            continue
        r = amazon_api.patch_listing_images(sku, urls, clear=whole and len(urls) == len(imgs))
        if not r.get("ok"):
            m = [i.get("message") for i in r.get("issues") or [] if i.get("severity") == "ERROR"]
            why.append(f"{sku}：{(m or [r.get('error') or '理由が返ってきません'])[0]}"[:200])
    if not why:
        for c in kids:                  # 「画像が入りました」の知らせを重ねて出さない
            c.submitted_at = now
        db.commit()
    return why


def main_ng(message: str) -> bool:
    """メイン画像に文字やロゴがある、というAmazonの指摘か。"""
    return "メイン画像" in (message or "") and "テキスト" in message


def _white(db: Session, row: AmazonListing) -> list:
    """[(今のメイン, 白抜き)]。色やサイズが複数なら、全部にそろっているときだけ。"""
    kids = _kids(db, row.id)
    if not kids:
        return []
    # もう替えてある。Amazonの指摘はしばらく残るので、もう一度押すと元に戻ってしまう
    if any('"white_done"' in (p or "") for (p,) in db.query(ImageDelivery.plan).filter(
            ImageDelivery.listing_id == row.id,
            ImageDelivery.status.in_(("done", "sending"))).all()):
        return []
    imgs = (db.query(AmazonListingImage)
            .filter(AmazonListingImage.listing_id == row.id)
            .order_by(AmazonListingImage.sort_order).all())
    if len(imgs) < 2 or any(i.archived for i in imgs):
        return []
    if len(kids) > 1:
        # 色ごとのメインと、カラバリ用（文字なし）を入れ替える
        by = {(i.child_id, i.role): i for i in imgs}
        pairs = [(by.get((c.id, "main")), by.get((c.id, "variation"))) for c in kids]
        ok = all(a and b and mark_of(b.file_name or "").isalpha()
                 and not _same(a, b) for a, b in pairs)
        return pairs if ok else []
    if any(i.child_id for i in imgs):
        return []
    # 英字の画像は、メインか白抜き（数字は説明画像）
    white = next((i for i in reversed(imgs[1:]) if mark_of(i.file_name or "").isalpha()), None)
    return [(imgs[0], white)] if white else []


def _same(a, b) -> bool:
    from app.api.routes import amazon_listings as al
    return al._same_image(a, b)


def fix_lines(db: Session, row: AmazonListing) -> list:
    from app.services import box_image, line_links
    now = box_image.state(db, row.parent_sku)
    ask = {"": ["", "▼箱型を頼む", line_links.app(f"image-box?l={row.id}")],
           "used": ["箱型でも断られています。", "", "▼白抜き（文字なし）を頼む",
                    line_links.app(f"image-box?l={row.id}")],
           "asked": ["箱型は頼んであります。届いたら自動で差し替えます。"],
           "white_asked": ["白抜きは頼んであります。届いたら自動で差し替えます。"],
           }.get(now, ["箱型も白抜きも使っています。セラーセントラルで指摘を確かめてください。"])
    d = (db.query(ImageDelivery).filter(ImageDelivery.listing_id == row.id)
         .order_by(ImageDelivery.id.desc()).first())
    if d and _white(db, row):
        return ["", "▼白抜きをメインにして送り直す", line_links.app(f"image-in?id={d.id}")] + ask
    return ask


def amazon_state(db: Session, row) -> dict:
    """送ったあと、Amazonでどうなっているか（画面に出す）。"""
    from app.services import amazon_api
    kids = _kids(db, row.id) if row else []
    if not kids:
        return {"found": False}
    got = [amazon_api.fetch_listing(c.sku) for c in kids]
    url = "/api/amazon-listings/public-image/"
    return {"found": all(g.get("found") for g in got),
            "images": min((g.get("image_count") or 0) for g in got),
            "searchable": all("DISCOVERABLE" in (g.get("status") or []) for g in got),
            "main_ng": any(main_ng(i.get("message")) for g in got for i in g.get("issues") or []),
            "white": [{"now": url + a.public_token, "to": url + b.public_token}
                      for a, b in _white(db, row)], "listing_id": row.id}


def white_main(db: Session, d: ImageDelivery) -> None:
    """白抜きをメインにする（今のメインと入れ替え）。送るのは run。"""
    with _lock:
        db.refresh(d)
        if d.status != "done":
            raise ValueError("いま送っているところです")
        row = db.get(AmazonListing, d.listing_id)
        pairs = _white(db, row)
        if not pairs:
            raise ValueError("白抜きの画像が見つかりません。リサーチシートで並べ替えてください")
        for old, white in pairs:
            if old.child_id:
                old.role, white.role = white.role, old.role
            else:
                old.sort_order, white.sort_order = white.sort_order, old.sort_order
        d.plan = json.dumps({**json.loads(d.plan or "{}"), "white_done": True},
                            ensure_ascii=False)
        d.status = "sending"
        db.commit()


def run(delivery_id: int) -> None:
    """裏で送る。画面を閉じても進む。"""
    from app.core.database import SessionLocal
    from app.services import auto_master, auto_submit
    db = SessionLocal()
    try:
        d = db.get(ImageDelivery, delivery_id)
        row = db.get(AmazonListing, d.listing_id)
        try:
            why = send_images(db, row, whole=d.kind == "full")
        except Exception as e:
            db.rollback()
            logger.exception("[image-intake] 送信で失敗")
            why = [f"{type(e).__name__}: {e}"[:200]]
        d = db.get(ImageDelivery, delivery_id)
        d.status, d.error = "done", "／".join(why)[:1000]
        db.query(ImageDeliveryFile).filter(
            ImageDeliveryFile.delivery_id == d.id).delete()
        db.commit()
        if why:
            auto_master._notify(db, row, "⚠️ 画像をAmazonに送れませんでした",
                                ["・" + x for x in why[:8]]
                                + ["画像はツールに入っています。下のリンクから送り直せます。"])
        else:
            auto_submit.wait_check(db, row.id, images=True)
    finally:
        db.close()
