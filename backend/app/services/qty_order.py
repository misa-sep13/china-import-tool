"""初回発注数の答えから、そのままタオタロウへ初回発注する。

ゆなさんが状況確認シートで「何個・VINEは要るか」を答えたら、
発注画面と同じ下調べ（order-preview）と送信（order-submit）を
サーバーで続けて行う。備考・検品オプション・FBAの指定は、画面と
同じく商品マスタから入る。

止めるところ
  ・出品の準備（❶）や商品マスタ登録（❷）がまだ → 待つ。10分おきに見直し、
    揃ったら発注する（retry_waiting）
  ・下調べで色が決まらない・在庫が足りないなど → 発注しない。理由を知らせる
  ・送ったが断られた（最低ロットなど） → 理由を知らせる

止まったものは自動では送り直さない。タオタロウ側で注文ができたか
分からないまま送り直すと、二重に発注してしまうため。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import bindparam, text as sa_text
from sqlalchemy.orm import Session

from app.models.amazon_listing import AmazonListing, AmazonListingChild
from app.models.product import Product
from app.models.qty_ask import QtyAsk

logger = logging.getLogger(__name__)

# 待つのは2週間まで。それより古い答えで黙って発注されると驚くので、
# 期限を過ぎたものは止めて知らせる
WAIT_DAYS = 14


class _Wait(Exception):
    """まだ発注できない（揃っていない）。あとで見直す。"""


class _Stop(Exception):
    """発注しない。人が見る。"""


def _answer(r: QtyAsk) -> dict:
    try:
        d = json.loads(r.answer or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _claim(db: Session, ask_id: int, from_states: tuple) -> bool:
    """送る札を取る。同じ答えを2か所から同時に発注しないため。

    答えた直後の発注と10分おきの見直しが重なっても、札を取れた
    1か所だけが送る。
    """
    n = db.execute(sa_text(
        "UPDATE qty_asks SET order_state = 'ordering' "
        "WHERE id = :id AND COALESCE(order_state, '') IN :st"
    ).bindparams(bindparam("st", expanding=True)),
        {"id": ask_id, "st": list(from_states)}).rowcount
    db.commit()
    return bool(n)


# 発注画面（TaotaroOrderModal.jsx の VIDEO_REQ）と同じ文面にしておく。
# 動画撮影の項目はAPIに無く、現場の人が読む「その他のご要望」に書いて頼む
VIDEO_REQ = "動画撮影をお願いします。開封・全体・動作等が分かるもので商品紹介動画として使えるレベルのもの"


def main_key(ans: dict) -> str | None:
    """メインの色。いちばん多く頼む色（同じ数なら先に並んでいるほう）。"""
    best = None
    for k, v in ans.items():
        n = int((v or {}).get("qty") or 0)
        if n and (best is None or n > int(ans[best].get("qty") or 0)):
            best = k
    return best


def first_inspect(ans: dict, key: str, base) -> dict:
    """初回だけのオプションを足す。商品マスタには覚えさせない（2回目からは付けない）。

    ・メインの色：動画撮影（商品紹介動画に使う。1色分でよい）
    ・VINEに出す色：全量開封検品
    """
    out = dict(base or {})
    v = ans.get(key) or {}
    if v.get("open", bool(v.get("vine"))):
        out["var10"] = "1"
    video = v["video"] if "video" in v else key == main_key(ans)
    cur = str(out.get("var7") or "").strip()
    if video and VIDEO_REQ not in cur:
        out["var7"] = f"{VIDEO_REQ}／{cur}" if cur else VIDEO_REQ
    return out


def _check_double(db: Session, r: QtyAsk, targets: list) -> None:
    """手で先に頼んであれば止める。タオタロウを読めないうちは発注しない。"""
    from app.services import qty_manual
    try:
        orders = qty_manual.taotaro_orders(qty_manual.since_of(r))
    except Exception as e:
        raise _Wait(f"二重に発注しないための確認で、タオタロウの注文を読めませんでした（{e}）")
    done = qty_manual.done_of(db, r, orders)
    hit = {k: done[k] for _, _, k in targets if k in done}
    if hit:
        raise _Stop("もう発注してあります：" + qty_manual.words(hit)
                    + "。二重になるので発注していません")


def _targets(db: Session, r: QtyAsk) -> list:
    """答えの色ごとの数を、商品マスタのSKUに当てる。[(sku, qty, 色)]"""
    ans = _answer(r)
    want = {k: (v or {}).get("qty") for k, v in ans.items()
            if (v or {}).get("qty") not in (None, "", 0)}
    if not want:
        raise _Stop("発注数が0なので、発注するものがありません")
    lst = (db.query(AmazonListing)
           .filter(AmazonListing.research_id == r.research_id).first())
    if lst is None:
        raise _Wait("出品の準備（❶ SKUとJANを決める）がまだです")
    kids = [c for c in (db.query(AmazonListingChild)
                        .filter(AmazonListingChild.listing_id == lst.id)
                        .order_by(AmazonListingChild.sort_order,
                                  AmazonListingChild.id).all())
            if (c.sku or "").strip()]
    if not kids:
        raise _Wait("出品の準備（❶）でSKUがまだ決まっていません")
    out = []
    for key, qty in want.items():
        if key == "":
            # 色の無い商品。子が1つならそれ
            if len(kids) != 1:
                raise _Stop("色の無い商品として答えましたが、SKUが"
                            f"{len(kids)}つあります。発注画面から頼んでください")
            hit = kids[0]
        else:
            hits = [c for c in kids if (c.axis1 or "").strip() == key.strip()]
            if len(hits) != 1:
                raise _Stop(f"「{key}」に当たるSKUが見つかりません"
                            "（色名を変えましたか？）。発注画面から頼んでください")
            hit = hits[0]
        try:
            n = int(qty)
        except (TypeError, ValueError):
            raise _Stop(f"「{key or '本体'}」の数が数字ではありません")
        out.append((hit.sku.strip(), n, key))
    for sku, _, _ in out:
        if not db.query(Product).filter(Product.sku == sku).first():
            raise _Wait("商品マスタ登録（❷ 📦 商品マスタに登録）がまだです"
                        f"（{sku} がありません）")
    return out


def _do_order(db: Session, r: QtyAsk) -> str:
    """下調べして、全部通れば送る。送った中身を返す。"""
    from app.api.routes import taotaro as tr
    from app.services import taotaro

    if not taotaro.is_configured():
        raise _Stop("タオタロウのトークンが未設定です")
    targets = _targets(db, r)
    _check_double(db, r, targets)
    ans = _answer(r)
    key_of = {sku: key for sku, _, key in targets}

    items = []
    for sku, qty, _ in targets:
        p = db.query(Product).filter(Product.sku == sku).first()
        items.append(tr.PreviewItem(
            sku=sku, qty=qty, buy_url=(p.buy_url or ""), name=(p.name or ""),
            color=(p.color or ""), size=(p.size or ""), spec=(p.spec or "")))
    pv = tr.order_preview(tr.PreviewRequest(items=items), db)
    bad = [x for x in pv["items"] if not x.get("ok")]
    if bad:
        raise _Stop("下調べで止まりました：" + "／".join(
            f"{x.get('sku')} {x.get('error') or '確認が要ります'}" for x in bad))

    extra = (r.note or "").strip()
    sub = []
    for x in pv["items"]:
        remark = " / ".join([s for s in [x.get("note") or "", extra] if s])
        sub.append(tr.SubmitItem(
            sku=x["sku"], qty=int(x["qty"]), buy_url=x.get("buy_url") or "",
            title=x.get("title") or x.get("name") or x["sku"],
            platform=x["platform"], product_id=int(x["product_id"]),
            sku_id=str(x["chosen"]["sku_id"]), remark=remark,
            origin_sku=x.get("origin_sku") or x["sku"],
            origin_qty=x.get("origin_qty"),
            is_accessory=bool(x.get("is_accessory")),
            asin=x.get("asin") or "", fnsku=x.get("fnsku") or "",
            # 初回発注はAmazon（FBA）行き。発注画面と同じ既定
            fba=1,
            # 付属品の行には付けない（本体の色ごとに頼むもの）
            inspect=(x.get("inspect") or {}) if x.get("is_accessory") or x["sku"] not in key_of
            else first_inspect(ans, key_of[x["sku"]], x.get("inspect")),
            remember_sku=True, remember_inspect=False))
    try:
        res = tr.order_submit(tr.SubmitRequest(items=sub), db=db,
                              via="初回発注（自動）")
    except Exception as e:
        msg = getattr(e, "detail", None) or str(e)
        raise _Stop(f"タオタロウに断られました：{msg}"
                    "（注文ができていないか、タオタロウの画面で確かめてください）")
    if res.get("failed") or res.get("error"):
        raise _Stop(f"一部が通りませんでした（{res.get('ordered')}/{res.get('sent')}行）："
                    f"{res.get('error') or ''}"
                    "（通った分は発注済みに入っています。残りは発注画面から）")
    return "、".join(f"{x.sku}×{x.qty}" for x in sub)


def try_order(db: Session, ask_id: int, from_states=("", "waiting_master")) -> str:
    """1件を発注まで進める。戻り値は進み具合（order_state）。"""
    r = db.query(QtyAsk).filter(QtyAsk.id == ask_id).first()
    if r is None or r.answered_at is None or r.is_cancelled:
        return ""
    if not _claim(db, ask_id, tuple(from_states)):
        return r.order_state or ""
    db.refresh(r)
    state, note = "", ""
    try:
        note = _do_order(db, r)
        state = "ordered"
        r.ordered_at = datetime.now(timezone.utc)
    except _Wait as e:
        state, note = "waiting_master", str(e)
        ans_at = r.answered_at
        if ans_at and ans_at.tzinfo is None:
            ans_at = ans_at.replace(tzinfo=timezone.utc)
        if ans_at and datetime.now(timezone.utc) - ans_at > timedelta(days=WAIT_DAYS):
            state = "stopped"
            note = f"{WAIT_DAYS}日待っても揃わなかったので止めました：{e}"
    except _Stop as e:
        state, note = "stopped", str(e)
    except Exception as e:                      # 思わぬ失敗も止めて知らせる
        logger.warning(f"[qty-order] {ask_id} で失敗: {e}")
        state, note = "stopped", f"思わぬ失敗です：{e}（タオタロウの画面で注文の有無を確かめてください）"
    prev_note = r.order_note or ""
    r.order_state, r.order_note = state, note
    db.commit()
    # 待ちのまま同じ理由なら、10分おきに鳴らさない
    if not (state == "waiting_master" and prev_note == note):
        _notify(r)
    return state


def _head(r: QtyAsk) -> str:
    return ((r.sku + "　") if r.sku else "") + (r.name or "")


def _option_words(ans: dict) -> str:
    """付けたオプションを言葉にする。"""
    op, vd = [], []
    for k, v in ans.items():
        if not (v or {}).get("qty"):
            continue
        x = first_inspect(ans, k, {})
        if x.get("var10"):
            op.append(k or "本体")
        if x.get("var7"):
            vd.append(k or "本体")
    return "　".join([f"動画撮影：{'・'.join(vd) or 'なし'}",
                     f"全量開封検品：{'・'.join(op) or 'なし'}"])


def _notify(r: QtyAsk) -> None:
    from app.services import chatwork
    ans = _answer(r)
    vine = [k or "本体" for k, v in ans.items() if (v or {}).get("vine")]
    if r.order_state == "ordered":
        title = "初回発注しました"
        lines = [_head(r), r.order_note or "",
                 ("VINE：" + "・".join(vine)) if vine else "VINE：なし",
                 _option_words(ans)]
    elif r.order_state == "waiting_master":
        title = "初回発注：登録待ち"
        lines = [_head(r), r.order_note or "",
                 "済んだら自動で発注します（10分おきに見ています）。"]
    else:
        title = "初回発注が止まりました"
        lines = [_head(r), r.order_note or "", "発注画面から頼んでください。"]
    try:
        chatwork.notify_work(title, lines)
    except Exception as e:
        logger.warning(f"[qty-order] チャットワークに送れません: {e}")
    # 止まったとき・発注したときはゆなさんの手元にも
    if r.order_state in ("ordered", "stopped"):
        try:
            from app.services import line_links, secretary_line
            if secretary_line.is_configured():
                mark = "✅" if r.order_state == "ordered" else "⚠️"
                stop = r.order_state == "stopped"
                secretary_line.push(
                    f"{mark} {title}\n" + "\n".join(x for x in lines if x)
                    + ("\n\n▼発注画面\n" + line_links.app("")
                       + "\n▼頼み終わったら片付ける\n" + line_links.app("work-status")
                       if stop else "\n\n▼発注済みリスト\n" + line_links.app("?tab=history")))
        except Exception as e:
            logger.warning(f"[qty-order] LINEに送れません: {e}")


def retry_waiting(db: Session) -> dict:
    """登録待ちのものを見直す。揃っていれば発注する。"""
    ids = [x.id for x in db.query(QtyAsk.id)
           .filter(QtyAsk.order_state == "waiting_master",
                   QtyAsk.is_cancelled == 0).all()]
    done = {}
    for i in ids:
        s = try_order(db, i, from_states=("waiting_master",))
        done[s] = done.get(s, 0) + 1
    return {"checked": len(ids), **done}
