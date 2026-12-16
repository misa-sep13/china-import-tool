"""Amazonの商品紹介（A+）コンテンツを、APIで作って出す。

パソコンの商品ページはサブ画像を6〜7枚しか出さない（9枚入れても隠れる）。
A+ なら入れたぶんが必ず全部出るので、隠れた画像のぶんをここで埋める。

流れ
  1. 画像を Uploads API に上げて uploadDestinationId をもらう
  2. その id を使って A+ 文書（モジュールの並び）を作る
  3. ASIN に紐づける
  4. 審査に出す（Amazonの承認が要る。出すのは社長のOKのあと）
"""
import hashlib
import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from app.services import amazon_api

log = logging.getLogger("amazon_aplus")

BASE = "https://sellingpartnerapi-fe.amazon.com"
MP = "A1VC38T7YXB528"            # 日本
APLUS = "/aplus/2020-11-01"
# 出品者が作るA+は EBC（ベンダーは EMC）。プレミアムも EBC で作る
CONTENT_TYPE = "EBC"


def _req(method: str, path: str, body=None, query=None, raw=None,
         content_type="application/json", timeout=60):
    q = dict(query or {})
    q.setdefault("marketplaceId", MP)
    url = f"{BASE}{path}?{urllib.parse.urlencode(q)}"
    data = raw if raw is not None else (
        json.dumps(body, ensure_ascii=False).encode() if body is not None else None)
    req = urllib.request.Request(url, data=data, method=method, headers={
        "x-amz-access-token": amazon_api._get_access_token(),
        "Content-Type": content_type,
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            txt = res.read()
            return {"ok": True, "data": json.loads(txt) if txt else {}}
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode()[:800]
        except Exception:
            pass
        return {"ok": False, "status": e.code, "error": detail}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}


def upload_image(data: bytes, content_type: str = "image/png") -> dict:
    """画像を上げて uploadDestinationId をもらう。A+ の画像はこれで指す。"""
    md5 = hashlib.md5(data).digest()
    import base64
    q = {
        "marketplaceIds": MP,
        "contentMD5": base64.b64encode(md5).decode(),
        "contentType": content_type,
    }
    url = (f"{BASE}/uploads/2020-11-01/uploadDestinations/"
           f"aplus/2020-11-01/contentDocuments?{urllib.parse.urlencode(q)}")
    req = urllib.request.Request(url, data=b"", method="POST", headers={
        "x-amz-access-token": amazon_api._get_access_token(),
        "Content-Type": "application/json; charset=utf-8",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            d = json.loads(res.read())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode()[:800]
        except Exception:
            pass
        return {"ok": False, "status": e.code, "error": detail}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}

    dest = d.get("payload") or d
    url = dest.get("url") or ""
    parts = urllib.parse.urlparse(url)
    fields = urllib.parse.parse_qsl(parts.query)

    if fields and any(k.lower() == "policy" for k, _ in fields):
        # 署名付きのフォーム送信（S3のPOST）。PUTで送ると acl と policy がぶつかる
        target = f"{parts.scheme}://{parts.netloc}{parts.path}"
        boundary = "----aplus" + hashlib.md5(data[:64]).hexdigest()
        buf = []
        for k, v in fields:
            buf.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                       f'name="{k}"\r\n\r\n{v}\r\n'.encode())
        buf.append(f'--{boundary}\r\nContent-Disposition: form-data; '
                   f'name="file"; filename="image.png"\r\n'
                   f"Content-Type: {content_type}\r\n\r\n".encode())
        buf.append(data)
        buf.append(f"\r\n--{boundary}--\r\n".encode())
        body = b"".join(buf)
        put = urllib.request.Request(
            target, data=body, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        put = urllib.request.Request(url, data=data, method="PUT",
                                     headers={"Content-Type": content_type})
        for k, v in (dest.get("headers") or {}).items():
            put.add_header(k, v)
    try:
        with urllib.request.urlopen(put, timeout=120):
            pass
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode()[:600]
        except Exception:
            detail = ""
        return {"ok": False, "error": "画像を送れませんでした",
                "status": e.code, "detail": detail}
    except Exception as e:
        return {"ok": False, "error": f"画像を送れませんでした（{type(e).__name__}）"}
    return {"ok": True, "upload_destination_id": dest.get("uploadDestinationId")}


def list_documents(page_token: str = None) -> dict:
    q = {"pageSize": 20}
    if page_token:
        q["pageToken"] = page_token
    return _req("GET", f"{APLUS}/contentDocuments", query=q)


def get_document(key: str) -> dict:
    return _req("GET", f"{APLUS}/contentDocuments/{key}",
                query={"includedDataSet": "CONTENTS,METADATA"})


def create_document(name: str, modules: list) -> dict:
    """A+文書を作る（下書き）。出すのはまだ先。"""
    return _req("POST", f"{APLUS}/contentDocuments", body={
        "contentDocument": {
            "name": name,
            "contentType": CONTENT_TYPE,
            "locale": "ja-JP",
            "contentModuleList": modules,
        },
    })


def update_document(key: str, name: str, modules: list) -> dict:
    return _req("POST", f"{APLUS}/contentDocuments/{key}", body={
        "contentDocument": {
            "name": name,
            "contentType": CONTENT_TYPE,
            "locale": "ja-JP",
            "contentModuleList": modules,
        },
    })


def validate(name: str, modules: list, asins: list = None) -> dict:
    """出す前に、中身をAmazonに見てもらう（作らない）。"""
    body = {
        "contentDocument": {
            "name": name,
            "contentType": CONTENT_TYPE,
            "locale": "ja-JP",
            "contentModuleList": modules,
        },
    }
    q = {}
    if asins:
        q["asinSet"] = ",".join(asins)
    return _req("POST", f"{APLUS}/contentAsinValidations", body=body, query=q)


def link_asins(key: str, asins: list) -> dict:
    """文書をASINに紐づける。"""
    return _req("POST", f"{APLUS}/contentDocuments/{key}/asins",
                body={"asinSet": asins})


def submit_for_approval(key: str) -> dict:
    """審査に出す。ここから先はAmazonの承認待ちで、通ればページに出る。"""
    return _req("POST", f"{APLUS}/contentDocuments/{key}/approvalSubmissions")
