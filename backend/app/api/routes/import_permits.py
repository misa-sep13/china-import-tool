"""輸入許可書の保管。

通関業者から届く許可書をメールから拾ってツールへ入れ、
税理士へ渡すときにまとめて書き出せるようにする。

原本のPDFをそのまま持つ。読み取った金額は一覧で見分けるためのもので、
原価の按分は今までどおり仕入管理側で行う（数字を二重に持たない）。
"""
import io
import zipfile
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session, defer

from app.core.database import get_db
from app.models.import_permit import ImportPermit
from app.services import google_drive, permit_mail, permit_ocr

router = APIRouter(prefix="/import-permits", tags=["import_permits"])

# 棚に入れる書類の種別。税理士へ月ごとにまとめて渡すので、同じ棚で種別だけ分ける。
#   permit  … 輸入許可書（メールから自動で拾う）
#   invoice … タオタロウの請求書（APIから拾う）
#   rms     … 楽天RMSの店舗別内訳書（手で入れる）
#   yamato  … ヤマト運輸の送料請求書（手で入れる）
#   other   … その他
DOC_KINDS = {
    "permit": "輸入許可書",
    "invoice": "請求書",
    "rms": "RMS店舗別内訳書",
    "yamato": "ヤマト請求書",
    "wholesale": "卸請求書",
    # 税理士から四半期ごとに届く試算表・損益計算書・決算書。
    # Downloadsに置いたままだと決算のときに探すことになるので、
    # 他の書類と同じ棚に月ごとで並べる
    "tax": "税理士の資料",
    "other": "その他書類",
}
# 手で入れる種別。PDFを許可書として読まず、指定の月に置く
MANUAL_KINDS = ("rms", "yamato", "wholesale", "tax", "other")

_MEDIA = {
    "pdf": "application/pdf", "csv": "text/csv; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xls": "application/vnd.ms-excel", "png": "image/png",
    "jpg": "image/jpeg", "jpeg": "image/jpeg",
}


def _media_type(filename: str) -> str:
    ext = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else "pdf"
    return _MEDIA.get(ext, "application/octet-stream")


def _brief(p: ImportPermit) -> dict:
    return {
        "id": p.id,
        "kind": p.kind or "permit",
        "permit_no": p.permit_no,
        "permit_date": p.permit_date,
        "permit_cny": p.permit_cny,
        "exchange_rate": p.exchange_rate,
        "total_tax": p.total_tax,
        "customs_duty": p.customs_duty,
        "consumption_tax": p.consumption_tax,
        "local_consumption_tax": p.local_consumption_tax,
        "filename": p.filename,
        "size_bytes": p.size_bytes,
        "source": p.source,
        "mail_subject": p.mail_subject,
        "mail_from": p.mail_from,
        "mail_date": p.mail_date,
        "drive_url": p.drive_url,
        "note": p.note,
        # 便を見分けるための値（仕入管理で、どの許可書がどの便かを選ぶときに出す）
        "cargo_weight": p.cargo_weight,
        "package_count": p.package_count,
        "transport": p.transport,
        "arrival_date": p.arrival_date,
        "created_at": p.created_at,
    }


def _read_out(read) -> dict:
    """画像から読んだ結果の、画面へ返すぶん。

    AIが返した生の中身まで返すと画面が重くなるので、何を読んだか・
    何を読めなかったかだけにする。
    """
    if not read:
        return None
    if read.get("error"):
        return {"ok": False, "error": read["error"]}
    return {"ok": True, "form": read.get("form"),
            "unreadable": read.get("unreadable") or [],
            "fields": read.get("fields") or {}}


def _sort_date(p: ImportPermit) -> str:
    """並べ替えと絞り込みに使う日付。

    許可年月日が読めなかったPDFはメールの日付で代える。どちらも無ければ
    末尾に置く（消えてしまうより、日付なしとして見えているほうがよい）。
    """
    return p.permit_date or p.mail_date or ""


def _dedupe(rows: list) -> list:
    """申告番号が同じものは1つにする。

    同じ許可書が2通のメール（送付と再送）で届くことがあり、そのまま貯めると
    税理士へ渡すZIPに同じPDFが2つ入る。古いほう（先に取り込んだもの）を残す。
    番号を読めなかったものは、別物として全部残す（消すより多いほうが安全）。
    """
    seen, out = set(), []
    for p in sorted(rows, key=lambda x: x.id):
        no = (p.permit_no or "").strip()
        key = ((p.kind or "permit"), no)
        if no and key in seen:
            continue
        if no:
            seen.add(key)
        out.append(p)
    return out


def _rows(db: Session):
    """一覧用。PDF本体は読まない。

    毎回すべてのPDFを引くと通信量がすぐ上限に当たる（Supabaseの無料枠で
    実際に超過したことがある）。本体は開くときだけ読む。
    """
    return db.query(ImportPermit).options(defer(ImportPermit.pdf)).all()


@router.get("/")
def list_permits(year: Optional[int] = None, month: Optional[int] = None,
                 kind: Optional[str] = None, db: Session = Depends(get_db)):
    rows = _rows(db)
    rows = [p for p in rows if _matches(p, year, month)
            and (not kind or (p.kind or "permit") == kind)]
    keep = {p.id for p in _dedupe(rows)}
    rows.sort(key=lambda p: (_sort_date(p) or "0000", p.id), reverse=True)
    return {
        "items": [dict(_brief(p), duplicate=p.id not in keep) for p in rows],
        # 合計は重複を除いた数字。二重に足すと税額が合わなくなる
        "total_tax": sum(int(p.total_tax or 0) for p in _dedupe(rows)
                         if (p.kind or "permit") == "permit"),
        "duplicates": len(rows) - len(keep),
        "counts": {k: sum(1 for p in rows if (p.kind or "permit") == k) for k in DOC_KINDS},
        "drive_ready": google_drive.is_configured(),
    }


def _matches(p: ImportPermit, year, month) -> bool:
    d = _sort_date(p)
    if year and not d.startswith(f"{year:04d}"):
        return False
    if month and d[5:7] != f"{month:02d}":
        return False
    return True


@router.get("/folders")
def folders():
    """メールのフォルダ一覧。振り分けている場合に選んでもらう。"""
    try:
        return {"items": permit_mail.list_folders()}
    except permit_mail.PermitMailError as e:
        raise HTTPException(status_code=502, detail=str(e))


class FetchIn(BaseModel):
    days: int = 60
    to_drive: bool = False
    # 空なら受信トレイ、"*" ならごみ箱などを除く全フォルダ
    folder: str = ""


@router.post("/fetch-mail")
def fetch_mail(data: FetchIn, db: Session = Depends(get_db)):
    """卸発注のメールを見て、輸入許可書のPDFを取り込む。

    同じ添付を二度入れないよう、メールのMessage-IDと添付名で見分ける。
    何度押しても増えないので、迷ったら押してよい。
    """
    stats = {}
    try:
        found = permit_mail.scan(days=data.days, folder=data.folder, stats=stats)
    except permit_mail.PermitMailError as e:
        raise HTTPException(status_code=502, detail=str(e))

    known = {(p.mail_message_id, p.filename)
             for p in db.query(ImportPermit.mail_message_id,
                               ImportPermit.filename).all()}
    # 同じ許可書が別のメールで再送されることがある。添付が違っても
    # 申告番号が同じなら同じ書類なので入れない
    known_no = {(p.permit_no or "").strip()
                for p in db.query(ImportPermit.permit_no)
                .filter(ImportPermit.kind == "permit").all()
                if (p.permit_no or "").strip()}
    added, drive_errors = [], []
    for row in found:
        key = (row["mail_message_id"], row["filename"])
        no = (row.get("permit_no") or "").strip()
        if key in known or (no and no in known_no):
            continue
        known.add(key)
        if no:
            known_no.add(no)
        p = ImportPermit(**row)
        db.add(p)
        db.flush()
        added.append(p)

    # 置き先が設定されていれば控えも送る。ここで失敗しても取り込みは残す
    if data.to_drive and added and google_drive.is_configured():
        for p in added:
            try:
                d = google_drive.upload_pdf(_drive_name(p), p.pdf)
                p.drive_file_id, p.drive_url = d["file_id"], d["url"]
            except google_drive.DriveError as e:
                drive_errors.append(f"{p.filename}: {e}")

    db.commit()
    return {
        "scanned": len(found),
        "added": len(added),
        "skipped": len(found) - len(added),
        "items": [_brief(p) for p in added],
        "drive_errors": drive_errors,
        # 0件だったときに、どこで止まったかが分かるように
        "stats": stats,
    }


class TaotaroInvoiceIn(BaseModel):
    # 新しいほうから何便ぶん見るか。ふだんは20で足りる
    limit: int = 20


@router.post("/fetch-taotaro-invoices")
def fetch_taotaro_invoices(data: TaotaroInvoiceIn, db: Session = Depends(get_db)):
    """タオタロウの請求書PDFを取り込む。

    請求書のダウンロードURLは期限付きなので、その場で落として保管する
    （仕様書もそう勧めている）。同じ便を二度入れないよう配送依頼IDで見分ける
    ので、何度押しても増えない。
    """
    from app.services import taotaro
    if not taotaro.is_configured():
        raise HTTPException(status_code=502,
                            detail="タオタロウのトークンが未設定です")
    try:
        d = taotaro.list_send_orders(page=1, limit=max(1, min(data.limit, 100)))
    except taotaro.TaotaroError as e:
        raise HTTPException(status_code=502, detail=e.message)

    known = {p.mail_message_id for p in
             db.query(ImportPermit.mail_message_id)
             .filter(ImportPermit.kind == "invoice").all()}
    added, skipped, not_ready = [], 0, []
    for x in d.get("items") or []:
        sid = x.get("sid")
        key = f"taotaro:invoice:{sid}"
        if not sid or key in known:
            skipped += 1
            continue
        # 発行前の便は毎回ここに来る。出荷前は請求書が無いのが普通なので
        # 失敗扱いにせず、名前だけ返して次に進む
        if not x.get("have_invoice"):
            not_ready.append(x.get("sn") or str(sid))
            continue
        try:
            fname, raw = taotaro.invoice_file(sid)
        except taotaro.TaotaroError as e:
            not_ready.append(f"{x.get('sn') or sid}（{e.message}）")
            continue
        known.add(key)
        p = ImportPermit(
            kind="invoice",
            permit_no=str(x.get("sn") or sid),
            # 請求書に許可日は無いので、便の更新日を日付として使う
            permit_date=str(x.get("updated_at") or "")[:10],
            # 仕様書はPDFと書いているが、実際に落ちてくるのはExcelのことがある。
            # 拡張子を決め打ちすると、開けないファイルとして保管してしまう
            filename=f"{x.get('sn') or sid}{fname[fname.rfind('.'):]}",
            size_bytes=len(raw), pdf=raw, source="taotaro",
            mail_message_id=key,
            mail_subject=f"タオタロウ請求書 {x.get('sn') or sid}",
            mail_from="タオタロウ",
            mail_date=str(x.get("updated_at") or "")[:10],
            note=(f"費用合計 {x.get('total_send_fee')}元"
                  if x.get("total_send_fee") is not None else ""),
        )
        db.add(p)
        db.flush()
        added.append(p)
    db.commit()
    return {
        "added": len(added), "skipped": skipped,
        "not_ready": not_ready[:10],
        "items": [_brief(p) for p in added],
    }


@router.get("/debug-folder")
def debug_folder(folder: str = "INBOX", last: int = 15, try_num: str = ""):
    """フォルダの件数と、最後の数通の件名・日付（取り込めないときの調べ用）。"""
    try:
        return permit_mail.debug_folder(folder, last, try_num)
    except permit_mail.PermitMailError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/scan-candidates")
def scan_candidates(days: int = 60, folder: str = ""):
    """PDFの添付を並べる（拾えなかったときの調査用）。"""
    try:
        return {"items": permit_mail.scan_candidates(days=days, folder=folder)}
    except permit_mail.PermitMailError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/upload")
async def upload_permit(file: UploadFile = File(...),
                        kind: str = Form("permit"),
                        period: str = Form(""),
                        fallback: str = Form(""),
                        db: Session = Depends(get_db)):
    """手元の書類を直接入れる。

    kind=permit（既定）は輸入許可書として読み取る（メールで届かなかったぶんの補い）。
    rms・yamato・other は period（YYYY-MM）の月の書類として置く。
    period="auto" なら中身とファイル名から何月分かを読み取り、読めなければ fallback の月にする。
    """
    content = await file.read()
    if not content:
        raise HTTPException(400, "ファイルが空です")
    if kind in MANUAL_KINDS:
        import re
        found = None
        if period == "auto":
            from app.services.doc_period import detect
            found = detect(content, file.filename or "", kind=kind)
            period = found["period"] or fallback
        if not re.fullmatch(r"\d{4}-\d{2}", period or ""):
            raise HTTPException(400, "どの月の書類か（2026-10 の形）を指定してください")
        # 同じ中身の書類がもう入っていれば、入れ直さない。
        # 「請求書 (1).pdf」「請求書 - コピー.pdf」のように名前だけ違う
        # 同じファイルを一緒に選んでしまうことがある
        same = (db.query(ImportPermit)
                .filter(ImportPermit.kind == kind,
                        ImportPermit.size_bytes == len(content)).all())
        for q in same:
            if q.pdf == content:
                return {**_brief(q), "looks_like_permit": None,
                        "period": (q.permit_date or "")[:7],
                        "detected": found, "duplicate": True}
        p = ImportPermit(kind=kind, permit_date=f"{period}-01",
                         filename=file.filename or f"{kind}.pdf",
                         size_bytes=len(content), pdf=content, source="upload",
                         mail_message_id=f"upload:{datetime.now().isoformat()}")
        db.add(p)
        db.commit()
        db.refresh(p)
        cost = None
        if kind == "wholesale":
            # 卸の請求書は、入れたその場で読み、単価で楽天マスタの原価を変える
            from app.api.routes import accounting as acc
            try:
                parsed = acc.parse_wholesale_docs(db, [p])
                cost = acc._apply_wholesale_cost(db, [p.id])
                cost["read"] = parsed.get("read", 0)
                cost["failed"] = parsed.get("failed") or []
            except Exception as e:
                db.rollback()
                cost = {"error": f"請求書を読めませんでした：{str(e)[:200]}"}
            db.refresh(p)
            period = (p.permit_date or "")[:7] or period
        return {**_brief(p), "looks_like_permit": None, "period": period,
                "detected": found, "cost": cost}
    if kind not in ("permit",):
        raise HTTPException(400, f"種別が違います（{kind}）")
    parsed = permit_mail.parse_permit_pdf(content)
    is_permit = parsed.pop("is_permit")
    # 文字が1つも入っていないPDF（EMSの課税通知書はスキャン）は
    # ここで日付も番号も空になる。そのときだけ画像として読む。
    # 読めなくても取り込みは続ける（原本は残るので手で直せる）
    read = None
    if not parsed.get("permit_date") and not parsed.get("permit_no") \
            and permit_ocr.is_enabled():
        try:
            read = await permit_ocr.read_permit(content)
            parsed.update(read["fields"])
        except Exception as e:
            read = {"error": str(e)[:300]}
    p = ImportPermit(**parsed, filename=file.filename or "permit.pdf",
                     size_bytes=len(content), pdf=content, source="upload",
                     mail_message_id=f"upload:{datetime.now().isoformat()}")
    if read and read.get("fields"):
        p.note = permit_ocr.NOTE
    db.add(p)
    db.commit()
    db.refresh(p)
    # 許可書に見えなくても入れる。体裁が変わっただけのこともあるので、
    # 弾くより「読めなかった」と伝えて人に判断してもらう
    return {**_brief(p), "looks_like_permit": is_permit,
            "read": _read_out(read)}


def _drive_name(p: ImportPermit) -> str:
    """保存するときの名前。日付が頭に付いていないと年度ごとに探せない。

    許可書と請求書が同じ棚に入るので、種別も名前に入れる。
    """
    d = _sort_date(p) or "日付不明"
    label = DOC_KINDS.get(p.kind or "permit", "書類")
    no = f"_{p.permit_no}" if p.permit_no else ""
    # 請求書はExcelで落ちてくることがある。拡張子は保管したものに合わせる
    name = (p.filename or "")
    ext = name[name.rfind("."):] if "." in name else ".pdf"
    return f"{d}_{label}{no}{ext}"


@router.post("/{permit_id}/to-drive")
def to_drive(permit_id: int, db: Session = Depends(get_db)):
    p = db.query(ImportPermit).filter(ImportPermit.id == permit_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="見つかりません")
    try:
        d = google_drive.upload_pdf(_drive_name(p), p.pdf)
    except google_drive.DriveError as e:
        raise HTTPException(status_code=502, detail=str(e))
    p.drive_file_id, p.drive_url = d["file_id"], d["url"]
    db.commit()
    return {"drive_url": p.drive_url}


@router.get("/{permit_id}/pdf")
def download_pdf(permit_id: int, db: Session = Depends(get_db)):
    p = db.query(ImportPermit).filter(ImportPermit.id == permit_id).first()
    if not p or not p.pdf:
        raise HTTPException(status_code=404, detail="見つかりません")
    return StreamingResponse(io.BytesIO(p.pdf), media_type=_media_type(p.filename))


@router.get("/zip")
def download_zip(year: Optional[int] = None, month: Optional[int] = None,
                 kind: Optional[str] = None, db: Session = Depends(get_db)):
    """まとめて書き出す。税理士へ渡すのはこれ1つで足りる。"""
    rows = _dedupe([p for p in _rows(db) if _matches(p, year, month)
                    and (not kind or (p.kind or "permit") == kind)])
    if not rows:
        raise HTTPException(status_code=404, detail="対象の許可書がありません")
    rows.sort(key=_sort_date)

    # 一覧はPDF本体を読まない作りなので、ここで必要なぶんだけ引き直す。
    # 1件ずつの遅延読み込みに任せると、どこで転んだのか分からなくなる
    ids = [p.id for p in rows]
    try:
        blobs = dict(
            db.query(ImportPermit.id, ImportPermit.pdf)
            .filter(ImportPermit.id.in_(ids)).all())
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"PDFを読めませんでした（{type(e).__name__}: {e}）")

    buf = io.BytesIO()
    missing = []
    try:
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            used = set()
            for p in rows:
                data = blobs.get(p.id)
                if not data:
                    # 本体が入っていない行。黙って空ファイルを入れると
                    # 税理士の手元で開けないものが混ざる
                    missing.append(p.permit_no or str(p.id))
                    continue
                name = _drive_name(p)
                # 同じ日に2便あると名前がぶつかる。上書きすると片方が消える
                i = 2
                while name in used:
                    base = _drive_name(p)
                    stem, dot, ext = base.rpartition(".")
                    name = f"{stem}_{i}.{ext}" if dot else f"{base}_{i}"
                    i += 1
                used.add(name)
                z.writestr(name, data)
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"ZIPを作れませんでした（{type(e).__name__}: {e}）")
    if not used:
        raise HTTPException(
            status_code=404,
            detail="PDFの本体が入っている許可書がありませんでした"
                   + (f"（本体なし: {'、'.join(missing)}）" if missing else ""))
    buf.seek(0)

    # HTTPヘッダーはASCIIしか通らない。「全期間」を入れて落ちていた
    span = f"{year}" if year else "all"
    if month:
        span = f"{span}-{month:02d}"
    name = f"import-permits-{span}.zip"
    return StreamingResponse(
        buf, media_type="application/zip",
        headers={"Content-Disposition":
                 f'attachment; filename="{name}"'})


class PeriodIn(BaseModel):
    period: str


@router.patch("/{permit_id}/period")
def update_period(permit_id: int, data: PeriodIn, db: Session = Depends(get_db)):
    """手で入れた書類の月を付け替える（読み取りが外れたとき用）。"""
    import re
    p = db.query(ImportPermit).filter(ImportPermit.id == permit_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="見つかりません")
    if (p.kind or "permit") not in MANUAL_KINDS:
        raise HTTPException(400, "月を付け替えられるのは手で入れた書類だけです")
    if not re.fullmatch(r"\d{4}-\d{2}", data.period or ""):
        raise HTTPException(400, "月は 2026-10 の形で指定してください")
    p.permit_date = f"{data.period}-01"
    db.commit()
    return _brief(p)


class PermitFieldsIn(BaseModel):
    """読み取れなかった許可書（画像だけのPDF。EMSの国際郵便物課税通知書など）に、
    人が読んだ値を入れる。送った項目だけ書き換える。"""
    permit_no: Optional[str] = None
    permit_date: Optional[str] = None
    customs_duty: Optional[int] = None
    consumption_tax: Optional[int] = None
    local_consumption_tax: Optional[int] = None
    total_tax: Optional[int] = None
    transport: Optional[str] = None
    note: Optional[str] = None


@router.patch("/{permit_id}/fields")
def update_fields(permit_id: int, data: PermitFieldsIn, db: Session = Depends(get_db)):
    p = db.query(ImportPermit).filter(ImportPermit.id == permit_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="見つかりません")
    for k, v in data.model_dump(exclude_unset=True).items():
        setattr(p, k, v)
    db.commit()
    return _brief(p)


@router.post("/{permit_id}/read-image")
async def read_image(permit_id: int, db: Session = Depends(get_db)):
    """スキャンされた書類を、1ページ目の画像としてAIに読ませて埋める。

    EMSの国際郵便物課税通知書のように、PDFの中に文字が1つも入って
    いないものが対象。読んだ値はメモに「確かめてください」と残す。
    間違っていたら画面（/fields）で直せる。
    """
    p = db.query(ImportPermit).filter(ImportPermit.id == permit_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="見つかりません")
    if not p.pdf:
        raise HTTPException(400, "PDFが保存されていません")
    if not permit_ocr.is_enabled():
        raise HTTPException(400, "ANTHROPIC_API_KEY が未設定のため読めません")
    try:
        read = await permit_ocr.read_permit(p.pdf)
    except Exception as e:
        raise HTTPException(502, f"読み取れませんでした: {str(e)[:300]}")
    for k, v in read["fields"].items():
        setattr(p, k, v)
    p.note = permit_ocr.NOTE
    db.commit()
    db.refresh(p)
    return {**_brief(p), "read": _read_out(read)}


class NoteIn(BaseModel):
    note: str = ""


@router.patch("/{permit_id}")
def update_note(permit_id: int, data: NoteIn, db: Session = Depends(get_db)):
    p = db.query(ImportPermit).filter(ImportPermit.id == permit_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="見つかりません")
    p.note = data.note
    db.commit()
    return _brief(p)


@router.delete("/{permit_id}")
def delete_permit(permit_id: int, db: Session = Depends(get_db)):
    p = db.query(ImportPermit).filter(ImportPermit.id == permit_id).first()
    if not p:
        raise HTTPException(status_code=404, detail="見つかりません")
    db.delete(p)
    db.commit()
    return {"ok": True}


@router.post("/dedupe")
def dedupe_documents(db: Session = Depends(get_db)):
    """同じ中身の書類が二重に入っていたら、古いほうを残して消す。

    「請求書 (1).pdf」「請求書 - コピー.pdf」のように名前だけ違う同じ
    ファイルを、一緒に選んでしまうことがある。金額は請求Noで重ねないので
    二重計上にはならないが、書類の一覧とZIPに同じものが並ぶ。
    """
    rows = (db.query(ImportPermit)
            .order_by(ImportPermit.id.asc()).all())
    seen = {}
    removed = []
    for p in rows:
        if not p.pdf:
            continue
        key = ((p.kind or "permit"), p.size_bytes or 0)
        for q in seen.get(key, []):
            if q.pdf == p.pdf:
                removed.append({"id": p.id, "file": p.filename,
                                "kept": q.id, "kept_file": q.filename})
                db.delete(p)
                break
        else:
            seen.setdefault(key, []).append(p)
    db.commit()
    return {"ok": True, "removed": len(removed), "items": removed[:50]}
