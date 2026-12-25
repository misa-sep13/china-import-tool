"""タオタロウ（代理購入）APIの呼び出し。

配送依頼・注文・費用の内訳を取ってくる。これまで配送依頼のExcelを
解析して商品を推測していたが、APIには out_id（自社の管理番号）が
そのまま入るので、推測による取り違えが起きなくなる。

仕様上の注意点をここに集約している:
  ・成功でも失敗でも {code, message, data} の形で返る。HTTPが200でも
    code が200でなければ失敗なので、code で判定する
  ・Accept-Language: ja を付けないとエラーが中国語で返る
  ・レート制限は1分100回。残り回数がヘッダーで返る
  ・日時は秒単位のUNIXタイムスタンプ（ミリ秒ではない）
  ・支払いAPIは取り消せないため、ここでは実装しない（管理画面で行う）
"""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Optional

from app.core.config import settings

TIMEOUT = 30
# 残りがこれを下回ったら少し待つ。一覧を全ページ取るときに効く
RATE_LOW = 5
# 一時的な不調のときに待つ秒数。この回数だけ送り直す（GETのみ）
_RETRY_WAITS = (2, 5)
# 向こう側の一時的な不調。429は呼びすぎ
_RETRY_STATUS = {429, 500, 502, 503, 504}


class TaotaroError(Exception):
    """業務エラー。message はそのまま画面に出せる日本語。"""

    def __init__(self, message: str, code: int = 0, status: int = 0):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def is_configured() -> bool:
    return bool(settings.TAOTARO_API_TOKEN)


def _request(path: str, params: Optional[dict] = None,
             body: Optional[dict] = None, method: str = "GET",
             timeout: Optional[int] = None) -> dict:
    if not is_configured():
        raise TaotaroError("タオタロウのトークンが未設定です（TAOTARO_API_TOKEN）")

    url = settings.TAOTARO_API_BASE.rstrip("/") + path
    if params:
        clean = {k: v for k, v in params.items() if v not in (None, "")}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)

    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {settings.TAOTARO_API_TOKEN}",
        "Accept": "application/json",
        # 付けないとエラーが中国語で返る
        "Accept-Language": "ja",
        "Content-Type": "application/json",
        # 自社サービス名を入れるよう仕様書で勧められている
        "User-Agent": "china-import-tool/1.0",
    })

    # タオタロウが重い日があり、1回のタイムアウトで処理ごと落ちていた。
    # 発注済の突き合わせはタオタロウを17回続けて呼ぶので、どれか1つが
    # 30秒を超えると全部やり直しになる（GitHub Actions #80 がこれ）。
    # 少し待って送り直す。
    #
    # 送り直すのはGETだけ。POSTは配送依頼の作成などで、返事が来ないまま
    # 向こうでは成立していることがある。送り直すと二重に作ってしまう
    last = None
    for attempt in range(len(_RETRY_WAITS) + 1):
        try:
            with urllib.request.urlopen(req, timeout=(timeout or TIMEOUT)) as res:
                raw = res.read()
                remaining = res.headers.get("X-RateLimit-Remaining")
            break
        except urllib.error.HTTPError as e:
            raw = e.read()
            remaining = e.headers.get("X-RateLimit-Remaining")
            if (e.code in _RETRY_STATUS and method == "GET"
                    and attempt < len(_RETRY_WAITS)):
                time.sleep(_RETRY_WAITS[attempt])
                continue
            try:
                j = json.loads(raw)
            except Exception:
                raise TaotaroError(
                    f"タオタロウAPIがエラーを返しました（HTTP {e.code}）",
                    status=e.code)
            # 存在しないパスのときだけ code を含まない形で返ってくる
            raise TaotaroError(j.get("message") or f"HTTP {e.code}",
                               code=j.get("code") or 0, status=e.code)
        except Exception as e:
            last = e
            if method == "GET" and attempt < len(_RETRY_WAITS):
                time.sleep(_RETRY_WAITS[attempt])
                continue
            raise TaotaroError(
                f"タオタロウAPIに繋がりませんでした（{type(e).__name__}）")
    else:
        raise TaotaroError(
            "タオタロウAPIに繋がりませんでした"
            f"（{type(last).__name__ if last else 'Timeout'}・再試行しても駄目でした）")

    try:
        j = json.loads(raw)
    except Exception:
        raise TaotaroError("タオタロウAPIの応答を読めませんでした")

    if j.get("code") != 200:
        raise TaotaroError(j.get("message") or "タオタロウAPIがエラーを返しました",
                           code=j.get("code") or 0)

    # 一覧を全ページ取るときに上限へ当たらないよう、残りが少なければ休む
    try:
        if remaining is not None and int(remaining) <= RATE_LOW:
            time.sleep(3)
    except ValueError:
        pass
    return j.get("data") or {}


def _ts(value) -> Optional[str]:
    """秒単位のタイムスタンプをISO文字列にする。0やNoneはNoneのまま。"""
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    return datetime.fromtimestamp(n, tz=timezone.utc).isoformat()


def ping() -> dict:
    """疎通確認。注文を1件だけ取って、繋がるかどうかを見る。"""
    data = _request("/api/v1/orders", {"page": 1, "limit": 1})
    items = data.get("items") or []
    return {
        "ok": True,
        "orders_sample": len(items),
        "has_more_pages": bool(data.get("has_more_pages")),
    }


def list_send_orders(page: int = 1, limit: int = 20, state: Optional[int] = None,
                     keyword: str = "", start_time: Optional[int] = None) -> dict:
    """配送依頼の一覧。state は「ステータス一覧」参照（7=お支払い待ち）。"""
    data = _request("/api/v1/send-orders", {
        "page": page, "limit": limit, "state": state,
        "keyword": keyword or None, "start_time": start_time,
    })
    items = data.get("items") or []
    return {
        "items": [_send_order_brief(x) for x in items],
        "page": data.get("page") or page,
        "has_more_pages": bool(data.get("has_more_pages")),
    }


def _latest_trace(x: dict) -> dict:
    """いちばん新しい追跡の1件。どの便かを見分けるのに使う。

    一覧では追跡が付かないこともあるので、無ければ None を返す。
    """
    best = None
    for a in x.get("airbills") or []:
        for t in (a.get("trace_info") or a.get("trace_info_array") or []):
            if not isinstance(t, dict):
                continue
            when = str(t.get("time") or "")
            if not best or when > str(best.get("time") or ""):
                best = t
    if not best:
        return None
    return {"time": best.get("time"), "location": best.get("location")}


# 追跡に出る「配達が終わった」の言い方。
# 業者によって言い方が違う。実物で見たのは
#   「さいたま営業所(配達完了)」      佐川
#   「(配達は終了致しました。)」       日本郵便
# 「本日、配達にお伺いする予定です。」と
# 「(配送委託業者ステータス更新 配達中)」は配達の前なので拾わない
# （「配達」だけで見ると当たってしまう）
DELIVERED_WORDS = ("配達完了", "配達済", "配達は終了", "配達を終了",
                   "お届け完了", "お届け済", "配送完了", "签收", "簽收")


# 受取人で荷物の行き先を見分ける。FBA宛はそのままAmazonの倉庫へ行くので、
# 楽天の在庫に入れてはいけないし、納品プランの作業が要るのもこちらだけ。
# 楽天の荷物は就労支援の作業所（あざみ共同作業所）か美園工芸社あてに届く。
# 表記ゆれが多い（「社会福祉法人 鴻沼福祉会 あざみ共同作業所（美園工芸社分）」
# など5通りあった）ので、含まれる語で見る
WELFARE_WORDS = ("あざみ", "美園工芸社", "美国工芸社")


def destination(x: dict) -> str:
    """この便の行き先。"fba" / "rakuten" / "unknown"。

    配達の自動入荷と、納品プランの知らせの両方で使う。
    別々に書くと、片方だけ直して食い違う。
    """
    c = str(x.get("consignee") or "")
    if "FBA" in c.upper():
        return "fba"
    if any(w in c for w in WELFARE_WORDS):
        return "rakuten"
    return "unknown"


def delivered_at(x: dict) -> str:
    """配達が終わった日時。追跡の文言から拾う。無ければ空。

    状態（state）は配達されても「出荷済み」のままで、こちらが受領を
    押すまで「受け取り済み」にならない。実際の追跡は
    「さいたま営業所（配達完了） 2026-11-17 11:31:00」と出るので、
    そちらを見る。
    """
    best = ""
    for a in x.get("airbills") or []:
        for t in (a.get("trace_info") or a.get("trace_info_array") or []):
            if not isinstance(t, dict):
                continue
            text = " ".join(str(t.get(k) or "") for k in
                            ("location", "content", "desc", "status", "remark"))
            if not any(w in text for w in DELIVERED_WORDS):
                continue
            when = str(t.get("time") or "")
            if when > best:
                best = when
    return best


def _summary(x: dict) -> dict:
    """便の中身のあらまし。番号だけではどの便か分からないので添える。

    商品名は原文（中国語）のままだと読みにくいので、呼び出し側で
    自社の商品名に置き換えられるよう、照合の材料も一緒に返す。
    """
    orders = x.get("orders") or []
    lines = []
    for o in orders:
        props = o.get("good_skus") or []
        lines.append({
            "buy_url": (o.get("goods_url") or o.get("url") or "").strip(),
            "supplier_spec": _prop(props, _COLOR_KEYS),
            "size": _prop(props, _SIZE_KEYS),
            "customer_memo": str(o.get("out_id") or "").strip(),
            # 管理番号が合わないときの引き直し用
            "asin": o.get("asin") or "",
            "fnsku": o.get("fnsku") or "",
            "name_cn": (o.get("goods_name_trans") or o.get("goods_name") or "").strip(),
        })
    return {"order_count": len(orders), "lines": lines}


# 「723360に同梱してください」のような特殊説明。配送依頼のあとに届いた注文を、
# 別の配送依頼にして先の便へ同梱してもらうときに書く。入荷のときに子の便を
# 取りこぼさないよう、どの便に同梱されるかを読み取る
_BUNDLE_RE = re.compile(r"(\d{5,7})\s*(?:番|号)?\s*(?:に|へ|と)?\s*(?:一緒に|まとめて)?\s*同梱")


def _remark_of(x: dict) -> str:
    for k in ("remark", "comment", "special_remark", "note"):
        v = x.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def bundle_target(x: dict) -> Optional[int]:
    """この配送依頼が同梱される先の配送依頼ID。無ければ None。"""
    m = _BUNDLE_RE.search(_remark_of(x))
    if not m:
        return None
    t = int(m.group(1))
    return t if t != x.get("sid") else None


def bundle_group(sid: int, pages: int = 3) -> dict:
    """同梱でひとまとまりになる便。親（同梱先）と、そこへ同梱される子の一覧。

    選んだのが子でも親でも、同じまとまりを返す。
    """
    items = []
    for page in range(1, pages + 1):
        d = _request("/api/v1/send-orders", {"page": page, "limit": 100})
        items += d.get("items") or []
        if not d.get("has_more_pages"):
            break
    by_sid = {x.get("sid"): x for x in items}
    me = by_sid.get(int(sid)) or {}
    main = bundle_target(me) or int(sid)
    children = [x.get("sid") for x in items
                if x.get("sid") != main and bundle_target(x) == main]
    return {"main": main, "children": children,
            "found": main in by_sid}


def _send_order_brief(x: dict) -> dict:
    sm = _summary(x)
    return {
        "remark": _remark_of(x),
        "bundle_with": bundle_target(x),
        # どの便か見分けるための情報。番号と金額だけでは判断できない
        "latest_trace": _latest_trace(x),
        # 配達が終わった日時（追跡の「配達完了」から）。見回りで使う
        "delivered_at": delivered_at(x),
        "tracking_url": x.get("shipping_website_url"),
        "order_count": sm["order_count"],
        "lines": sm["lines"],
        "sid": x.get("sid"),
        "sn": x.get("sn"),
        "state": x.get("state"),
        "state_label": SEND_ORDER_STATES.get(x.get("state"), ""),
        "consignee": x.get("consignee"),
        "delivery_name": x.get("delivery_name"),
        "count_weight": x.get("count_weight"),
        "total_send_fee": x.get("total_send_fee"),
        "have_invoice": x.get("have_invoice"),
        "created_at": _ts(x.get("created_at")),
        "updated_at": _ts(x.get("updated_at")),
    }


def get_send_order(sid: int, raw: bool = False) -> dict:
    """配送依頼の詳細。費用の内訳と、同梱されている注文の明細。

    2026-10-27版から、インボイスができると箱ごとの情報が返る
    （box_count・boxes_ready・boxes[]・orders[].box_ref）。
    """
    x = _request(f"/api/v1/send-orders/{int(sid)}")
    # 一部だけ使う注文も、便には注文した数のまま載る。配送依頼のときに
    # 控えた「実際に使う数」へ読み替える（取り込み・納品プランが全部ここを通る）
    from app.services import warehouse_left
    used = warehouse_left.units_in(int(sid))
    for o in (x.get("orders") or []) if used else []:
        if o.get("oid") in used:
            o["goods_num_ordered"] = o.get("goods_num")
            o["goods_num"] = used[o["oid"]]
    if raw:
        return x
    orders = x.get("orders") or []
    return {
        "sid": x.get("sid"),
        "sn": x.get("sn"),
        "state": x.get("state"),
        "state_label": SEND_ORDER_STATES.get(x.get("state"), ""),
        "consignee": x.get("consignee"),
        "address": x.get("address"),
        "delivery_name": x.get("delivery_name"),
        # 追跡番号は sn そのもの。業者に毎回聞かなくてもここから取れる
        "tracking_url": x.get("tracking_url"),
        "latest_trace": x.get("latest_trace"),
        "delivered_at": delivered_at(x),
        "count_weight": x.get("count_weight"),
        # 費用は荷物がたどる順。単位はすべて人民元
        "send_price": x.get("send_price"),        # 中国国内運賃
        "server_fee": x.get("server_fee"),        # 代行手数料（検品オプション込み）
        "freight": x.get("freight"),              # 国際送料
        "customs_fee": x.get("customs_fee"),      # 通関手数料（関税そのものではない）
        "remote_fee": x.get("remote_fee"),        # 遠隔地配送
        "total_send_fee": x.get("total_send_fee"),
        "airbills": x.get("airbills") or [],
        "have_invoice": x.get("have_invoice"),
        "comment": x.get("comment"),
        "remark": _remark_of(x),
        "bundle_with": bundle_target(x),
        "created_at": _ts(x.get("created_at")),
        "updated_at": _ts(x.get("updated_at")),
        "orders": [_order_brief(o) for o in orders],
        # インボイス作成後に入る。これが true なら箱の中身まで分かる
        "boxes_ready": x.get("boxes_ready"),
        "box_count": x.get("box_count"),
        "boxes": x.get("boxes") or [],
    }


def _order_brief(o: dict) -> dict:
    """同梱注文の1明細。out_id が自社の管理番号（SKU）。"""
    return {
        "oid": o.get("oid"),
        # 紐づく配送依頼。まだ便に入っていなければ0かNone
        "sid": o.get("sid"),
        "out_id": o.get("out_id"),
        # 2026-11-05版から、注文にASIN・FNSKUが入って返る。
        # 管理番号の打ち間違い（a020_white と a020_silver）で
        # 商品が引けないことがあるので、引き直しに使う
        "asin": (o.get("asin") or "").strip(),
        "fnsku": (o.get("fnsku") or "").strip(),
        # FBA納品の印。ツールからAmazon用に発注すると必ず付く。
        # 同じSKUをAmazonと楽天の両方で使っている商品（y127）は、これで見分ける
        "fba": str(o.get("fba") or "").strip(),
        "state": o.get("state"),
        "state_label": ORDER_STATES.get(o.get("state"), ""),
        "title": o.get("goods_name"),
        "title_trans": o.get("goods_name_trans"),
        "url": o.get("goods_url") or o.get("url"),
        "image": o.get("goods_img"),
        "sku_props": o.get("good_skus") or [],
        "quantity": o.get("goods_num"),
        # 値下げ交渉が成立していれば bargain_price が実際の単価
        "unit_price": o.get("bargain_price") or o.get("goods_price"),
        "list_price": o.get("goods_price"),
        "bargain_total": o.get("bargain_total"),
        "send_price": o.get("send_price"),        # この注文に按分された中国国内運賃
        "express_no": o.get("express_no"),
        "remark": o.get("goods_remark"),
        "created_at": _ts(o.get("created_at")),
        "arrived_at": _ts(o.get("arrived_at")),
        # どの箱に入っているか（倉庫が書いた箱番号のまま）
        "box_ref": o.get("box_ref"),
    }


# 注文ステータス（仕様書「ステータス一覧」より）
ORDER_STATES = {
    1: "買付中", 2: "買付完了", 3: "ショップから出荷", 4: "入庫済み",
    7: "オプションサービス中", 5: "配送依頼提出済", 8: "航空禁輸",
    9: "不良対応中", 6: "無効オーダー・返金待ち", 10: "無効オーダー・返金済み",
    11: "無効・廃棄済み",
}

# 配送依頼ステータス。7=お支払い待ちを監視すると出荷遅延を防げる
SEND_ORDER_STATES = {
    1: "配送依頼提出済", 6: "審査待ち", 5: "梱包作業中", 7: "お支払い待ち",
    8: "出荷待ち", 2: "出荷済み", 3: "受け取り済み", 4: "無効な配送依頼",
}


# ---------- 取り込み用（配送依頼Excelの代わり） ----------
#
# 配送依頼のExcelを解析して商品を推測していたが、色とサイズの取り違えや
# URLの空白で紐づかない事故が続いた。APIなら
#   ・out_id に自社の管理番号が入る（推測が要らない）
#   ・sid で便が一意に決まる（二重取り込みの判定が確実）
#   ・入庫日・注文ごとの中国国内送料まで取れる（Excelには無い）
# ため、同じ形に整えて既存の取り込み処理へそのまま渡せるようにする。

_COLOR_KEYS = ("颜色", "颜色分类", "颜色名称", "主色")
_SIZE_KEYS = ("规格", "规格型号", "尺码", "尺寸", "型号")


def _prop(props: list, keys: tuple) -> str:
    for p in props or []:
        if str(p.get("name") or "").strip() in keys:
            return str(p.get("value") or "").strip()
    return ""


def send_order_rows(sid: int) -> dict:
    """配送依頼1件を、Excel取り込みと同じ形の行にして返す。

    既存の _import_rows / 配送依頼の照合がそのまま使える形に揃える。
    """
    d = get_send_order(sid)
    rows = []
    for o in d.get("orders") or []:
        props = o.get("sku_props") or []
        color = _prop(props, _COLOR_KEYS)
        size = _prop(props, _SIZE_KEYS)
        # 色欄が空でサイズ欄に色まで入っている商品がある（Excelでも同じ）。
        # 照合側が両方を見るので、取れたものをそのまま渡す
        rows.append({
            "sheet": d.get("sn") or f"taotaro:{sid}",
            "shipment_no": str(d.get("sid") or ""),
            "order_date": (o.get("created_at") or "")[:10],
            "order_no": str(o.get("oid") or ""),
            "name_cn": o.get("title") or "",
            "supplier_spec": color,
            "size": size,
            "buy_url": (o.get("url") or "").strip(),
            # タオタロウはURLで画像をくれる。data:URLではないが、
            # 受け取る側（welfare の画像配信）がURLも読めるようにしてある。
            # 空のままだと取込んだ行だけ写真が出ない（Excel取込は出る）
            "image_data_url": (o.get("image") or "").strip(),
            "unit_price": str(o.get("unit_price") or ""),
            "units": int(o.get("quantity") or 0),
            "instruction": "",
            "note": "",
            "remaining_units": None,
            # ここが肝。発注時に自社SKUを入れておけば照合が要らなくなる
            "customer_memo": str(o.get("out_id") or "").strip(),
            # 管理番号が合わないときの引き直し用。手で入れるものなので
            # 打ち間違いがある（a020_silver を a020_white と入れてあった）
            "asin": o.get("asin") or "",
            "fnsku": o.get("fnsku") or "",
            # Excelには無い情報。原価計算や進捗表示に使える
            "arrived_at": o.get("arrived_at"),
            "state": o.get("state"),
            "state_label": o.get("state_label"),
            "domestic_freight_cny": o.get("send_price"),
            "image_url": o.get("image"),
        })
    return {
        "sid": d.get("sid"),
        "sn": d.get("sn"),
        "state": d.get("state"),
        "state_label": d.get("state_label"),
        "count_weight": d.get("count_weight"),
        "fees": {
            "send_price": d.get("send_price"),
            "server_fee": d.get("server_fee"),
            "freight": d.get("freight"),
            "customs_fee": d.get("customs_fee"),
            "remote_fee": d.get("remote_fee"),
            "total_send_fee": d.get("total_send_fee"),
        },
        "rows": rows,
    }


def _shipped_date(d: dict) -> str:
    """出荷日。APIに専用の項目が無いので、いちばん古い追跡（中国側の集荷）を使う。

    Excelの「出荷日」に当たるものが仕様書に無い。追跡の最初の記録が
    実際に荷物が動き出した日なので、これがいちばん近い。
    追跡がまだ付いていない便（出荷待ちなど）は更新日で代える。
    """
    times = []
    for a in d.get("airbills") or []:
        for t in (a.get("trace_info") or a.get("trace_info_array") or []):
            if isinstance(t, dict) and t.get("time"):
                times.append(str(t["time"]))
    if times:
        return min(times)[:10].replace("/", "-")
    return str(d.get("updated_at") or d.get("created_at") or "")[:10]


def _tracking_no(d: dict) -> str:
    """追跡番号。分割発送だと複数あるので、まとめて1つの文字列にする。"""
    nos = [str(a.get("express_no") or "").strip()
           for a in d.get("airbills") or []]
    return ",".join([n for n in nos if n])


def send_order_shipment(sid: int) -> dict:
    """配送依頼1件を、楽天発注管理の配送依頼Excelと同じ形にして返す。

    parse-excel の戻り値に合わせてあるので、そのあとの照合・保存・
    入荷反映は今までどおり動く。Excelと違うのは:
      ・お客様管理番号（out_id）が必ず入る。色とサイズの取り違えが起きない
      ・URLに余計な空白や改行が入らない
      ・箱数はAPIに無いので0。必要なら画面で入れてもらう
    """
    d = get_send_order(sid)
    items = []
    for o in d.get("orders") or []:
        props = o.get("sku_props") or []
        items.append({
            # 中国語の原文より訳のほうが画面で分かりやすい。照合には使わない
            "name_cn": (o.get("title_trans") or o.get("title") or "").strip(),
            "color": _prop(props, _COLOR_KEYS),
            "size": _prop(props, _SIZE_KEYS),
            "buy_url": (o.get("url") or "").strip(),
            "unit_price_cny": float(o.get("unit_price") or 0),
            "qty": int(o.get("quantity") or 0),
            "customer_memo": str(o.get("out_id") or "").strip(),
            # 備考。お客様管理番号の代わりに、ここへ「4色セット」のように
            # 書いて発注していることがあるので、照合の手がかりとして一緒に渡す
            "customer_note": str(o.get("remark") or o.get("note")
                                 or o.get("memo") or "").strip(),
        })
    return {
        "shipped_date": _shipped_date(d),
        "tracking_no": _tracking_no(d),
        "order_no": str(d.get("sn") or d.get("sid") or ""),
        "box_count": 0,          # 仕様書に箱数が無い
        "total_weight_kg": float(d.get("count_weight") or 0),
        "sid": d.get("sid"),
        "state_label": d.get("state_label"),
        "items": items,
    }


# ---------- 発注（注文の作成） ----------
#
# これまではExcelを作って管理画面へ手で上げていた。APIで直接作れば
# 転記が消えるが、代わりに「どのSKU（色・サイズ）を買うか」を機械が
# 決めることになる。ここを間違えると違う色が届くので、
#   ・一度人が確認した組み合わせは商品マスタに覚える
#   ・自動で決められなかったものは発注せず、画面で選んでもらう
# という形にしてある。黙って推測で発注はしない。

# 検品オプション。var8/var9/var11/var12 は仕様書上「使用しない」
INSPECT_FLAGS = {
    "var1": "オプション検品・アパレル検品",
    "var10": "全量開封検品",
    "var2": "OPP袋交換",
    "var3": "織ネーム取り外し",
    "var4": "織ネーム縫い付け",
    "var5": "下げ札取り付け",
    "var6": "下げ札取り外し",
}
INSPECT_TEXT = {"var7": "その他のご要望"}


def _platform_of(url: str) -> str:
    """URLから仕入元を見分ける。仕様書の platform に渡す値。"""
    u = (url or "").lower()
    if "1688.com" in u:
        return "1688"
    if "taobao.com" in u or "tmall.com" in u:
        return "taobao"
    return ""


def goods_detail(url: str) -> dict:
    """商品詳細。product_id と sku_id はここからしか取れない。

    仕様書の注意:
      ・淘宝で商品が無いと 400。1688で無い場合はサーバーエラーになることが
        あるため、リトライせずスキップする実装が推奨されている
      ・価格と在庫はキャッシュされるので、発注の直前に取り直す
    """
    from app.services import page_facts
    d = _request("/api/v1/goods/detail", {"url": (url or "").strip()})
    skus = []
    # 画面に出すのは訳（読みやすい）。ただし訳語は商品マスタの書き方と
    # 揃わないことが多いので、照合には原文も使う。両方持たせておく
    names = d.get("props_list_trans") or d.get("props_list") or {}
    raw_names = d.get("props_list") or {}
    imgs = d.get("props_img") or {}
    for s in d.get("skus") or []:
        # properties は "0:0;1:1" の形。props_list を引くと日本語になる
        keys = [k for k in str(s.get("properties") or "").split(";") if k]
        parts = [str(names.get(k) or k) for k in keys]
        raw_parts = [str(raw_names.get(k) or k) for k in keys]
        # 属性ごとの画像。色の属性にだけ付いていることが多いので、
        # 見つかった最初のものを使う。無ければ商品の1枚目で代える
        img = ""
        for k in keys:
            if imgs.get(k):
                img = imgs[k]
                break
        if not img:
            pics = d.get("item_pics") or []
            img = pics[0] if pics else ""
        # 「//img.alicdn.com/...」の形で返ることがある。そのままでは
        # 画面から読めないので、httpsを補う
        img = str(img or "").strip()
        if img.startswith("//"):
            img = "https:" + img
        # 画面に出すのは中国語の原文。タオタロウのExcel取込画面が
        # 「颜色：灰色；规格：30*30cm-拷边加厚；」と中国語で出るので、
        # 同じ書き方にしておかないと同じものかどうか見比べられない。
        # 原文が無い商品だけ訳で代える
        # 区切りもタオタロウの取込画面に合わせる（全角のコロンと semicolon）
        raw_label = "；".join([x.replace(":", "：") for x in raw_parts if x])
        if raw_label:
            raw_label += "；"
        skus.append({
            "sku_id": str(s.get("sku_id") or ""),
            "label": raw_label or " / ".join(parts),
            # 訳。原文だけでは分からないときの手がかりに残す
            "label_ja": " / ".join(parts),
            # 照合用の原文
            "label_raw": " / ".join(raw_parts),
            "properties": s.get("properties"),
            # offer_price（仕入価格）が本来の発注単価。無ければ price
            "price": s.get("offer_price") if s.get("offer_price") is not None
                     else s.get("price"),
            "list_price": s.get("price"),
            "stock": s.get("quantity"),
            "image": img,
        })
    return {
        "product_id": d.get("product_id"),
        "platform": d.get("platform") or _platform_of(url),
        "title": d.get("title"),
        "title_trans": d.get("title_trans") or d.get("title"),
        "status": d.get("status"),
        "min_order_quantity": d.get("min_order_quantity") or 1,
        "price_range": d.get("price_range") or [],
        "location": d.get("location"),
        "images": d.get("item_pics") or [],
        "all_images": page_facts.image_urls(d),
        "synced_at": d.get("synced_at"),
        "raw_keys": sorted(d.keys()),
        "attributes": page_facts.attributes(d.get("product_attribute")),
        "attributes_raw": d.get("product_attribute"),
        "skus": skus,
    }


# 日本語の漢字と簡体字で同じ色を指すもの。仕入先は簡体字、こちらの
# 商品マスタは日本語で書かれていることがあり、そのままでは一致しない
# 訳が「ブルー」、商品マスタが「藍色」のように、同じ色でも書き方が違う。
# よく使う色だけ、漢字の色名へ寄せてから比べる
_COLOR_SAME = {
    "ブルー": "蓝", "ネイビー": "藏青", "ダークブルー": "深蓝",
    "ホワイト": "白", "ブラック": "黑", "レッド": "红", "ピンク": "粉",
    "グリーン": "绿", "ダークグリーン": "深绿", "イエロー": "黄",
    "オレンジ": "橙", "パープル": "紫", "グレー": "灰", "ブラウン": "棕",
    "ベージュ": "米", "ゴールド": "金", "シルバー": "银", "カーキ": "卡其",
    "クリア": "透明", "ローズレッド": "玫红", "アイボリー": "象牙",
    "肌の色": "肤", "肌色": "肤",
}

# 数量の単位。訳が「12カプセル」、商品マスタが「12粒」のように
# 同じものを別の言葉で書いている。数字だけ残るよう単位を落とす
_UNIT_WORDS = [
    "カプセル", "錠剤", "錠", "個入り", "個", "粒", "枚", "セット", "組",
    "pcs", "pc", "set",
]

_HAN_SAME = {
    "藍": "蓝", "灰": "灰", "緑": "绿", "紅": "红", "黒": "黑", "白": "白",
    "銀": "银", "褐": "褐", "紫": "紫", "橙": "橙", "黄": "黄", "粉": "粉",
    "図": "图", "無": "无", "號": "号", "号": "号", "碼": "码", "码": "码",
    "標": "标", "準": "准", "軍": "军", "楓": "枫", "櫻": "樱", "藍色": "蓝色",
}


def _norm(s: str) -> str:
    """照合用に、記号と空白を落として比べやすくする。

    仕入先は簡体字、商品マスタは日本語で書かれていることがあるので、
    よく出る漢字だけ簡体字へ寄せてから比べる。
    """
    import re
    t = str(s or "")
    # 長い名前から先に置き換える。「ダークブルー」が「ブルー」で
    # 先に潰れないようにするため
    for a in sorted(_COLOR_SAME, key=len, reverse=True):
        t = t.replace(a, _COLOR_SAME[a])
    for a, b in _HAN_SAME.items():
        t = t.replace(a, b)
    return re.sub(r"[\s　・/／,、。.\-_（）()【】\[\]]", "", t).lower()


def _parts(s: str) -> list:
    """仕様の文字列を、属性ごとの断片に割る。

    商品マスタの仕様は「藍色12粒、HS-88」のように複数の属性が
    1つの文字列にまとまっている。仕入先のラベルは属性ごとに
    分かれているので、こちらも割ってから突き合わせる。
    """
    import re
    out = []
    # 【】は「白色【2粒】」のように属性の切れ目として使われるので、
    # 記号として落とさず、ここで区切りとして扱う
    for x in re.split(r"[、,/／|｜\s　【】\[\]（）()]+", str(s or "")):
        x = _norm(x)
        if x:
            out.append(x)
    return out


def _label_parts(label: str) -> list:
    """仕入先のラベル「カラー：赤 / サイズ：M」を、値だけの断片にする。

    属性名（カラー・颜色分类など）は商品マスタに入っていないので落とす。

    値は商品マスタ側と同じ割り方（_parts）で細かくする。揃えないと
    「34*34cm39克（蜂窝系列）」がラベル側では1つの塊のままになり、
    完全一致では決まらない。そうなると部分一致まで落ちて、
    「灰色」が「浅灰色」にも当たってしまい、どちらか決められなくなる。
    実際、キッチンタオル4色のうち3色がこれで選び直しになっていた。
    """
    import re
    out = []
    # 「颜色：乳白色；规格：34*34cm39克」のように ； で並ぶ書き方もある
    for seg in re.split(r"[/／；;]+", str(label or "")):
        seg = seg.strip()
        if not seg:
            continue
        # 「颜色分类：蓝色」→「蓝色」。区切りが無ければそのまま
        for sep in ("：", ":"):
            if sep in seg:
                seg = seg.split(sep, 1)[1]
                break
        out.extend(_parts(seg))
    return out


def _drop_units(s: str) -> str:
    """数量の単位と、色名の「色」を落とす。

    「蓝色12粒」と「蓝12カプセル」のように、同じものでも単位の訳語が
    違ったり、色名に「色」が付いたり付かなかったりする。
    数と色の字だけ残せば、同じものは同じ形になる。
    """
    t = str(s or "")
    for w in sorted(_UNIT_WORDS, key=len, reverse=True):
        t = t.replace(w, "")
    return t.replace("色", "")


def _fits(want: str, parts: list) -> bool:
    """欲しい断片が、ラベルのどれかに当てはまるか。

    表記のゆれ（「白色2粒」と「白色 2粒装」など）で完全一致しないため、
    どちらかがもう一方を含んでいれば同じとみなす。
    単位の言い換え（粒／カプセル）も揃えてから比べる。
    """
    if any(want == p or want in p or p in want for p in parts):
        return True
    w = _drop_units(want)
    if not w:
        return False
    return any(w == _drop_units(p) for p in parts)


def match_sku(skus: list, color: str, size: str, spec: str = "") -> dict:
    """色・サイズから、どのSKUかを当てる。

    当たらなければ None を返す。**推測で近いものを返さない**。
    間違った色を発注するくらいなら、画面で選んでもらったほうがよい。

    商品マスタの書き方が仕入先と揃っていないので、
      1. 属性ごとに割って、全部そろうものを探す
      2. それで決まらなければ、いちばん特徴の出る先頭（たいてい色）だけで探す
    の順に絞る。どちらも1つに決まらなければ諦める。
    """
    # 探し方は2通り試す。仕様だけ → 色・サイズも足したもの、の順。
    #
    # 仕様は仕入先のページから写した中国語（「晨雾粉【防尘防水/站立式】」）
    # だが、色は自分たちが付けた日本語（「ピンク」）。両方を「全部そろう
    # もの」として求めると、日本語の色が中国語のラベルに当たらず、
    # 必ず全滅する。メイクブラシケースが毎回選び直しになっていた
    tries = []
    if _parts(spec):
        tries.append(_parts(spec))
    both = []
    for x in (color, size, spec):
        both.extend(_parts(x))
    if both and both not in tries:
        tries.append(both)
    if not tries or not skus:
        return None

    # 仕様が、ある選択肢の原文と丸ごと同じなら、それに決める。
    # 色と規格が同じ言葉（「无现货 / 无现货」と「无现货 / 样品专拍」）だと、
    # 断片ごとに見る下の探し方では、どれにも当たって1つに決まらない
    if spec:
        whole = [s for s in skus if s.get("label_raw") and _norm("".join(
            p.split(":", 1)[-1].split("：", 1)[-1]
            for p in str(s["label_raw"]).split(" / "))) == _norm(spec)]
        if len(whole) == 1:
            return whole[0]

    # 訳と原文の両方を候補にする。どちらかで当たればよい
    labels = []
    for s in skus:
        parts = _label_parts(s.get("label")) + _label_parts(s.get("label_raw"))
        if parts:
            labels.append((s, parts))
    if not labels:
        return None

    # 完全一致を先に見る。部分一致だけで絞ると、「蓝色」を探したときに
    # 「深蓝色（ダークブルー）」まで拾ってしまい、決まらなくなる
    def exact(w, parts):
        return any(w == p for p in parts)

    for want in tries:
        for test in (exact, _fits):
            # 1. 指定された属性がすべて当てはまるもの
            hit = [s for s, parts in labels if all(test(w, parts) for w in want)]
            if len(hit) == 1:
                return hit[0]

            # 2. 先頭の断片（色であることが多い）だけで絞る。
            #    「藍色12粒、HS-88」の HS-88 が仕入先のラベルに無い、という形で
            #    落ちることが多いため
            hit = [s for s, parts in labels if test(want[0], parts)]
            if len(hit) == 1:
                return hit[0]

    return None


def unmatched_reason(skus: list, color: str, size: str, spec: str = "") -> str:
    """決められなかった理由を、人が読める一文にする。

    「色・サイズがどれに当たるか決められませんでした」だけだと、
    毎回いちいち選ぶ理由が分からない。たいていは仕入先のページが
    色とサイズの2本立てで、商品マスタに片方しか書いていない、という形。
    当たった候補を並べて出せば、マスタに何を足せばよいか分かる。
    """
    wants = []
    for x in (spec, color, size):
        for w in _parts(x):
            if w not in wants:
                wants.append(w)
    if not wants or not skus:
        return ""

    labels = []
    for sk in skus:
        parts = _label_parts(sk.get("label")) + _label_parts(sk.get("label_raw"))
        if parts:
            labels.append((sk, parts))

    hit = [sk for sk, parts in labels if all(_fits(w, parts) for w in wants)]
    if len(hit) < 2:
        return ""
    names = [str(sk.get("label") or sk.get("label_raw") or "").strip()
             for sk in hit[:4]]
    more = f"ほか{len(hit) - 4}件" if len(hit) > 4 else ""
    return ("マスタの仕様「" + str(spec or color or size).strip() + "」は"
            f"{len(hit)}つに当てはまります（"
            + " ／ ".join(x for x in names + [more] if x) + "）。"
            "仕入先のページが色とサイズの2本立てで、マスタに片方しか"
            "入っていません。下で選んで発注すれば、その組み合わせを覚えます")


def inspect_options(raw) -> dict:
    """商品マスタに覚えた検品オプションを、リクエストに載せる形にする。"""
    import json as _json
    if isinstance(raw, str):
        try:
            raw = _json.loads(raw or "{}")
        except Exception:
            return {}
    out = {}
    for k in INSPECT_FLAGS:
        if raw and raw.get(k):
            # 仕様書には「1 =依頼する」と数字で書かれているが、
            # 実際に数値で送ると「文字列で指定してください」と断られる
            out[k] = "1"
    for k in INSPECT_TEXT:
        v = str((raw or {}).get(k) or "").strip()
        if v:
            out[k] = v
    return out


# 1回に投げる注文の数。仕様書（2026-09-24版）より。
# タオタロウは確定時に1商品ごとに1688へ金額を確認しに行くため、件数が増えると
# 往復の合計がゲートウェイの待ち時間（約20秒）を超えて504になる。
# 504のときは注文が作られたかどうかが応答から分からないので、
# そのまま再送すると二重に発注される。分けて投げる。
# 1回に送る行数。20行だとタオタロウの返事が30秒を超えることがあり、
# 注文は向こうで作られているのにこちらはTimeoutError、という形になる
# （2026-12-17に2回起きた）。小さく刻んで、1回を短く終わらせる
ORDER_CHUNK = 5
# 発注だけは長めに待つ。送り直せないので、待てるだけ待つ
ORDER_TIMEOUT = 120
# 「処理中です…30秒後にお試しください」で断られたときの待ちと回数
_BUSY_WAIT = 35
_BUSY_TRIES = 3


def create_orders(goods_list: list) -> dict:
    """注文を作成する。goods_list は1件以上。

    仕様書に data の中身の記載が無いため、返ってきた形から注文IDを
    拾えるだけ拾う。拾えなくても「作成された」ことは code=200 で分かるので、
    IDが取れない場合は out_id で照会し直せるようにしている。

    20件ずつに分けて投げる。途中で失敗したら、そこで止めて何件目までが
    通ったかを伝える。黙って続けると、作られたのか分からないまま次を
    投げることになる。
    """
    if not goods_list:
        raise TaotaroError("発注する商品がありません")

    oids: list = []
    raws: list = []
    ok_index: list = []     # 通った行の位置（1件ずつ送り直したときに要る）
    failed: list = []       # 弾かれた行。{"index", "out_id", "error"}
    for i in range(0, len(goods_list), ORDER_CHUNK):
        chunk = goods_list[i:i + ORDER_CHUNK]
        try:
            data = _order_chunk(chunk)
        except TaotaroError as e:
            # タオタロウは「goods_list.4」としか返さないので、どの商品か
            # 分からない。送った並びからSKUを引いて書き足す
            e.message = _name_goods_list(e.message, chunk)
            # 1688の最低数で弾かれたときは、その1行のせいで同じ便の
            # ほかの行まで送れなくなる（a017_1が300個に足りず、
            # 一緒に出した a017_hook も落ちた）。検査で止まった場合は
            # 注文は作られていないので、1件ずつ送り直して通る行だけ通す
            if len(chunk) > 1 and "最小発注数" in str(e.message):
                for j, g in enumerate(chunk):
                    try:
                        d1 = _request("/api/v1/orders",
                                      body={"goods_list": [g]},
                                      method="POST", timeout=ORDER_TIMEOUT)
                    except TaotaroError as e1:
                        failed.append({
                            "index": i + j,
                            "out_id": g.get("out_id") or "",
                            "error": _name_goods_list(e1.message, [g])})
                        continue
                    raws.append(d1)
                    ok_index.append(i + j)
                    for oid in _pick_oids(d1):
                        if oid not in oids:
                            oids.append(oid)
                continue
            # 返事が来なかっただけで、向こうでは注文が作られていること
            # がある（2026-12-17、20行で2回）。送り直すと二重になるので、
            # 送り直さずに管理番号で確かめる
            if "繋がりませんでした" in str(e.message):
                made, lost = _confirm_made(chunk)
                for j, g in enumerate(chunk):
                    if j in made:
                        ok_index.append(i + j)
                        for oid in made[j]:
                            if oid not in oids:
                                oids.append(oid)
                    else:
                        failed.append({
                            "index": i + j,
                            "out_id": g.get("out_id") or "",
                            "error": "返事が来ず、注文もできていません"})
                if lost:
                    # 確かめることすらできなかった。ここで止める
                    if i == 0:
                        raise
                    break
                continue
            if i == 0:
                raise
            # ここまでの注文は本当に作られている。例外で投げると呼び出し側が
            # 何も記録できず、タオタロウには注文があるのにこちらの発注履歴は
            # 空、という状態になる（残高切れで実際にそうなった）。
            # 作れた件数を返して、その分だけ記録してもらう
            return {
                "oids": oids,
                "raw": raws[0] if len(raws) == 1 else raws,
                "done": i,
                "error": (
                    f"{i}件目までは発注できましたが、{i + 1}件目以降で止まりました"
                    f"（{e.message}）。二重に発注しないよう、ここで止めています。"
                    f"この{i}件は発注履歴に残しました。原因を直してから、"
                    f"{i + 1}件目から先だけを発注してください。"),
            }
        raws.append(data)
        ok_index.extend(range(i, i + len(chunk)))
        for oid in _pick_oids(data):
            if oid not in oids:
                oids.append(oid)
    return {"oids": oids, "raw": raws[0] if len(raws) == 1 else raws,
            "done": len(goods_list), "ok_index": ok_index, "failed": failed,
            "error": ("発注できなかった行があります：" + "／".join(
                f"{x['out_id']} {x['error']}" for x in failed)) if failed else ""}


def _order_chunk(chunk: list) -> dict:
    """1回ぶんを送る。「処理中です」で断られたら、待ってもう一度送る。

    タオタロウは同じ商品を続けて頼むと「処理中です。しばらくお待ち
    ください。同一商品のご注文は、30秒後にお試しください。」と断る。
    断られた＝注文は作られていないので、送り直しても二重にならない。
    念のため、送り直す前に管理番号で確かめる。
    """
    for attempt in range(_BUSY_TRIES + 1):
        try:
            return _request("/api/v1/orders", body={"goods_list": chunk},
                            method="POST", timeout=ORDER_TIMEOUT)
        except TaotaroError as e:
            if "処理中" not in str(e.message) or attempt >= _BUSY_TRIES:
                raise
            time.sleep(_BUSY_WAIT)
            made, lost = _confirm_made(chunk)
            if made or lost:
                # 断られたはずなのに作られている（または確かめられない）。
                # 送り直すと二重になるので、ここで止める
                raise
    raise TaotaroError("タオタロウが混み合っています")


def _confirm_made(chunk: list) -> tuple:
    """返事が来なかった注文が、向こうで作られていないか管理番号で確かめる。

    返すのは ({行の位置: [注文ID]}, 確かめられなかったか)。
    直前に作られたものだけを見る（同じ管理番号の古い注文と混ざらないよう、
    数が合うものに限る）。
    """
    made: dict = {}
    for j, g in enumerate(chunk):
        out_id = str(g.get("out_id") or "").strip()
        if not out_id:
            continue
        try:
            found = find_orders_by_out_id(out_id, limit=5)
        except Exception:
            return made, True
        want = int(g.get("quantity") or g.get("num") or 0)
        for o in found:
            if want and int(o.get("quantity") or 0) != want:
                continue
            if o.get("sid"):
                continue        # もう配送依頼に入っている＝前の発注
            made.setdefault(j, []).append(o.get("oid"))
            break
    return made, False


def _name_goods_list(message: str, chunk: list) -> str:
    """「goods_list.4」をSKU名に書き直す。

    どの商品で止まったかが分からないと、一覧を上から数える作業になる。
    しかも、送る前に外した行があると位置がずれて別の商品を指す。
    なのでエラーに書いてある商品IDで引くことを優先し、
    引けなかったときだけ並び順で当てる。
    """
    import re

    text = str(message or "")

    # 商品IDで引く。これが当たれば位置に関係なく正しい
    by_id = ""
    for m in re.finditer(r"\d{8,}", text):
        pid = m.group(0)
        for g in chunk:
            if (str(g.get("product_id") or "") == pid
                    or str(g.get("sku_id") or "") == pid):
                by_id = str(g.get("out_id") or "").strip()
                break
        if by_id:
            break

    def _sub(m):
        n = int(m.group(1))
        name = by_id
        if not name and 0 <= n < len(chunk):
            g = chunk[n] or {}
            name = (str(g.get("out_id") or "").strip()
                    or str(g.get("url") or "")[:60])
        # 返ってくる番号は0から数えたもの。人には1から数えて見せる
        return f"{n + 1}番目（{name}）" if name else f"{n + 1}番目"

    out = re.sub(r"goods_list\.(\d+)", _sub, text)
    if by_id and by_id not in out:
        out = f"{by_id}：{out}"
    return out


def _pick_oids(data) -> list:
    """応答から注文IDらしきものを集める。形が違っても落ちないようにする。"""
    out = []

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if k in ("oid", "order_id", "id") and isinstance(v, (int, str)):
                    s = str(v).strip()
                    if s and s not in out:
                        out.append(s)
                else:
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(data)
    return out


def find_orders_by_out_id(out_id: str, limit: int = 20) -> list:
    """自社の管理番号で注文を探す。作成直後の確認と、発注済の突き合わせに使う。"""
    d = _request("/api/v1/orders", {"page": 1, "limit": limit,
                                    "out_id": (out_id or "").strip()})
    return [_order_brief(o) for o in (d.get("items") or [])]


def cancel_orders(order_ids: list) -> list:
    """買付開始前の注文を取り消す。実際に消えたIDが返る。

    渡した数より少ないことがある（買付が始まっていた分）ので、
    呼び出し側で件数を突き合わせること。
    """
    ids = ",".join([str(x).strip() for x in order_ids if str(x).strip()])
    if not ids:
        raise TaotaroError("取り消す注文がありません")
    d = _request("/api/v1/orders/cancel", body={"order_ids": ids}, method="POST")
    return [str(x) for x in (d.get("order_ids") or [])]


# ---------- 配送依頼の作成 ----------

# 使う便は2つだけに決めてある。一覧には16種類あるが、毎回選ぶと
# 押し間違いが起きるし、月額会員専用の便は選べる人が限られる。
#  ・船便   … TW快速船便（月額会員専用）
#  ・航空便 … 価格優先。どの便になるかは向こうが選ぶので、
#             備考で「安い航空便で」と伝える
SHIP_WAYS = {
    "sea": {
        "label": "船便（TW快速船便）",
        "delivery_name": "TW快速船便（月額会員専用）",
        "note": "",
    },
    "air": {
        "label": "航空便（価格優先）",
        "delivery_name": "価格優先",
        "note": "安い航空便でお願いします。",
    },
}

# どの便でも毎回入れる一言。急ぎで回しているため
SHIP_REMARK_ALWAYS = "急ぎです。"


def delivery_methods() -> dict:
    """選べる配送方法と、原産地シールの選択肢。

    delivery_name は表示名そのものを送る決まりなので、
    こちらで文字を作らず、必ずこの一覧から取る。
    """
    d = _request("/api/v1/send-orders/delivery-methods")
    return {"methods": d.get("methods") or [],
            "origin_flags": d.get("origin_flags") or []}


def addresses(kind: Optional[int] = None) -> list:
    """住所録。1＝届け先・2＝輸入者・3＝送り主。"""
    d = _request("/api/v1/addresses", {"type": kind})
    return d.get("items") or []


def calendar_days(start_date: str, end_date: str) -> list:
    """営業日カレンダー。start_date・end_date は YYYY-MM-DD（366日まで）。

    どちらも必須で、片方でも無いと400になる（2026-11-29版の仕様書）。
    返る type は 1＝営業日・2＝中国事務所の休日・3＝日本事務所の休日・
    4＝全社休日。remark に「春節」などの理由が入る日がある。
    """
    d = _request("/api/v1/calendar",
                 {"start_date": start_date, "end_date": end_date})
    rows = d if isinstance(d, list) else (d.get("items") or d.get("days")
                                          or d.get("list") or [])
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        day = str(r.get("date") or r.get("day") or r.get("calendar_date") or "")[:10]
        if not day:
            continue
        try:
            kind = int(r.get("type") or r.get("day_type") or 1)
        except (TypeError, ValueError):
            kind = 1
        out.append({"date": day, "type": kind,
                    "remark": str(r.get("remark") or r.get("memo") or "").strip()})
    out.sort(key=lambda x: x["date"])
    return out


def create_send_order(oids: list, way: str, address_id: int,
                      made_in_china_flag: int = 3,
                      importer_address_id: Optional[int] = None,
                      extra_note: str = "",
                      client_order_id: Optional[str] = None) -> dict:
    """配送依頼を作る。

    client_order_id は二重に作らないための鍵。同じ鍵で送り直しても
    新しい依頼は作られず、最初の結果が返る（duplicate が true）。
    通信が切れて「作られたのか分からない」ときに、そのまま送り直せる。
    """
    way_def = SHIP_WAYS.get(way)
    if not way_def:
        raise TaotaroError("配送方法は sea か air を指定してください")
    ids = [int(x) for x in oids if str(x).strip()]
    if not ids:
        raise TaotaroError("配送依頼に入れる注文がありません")

    remark = "　".join([x for x in
                        [SHIP_REMARK_ALWAYS, way_def["note"], (extra_note or "").strip()]
                        if x])[:1000]

    body = {
        "oids": ids,
        "delivery_name": way_def["delivery_name"],
        "address_id": int(address_id),
        "made_in_china_flag": int(made_in_china_flag),
        "remark": remark,
    }
    if importer_address_id:
        body["importer_address_id"] = int(importer_address_id)
    if client_order_id:
        body["client_order_id"] = str(client_order_id)[:64]

    d = _request("/api/v1/send-orders", body=body, method="POST")
    return {
        "sid": d.get("sid"),
        "oids": d.get("oids") or ids,
        "state": d.get("state"),
        "state_label": d.get("state_name") or SEND_ORDER_STATES.get(d.get("state"), ""),
        # 同じ鍵で送り直したときに true。二重に作られていない印
        "duplicate": bool(d.get("duplicate")),
        "delivery_name": way_def["delivery_name"],
        "remark": remark,
    }


# ---------- 残高・入出金・請求書 ----------


def balance() -> dict:
    """残高。発注の前に足りているか見るためのもの。"""
    d = _request("/api/v1/account/balance")
    return {
        "money": d.get("money"),
        "currency": d.get("currency") or "CNY",
        "updated_at": _ts(d.get("updated_at")),
    }


# 取引種別のうち、仕入原価として按分に回すもの。
# 「商品購入」は注文ごと、配送費は便ごとに出るので、集計の単位が違う
def _txn(x: dict) -> dict:
    money = x.get("money")
    return {
        "id": x.get("id"),
        "at": _ts(x.get("add_time")),
        # debit=引落（マイナス）、credit=入金
        "kind": x.get("kind"),
        "action": x.get("action_name"),
        "money": money,
        "balance_after": x.get("account_money"),
        "exchange_rate": x.get("exchange_rate"),
        "exchange_money": x.get("exchange_money"),
        # ここが肝。明細が注文・配送依頼に1対1で紐づくので突合できる
        "oid": x.get("oid"),
        "sid": x.get("sid"),
        "sn": x.get("sn"),
        "product_total_price": x.get("product_total_price"),
        "service_charge": x.get("service_charge"),
        "remark": x.get("remark"),
    }


def transactions(page: int = 1, limit: int = 50,
                 start_time: Optional[int] = None,
                 end_time: Optional[int] = None) -> dict:
    """入出金明細。会計との突合と、便ごとの実額を取るのに使う。"""
    d = _request("/api/v1/account/transactions", {
        "page": page, "limit": limit,
        "start_time": start_time, "end_time": end_time,
    })
    return {
        "items": [_txn(x) for x in (d.get("items") or [])],
        "page": d.get("page") or page,
        "has_more_pages": bool(d.get("has_more_pages")),
    }


def transactions_for(sid: int, max_pages: int = 6) -> list:
    """ある配送依頼に紐づく明細だけを集める。

    絞り込みの条件が仕様書に無いので、新しいほうから何ページか見て
    sid が一致するものを拾う。便は新しいものを扱うことがほとんどなので、
    これで足りる（見つからなければページを増やす）。
    """
    out = []
    for page in range(1, max_pages + 1):
        d = transactions(page=page, limit=100)
        for x in d["items"]:
            if str(x.get("sid") or "") == str(sid):
                out.append(x)
        if not d["has_more_pages"]:
            break
    return out


def invoice(sid: int) -> dict:
    """請求書PDFのダウンロード先。

    URLは期限付きなので、受け取ったらすぐ落として自社側で保管する
    （仕様書にもそう書かれている）。まだ生成されていないことがあるので、
    status を見て呼び出し側で分ける。
    """
    d = _request(f"/api/v1/send-orders/{int(sid)}/invoice")
    inv = d.get("invoice") or {}
    return {
        "ready": int(inv.get("status") or 0) == 200,
        "status": inv.get("status"),
        "message": inv.get("msg") or "",
        "url": inv.get("url") or "",
        "expires_in": inv.get("exp"),
        "shipping_info": d.get("shipping_info") or [],
    }


def invoice_file(sid: int) -> tuple:
    """請求書の中身を取ってくる。(ファイル名, bytes) を返す。

    仕様書には「請求書PDF」と書かれているが、実際に落ちてくるのは
    いつも手で添付してもらっているインボイスのExcelそのもので、
    箱ごとの寸法・重量（箱规）と、箱と注文の対応（箱单）まで入っている。
    拡張子は中身を見て決める。決め打ちにすると、PDFに戻ったときに壊れる。
    """
    import urllib.request

    inv = invoice(sid)
    if not inv["ready"] or not inv["url"]:
        raise TaotaroError(inv["message"] or "請求書がまだ発行されていません")
    try:
        req = urllib.request.Request(inv["url"], headers={
            "User-Agent": "china-import-tool/1.0"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
            raw = res.read()
    except Exception as e:
        raise TaotaroError(f"請求書を取得できませんでした（{type(e).__name__}）")
    if not raw:
        raise TaotaroError("請求書が空でした")
    ext = "pdf" if raw[:5] == b"%PDF-" else ("xlsx" if raw[:2] == b"PK" else "bin")
    return (f"{sid}.{ext}", raw)


def invoice_workbook(sid: int) -> bytes:
    """請求書のExcelを取ってくる。仕入管理の取り込みで使う。"""
    name, raw = invoice_file(sid)
    if not name.endswith(".xlsx"):
        raise TaotaroError(
            "この便の請求書はExcelではありませんでした。"
            "お手元のインボイスを使ってください")
    return raw
def list_orders(page: int = 1, limit: int = 100,
                start_time: Optional[int] = None) -> dict:
    """注文の一覧。発注済との突き合わせに使う。"""
    d = _request("/api/v1/orders", {"page": page, "limit": limit,
                                    "start_time": start_time})
    return {"items": [_order_brief(o) for o in (d.get("items") or [])],
            "has_more_pages": bool(d.get("has_more_pages"))}


def order_match_row(o: dict) -> dict:
    """注文1件を、荷受けの照合に渡せる形にする。

    管理番号を入れずに出した古い注文は out_id が空なので、
    URLと色・サイズで引くしかない。荷受けと同じ照合を通せば、
    同じURLの色違いも見分けられる。
    """
    props = o.get("sku_props") or []
    return {
        "buy_url": (o.get("url") or "").strip(),
        "supplier_spec": _prop(props, _COLOR_KEYS),
        "size": _prop(props, _SIZE_KEYS),
        "customer_memo": str(o.get("out_id") or "").strip(),
        "name_cn": o.get("title") or "",
    }


def send_order_states(pages: int = 3) -> dict:
    """便ごとの状態。注文が届いたかどうかの判定に使う。"""
    out = {}
    for page in range(1, max(1, pages) + 1):
        d = list_send_orders(page=page, limit=100)
        for x in d.get("items") or []:
            if x.get("sid") is not None:
                out[x["sid"]] = x.get("state")
        if not d.get("has_more_pages"):
            break
    return out


# ---------- 試算・判定（2026-09-24 提供開始） ----------
#
# 上流（1688・淘宝）に一切アクセスしない。数字を入れると数字が返るだけなので
# 速く、リサーチ権限も要らない。
#   quote     … 日本での売価から、工場に払える上限を逆算
#   screening … 日本に入れるのに認証が要るか（電安法・電波法・食衛法・PSC・薬機法）
#   freight   … ルート別の1個あたり国際送料
#
# 応答の形は実物を見ていないので、こちらで組み替えない。そのまま画面へ渡す。


def tools_quote(payload: dict) -> dict:
    """売価から、工場に払える上限を逆算する。

    採算が取れないと allowance_cny が null で返る。「仕入値0でも赤字」
    という意味なので、0として扱わないこと（仕様書の注意）。
    """
    if not payload.get("price_jpy"):
        raise TaotaroError("日本での売価（円）を入れてください")
    return _request("/api/v1/tools/quote", body=payload, method="POST")


def tools_screening(payload: dict) -> dict:
    """日本に入れるのに認証が要るかを見る。

    power と wireless は文字列（none / usb / battery / ac、
    none / bt / wifi / other）。真偽値で送るとエラーになる。
    """
    if not (payload.get("product_name") or "").strip():
        raise TaotaroError("商品名を入れてください")
    return _request("/api/v1/tools/screening", body=payload, method="POST")


def tools_freight(payload: dict) -> dict:
    """ルート別の1個あたり国際送料。

    荷姿がルートの上限を超えるものは比較から外れ、blocked_routes に
    理由つきで入る（送れないルートの値段は出さない）。
    """
    return _request("/api/v1/tools/freight", body=payload, method="POST")


def _box_ref_parts(ref, total: int) -> list:
    """box_ref を [(箱番号, 数量), ...] にほどく。

    1箱に収まるときは箱番号だけ（"11"）、分かれるときは
    「箱/数#箱/数」（"1/80#11/20"）で入ってくる。
    """
    s = str(ref or "").strip()
    if not s:
        return []
    out = []
    for part in s.split("#"):
        part = part.strip()
        if not part:
            continue
        if "/" in part:
            no, _, qty = part.partition("/")
            try:
                out.append((int(no), int(qty)))
            except ValueError:
                continue
        else:
            try:
                out.append((int(part), int(total)))
            except ValueError:
                continue
    return out


def send_order_boxes(sid: int) -> dict:
    """配送依頼の箱と、その中身を返す。

    インボイスができると箱ごとの情報が入る（2026-10-27版）。
    これが取れればインボイスのExcelを読む必要がない。
    """
    x = get_send_order(sid, raw=True)
    boxes = {}
    for b in (x.get("boxes") or []):
        try:
            no = int(b.get("box_no"))
        except (TypeError, ValueError):
            continue
        boxes[no] = {
            "box_no": no,
            "express_no": b.get("express_no"),
            "length_cm": b.get("length_cm"),
            "width_cm": b.get("width_cm"),
            "height_cm": b.get("height_cm"),
            "weight_kg": b.get("weight_kg"),
            "items": [],
        }

    unknown = []
    for o in (x.get("orders") or []):
        qty = int(o.get("goods_num") or 0)
        parts = _box_ref_parts(o.get("box_ref"), qty)
        if not parts:
            unknown.append({"oid": o.get("oid"), "out_id": o.get("out_id") or "",
                            "name_cn": o.get("goods_name") or "", "qty": qty})
            continue
        for no, n in parts:
            box = boxes.get(no)
            if box is None:
                # 箱の一覧に無い番号。倉庫の書き間違いもあるので拾っておく
                box = boxes.setdefault(no, {
                    "box_no": no, "express_no": None, "length_cm": None,
                    "width_cm": None, "height_cm": None, "weight_kg": None,
                    "items": [],
                })
            box["items"].append({
                "oid": o.get("oid"),
                "sku": str(o.get("out_id") or "").strip(),
                "buy_url": (o.get("goods_url") or "").strip(),
                "name_cn": o.get("goods_name") or "",
                "asin": (o.get("asin") or "").strip(),
                "fnsku": (o.get("fnsku") or "").strip(),
                # 仕様（色・サイズ）。付属品を本体と同じ管理番号で発注していると、
                # 管理番号・FNSKUでは本体と見分けられず、ここでしか分からない
                # （a021 のチューブ絞りが a021_stand として数えられていた）
                "spec": " / ".join(str(p.get("value") or "")
                                   for p in (o.get("good_skus") or [])),
                "qty": n,
            })

    return {
        "sid": x.get("sid"),
        "sn": x.get("sn"),
        "state": x.get("state"),
        "boxes_ready": bool(x.get("boxes_ready")),
        "box_count": x.get("box_count"),
        "boxes": [boxes[k] for k in sorted(boxes)],
        # 箱が決まっていない注文。インボイス作成前はここに全部入る
        "unassigned": unknown,
    }
