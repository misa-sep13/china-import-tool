"""Amazon広告（スポンサープロダクト）の自動運用。

もとにしたのは友人の店の運用（docs/Amazon広告の運用方法.md）。数字はこの店の
データで確かめてから決める前提で、ここでは「つまみ」として AdsOpsState に持つ
（画面で変えられる）。初期値は友人の店の値。

毎日の流れ（日本時間）
  7:00  広告レポートの取り込み（ads_reports）
  8:45  新商品の入札・足りないキャンペーン（P/G/E）の補充       job=newprod
  9:00  予算（予算切れへの対応）                                  job=budget
  9:30  昇格（A→P/G→E）・除外キーワード・アーカイブ              job=promote / negative / archive
  9:45  毎週の調整（月曜だけ。TACOSを目標へ寄せる本体）          job=weekly
  7〜23時 毎時：予算の使い具合の記録・広告費の暴走の見張り・セール中の継ぎ足し
  8:00  直近7日のTACOSが高すぎたら知らせる

書き込みの安全装置（apply）
  1. 送る直前にAmazonから読み直し、計画の「前の値」と今の値が合わない行は送らない
  2. 2円未満・半分より大きい下げ・決まりにない上げ があったら1件も送らない
  3. 一部が失敗したら、成功した分も元に戻す
  4. 送ったあと読み直して全件照合する
  5. 送った中身（前の値・後の値・どの決まりか）を AdsChange に残す。run ごとに戻せる
  6. 処理ごとに 止める（off）/ 送らない試し（dry）/ 送る（live）。初めは全部 dry
"""
import json
import logging
import math
import re
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models.ads_ops import (AdsBudgetUsage, AdsChange, AdsControl,
                                AdsOpsState, AdsReportDaily)
from app.services import ads_sp

logger = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))
TAX = 1.1

JOBS = {
    "newprod":  {"name": "新商品の入札・P/G/Eの補充", "at": (8, 45)},
    "budget":   {"name": "予算（予算切れへの対応）", "at": (9, 0)},
    "promote":  {"name": "昇格（A→P/G→E）", "at": (9, 30)},
    "negative": {"name": "除外キーワード", "at": (9, 30)},
    "archive":  {"name": "アーカイブ", "at": (9, 30)},
    "weekly":   {"name": "毎週の調整（月曜・TACOSを目標へ）", "at": (9, 45)},
    "watch":    {"name": "見張り（広告費の暴走を戻す）", "at": None},
    "sale":     {"name": "セール中の予算の継ぎ足し", "at": None},
}

PARAMS = {
    "target_tacos": 7.0,        # 目標のTACOS（%・税込）
    "alert_tacos": 9.0,         # これを超えたら毎朝知らせる
    "weekly_max_cut": 10.0,     # 1週間で削る広告費の上限（%）
    "zero_cut": 30.0,           # 注文0で多くクリックされた語の入札を下げる幅（%）
    "strong_orders": 5,         # 強い語：60日にこれ以上売れた
    "strong_up": 10.0,          # 強い語を上げる幅（%・週）
    "promote_a": 2,             # A→P/G：60日の注文
    "promote_p": 3,             # P→E：60日の注文
    "default_cvr": 7.5,         # 数字が少ない商品のCVR（%）
    "neg_min_age": 14,          # 除外の判定に使うのは、この日数より古いデータだけ
    "neg_expire": 180,          # 除外をこの日数で外す
    "neg_max_clicks": 80,       # 除外の判定に待つクリック数の上限（CVRが低い商品で待ちすぎないように）
    "archive_days": 60,         # 作ってこの日数・注文0でアーカイブ
    "budget_up": 30.0,          # 黒字で予算切れ → 予算を上げる幅（%）
    "budget_cap": 20000,        # 1キャンペーンの予算の上限（円）
    "loss_bid_down": 10.0,      # 赤字で予算切れ → 入札を下げる幅（%）
    "min_bid": 2,               # 入札の下限（円）
    "new_cap_rate": 7.5,        # 新商品の入札の上限 ＝ 1個の広告前利益 × これ（%）
    "new_days": 90,             # レビュー後この日数は新商品として扱う
    "new_loss_limit": 20000,    # 新商品1つあたりの広告の赤字の上限（円）
    "runaway": 1.5,             # 広告費のペースが普段のこれ倍以上で…
    "control_share": 25.0,      # ずっと比べる組に入れる広告費の割合（%）
    "rollback_drop": 15.0,      # 比べる組より売上の伸びがこれ（pt）以上低ければ戻す
    "sale_after": 3,            # セールの後この日数も下げる動きを止める
    "sale_topup": 1.5,          # セール中、予算の9割を使ったら ×これ（1日2回まで）
    "storage_months": 2.0,      # 1個が倉庫にいる月数（1個あたり保管料の計算に使う）
    "budget_a": 200,            # 新しく作るオートの予算（円）
    "budget_pge": 200,          # 新しく作る P/G/E の予算（円）
}

NAME_RE = re.compile(r"^(A_オート|P_フレーズ|G_商品|E_完全)_(.+)$")
TYPE_OF = {"A_オート": "A", "P_フレーズ": "P", "G_商品": "G", "E_完全": "E"}
PREFIX = {"A": "A_オート", "P": "P_フレーズ", "G": "G_商品", "E": "E_完全"}
ASIN_RE = re.compile(r"^b0[0-9a-z]{8}$", re.I)


# ---------------------------------------------------------------- つまみ・スイッチ

def _get(db, key, default=None):
    r = db.query(AdsOpsState).get(key)
    if not r or r.value is None:
        return default
    try:
        return json.loads(r.value)
    except ValueError:
        return default


def _set(db, key, value):
    r = db.query(AdsOpsState).get(key)
    if not r:
        r = AdsOpsState(key=key)
        db.add(r)
    r.value = json.dumps(value, ensure_ascii=False)
    db.commit()


def params(db) -> dict:
    p = dict(PARAMS)
    p.update(_get(db, "params", {}) or {})
    return p


def switches(db) -> dict:
    s = {k: "dry" for k in JOBS}
    s.update(_get(db, "switches", {}) or {})
    return s


def now_jst():
    return datetime.now(JST)


# ---------------------------------------------------------------- 材料をそろえる

class Ctx:
    """1回の処理で使う材料。Amazonの今の状態と、レポート・利益の数字。"""

    def __init__(self, db: Session, live_lists: bool = True):
        from app.services.ads_auto_launch import get_conn
        self.db = db
        self.p = params(db)
        self.now = now_jst()
        self.today = self.now.date()
        conn = get_conn(db)
        if not (conn.refresh_token and conn.profile_id):
            raise RuntimeError("広告APIがつながっていません")
        self.rt, self.pid = conn.refresh_token, conn.profile_id
        if live_lists:
            self.reload()
        self.latest = (db.query(AdsReportDaily.day).filter(AdsReportDaily.kind == "target")
                       .order_by(AdsReportDaily.day.desc()).first() or [None])[0]
        self._profit = None
        self._rows = {}

    def reload(self):
        rt, pid = self.rt, self.pid
        self.campaigns = {str(c["campaignId"]): c for c in ads_sp.campaigns(rt, pid)}
        self.ad_groups = {str(g["adGroupId"]): g for g in ads_sp.ad_groups(rt, pid)}
        self.keywords = {str(k["keywordId"]): k for k in ads_sp.keywords(rt, pid)}
        self.targets = {str(t["targetId"]): t for t in ads_sp.targets(rt, pid)}
        self.pads = ads_sp.product_ads(rt, pid)
        # キャンペーン → 種類（A/P/G/E/他）と商品のラベル
        self.ctype, self.cproduct = {}, {}
        for cid, c in self.campaigns.items():
            m = NAME_RE.match(c.get("name") or "")
            self.ctype[cid] = TYPE_OF[m.group(1)] if m else "other"
            self.cproduct[cid] = m.group(2) if m else (c.get("name") or cid)
        self.skus = defaultdict(set)          # 商品 → SKU
        for a in self.pads:
            cid = str(a.get("campaignId"))
            if cid in self.cproduct and a.get("sku"):
                self.skus[self.cproduct[cid]].add(a["sku"])
        # 商品 → {A: cid, P: cid, …}
        self.pcamp = defaultdict(dict)
        for cid, t in self.ctype.items():
            if t != "other" and self.campaigns[cid].get("state") != "ARCHIVED":
                self.pcamp[self.cproduct[cid]][t] = cid
        self.groups_of = defaultdict(list)
        for gid, g in self.ad_groups.items():
            self.groups_of[str(g["campaignId"])].append(gid)

    # ---- 利益（広告前）
    def profit(self) -> dict:
        """商品 → {rate: 広告前利益率, unit: 1個の広告前利益}。直近60日の実績。

        売れていない商品は、商品マスタの販売価格・原価・手数料から見積もる。
        """
        if self._profit is not None:
            return self._profit
        from app.models.product import Product
        from app.services.amazon_money import compute_profit
        items = {x["sku"]: x for x in compute_profit(
            self.db, self.today - timedelta(days=60), self.today - timedelta(days=1))["items"]}
        prods = {p.sku: p for p in self.db.query(Product).all()}
        out = {}
        for prod, skus in self.skus.items():
            pre = rev = units = 0.0
            for s in skus:
                x = items.get(s)
                if x and x.get("revenue"):
                    # 保管料だけは「倉庫にある在庫ぜんぶ」の額で、ほかの費用は
                    # 売れた分だけ。これを売れた数で割ると、Vineで配った分や
                    # 売れ残りの保管料まで1個に乗る。a016_1 は有償1個に在庫
                    # 10個ぶんが乗って、利益率が -20% に見えていた。
                    # いったん戻して、1個が自分で食う分に置き換える
                    pre += ((x.get("profit") or 0) + (x.get("ads") or 0)
                            + (x.get("storage_est") or 0))
                    pre -= _storage_unit(prods.get(s), self.p) * (x.get("paid_units") or 0)
                    rev += x["revenue"]
                    units += x.get("paid_units") or 0
            if rev > 0 and units > 0:
                out[prod] = {"rate": pre / rev, "unit": pre / units, "src": "実績"}
                continue
            est = []
            for s in skus:
                p = prods.get(s)
                if p and p.selling_price and p.cost_jpy is not None and p.fba_fee is not None:
                    u = p.selling_price - p.cost_jpy - p.fba_fee - _storage_unit(p, self.p)
                    est.append((u / p.selling_price, u))
            if est:
                out[prod] = {"rate": sum(e[0] for e in est) / len(est),
                             "unit": sum(e[1] for e in est) / len(est), "src": "見積"}
            else:
                out[prod] = {"rate": 0.3, "unit": 0, "src": "不明"}
        self._profit = out
        return out

    # ---- レポート
    def rows(self, kind, days, end=None):
        end = end or (self.today - timedelta(days=1))
        key = (kind, days, end)
        if key not in self._rows:
            self._rows[key] = (self.db.query(AdsReportDaily)
                               .filter(AdsReportDaily.kind == kind,
                                       AdsReportDaily.day > end - timedelta(days=days),
                                       AdsReportDaily.day <= end).all())
        return self._rows[key]

    def new_products(self) -> dict:
        """商品 → 広告を始めた日（新商品の期間のうちだけ）。"""
        from app.models.ads_auto import AdsLaunch
        out = {}
        for r in self.db.query(AdsLaunch).filter(AdsLaunch.campaign_id.isnot(None)).all():
            prod = self.cproduct.get(str(r.campaign_id))
            if prod and r.launched_at:
                d = r.launched_at.date()
                if (self.today - d).days <= self.p["new_days"]:
                    out[prod] = min(d, out.get(prod, d))
        return out

    def control(self) -> set:
        return {r.product for r in self.db.query(AdsControl).filter(AdsControl.is_control == True).all()}  # noqa

    def in_sale(self) -> bool:
        """参加するセールの間と、その後 sale_after 日。下げる動きを止める。"""
        from app.models.daily_sales import SaleWindow
        after = int(self.p["sale_after"])
        for w in self.db.query(SaleWindow).all():
            if getattr(w, "ads_participate", True) and \
                    w.start_date <= self.today <= w.end_date + timedelta(days=after):
                return True
        return False

    def cvr(self, prod) -> float:
        """商品のCVR（注文÷クリック）。クリック100未満なら既定値。"""
        cl = od = 0
        for r in self.rows("target", 60):
            if self.cproduct.get(r.campaign_id) == prod:
                cl += r.clicks
                od += r.orders
        return od / cl if cl >= 100 and od > 0 else self.p["default_cvr"] / 100

    def eff_bid(self, kind, eid) -> float:
        if kind == "keyword":
            k = self.keywords.get(eid) or {}
            return float(k.get("bid") or (self.ad_groups.get(str(k.get("adGroupId"))) or {}).get("defaultBid") or 0)
        t = self.targets.get(eid) or {}
        return float(t.get("bid") or (self.ad_groups.get(str(t.get("adGroupId"))) or {}).get("defaultBid") or 0)

    def recently_changed(self, days=14) -> set:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        return {r.entity_id for r in self.db.query(AdsChange).filter(
            AdsChange.mode == "live", AdsChange.status == "sent",
            AdsChange.created_at >= since).all()}


def _storage_unit(p, params) -> float:
    """1個が自分で食う保管料（円）。体積 × 年平均の料率 × 保管月数。

    保管料は在庫ぜんぶにかかるので、売れた数で割ると新商品やVineを
    多く配った商品で1個あたりが実際の10〜20倍に膨らむ。1個が倉庫に
    いる間に食う分だけを乗せる。料率は年平均（STORAGE_RATE_AVG）で、
    10〜12月の繁忙期料金で利益率が季節に振られないようにする。
    """
    from app.services.amazon_money import STORAGE_RATE_AVG
    if not (p and p.pkg_l_cm and p.pkg_w_cm and p.pkg_h_cm):
        return 0.0
    vol = p.pkg_l_cm * p.pkg_w_cm * p.pkg_h_cm / 1000.0   # リットル
    rate = STORAGE_RATE_AVG["大型" if (p.category or "") == "大型" else "標準"]
    return vol * rate * float(params.get("storage_months") or 2.0)


def _acos(cost, sales):
    return (cost * TAX / sales) if sales > 0 else None


def _agg(rows, key):
    out = defaultdict(lambda: {"clicks": 0, "cost": 0.0, "orders": 0, "sales": 0.0, "impr": 0})
    for r in rows:
        k = key(r)
        if k is None:
            continue
        v = out[k]
        v["clicks"] += r.clicks
        v["cost"] += r.cost
        v["orders"] += r.orders
        v["sales"] += r.sales
        v["impr"] += r.impressions
    return out


def _act(**kw):
    kw.setdefault("up", False)
    return kw


def _bid_action(ctx, rule, kind, eid, new, why, up=False):
    """キーワード／ターゲットの入札を変える行。kind=keyword/target/adgroup。"""
    if kind == "adgroup":
        g = ctx.ad_groups[eid]
        before = float(g.get("defaultBid") or 0)
        cid, gid, text = str(g["campaignId"]), eid, "広告グループの入札"
    else:
        x = (ctx.keywords if kind == "keyword" else ctx.targets)[eid]
        before = ctx.eff_bid(kind, eid)
        cid, gid = str(x["campaignId"]), str(x["adGroupId"])
        text = x.get("keywordText") or _expr_text(x)
    new = max(float(ctx.p["min_bid"]), round(new))
    if new == before:
        return None
    return _act(rule=rule, entity=f"{kind}_bid", entity_id=eid, campaign_id=cid,
                ad_group_id=gid, product=ctx.cproduct.get(cid, ""), text=text,
                before=before, after=new, why=why, up=up)


def _expr_text(t):
    ex = t.get("expression") or t.get("resolvedExpression") or []
    return " ".join(f"{e.get('type')}={e.get('value', '')}" for e in ex) or t.get("expressionType", "")


# ---------------------------------------------------------------- 決まり

def job_newprod(ctx, notes: list = None) -> list:
    """新商品：クリック0なら入札×1.1（上限＝1個の広告前利益×率）、
    3件分のクリックで注文0なら毎日×0.9。足りない P/G/E を作る。"""
    p, acts = ctx.p, []
    news = ctx.new_products()
    prof = ctx.profit()
    day = ctx.latest
    if not day:
        return []
    yest = _agg([r for r in ctx.rows("target", 1, day)], lambda r: r.ad_group_id)
    since = _agg(ctx.rows("target", int(p["new_days"])), lambda r: r.ad_group_id)
    used = _usage_out(ctx, day)
    if notes is not None:
        notes.append({"day": str(day), "new_products": {k: str(v) for k, v in news.items()}})
    for prod, started in news.items():
        cid = ctx.pcamp.get(prod, {}).get("A")
        if not cid:
            continue
        c = ctx.campaigns[cid]
        if c.get("state") != "ENABLED":
            continue
        unit = (prof.get(prod) or {}).get("unit") or 0
        cap = max(p["min_bid"], unit * p["new_cap_rate"] / 100) if unit > 0 else None
        loss = _loss_since(ctx, prod, started, prof)
        for gid in ctx.groups_of.get(cid, []):
            g = ctx.ad_groups[gid]
            bid = float(g.get("defaultBid") or 0)
            y = yest.get(gid, {"clicks": 0})
            tot = since.get(gid, {"clicks": 0, "orders": 0})
            need = math.ceil(3 / (p["default_cvr"] / 100))
            if tot["orders"] == 0 and tot["clicks"] >= need:
                a = _bid_action(ctx, "新商品：3件分のクリックで注文0 → ×0.9", "adgroup", gid, bid * 0.9,
                                f"広告を始めてからクリック{tot['clicks']}回・注文0（3件分は約{need}回）")
                if a:
                    acts.append(a)
                continue
            if y["clicks"] > 0:
                if notes is not None:
                    notes.append({"product": prod, "ad_group": gid, "bid": bid,
                                  "skip": [f"{day.month}/{day.day} にクリック{y['clicks']}回"]})
                continue
            why = []
            if (str(c.get("startDate") or "") == ctx.today.isoformat()):
                why.append("作った当日")
            if cid in used:
                why.append("予算切れ")
            if not _serving(ctx, cid):
                why.append("在庫切れか広告に出られない")
            if loss > p["new_loss_limit"]:
                why.append(f"広告の赤字が{int(loss):,}円で上限超え")
            if why:
                if notes is not None:
                    notes.append({"product": prod, "ad_group": gid, "bid": bid, "skip": why})
                continue
            # 1個の利益が分からない、またはマイナスなら上げない。
            # 上限は「利益 × 7.5%」なので、利益が0以下だと上限が無くなり、
            # 一番上げてはいけない商品の入札だけが毎日 ×1.1 で上がり続ける
            # （a016_1 が 16→22円 まで上がった）
            if cap is None:
                if notes is not None:
                    notes.append({"product": prod, "ad_group": gid, "bid": bid,
                                  "skip": ["1個の広告前利益が0以下か分からないので上げません"]})
                continue
            new = min(max(bid + 1, bid * 1.1), cap)
            if new <= bid:
                continue
            a = _bid_action(ctx, "新商品：前日クリック0 → ×1.1", "adgroup", gid, new,
                            f"{day.month}/{day.day} のクリック0。上限{cap:.0f}円"
                            f"（1個の広告前利益{unit:.0f}円×{p['new_cap_rate']}%）",
                            up=True)
            if a:
                acts.append(a)
    # 足りないキャンペーンの補充（オートがある商品に P/G/E を）
    for prod, have in ctx.pcamp.items():
        if "A" not in have:
            continue
        a_cid = have["A"]
        skus = sorted({a["sku"] for a in ctx.pads if str(a.get("campaignId")) == a_cid and a.get("sku")})
        if not skus:
            continue
        a_bid = max([float(ctx.ad_groups[g].get("defaultBid") or 0) for g in ctx.groups_of.get(a_cid, [])] or [16])
        for t in ("P", "G", "E"):
            if t not in have:
                acts.append(_act(rule="足りないキャンペーンの補充", entity="campaign_create",
                                 entity_id="", campaign_id="", ad_group_id="", product=prod,
                                 text=f"{PREFIX[t]}_{prod}", before="", after=json.dumps(
                                     {"type": t, "skus": skus, "bid": a_bid,
                                      "budget": ctx.p["budget_pge"]}, ensure_ascii=False),
                                 why=f"{prod} に {PREFIX[t]} がありません（入れ物だけ作る。語は昇格で入る）",
                                 up=True))
    return acts


def _usage_out(ctx, day) -> set:
    """その日、22時より前に予算を使い切ったキャンペーン。記録が無ければ広告費≧予算の9割で代用。"""
    out = set()
    recs = ctx.db.query(AdsBudgetUsage).filter(AdsBudgetUsage.day == day).all()
    have = {r.campaign_id for r in recs}
    for r in recs:
        if r.hour < 22 and r.usage_pct >= 99:
            out.add(r.campaign_id)
    for r in ctx.rows("campaign", 1, day):
        if r.campaign_id not in have and r.budget and r.cost >= 0.9 * r.budget:
            out.add(r.campaign_id)
    return out


def _serving(ctx, cid) -> bool:
    ok = False
    for a in ctx.pads:
        if str(a.get("campaignId")) == cid and a.get("state") == "ENABLED":
            st = ((a.get("extendedData") or {}).get("servingStatus") or "").upper()
            if not st or st in ("AD_STATUS_LIVE", "ADVERTISED_PRODUCT_STATUS_LIVE", "ENABLED", "LIVE"):
                ok = True
    return ok


def _loss_since(ctx, prod, started, prof) -> float:
    rate = (prof.get(prod) or {}).get("rate") or 0
    days = (ctx.today - started).days + 1
    cost = sales = 0.0
    for r in ctx.rows("campaign", max(days, 1)):
        if ctx.cproduct.get(r.campaign_id) == prod:
            cost += r.cost
            sales += r.sales
    return cost * TAX - sales * rate


def job_budget(ctx) -> list:
    """黒字で22時前に予算切れ → +30%。赤字で予算切れ → 入札−10%。上げた後は判定し直す。"""
    p, acts = ctx.p, []
    day = ctx.latest
    if not day:
        return []
    out = _usage_out(ctx, day)
    prof = ctx.profit()
    news = ctx.new_products()
    ctrl = ctx.control()
    sale = ctx.in_sale()
    hist = _budget_history(ctx)
    for cid, c in ctx.campaigns.items():
        if c.get("state") != "ENABLED":
            continue
        prod = ctx.cproduct[cid]
        rate = (prof.get(prod) or {}).get("rate") or 0
        budget = float((c.get("budget") or {}).get("budget") or 0)
        h = hist.get(cid)
        if h:   # 上げた後：変えた日〜4日前で判定し直す
            s, e = h["day"], ctx.today - timedelta(days=4)
            if e < s:
                continue
            rows = [r for r in ctx.rows("campaign", (ctx.today - s).days + 1) if r.campaign_id == cid and r.day <= e]
            cost = sum(r.cost for r in rows)
            sales = sum(r.sales for r in rows)
            orders = sum(r.orders for r in rows)
            ac = _acos(cost, sales)
            if orders < 3 and cost < h["base"] * 3:
                continue
            if ac is not None and ac <= rate and cid in out:
                new = min(budget * 1.3, p["budget_cap"])
                if new > budget:
                    acts.append(_act(rule="上げた後も黒字で予算切れ → ×1.3", entity="budget", entity_id=cid,
                                     campaign_id=cid, ad_group_id="", product=prod, text=c.get("name"),
                                     before=budget, after=round(new), up=True,
                                     why=f"{s.month}/{s.day}〜：ACOS{ac*100:.0f}%（広告前利益率{rate*100:.0f}%）・予算切れ"))
            elif (ac is None or ac > rate) and not sale:
                new = max(budget / 1.3, h["base"])
                if new < budget:
                    acts.append(_act(rule="上げた後に赤字 → ÷1.3", entity="budget", entity_id=cid,
                                     campaign_id=cid, ad_group_id="", product=prod, text=c.get("name"),
                                     before=budget, after=round(new),
                                     why=f"{s.month}/{s.day}〜：ACOS{'-' if ac is None else f'{ac*100:.0f}%'}（利益率{rate*100:.0f}%）"))
            continue
        if cid not in out:
            continue
        rows = [r for r in ctx.rows("campaign", 30) if r.campaign_id == cid]
        cost = sum(r.cost for r in rows)
        sales = sum(r.sales for r in rows)
        ac = _acos(cost, sales)
        new_ok = prod in news and _loss_since(ctx, prod, news[prod], prof) <= p["new_loss_limit"]
        if (ac is not None and ac <= rate) or new_ok:
            new = min(budget * (1 + p["budget_up"] / 100), p["budget_cap"])
            if new > budget:
                acts.append(_act(rule="黒字で予算切れ → +30%" if not new_ok or (ac is not None and ac <= rate)
                                 else "新商品で予算切れ → +30%",
                                 entity="budget", entity_id=cid, campaign_id=cid, ad_group_id="",
                                 product=prod, text=c.get("name"), before=budget, after=round(new), up=True,
                                 why=f"{day.month}/{day.day} に22時前で予算切れ。30日のACOS"
                                     f"{'-' if ac is None else f'{ac*100:.0f}%'}（広告前利益率{rate*100:.0f}%）"))
        elif not sale and prod not in ctrl:
            for kind, eid in _entities_of(ctx, cid):
                a = _bid_action(ctx, "赤字で予算切れ → 入札−10%", kind, eid,
                                ctx.eff_bid(kind, eid) * (1 - p["loss_bid_down"] / 100),
                                f"{day.month}/{day.day} に予算切れ。30日のACOS"
                                f"{'-' if ac is None else f'{ac*100:.0f}%'}（利益率{rate*100:.0f}%）")
                if a:
                    acts.append(a)
    return acts


def _budget_history(ctx) -> dict:
    """自動で予算を上げたキャンペーン → {day: 最後に変えた日, base: 上げる前の予算}。"""
    out = {}
    rows = (ctx.db.query(AdsChange).filter(AdsChange.entity == "budget", AdsChange.mode == "live",
                                           AdsChange.status == "sent")
            .order_by(AdsChange.created_at.asc()).all())
    for r in rows:
        d = r.created_at.astimezone(JST).date()
        cur = out.get(r.entity_id)
        try:
            before = float(r.before)
        except (TypeError, ValueError):
            continue
        if cur is None:
            out[r.entity_id] = {"day": d, "base": before}
        else:
            cur["day"] = d
    return out


def _entities_of(ctx, cid):
    """キャンペーンの中の、入札を持つもの（有効なキーワード・ターゲット）。"""
    for eid, k in ctx.keywords.items():
        if str(k.get("campaignId")) == cid and k.get("state") == "ENABLED":
            yield "keyword", eid
    for eid, t in ctx.targets.items():
        if str(t.get("campaignId")) == cid and t.get("state") == "ENABLED":
            yield "target", eid


def _exists_kw(ctx, cid, text, match) -> bool:
    t = text.strip().lower()
    for k in ctx.keywords.values():
        if str(k.get("campaignId")) == cid and k.get("state") in ("ENABLED", "PAUSED") \
                and (k.get("keywordText") or "").strip().lower() == t and k.get("matchType") == match:
            return True
    return False


def _exists_asin(ctx, cid, asin) -> bool:
    for t in ctx.targets.values():
        if str(t.get("campaignId")) == cid and t.get("state") in ("ENABLED", "PAUSED"):
            for e in t.get("expression") or []:
                if (e.get("value") or "").upper() == asin.upper():
                    return True
    return False


def job_promote(ctx) -> list:
    """A で 60日2件・直近30日1件・黒字 → P（語）/ G（ASIN）。P で 60日3件 → E。
    最初の入札 ＝ その語が元の広告で実際に払っていた1クリックの値段。"""
    p, acts = ctx.p, []
    prof = ctx.profit()
    r60 = ctx.rows("term", 60)
    r30 = {(r.campaign_id, r.search_term.lower()) for r in ctx.rows("term", 30) if r.orders > 0}
    agg = _agg(r60, lambda r: (r.campaign_id, r.search_term.lower()) if r.search_term else None)
    for (cid, term), v in agg.items():
        typ = ctx.ctype.get(cid)
        if typ not in ("A", "P"):
            continue
        prod = ctx.cproduct[cid]
        rate = (prof.get(prod) or {}).get("rate") or 0
        need = p["promote_a"] if typ == "A" else p["promote_p"]
        ac = _acos(v["cost"], v["sales"])
        if v["orders"] < need or (cid, term) not in r30 or ac is None or ac > rate:
            continue
        cpc = max(p["min_bid"], round(v["cost"] / v["clicks"])) if v["clicks"] else p["min_bid"]
        why = f"60日に{v['orders']}件・ACOS{ac*100:.0f}%（広告前利益率{rate*100:.0f}%）。入札は払っていた1クリック{cpc}円"
        if typ == "A" and ASIN_RE.match(term):
            dest = ctx.pcamp[prod].get("G")
            if not dest or _exists_asin(ctx, dest, term):
                continue
            acts.append(_act(rule="昇格 A→G（ASIN）", entity="target_create", entity_id="", campaign_id=dest,
                             ad_group_id=(ctx.groups_of.get(dest) or [""])[0], product=prod, text=term.upper(),
                             before="", after=cpc, why=why, up=True))
        else:
            t, match = ("P", "PHRASE") if typ == "A" else ("E", "EXACT")
            dest = ctx.pcamp[prod].get(t)
            if not dest or _exists_kw(ctx, dest, term, match):
                continue
            acts.append(_act(rule=f"昇格 {typ}→{t}", entity="keyword_create", entity_id="", campaign_id=dest,
                             ad_group_id=(ctx.groups_of.get(dest) or [""])[0], product=prod, text=term,
                             before="", after=cpc, why=why + f"（{match}）", up=True))
    return [a for a in acts if a["ad_group_id"]]


def job_negative(ctx) -> list:
    """オートの検索語だけ：「その商品のCVRなら3件売れているはずのクリック」で注文0 → 完全一致で除外。
    14日より古いデータだけで判定。一度でも売れた語は除外しない。180日で外す。"""
    p, acts = ctx.p, []
    if ctx.in_sale():
        return []
    old_end = ctx.today - timedelta(days=int(p["neg_min_age"]))
    old = _agg(ctx.rows("term", 180, old_end),
               lambda r: (r.campaign_id, r.ad_group_id, r.search_term.lower()) if r.search_term else None)
    sold = {(r.campaign_id, r.search_term.lower()) for r in ctx.rows("term", 365) if r.orders > 0}
    have = set()
    for n in ads_sp.negative_keywords(ctx.rt, ctx.pid):
        have.add((str(n.get("adGroupId")), (n.get("keywordText") or "").lower()))
    for (cid, gid, term), v in old.items():
        if ctx.ctype.get(cid) != "A" or (cid, term) in sold or (gid, term) in have:
            continue
        prod = ctx.cproduct[cid]
        # 「3件売れていいはずのクリック数」で見るが、CVRが低い商品ほど
        # この数が伸びて見切りが遅れる（a018_1 は CVR 0.9% で344回待つ）。
        # 1個の利益 ÷ CPC で損益ゼロのクリック数を出すと a018_1 で28回なので、
        # その3回ぶん＝80回を上限にする
        need = min(int(p["neg_max_clicks"]), math.ceil(3 / ctx.cvr(prod)))
        if v["clicks"] < need:
            continue
        acts.append(_act(rule="除外（3件分のクリックで注文0）", entity="negative_create", entity_id="",
                         campaign_id=cid, ad_group_id=gid, product=prod, text=term, before="",
                         after="NEGATIVE_EXACT" if not ASIN_RE.match(term) else "ASIN",
                         why=f"{old_end.month}/{old_end.day}までにクリック{v['clicks']}回・注文0"
                             f"（見切りは{need}回"
                             + ("・上限" if need >= int(p["neg_max_clicks"]) else "・3件分")
                             + "）"))
    # 180日たった除外を外す
    limit = datetime.now(timezone.utc) - timedelta(days=int(p["neg_expire"]))
    for r in ctx.db.query(AdsChange).filter(AdsChange.entity == "negative_create", AdsChange.mode == "live",
                                            AdsChange.status == "sent", AdsChange.created_at < limit).all():
        if r.entity_id:
            acts.append(_act(rule="除外を180日で外す", entity="negative_delete", entity_id=r.entity_id,
                             campaign_id=r.campaign_id, ad_group_id=r.ad_group_id, product=r.product,
                             text=r.text, before=r.after, after="", why="除外してから180日"))
    return acts


def job_archive(ctx) -> list:
    """P/E/G で、作って60日以上・60日注文0・クリック1回以上 → アーカイブ（新商品・比べる組は除く）。"""
    p, acts = ctx.p, []
    if ctx.in_sale():
        return []
    news, ctrl = ctx.new_products(), ctx.control()
    agg = _agg(ctx.rows("target", int(p["archive_days"])), lambda r: r.target_id)
    for kind, pool in (("keyword", ctx.keywords), ("target", ctx.targets)):
        for eid, x in pool.items():
            cid = str(x.get("campaignId"))
            if ctx.ctype.get(cid) not in ("P", "E", "G") or x.get("state") != "ENABLED":
                continue
            prod = ctx.cproduct[cid]
            if prod in news or prod in ctrl:
                continue
            made = (x.get("extendedData") or {}).get("creationDateTime")
            try:
                made_d = datetime.fromisoformat(str(made).replace("Z", "+00:00")).date()
            except ValueError:
                continue
            if (ctx.today - made_d).days < p["archive_days"]:
                continue
            v = agg.get(eid) or {"clicks": 0, "orders": 0}
            if v["orders"] == 0 and v["clicks"] >= 1:
                acts.append(_act(rule="アーカイブ（60日注文0）", entity=f"{kind}_state", entity_id=eid,
                                 campaign_id=cid, ad_group_id=str(x.get("adGroupId")), product=prod,
                                 text=x.get("keywordText") or _expr_text(x), before="ENABLED", after="ARCHIVED",
                                 why=f"作って{(ctx.today - made_d).days}日・60日でクリック{v['clicks']}回・注文0"))
    return acts


def _paid_rev(r) -> float:
    """その日の売上からVine（無料配布）の分を除く。Vineの注文にも価格が入っているため。"""
    u, v = r.units or 0, r.vine_units or 0
    if not u or not r.revenue:
        return 0.0
    return r.revenue * max(u - v, 0) / u


def shop_tacos(ctx, days=7):
    """直近 days 日の店全体TACOS（税込・Vine除く・参加するセール中と後3日は除く）。"""
    from app.models.daily_sales import DailySales, SaleWindow
    end = ctx.latest
    if not end:
        return None
    after = int(ctx.p["sale_after"])
    wins = [(w.start_date, w.end_date + timedelta(days=after))
            for w in ctx.db.query(SaleWindow).all() if getattr(w, "ads_participate", True)]
    use = []
    d = end
    while len(use) < days and (end - d).days < days + 30:
        if not any(s <= d <= e for s, e in wins):
            use.append(d)
        d -= timedelta(days=1)
    if len(use) < days:
        return None
    cost = sum(r.cost for r in ctx.db.query(AdsReportDaily).filter(
        AdsReportDaily.kind == "campaign", AdsReportDaily.day.in_(use)).all())
    sales = sum(_paid_rev(r) for r in ctx.db.query(DailySales).filter(DailySales.day.in_(use)).all())
    return {"tacos": (cost * TAX / sales * 100) if sales else None, "cost": cost * TAX,
            "sales": sales, "from": min(use).isoformat(), "to": max(use).isoformat()}


def job_weekly(ctx, force=False) -> list:
    """月曜：TACOSが目標より上なら差の半分を削る（1週間で広告費の最大10%）。下なら強い語だけ+10%。"""
    p, acts = ctx.p, []
    if not force and ctx.today.weekday() != 0:
        return []
    if ctx.in_sale():
        return []
    pause = _get(ctx.db, "weekly_pause_until")
    if pause and ctx.today.isoformat() < pause:
        return []
    assign_control(ctx)
    t = shop_tacos(ctx)
    if not t or t["tacos"] is None:
        return []
    tacos, target = t["tacos"], p["target_tacos"]
    prof, ctrl = ctx.profit(), ctx.control()
    changed = ctx.recently_changed(14)
    a60 = _agg(ctx.rows("target", 60), lambda r: r.target_id)
    a7 = _agg(ctx.rows("target", 7), lambda r: r.target_id)
    ents = []
    for kind, pool in (("keyword", ctx.keywords), ("target", ctx.targets)):
        for eid, x in pool.items():
            cid = str(x.get("campaignId"))
            if x.get("state") != "ENABLED" or cid not in ctx.campaigns:
                continue
            ents.append((kind, eid, x, cid, ctx.cproduct[cid]))
    head = f"店全体TACOS {tacos:.1f}%（{t['from'][5:]}〜{t['to'][5:]}・目標{target}%）。"
    if tacos > target:
        week_cost = t["cost"] / TAX
        need = week_cost * min((tacos - target) / 2 / tacos, p["weekly_max_cut"] / 100)
        cand = []
        for kind, eid, x, cid, prod in ents:
            if prod in ctrl or eid in changed:
                continue
            v = a60.get(eid)
            if not v:
                continue
            rate = (prof.get(prod) or {}).get("rate") or 0
            thr = math.ceil(3 / ctx.cvr(prod))
            made = (x.get("extendedData") or {}).get("creationDateTime")
            young = False
            try:
                young = (ctx.today - datetime.fromisoformat(str(made).replace("Z", "+00:00")).date()).days <= 60
            except ValueError:
                pass
            if young and v["clicks"] < thr:
                continue
            bid = ctx.eff_bid(kind, eid)
            w7 = (a7.get(eid) or {}).get("cost", 0)
            if v["orders"] == 0 and v["clicks"] >= thr:
                f = 1 - p["zero_cut"] / 100
                cand.append((0, -v["cost"], kind, eid, bid * f, w7 * (1 - f),
                             f"60日でクリック{v['clicks']}回・注文0"))
            elif v["orders"] > 0:
                ac = _acos(v["cost"], v["sales"])
                if ac and ac > rate:
                    f = max(0.5, rate / ac)
                    cand.append((1, -v["cost"], kind, eid, bid * f, w7 * (1 - f),
                                 f"60日のACOS{ac*100:.0f}%（広告前利益率{rate*100:.0f}%）→ 損益ゼロの入札へ"))
        cand.sort()
        saved = 0.0
        for cat, _c, kind, eid, new, save, why in cand:
            if saved >= need:
                break
            a = _bid_action(ctx, "毎週：注文0を下げる" if cat == 0 else "毎週：赤字を損益ゼロへ", kind, eid, new, head + why)
            if a:
                acts.append(a)
                saved += save
    else:
        last_up = _weekly_ups(ctx)
        for kind, eid, x, cid, prod in ents:
            v = a60.get(eid)
            if not v or prod in ctrl:
                continue
            rate = (prof.get(prod) or {}).get("rate") or 0
            ac = _acos(v["cost"], v["sales"])
            bid = ctx.eff_bid(kind, eid)
            if eid in last_up and (ac is None or ac > rate / 2):
                a = _bid_action(ctx, "毎週：強い語が弱まった → 上げる前に戻す", kind, eid, last_up[eid],
                                head + f"60日のACOS{'-' if ac is None else f'{ac*100:.0f}%'}が利益率の半分（{rate*50:.0f}%）を超えた")
            elif v["orders"] >= p["strong_orders"] and ac is not None and ac <= rate / 2 and eid not in changed:
                a = _bid_action(ctx, "毎週：強い語を+10%", kind, eid, bid * (1 + p["strong_up"] / 100),
                                head + f"60日に{v['orders']}件・ACOS{ac*100:.0f}%（利益率の半分{rate*50:.0f}%以下）", up=True)
            else:
                a = None
            if a:
                acts.append(a)
    return acts


def _weekly_ups(ctx) -> dict:
    """毎週の調整で上げた語 → 最初に上げる前の入札（戻すときに使う）。"""
    out = {}
    for r in (ctx.db.query(AdsChange).filter(AdsChange.job == "weekly", AdsChange.mode == "live",
                                             AdsChange.status == "sent", AdsChange.rule == "毎週：強い語を+10%")
              .order_by(AdsChange.created_at.asc()).all()):
        try:
            out.setdefault(r.entity_id, float(r.before))
        except (TypeError, ValueError):
            pass
    for r in ctx.db.query(AdsChange).filter(AdsChange.rule.like("毎週：強い語が弱まった%"),
                                            AdsChange.status == "sent").all():
        out.pop(r.entity_id, None)
    return out


def assign_control(ctx, force=False):
    """ずっと比べる組を決める（まだ無ければ）。広告費の順に2つずつ組にし、くじで片方。"""
    import random
    if ctx.db.query(AdsControl).count() and not force:
        return
    spend = defaultdict(float)
    for r in ctx.rows("campaign", 30):
        spend[ctx.cproduct.get(r.campaign_id, r.campaign_id)] += r.cost
    prods = sorted([k for k in ctx.pcamp if k], key=lambda k: -spend.get(k, 0))
    if len(prods) < 4:
        return
    ctx.db.query(AdsControl).delete()
    total = sum(spend.get(k, 0) for k in prods) or 1
    share, rng = 0.0, random.Random()
    for i in range(0, len(prods), 2):
        pair = prods[i:i + 2]
        pick = rng.choice(pair) if share / total * 100 < ctx.p["control_share"] and (i // 2) % 2 == 0 else None
        for k in pair:
            is_c = (k == pick)
            if is_c:
                share += spend.get(k, 0)
            ctx.db.add(AdsControl(product=k, is_control=is_c, pair_no=i // 2, spend_at_assign=spend.get(k, 0)))
    ctx.db.commit()


def rollback_check(ctx) -> list:
    """毎週削ってから14日：削った商品の売上の伸びが、比べる組より15pt以上低ければ戻す。"""
    from app.models.daily_sales import DailySales
    done = set(_get(ctx.db, "weekly_evaluated", []) or [])
    runs = defaultdict(list)
    limit = datetime.now(timezone.utc) - timedelta(days=14)
    for r in ctx.db.query(AdsChange).filter(AdsChange.job == "weekly", AdsChange.mode == "live",
                                            AdsChange.status == "sent", AdsChange.created_at < limit).all():
        if r.run_id not in done and r.after is not None and r.before is not None:
            try:
                if float(r.after) < float(r.before):
                    runs[r.run_id].append(r)
            except ValueError:
                pass
    out = []
    ctrl = ctx.control()
    for run_id, rows in runs.items():
        d0 = rows[0].created_at.astimezone(JST).date()
        cut = {r.product for r in rows}

        def growth(prods):
            skus = set()
            for k in prods:
                skus |= ctx.skus.get(k, set())
            def s(a, b):
                return sum(_paid_rev(x) for x in ctx.db.query(DailySales).filter(
                    DailySales.sku.in_(skus), DailySales.day >= a, DailySales.day < b).all())
            before = s(d0 - timedelta(days=14), d0)
            after = s(d0, d0 + timedelta(days=14))
            return (after / before - 1) * 100 if before else None
        g_cut, g_ctl = growth(cut), growth(ctrl)
        done.add(run_id)
        if g_cut is not None and g_ctl is not None and g_cut < g_ctl - ctx.p["rollback_drop"]:
            out.append({"run_id": run_id, "cut": g_cut, "control": g_ctl})
            _set(ctx.db, "weekly_pause_until", (ctx.today + timedelta(days=14)).isoformat())
    _set(ctx.db, "weekly_evaluated", sorted(done))
    return out


# ---------------------------------------------------------------- 見張り（毎時）

def record_usage(ctx):
    ids = [cid for cid, c in ctx.campaigns.items() if c.get("state") == "ENABLED"]
    if not ids:
        return 0
    n = 0
    for u in ads_sp.budget_usage(ctx.rt, ctx.pid, ids):
        ctx.db.add(AdsBudgetUsage(at=datetime.now(timezone.utc), day=ctx.today, hour=ctx.now.hour,
                                  campaign_id=str(u.get("campaignId")), budget=float(u.get("budget") or 0),
                                  usage_pct=float(u.get("budgetUsagePercent") or 0)))
        n += 1
    ctx.db.commit()
    return n


def _spend_at(ctx, day, hour) -> float:
    rows = ctx.db.query(AdsBudgetUsage).filter(AdsBudgetUsage.day == day, AdsBudgetUsage.hour == hour).all()
    return sum(r.budget * r.usage_pct / 100 for r in rows)


def _orders_today(ctx) -> int:
    from app.services.amazon_api import _call_sp_api
    import urllib.parse
    start = datetime(ctx.today.year, ctx.today.month, ctx.today.day, tzinfo=JST).astimezone(timezone.utc)
    q = urllib.parse.urlencode({"MarketplaceIds": "A1VC38T7YXB528",
                                "CreatedAfter": start.strftime("%Y-%m-%dT%H:%M:%SZ")})
    n, token = 0, None
    for _ in range(10):
        path = f"/orders/v0/orders?{q}" + (f"&NextToken={urllib.parse.quote(token)}" if token else "")
        res = (_call_sp_api(path) or {}).get("payload") or {}
        n += sum(1 for o in res.get("Orders") or [] if o.get("OrderStatus") != "Canceled")
        token = res.get("NextToken")
        if not token:
            break
    return n


def job_watch(ctx) -> dict:
    """12時以降、広告費のペースが普段の1.5倍以上で注文が同じだけ増えていなければ、
    今日送った入札の上げを戻して知らせる。両方増えているなら知らせるだけ。1日1回。"""
    from app.models.daily_sales import DailySales
    if ctx.now.hour < 12 or _get(ctx.db, "watch_fired") == ctx.today.isoformat():
        return {}
    h = ctx.now.hour
    now_sp = _spend_at(ctx, ctx.today, h)
    past = [_spend_at(ctx, ctx.today - timedelta(days=i), h) for i in range(1, 8)]
    past = [x for x in past if x > 0]
    if len(past) < 3 or now_sp <= 0:
        return {}
    usual = sorted(past)[len(past) // 2]
    ratio = now_sp / usual if usual else 0
    if ratio < ctx.p["runaway"]:
        return {"ratio": ratio}
    units = [sum(x.units - (x.vine_units or 0) for x in ctx.db.query(DailySales).filter(
        DailySales.day == ctx.today - timedelta(days=i)).all()) for i in range(1, 15)]
    usual_orders = (sum(units) / len(units)) * h / 24 if units else 0
    try:
        o = _orders_today(ctx)
    except Exception as e:
        o = None
        logger.warning(f"[ads_ops] 今日の注文を読めません: {e}")
    o_ratio = (o / usual_orders) if (o is not None and usual_orders) else None
    _set(ctx.db, "watch_fired", ctx.today.isoformat())
    msg = (f"⚠️ Amazon広告：{h}時の広告費が普段の{ratio:.1f}倍（{now_sp:,.0f}円／普段{usual:,.0f}円）。"
           f"注文は{'?' if o_ratio is None else f'{o_ratio:.1f}倍'}。")
    if o_ratio is not None and o_ratio >= ratio / ctx.p["runaway"]:
        _line(msg + "注文も増えているので、知らせるだけにします。")
        return {"ratio": ratio, "orders": o_ratio, "reverted": 0}
    start = datetime(ctx.today.year, ctx.today.month, ctx.today.day, tzinfo=JST).astimezone(timezone.utc)
    ups = [r for r in ctx.db.query(AdsChange).filter(AdsChange.mode == "live", AdsChange.status == "sent",
                                                     AdsChange.created_at >= start,
                                                     AdsChange.entity.in_(["keyword_bid", "target_bid",
                                                                           "adgroup_bid", "budget"])).all()
           if _num(r.after) > _num(r.before)]
    mode = switches(ctx.db).get("watch")
    n = 0
    if ups and mode == "live":
        n = revert_rows(ctx, ups, why="見張り：広告費だけ増えた")
    _line(msg + (f"今日上げた{len(ups)}件を戻しました。" if n else
                 f"今日上げた{len(ups)}件を戻す候補です（見張りは「送らない試し」なので戻していません）。" if ups
                 else "今日はツールが上げたものはありません。"))
    return {"ratio": ratio, "orders": o_ratio, "reverted": n}


def job_sale(ctx) -> list:
    """参加するセール中：予算の9割を使ったキャンペーンを ×1.5（1日2回まで）。終わった翌日に戻す。"""
    from app.models.daily_sales import SaleWindow
    acts = []
    wins = [w for w in ctx.db.query(SaleWindow).all() if getattr(w, "ads_participate", True)]
    on = any(w.start_date <= ctx.today <= w.end_date for w in wins)
    base = _get(ctx.db, "sale_base", {}) or {}
    if on:
        cnt = _get(ctx.db, "sale_topups", {}) or {}
        cnt = {k: v for k, v in cnt.items() if v.get("day") == ctx.today.isoformat()}
        latest = {}
        for r in ctx.db.query(AdsBudgetUsage).filter(AdsBudgetUsage.day == ctx.today).all():
            latest[r.campaign_id] = r
        for cid, r in latest.items():
            c = ctx.campaigns.get(cid)
            if not c or c.get("state") != "ENABLED" or r.usage_pct < 90:
                continue
            if (cnt.get(cid) or {}).get("n", 0) >= 2:
                continue
            budget = float((c.get("budget") or {}).get("budget") or 0)
            base.setdefault(cid, budget)
            acts.append(_act(rule="セール中：予算の9割 → ×1.5", entity="budget", entity_id=cid, campaign_id=cid,
                             ad_group_id="", product=ctx.cproduct[cid], text=c.get("name"), before=budget,
                             after=round(budget * ctx.p["sale_topup"]), up=True,
                             why=f"{ctx.now.hour}時に予算の{r.usage_pct:.0f}%"))
            cnt[cid] = {"day": ctx.today.isoformat(), "n": (cnt.get(cid) or {}).get("n", 0) + 1}
        ctx._sale_state = (base, cnt)
    elif base:
        for cid, b in base.items():
            c = ctx.campaigns.get(cid)
            if c:
                now_b = float((c.get("budget") or {}).get("budget") or 0)
                if now_b != b:
                    acts.append(_act(rule="セールが終わった → 予算を戻す", entity="budget", entity_id=cid,
                                     campaign_id=cid, ad_group_id="", product=ctx.cproduct[cid],
                                     text=c.get("name"), before=now_b, after=b, why="セールの継ぎ足しを元へ"))
        ctx._sale_state = ({}, {})
    return acts


# ---------------------------------------------------------------- 送る（安全装置つき）

def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _line(text):
    try:
        from app.services.ads_auto_launch import _line as send
        send(text)
    except Exception as e:
        logger.warning(f"[ads_ops] LINEに送れません: {e}")


# お知らせに出す、何をしたかの呼び名
_ENTITY_JA = {
    "budget": "予算",
    "keyword_bid": "入札",
    "target_bid": "入札",
    "adgroup_bid": "入札",
    "keyword_create": "キーワード追加",
    "target_create": "ターゲット追加",
    "negative_create": "除外追加",
    "negative_delete": "除外の取り消し",
    "keyword_state": "キーワードの状態",
    "target_state": "ターゲットの状態",
    "campaign_create": "広告を開始",
    "campaign_state": "キャンペーンの状態",
}


def _yen(v) -> str:
    n = _num(v)
    return f"{n:,.0f}円" if n else str(v or "")


def _change_lines(db: Session, run_id: str, max_lines: int = 8,
                  statuses: tuple = ("sent",)) -> list:
    """送った変更を「商品ごとに何をしたか」の行にする。

    お知らせが「3件を送りました」だけだと、どの商品に何が起きたのか
    画面を開くまで分からない。短い商品名とSKU、金額の前後まで出す。
    """
    rows = (db.query(AdsChange)
            .filter(AdsChange.run_id == run_id,
                    AdsChange.status.in_(list(statuses)))
            .all())
    if not rows:
        return []

    who = {}
    try:
        from app.api.routes.ads import _product_of_campaigns
        from app.models.ads import AdsCampaign
        cids = {str(r.campaign_id or "") for r in rows if r.campaign_id}
        camps = (db.query(AdsCampaign)
                 .filter(AdsCampaign.campaign_id.in_(cids)).all()) if cids else []
        who = _product_of_campaigns(db, camps)
    except Exception as e:
        logger.warning(f"[ads_ops] 商品名を引けません: {e}")

    # 作ったばかりのキャンペーンは、まだ手元の一覧に無い（取り込みは毎朝）。
    # そのときは変更の記録に残っている呼び名（a07・a05_black）から商品を引く。
    # 引けないと「・a07 入札 16円→18円」のように記号だけのお知らせになる
    cache = {}

    def _by_label(label: str):
        label = (label or "").strip()
        if not label:
            return None
        if label in cache:
            return cache[label]
        try:
            from app.models.product import Product
            prods = (db.query(Product)
                     .filter(Product.is_active == True).all())   # noqa: E712
        except Exception:
            return None
        hit = next((p for p in prods if (p.sku or "") == label), None)
        if hit is None:
            # 「a07」のように色の付かない呼び名は、前方一致で先頭の子を代表に
            kids = sorted([p for p in prods
                           if (p.sku or "").startswith(label + "_")],
                          key=lambda p: p.sku or "")
            hit = kids[0] if kids else None
        got = ({"sku": hit.sku or "", "product_name": hit.name or ""}
               if hit is not None else None)
        cache[label] = got
        return got

    try:
        from app.services.vine_watch import _short
    except Exception:
        def _short(name, asin=""):
            return (name or asin or "")[:34]

    groups = {}
    order = []
    for r in rows:
        info = (who.get(str(r.campaign_id or ""))
                or _by_label(r.product or "") or {})
        sku = info.get("sku") or ""
        name = _short(info.get("product_name") or "") or (r.product or "") or sku
        key = (name, sku, _ENTITY_JA.get(r.entity or "", r.entity or ""))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(r)

    lines = []
    for key in order[:max_lines]:
        name, sku, what = key
        rs = groups[key]
        head = f"・{name}" + (f"（{sku}）" if sku else "")
        money = what in ("予算", "入札")
        if money and len(rs) == 1:
            body = f"{what} {_yen(rs[0].before)}→{_yen(rs[0].after)}"
        elif money:
            lo = min(_num(r.after) for r in rs)
            hi = max(_num(r.after) for r in rs)
            rng = _yen(lo) if lo == hi else f"{_yen(lo)}〜{_yen(hi)}"
            body = f"{what}を{len(rs)}件変更（{rng}）"
        elif len(rs) == 1:
            t = (rs[0].text or "").strip()
            body = what + (f"「{t[:20]}」" if t else "")
        else:
            body = f"{what} {len(rs)}件"
        lines.append(f"{head} {body}")
    if len(order) > max_lines:
        lines.append(f"・ほか{len(order) - max_lines}件")
    return lines


def _check(ctx, acts) -> list:
    """送る前の点検。問題があれば理由を返す（1つでもあれば1件も送らない）。"""
    bad = []
    for a in acts:
        e = a["entity"]
        if e.endswith("_bid") or e == "budget":
            b, n = _num(a["before"]), _num(a["after"])
            if e.endswith("_bid") and n < ctx.p["min_bid"]:
                bad.append(f"{a['text']}：入札{n}円が下限未満")
            if n > b and not a.get("up"):
                bad.append(f"{a['text']}：決まりにない上げ（{b}→{n}）")
            if n < b / 2 - 0.5:
                bad.append(f"{a['text']}：半分より大きい下げ（{b}→{n}）")
    return bad


def _fresh_value(ctx, a):
    e, eid = a["entity"], a["entity_id"]
    if e == "keyword_bid":
        return ctx.eff_bid("keyword", eid)
    if e == "target_bid":
        return ctx.eff_bid("target", eid)
    if e == "adgroup_bid":
        return float((ctx.ad_groups.get(eid) or {}).get("defaultBid") or 0)
    if e == "budget":
        return float(((ctx.campaigns.get(eid) or {}).get("budget") or {}).get("budget") or 0)
    if e in ("keyword_state", "target_state"):
        x = (ctx.keywords if e.startswith("keyword") else ctx.targets).get(eid) or {}
        return x.get("state")
    return None


def _send(ctx, acts) -> list:
    """種類ごとにまとめて送る。行ごとに (ok, 新しいID or エラー) を返す。"""
    rt, pid = ctx.rt, ctx.pid
    res = [None] * len(acts)

    def run(idx, fn, rows, id_key=None):
        if not idx:
            return
        r = fn(rt, pid, rows)
        okmap = {x.get("index"): x for x in r.get("success") or []}
        errmap = {x.get("index"): x for x in r.get("error") or []}
        for j, i in enumerate(idx):
            if j in okmap:
                res[i] = (True, str(okmap[j].get(id_key) or "") if id_key else "")
            else:
                from app.services.amazon_ads import explain
                res[i] = (False, explain(errmap.get(j) or {}))

    by = defaultdict(list)
    for i, a in enumerate(acts):
        by[a["entity"]].append(i)
    run(by["keyword_bid"], ads_sp.update_keywords,
        [{"keywordId": acts[i]["entity_id"], "bid": _num(acts[i]["after"])} for i in by["keyword_bid"]])
    run(by["target_bid"], ads_sp.update_targets,
        [{"targetId": acts[i]["entity_id"], "bid": _num(acts[i]["after"])} for i in by["target_bid"]])
    run(by["adgroup_bid"], ads_sp.update_ad_groups,
        [{"adGroupId": acts[i]["entity_id"], "defaultBid": _num(acts[i]["after"])} for i in by["adgroup_bid"]])
    run(by["budget"], ads_sp.update_campaigns,
        [{"campaignId": acts[i]["entity_id"], "budget": {"budgetType": "DAILY", "budget": _num(acts[i]["after"])}}
         for i in by["budget"]])
    run(by["keyword_state"], ads_sp.update_keywords,
        [{"keywordId": acts[i]["entity_id"], "state": acts[i]["after"]} for i in by["keyword_state"]])
    run(by["target_state"], ads_sp.update_targets,
        [{"targetId": acts[i]["entity_id"], "state": acts[i]["after"]} for i in by["target_state"]])
    run(by["keyword_create"], ads_sp.create_keywords,
        [{"campaignId": acts[i]["campaign_id"], "adGroupId": acts[i]["ad_group_id"], "state": "ENABLED",
          "keywordText": acts[i]["text"], "bid": _num(acts[i]["after"]),
          "matchType": "EXACT" if acts[i]["rule"].endswith("P→E") else "PHRASE"} for i in by["keyword_create"]],
        "keywordId")
    run(by["target_create"], ads_sp.create_targets,
        [{"campaignId": acts[i]["campaign_id"], "adGroupId": acts[i]["ad_group_id"], "state": "ENABLED",
          "bid": _num(acts[i]["after"]), "expressionType": "MANUAL",
          "expression": [{"type": "ASIN_SAME_AS", "value": acts[i]["text"].upper()}]} for i in by["target_create"]],
        "targetId")
    kw_neg = [i for i in by["negative_create"] if acts[i]["after"] != "ASIN"]
    as_neg = [i for i in by["negative_create"] if acts[i]["after"] == "ASIN"]
    run(kw_neg, ads_sp.create_negative_keywords,
        [{"campaignId": acts[i]["campaign_id"], "adGroupId": acts[i]["ad_group_id"], "state": "ENABLED",
          "keywordText": acts[i]["text"], "matchType": "NEGATIVE_EXACT"} for i in kw_neg], "negativeKeywordId")
    run(as_neg, ads_sp.create_negative_targets,
        [{"campaignId": acts[i]["campaign_id"], "adGroupId": acts[i]["ad_group_id"], "state": "ENABLED",
          "expression": [{"type": "ASIN_SAME_AS", "value": acts[i]["text"].upper()}]} for i in as_neg],
        "targetId")
    for i in by["negative_delete"]:
        try:
            if acts[i].get("before") == "ASIN":
                ads_sp.delete_negative_targets(rt, pid, [acts[i]["entity_id"]])
            else:
                ads_sp.delete_negative_keywords(rt, pid, [acts[i]["entity_id"]])
            res[i] = (True, "")
        except Exception as e:
            res[i] = (False, str(e)[:200])
    for i in by["campaign_create"]:
        try:
            res[i] = (True, _create_campaign(ctx, acts[i]))
        except Exception as e:
            res[i] = (False, str(e)[:300])
    return res


def _create_campaign(ctx, a) -> str:
    """P/G/E の入れ物を作る：キャンペーン → 広告グループ → 商品広告。語は昇格で入る。"""
    from app.services import amazon_ads
    spec = json.loads(a["after"])
    t, prod = spec["type"], a["product"]
    camp = {"name": f"{PREFIX[t]}_{prod}", "targetingType": "MANUAL", "state": "ENABLED",
            "startDate": ctx.today.isoformat(),
            "budget": {"budgetType": "DAILY", "budget": spec["budget"]},
            "dynamicBidding": {"strategy": "LEGACY_FOR_SALES", "placementBidding": []}}
    r = ads_sp.create_campaigns(ctx.rt, ctx.pid, [camp])
    if not r.get("success"):
        raise amazon_ads.AdsError("キャンペーンを作れません：" + amazon_ads.explain(r.get("error")))
    cid = str(r["success"][0]["campaignId"])
    try:
        g = ads_sp.create_ad_groups(ctx.rt, ctx.pid, [{"campaignId": cid, "name": f"{t}_{prod}",
                                                        "state": "ENABLED", "defaultBid": spec["bid"]}])
        if not g.get("success"):
            raise amazon_ads.AdsError("広告グループを作れません：" + amazon_ads.explain(g.get("error")))
        gid = str(g["success"][0]["adGroupId"])
        pa = ads_sp.create_product_ads(ctx.rt, ctx.pid, [{"campaignId": cid, "adGroupId": gid, "sku": s,
                                                           "state": "ENABLED"} for s in spec["skus"]])
        if not pa.get("success"):
            raise amazon_ads.AdsError("商品広告を作れません：" + amazon_ads.explain(pa.get("error")))
    except Exception:
        amazon_ads._archive_campaign(ctx.rt, ctx.pid, cid)
        raise
    return cid


def _undo_rows(acts, results) -> list:
    """成功した行を元に戻すための行を作る。"""
    back = []
    for a, r in zip(acts, results):
        if not r or not r[0]:
            continue
        e = a["entity"]
        if e.endswith("_bid") or e == "budget":
            back.append(dict(a, before=a["after"], after=a["before"], up=True))
        elif e in ("keyword_create", "target_create"):
            back.append(dict(a, entity=e.replace("_create", "_state"), entity_id=r[1],
                             before="ENABLED", after="ARCHIVED"))
        elif e == "negative_create":
            back.append(dict(a, entity="negative_delete", entity_id=r[1], before=a["after"]))
        elif e == "campaign_create" and r[1]:
            back.append(dict(a, entity="campaign_archive", entity_id=r[1]))
    return back


def _send_undo(ctx, back):
    from app.services import amazon_ads
    simple = [b for b in back if b["entity"] != "campaign_archive"]
    if simple:
        _send(ctx, simple)
    for b in back:
        if b["entity"] == "campaign_archive":
            amazon_ads._archive_campaign(ctx.rt, ctx.pid, b["entity_id"])


def apply(ctx, job: str, acts: list, mode: str = None) -> dict:
    """計画を記録し、live なら安全装置を通して送る。"""
    db = ctx.db
    mode = mode or switches(db).get(job, "dry")
    acts = [a for a in acts if a]
    run_id = f"{job}-{ctx.now.strftime('%Y%m%d%H%M')}-{uuid.uuid4().hex[:6]}"
    out = {"run_id": run_id, "mode": mode, "planned": len(acts), "sent": 0, "skipped": 0, "failed": 0}
    if mode == "off" or not acts:
        return out

    def log(a, status, mode_, err=None, new_id=None):
        db.add(AdsChange(run_id=run_id, job=job, rule=a["rule"], entity=a["entity"],
                         entity_id=new_id or a.get("entity_id") or "", campaign_id=a.get("campaign_id"),
                         ad_group_id=a.get("ad_group_id"), product=a.get("product"), text=(a.get("text") or "")[:300],
                         before=str(a.get("before")), after=str(a.get("after")), why=a.get("why"),
                         mode=mode_, status=status, error=err))

    if mode != "live":
        for a in acts:
            log(a, "planned", "dry")
        db.commit()
        return out

    # 1. 読み直して、前の値が合わない行は送らない
    ctx.reload()
    go = []
    for a in acts:
        cur = _fresh_value(ctx, a)
        if cur is not None and str(cur) != str(a["before"]) and _num(cur) != _num(a["before"]):
            log(a, "skipped", "live", err=f"今の値が{cur}で計画の前の値{a['before']}と違う")
            out["skipped"] += 1
        else:
            go.append(a)
    # 2. 点検
    bad = _check(ctx, go)
    if bad:
        for a in go:
            log(a, "failed", "live", err="点検で止めた：" + " / ".join(bad[:5]))
        db.commit()
        out["failed"] = len(go)
        out["error"] = bad
        _line(f"⚠️ Amazon広告「{JOBS[job]['name']}」：点検で止めました（{len(bad)}件）。{bad[0]}")
        return out
    # 3. 送る。一部でも失敗したら、成功した分も戻す
    res = _send(ctx, go)
    fails = [i for i, r in enumerate(res) if not r or not r[0]]
    if fails:
        try:
            _send_undo(ctx, _undo_rows(go, res))
        except Exception as e:
            logger.warning(f"[ads_ops] 戻せませんでした: {e}")
        for a, r in zip(go, res):
            log(a, "failed", "live", err=(r[1] if r and not r[0] else "ほかの行が失敗したので戻した"))
        db.commit()
        out["failed"] = len(go)
        _line(f"⚠️ Amazon広告「{JOBS[job]['name']}」：{len(fails)}件が失敗したので、全部戻しました。")
        return out
    # 4. 読み直して照合
    ctx.reload()
    for a, r in zip(go, res):
        new_id = r[1] or a.get("entity_id")
        status, err = "sent", None
        if a["entity"].endswith("_bid") or a["entity"] == "budget" or a["entity"].endswith("_state"):
            cur = _fresh_value(ctx, a)
            if cur is not None and str(cur) != str(a["after"]) and _num(cur) != _num(a["after"]):
                err = f"送ったあと読み直すと{cur}（送った値{a['after']}）"
        log(a, status, "live", err=err, new_id=new_id)
    db.commit()
    out["sent"] = len(go)
    return out


def revert_rows(ctx, rows: list, why: str = "") -> int:
    """送った行を元に戻す（入札・予算は前の値へ、作ったものはアーカイブ、除外は外す）。"""
    acts, keep = [], []
    for r in rows:
        if r.status != "sent" or r.mode != "live":
            continue
        a = dict(rule=f"戻す：{r.rule}", entity=r.entity, entity_id=r.entity_id, campaign_id=r.campaign_id,
                 ad_group_id=r.ad_group_id, product=r.product, text=r.text, before=r.before, after=r.after,
                 why=why)
        if r.entity in ("keyword_state", "target_state"):
            continue   # アーカイブは戻せない（よい語ならオートがまた拾って昇格する）
        acts.append(a)
        keep.append(r)
    back = _undo_rows(acts, [(True, a["entity_id"]) for a in acts])
    if not back:
        return 0
    _send_undo(ctx, back)
    now = datetime.now(timezone.utc)
    for r in keep:
        r.status = "reverted"
        r.reverted_at = now
    ctx.db.commit()
    return len(keep)


# ---------------------------------------------------------------- 毎日の入口

def run_job(db: Session, job: str, mode: str = None, force: bool = False) -> dict:
    ctx = Ctx(db)
    fn = {"newprod": job_newprod, "budget": job_budget, "promote": job_promote,
          "negative": job_negative, "archive": job_archive,
          "weekly": lambda c: job_weekly(c, force=force), "sale": job_sale}[job]
    acts = fn(ctx)
    out = apply(ctx, job, acts, mode)
    if job == "sale" and out.get("mode") == "live" and hasattr(ctx, "_sale_state"):
        base, cnt = ctx._sale_state
        _set(db, "sale_base", base)
        _set(db, "sale_topups", cnt)
    return out


def tick(db: Session) -> dict:
    """スケジューラから5分ごとに呼ぶ。時刻が来ていて今日まだのものを順に動かす。"""
    from app.services import ads_reports
    now = now_jst()
    today = now.date().isoformat()
    last = _get(db, "last_run", {}) or {}
    sw = switches(db)
    done = {}

    def due(key, hm):
        return (now.hour, now.minute) >= hm and last.get(key) != today

    if due("reports", (7, 0)):
        try:
            done["reports"] = ads_reports.daily(db, now.date())
            last["reports"] = today
        except Exception as e:
            last["reports_error"] = f"{today} {e}"[:300]
            logger.warning(f"[ads_ops] レポートの取り込みに失敗: {e}")
        # 画面の「広告」一覧（キャンペーンの費用・売上）も同じときに更新する。
        # こちらは手で押したときだけ動く作りだったので、12/11から10日間
        # 止まったままになり、古い数字を見て判断しかけた
        try:
            done["campaigns"] = _sync_campaigns(days=14)
        except Exception as e:
            logger.warning(f"[ads_ops] 広告一覧の更新に失敗: {e}")
            done["campaigns"] = {"error": str(e)[:200]}
        _set(db, "last_run", last)
    if last.get("reports") != today:
        return done   # レポートが今日入っていないうちは、判断する処理は動かさない

    for job in ("newprod", "budget", "promote", "negative", "archive", "weekly"):
        if sw.get(job) == "off" or not due(job, JOBS[job]["at"]):
            continue
        try:
            out = run_job(db, job)
            done[job] = out
            if out.get("mode") == "live" and out.get("sent"):
                detail = _change_lines(db, out.get("run_id") or "")
                _line(f"📣 Amazon広告「{JOBS[job]['name']}」：{out['sent']}件を送りました。"
                      + ("\n" + "\n".join(detail) if detail else "")
                      + "\nツールの「広告 → 自動運用」で中身を見られます。")
        except Exception as e:
            logger.warning(f"[ads_ops] {job} でエラー: {e}")
            done[job] = {"error": str(e)[:300]}
        last[job] = today
        _set(db, "last_run", last)

    # 月曜：削ってから14日の見直し
    if now.weekday() == 0 and due("rollback", (9, 50)):
        try:
            ctx = Ctx(db)
            bad = rollback_check(ctx)
            for b in bad:
                rows = db.query(AdsChange).filter(AdsChange.run_id == b["run_id"]).all()
                n = revert_rows(ctx, rows, why="売上が比べる組より落ちた")
                _line(f"↩️ Amazon広告：毎週の削りで売上の伸びが{b['cut']:.0f}%（比べる組{b['control']:.0f}%）。"
                      f"{n}件を戻し、毎週の調整を2週間止めます。")
        except Exception as e:
            logger.warning(f"[ads_ops] 見直しでエラー: {e}")
        last["rollback"] = today
        _set(db, "last_run", last)

    # 8時：TACOSが高すぎたら知らせる
    if due("alert", (8, 0)):
        try:
            ctx = Ctx(db, live_lists=False)
            t = shop_tacos(ctx)
            if t and t["tacos"] is not None and t["tacos"] > ctx.p["alert_tacos"]:
                _line(f"⚠️ Amazon広告：直近7日の店全体TACOSが{t['tacos']:.1f}%"
                      f"（目安{ctx.p['alert_tacos']}%）。広告費{t['cost']:,.0f}円／売上{t['sales']:,.0f}円")
        except Exception as e:
            logger.warning(f"[ads_ops] TACOSの知らせでエラー: {e}")
        last["alert"] = today
        _set(db, "last_run", last)
    return done


_SERVING_JA = {
    "ADVERTISER_PAYMENT_FAILURE": "広告の支払いに失敗しています（広告コンソールの「お支払い」でカードを直してください）",
    "ADVERTISER_EXCEED_SPENDS_LIMIT": "広告費の上限に届いています",
    "ADVERTISER_ACCOUNT_OUT_OF_BUDGET": "アカウントの予算を使い切っています",
    "ADVERTISER_POLICING_SUSPENDED": "広告アカウントが停止されています",
}


def check_serving(ctx) -> dict:
    """広告が出ていない理由（支払いの失敗など）を見張る。全部の広告が止まるので1日1回LINEで知らせる。"""
    bad = defaultdict(int)
    for a in ctx.pads:
        if a.get("state") != "ENABLED":
            continue
        st = ((a.get("extendedData") or {}).get("servingStatus") or "").upper()
        if st.startswith("ADVERTISER_"):
            bad[st] += 1
    info = {"day": ctx.today.isoformat(), "at": ctx.now.isoformat(), "statuses": dict(bad)}
    prev = _get(ctx.db, "serving_alert") or {}
    _set(ctx.db, "serving_alert", info)
    if bad and prev.get("notified") != ctx.today.isoformat():
        why = "・".join(_SERVING_JA.get(k, k) for k in bad)
        _line(f"🚨 Amazon広告が止まっています（{sum(bad.values())}件）：{why}")
        info["notified"] = ctx.today.isoformat()
        _set(ctx.db, "serving_alert", info)
    elif not bad and prev.get("statuses"):
        _line("✅ Amazon広告がまた出るようになりました。")
    return dict(bad)


def hourly(db: Session) -> dict:
    """7〜23時、毎時1回：予算の使い具合の記録・セール中の継ぎ足し・見張り。"""
    now = now_jst()
    if not (7 <= now.hour <= 23):
        return {}
    key = f"{now.date().isoformat()}-{now.hour}"
    if _get(db, "hourly_last") == key:
        return {}
    _set(db, "hourly_last", key)
    ctx = Ctx(db)
    out = {"usage": record_usage(ctx), "serving": check_serving(ctx)}
    sw = switches(db)
    if sw.get("sale") != "off":
        try:
            out["sale"] = run_job(db, "sale")
        except Exception as e:
            out["sale"] = {"error": str(e)[:200]}
    if sw.get("watch") != "off":
        try:
            out["watch"] = job_watch(ctx)
        except Exception as e:
            out["watch"] = {"error": str(e)[:200]}
    return out


def _sync_campaigns(days: int = 14) -> dict:
    """画面の「広告」一覧（キャンペーンごとの費用・売上）を取り直す。

    毎朝のレポート取り込みと一緒に呼ぶ。別の糸で動かして待たない。
    """
    import threading
    import uuid as _uuid
    from app.api.routes.ads import _run_ads_sync, _resolve_report_range
    start, end, n = _resolve_report_range(days, None, None)
    job_id = str(_uuid.uuid4())
    t = threading.Thread(target=_run_ads_sync,
                         args=(job_id, n, start, end, 14), daemon=True)
    t.start()
    return {"job_id": job_id, "from": start, "to": end}
