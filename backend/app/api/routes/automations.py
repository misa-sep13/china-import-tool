"""いま自動で動いているものの一覧。

機能が増えるほど「何が勝手に動いていて、何を自分でやるのか」が
分からなくなる。画面に並べて、切れるものは切れるようにしておく。

並びはサーバー側で持つ。画面に書くと、巡回に足したのに一覧へ
書き忘れる（逆も起きる）。
"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.settings import OrderSettings

router = APIRouter(prefix="/automations", tags=["automations"])


# area: amazon / rakuten / both
# every: 動く間隔。画面にそのまま出す
_JOBS = [
    {
        "id": "rakuten_stock_sync", "link": "/rakuten/stock", "area": "rakuten", "every": "1分",
        "name": "受注を見て在庫を減らす",
        "what": "楽天の受注を拾って単品在庫を減らし、セット在庫を組み直して"
                "RMSへ戻します。キャンセルは在庫を戻します。",
    },
    {
        "id": "rms_stock_pull", "link": "/rakuten/stock", "area": "rakuten", "every": "1分",
        "name": "RMSから在庫を読み戻す",
        "what": "楽天側の在庫数をツールへ取り込みます。"
                "セットの構成品になっている単品は上書きしません。",
    },
    {
        "id": "delayed_cancel", "link": "/rakuten/orders", "area": "rakuten", "every": "30分",
        "name": "遅れて入るキャンセルを拾う",
        "what": "受注が後から取り消されていないかRMSで確かめ、在庫を戻します。",
    },
    {
        "id": "month_end_inventory", "link": "/accounting", "area": "both", "every": "1分（月末だけ）",
        "name": "月末の在庫を確定する",
        "what": "在庫はいまの値しか残らないので、月末に期末在庫として写し取ります。"
                "押し忘れるとその月の棚卸高が出せません。",
    },
    {
        "id": "send_order_watch", "link": "/rakuten/shipping", "area": "rakuten", "every": "10分",
        "name": "配送依頼の状態を知らせる",
        "what": "「お支払い待ち」「出荷待ち」「出荷済み」に変わったらチャットワークへ流します。"
                "支払いのお願いはメールで来るので、気づくのが遅れていました。"
                "FBA宛の便は、支払い待ちになったときと、支払いが済んでインボイスも"
                "できたときにLINEへ送ります。リンクを開いて1回押すと、納品プランの作成から"
                "輸送箱ラベルまで進みます（支払いと、ラベルをWeChatで送るのは人です）。",
    },
    {
        "id": "delivery_watch", "link": "/rakuten/shipping", "area": "rakuten", "every": "10分",
        "name": "配達が終わった便を入荷する",
        "what": "タオタロウの追跡が「配達完了」になったら、配送依頼を取り込んで"
                "在庫に入れ、LINEで知らせます。FBA宛の便は触りません。"
                "照合できない行があれば止めて理由を知らせます。",
        "switch": "auto_receive_on_delivery",
    },
    {
        "id": "permit_cost", "link": "/import-permits", "area": "rakuten", "every": "毎日 深夜2時すぎ",
        "name": "輸入許可書を拾って原価を出す",
        "what": "通関業者のメールから許可書を取り込み、どの便のものかを"
                "貨物重量と箱数で当て、インボイスをAPIで落として原価を計算・保存します。"
                "SKUに当たらない行があるものは止めます。航空便（EMS・OCS）は"
                "商品原価に配らないので、何もせず飛ばします。",
        "switch": "auto_cost_from_permit",
    },
    {
        "id": "fill_amazon_ids", "link": "/products", "area": "amazon", "every": "6時間",
        "name": "ASIN・FNSKUを埋める",
        "what": "出品済みなのにASIN・FNSKUが空のSKUを、Amazonから読んで入れます。"
                "自己発送はFBA在庫の取り込みに出てこないので、ここが唯一の入り口です。",
    },
    {
        "id": "image_intake", "link": "/research", "area": "amazon", "every": "10分",
        "name": "届いた商品画像を取り込む",
        "what": "チャットワークの画像制作依頼の部屋に画像が届いたら取り込み、"
                "並びの案（2枚目はサイズ・素材の画像）を作ってLINEで知らせます。"
                "Amazonへは、LINEのリンク先で押すまで送りません。",
    },
    {
        "id": "taotaro_inquiry", "link": "/orders", "area": "both", "every": "10分",
        "name": "タオタロウの問い合わせを知らせる",
        "what": "検品で色違いなどが見つかると、タオタロウが問い合わせを出します。"
                "未読のまま2時間たつと届くメールを読み、商品名・SKU・問い合わせの"
                "中身をLINEで知らせます。返事はタオタロウの画面でします"
                "（APIにもメールにも返事の口がありません）。",
    },
    {
        "id": "taotaro_qty_watch", "link": "/orders", "area": "both", "every": "1日1回",
        "name": "タオタロウの数と発注済を突き合わせる",
        "what": "タオタロウ側で数を増やされることがあります（最低ロットに"
                "届かず、5で頼んだ靴カバーが10になっていました）。こちらからは"
                "見えないので発注済がずれ、本体だけ増えて付属品の袋が足りない、"
                "ということが起きます。直近10日の注文数とツールの発注済を"
                "比べ、違うものだけLINEで知らせます。数は勝手に書き換えません"
                "（こちらの打ち間違いのこともあるため）。",
    },
    {
        "id": "reconcile_watch", "link": "/research", "area": "amazon", "every": "1日1回",
        "name": "記録と実物を突き合わせる",
        "what": "外注さんが目で見て気づいていたずれを拾います。採用・発注済なのに"
                "画像の依頼が出ていない／ツールでは発注済なのにタオタロウに注文が無い"
                "（APIに断られていた）／付属品の1688のURLが空・セット商品の納品時の"
                "指示が空／出品して3日たってもASINが付かない。新しく見つかったものだけ"
                "LINEで知らせます。直すのは人です。",
    },
    {
        "id": "order_shipped_watch", "link": "/orders", "area": "amazon", "every": "1日1回",
        "name": "納品済みの発注を発注済から外す",
        "what": "Amazonへ発送した荷物はその時点でFBA在庫の「納品中」に入ります。"
                "発注済に残すと同じ荷物を二重に数え、全在庫が多く見えて発注が"
                "止まります。納品実績と数がぴったり合う発注を納品済みにします。"
                "納品数が発注数に足りない行は、欠品・破損の可能性があるので"
                "自動では消さず、発注画面の候補に残します。",
    },
    {
        "id": "amazon_daily_sales", "link": "/amazon-sales", "area": "amazon", "every": "1日1回",
        "name": "日別の販売数をためる",
        "what": "季節商品の判定に去年の同じ時期と比べるため、今日の実績を残します。",
    },
    {
        "id": "product_images", "link": "/products", "area": "amazon", "every": "商品マスタを開いたとき",
        "name": "商品画像を取り込む",
        "what": "画像が空のSKUのぶんだけ、AmazonのカタログからURLを拾って入れます。",
    },
    {
        "id": "secretary_line", "link": "/secretary", "area": "both", "every": "毎朝1通",
        "name": "秘書の知らせ（LINE）",
        "what": "その日のやることと、期限を過ぎているものを1通にまとめて送ります。",
    },
    {
        "id": "taotaro_video", "link": "/rakuten/shipping", "area": "both", "every": "20分",
        "name": "タオタロウの動画をチャットワークへ",
        "what": "検品の動画がメールで届いたら、そのまま転送します。",
    },
    {
        "id": "bank_mf_sync", "link": "/accounting", "area": "both", "every": "1日1回",
        "name": "卸への出金をマネーフォワードから入れる",
        "what": "楽天銀行の入出金明細をマネーフォワードから読み、卸4社への"
                "出金だけを取り込みます（直近120日を毎回見ます）。"
                "月初にCSVを落として入れる作業の代わりです。"
                "何度流しても同じ出金は増えません。"
                "三井住友カード（建設用）は物販に入れないので触りません。",
        "switch": "auto_bank_from_mf",
    },
    {
        "id": "card_mf_sync", "link": "/accounting", "area": "both", "every": "1日1回",
        "name": "カードの利用明細をマネーフォワードから入れる",
        "what": "UPSIDER（物販用）の利用明細をマネーフォワードから読み、"
                "損益表のカード費目に入れます（直近120日を毎回見ます）。"
                "月ごとにCSVを落として入れる作業の代わりです。"
                "CSVを入れた月はCSVを優先するので、二重にはなりません。"
                "三井住友カード（建設用）は物販に入れないので触りません。",
        "switch": "auto_card_from_mf",
    },
    {
        "id": "freight_sync", "link": "/accounting?tab=freight", "area": "both", "every": "1日1回",
        "name": "便ごとの費用を取り込む",
        "what": "配送依頼（便）ごとの国内運賃・国際運賃・代行料・通関手数料を"
                "タオタロウから読み、出荷日の月で数えます。月次サマリーと"
                "損益表の送料はここから積んでいるので、止まるとその月から抜けます。"
                "何度流しても同じ便は増えません。",
    },
    {
        "id": "freight_watch", "link": "/secretary", "area": "both", "every": "1時間ごと",
        "name": "未取込の便をやることへ立てる",
        "what": "商品ごとの原価に配れていない便を数えて「○月の便を仕入管理に"
                "入れる」を立てます。インボイスのどの行がどのSKUかは人が"
                "見るしかないので、立て忘れを無くすだけです。取り込めば消えます。"
                "立てるのは配達が終わった便だけ（許可書が届けば原価は自動で"
                "出るので、着く前から並べても何もできません）。"
                "航空便（EMS・OCS）は商品原価に配らないので立てません。",
    },
    {
        "id": "ads_ops", "link": "/ads", "area": "amazon", "every": "毎朝7時〜・毎時",
        "name": "Amazon広告の自動運用",
        "what": "広告レポートを日ごとに取り込み、新商品の入札（クリック0なら少しずつ上げる）・"
                "予算切れへの対応・昇格（オート→フレーズ/商品→完全一致）・除外・アーカイブ・"
                "毎週のTACOS調整・広告費の暴走の見張りを動かします。処理ごとに"
                "「止める／送らない試し／送る」を広告の画面で切り替えます（初めは全部送らない試し）。",
    },
    {
        "id": "t4s_cost", "link": "/products", "area": "amazon", "every": "1時間ごと",
        "name": "tool4sellerに原価を入れる",
        "what": "商品マスタの原価（送料・輸入税込み）を、tool4sellerのコストセンターの"
                "「仕入れ単価」に入れます。物流単価は0にします（原価に送料まで"
                "入っているので、二重になるため）。違うSKUだけ送ります。"
                "過去の期間に別のコストを入れていなければ、過去の粗利もこの値で計算されます。",
        "switch": "auto_t4s_cost",
    },
    {
        "id": "ads_after_vine", "link": "/ads", "area": "amazon", "every": "1日1回",
        "name": "Vineでレビューが付いたら広告を始める",
        "what": "Vineで出荷された商品のレビューを見て、付いたらオートの広告"
                "（1日200円・入札16円・ダウンのみ）を始めます。"
                "最初は「知らせるだけ」で、広告の画面の「開始」を押したときだけ作ります。"
                "同じ商品の広告がもうあれば作りません。",
    },
    {
        "id": "rakuten_growth", "link": "/rakuten/growth", "area": "rakuten", "every": "1時間ごと",
        "name": "楽天RPPの見張り・SSクーポンの自動作成",
        "what": "在庫0になった商品の広告を止め（拡張機能が実行）、在庫が戻ったら再開します。"
                "クリックの暴走や、広告の数字が入らなくなったらLINEで知らせます。"
                "設定をオンにすると、SS開始の数日前にクーポンを楽天に作ります。",
    },
    {
        "id": "rakuten_monthly_sales", "link": "/rakuten/sales", "area": "rakuten", "every": "毎月5日 3:00",
        "name": "前月の売上を受注APIから取り込む",
        "what": "RMSから受注CSVを落とさなくても、受注APIから同じ形のデータを作って"
                "前月の売上を入れます（受注の一括取得はRenderのメモリに乗らないため"
                "GitHub Actionsで実行）。RPPの広告費は拡張機能の取り込みを使います。"
                "クーポン広告・アフィリエイトのCSVを手で入れた月は触りません。",
    },
    {
        "id": "billing_parse", "link": "/accounting", "area": "both", "every": "週1回",
        "name": "請求書を読み直す",
        "what": "書類タブに入れた楽天の店舗別内訳書・ヤマトの請求書・卸の請求書を読んで、"
                "損益表の明細に落とします。入れるだけでは計上されないので、ここで拾います。"
                "同じ請求書の行は入れ替わるだけなので、二重計上にはなりません。",
    },
    {
        "id": "manual_carry", "link": "/accounting", "area": "both", "every": "1日1回",
        "name": "「毎月」の固定費を前月から写す",
        "what": "家賃・人件費・法定福利費など「毎月」印を付けた行を、前月から当月へ写します。"
                "金額が毎月変わるもの（KANATA外注費・切手代）は印が付いていないので写りません。",
    },
    {
        "id": "rakuten_sales_sync", "link": "/rakuten/sales", "area": "rakuten", "every": "毎日 3:00",
        "name": "楽天の売上を集計する",
        "what": "GitHub Actions が60日ぶんの受注を集計し、結果だけツールへ入れます"
                "（Renderのメモリに乗らないため外に出してあります）。",
    },
]


class SwitchIn(BaseModel):
    key: str
    enabled: bool


def _waiting(db: Session) -> dict:
    """止まっていて人の手が要るものを、1件ずつ返す。

    件数だけ出して画面へのリンクを置いても、飛んだ先は何百行もある
    一覧で、どれが止まっているのか分からなかった。何がどう止まって
    いるのかと、やり直しの口をここで返す。
    """
    out = {}
    try:
        from app.services import delivery_watch
        out["delivery_watch"] = [{
            "label": f"{r.get('sn') or ''} {r.get('consignee') or ''}".strip(),
            "reason": r.get("reason") or "取り込めていません",
            "link": "/rakuten/shipping",
        } for r in delivery_watch.waiting_list(db)]
    except Exception:
        pass
    try:
        from app.services import rakuten_cost_watch
        out["permit_cost"] = [{
            "label": r.get("label") or "",
            "reason": r.get("reason") or "",
            "link": f"/import-permits?permit={r.get('permit_id')}",
            "retry": f"/rakuten/invoices/auto-retry/{r.get('permit_id')}",
            "skip": f"/rakuten/invoices/auto-skip/{r.get('permit_id')}",
        } for r in rakuten_cost_watch.waiting_list(db)]
    except Exception:
        pass
    return out


@router.get("")
def list_automations(db: Session = Depends(get_db)):
    st = db.query(OrderSettings).first()
    waiting = _waiting(db)
    rows = []
    for j in _JOBS:
        row = dict(j)
        key = j.get("switch")
        row["enabled"] = (bool(getattr(st, key, True)) if (key and st)
                          else (True if key else None))
        items = waiting.get(j["id"]) or []
        row["waiting"] = len(items)
        row["waiting_items"] = items
        rows.append(row)
    return rows


@router.get("/runs")
def list_runs(limit: int = 120, area: str = "", db: Session = Depends(get_db)):
    """自動でやったこと。新しい順。"""
    from app.models.automation_run import AutomationRun
    names = {j["id"]: j["name"] for j in _JOBS}
    links = {j["id"]: j.get("link", "") for j in _JOBS}
    q = db.query(AutomationRun)
    if area in ("amazon", "rakuten", "both"):
        q = q.filter(AutomationRun.area == area)
    rows = (q.order_by(AutomationRun.created_at.desc())
            .limit(max(1, min(int(limit), 400))).all())
    return [{
        "id": r.id, "job": r.job, "area": r.area, "status": r.status,
        "name": names.get(r.job, r.job), "summary": r.summary,
        "link": links.get(r.job, ""),
        "at": r.created_at,
    } for r in rows]


@router.put("/switch")
def set_switch(data: SwitchIn, db: Session = Depends(get_db)):
    """切れるものだけ切る。知らない名前は受け付けない。"""
    allowed = {j["switch"] for j in _JOBS if j.get("switch")}
    if data.key not in allowed:
        return {"ok": False, "message": "この項目は切り替えられません"}
    st = db.query(OrderSettings).first()
    if st is None:
        st = OrderSettings()
        db.add(st)
    setattr(st, data.key, bool(data.enabled))
    db.commit()
    return {"ok": True, "key": data.key, "enabled": bool(data.enabled)}


@router.get("/reconcile")
def reconcile_now(db: Session = Depends(get_db)):
    """記録と実物の突き合わせを今すぐ見る（知らせない）。"""
    from app.services import reconcile_watch
    return {"labels": reconcile_watch.LABELS, "items": reconcile_watch.find(db)}


@router.get("/taotaro-inquiries")
def taotaro_inquiries(days: int = 7):
    """タオタロウの問い合わせメールを見る（知らせない・既読にしない）。"""
    from app.services import permit_mail, taotaro_inquiry
    try:
        return {"items": taotaro_inquiry.read_mails(days=min(max(days, 1), 60))}
    except permit_mail.PermitMailError as e:
        raise HTTPException(502, str(e))


@router.post("/reconcile/notify")
def reconcile_notify(force: bool = False, db: Session = Depends(get_db)):
    """突き合わせて、新しいものをLINEで知らせる（force=trueで全部）。"""
    from app.services import reconcile_watch
    return reconcile_watch.notify(db, force=force)
