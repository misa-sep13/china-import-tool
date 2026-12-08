"""広告レポートを日ごとに取り込む（毎朝7時）。

決まりはどれも「60日で何件売れたか」「直近30日に売れたか」で判断するので、
合計ではなく1日1行で持つ。注文の帰属は1〜2週間かけて増えるので、
毎朝「直近14日」を取り直して入れ替える。初回だけ60日さかのぼる。
"""
import gzip
import json
import logging
import time
import urllib.request
from datetime import date, timedelta

from sqlalchemy.orm import Session

from app.models.ads_ops import AdsReportDaily
from app.services import amazon_ads

logger = logging.getLogger(__name__)

_REPORTS = {
    "target": {
        "reportTypeId": "spTargeting",
        "groupBy": ["targeting"],
        "columns": ["date", "campaignId", "campaignName", "adGroupId", "keywordId",
                    "keyword", "matchType", "targeting", "impressions", "clicks",
                    "cost", "purchases7d", "sales7d"],
    },
    "term": {
        "reportTypeId": "spSearchTerm",
        "groupBy": ["searchTerm"],
        "columns": ["date", "campaignId", "campaignName", "adGroupId", "keywordId",
                    "keyword", "matchType", "targeting", "searchTerm", "impressions",
                    "clicks", "cost", "purchases7d", "sales7d"],
    },
    "campaign": {
        "reportTypeId": "spCampaigns",
        "groupBy": ["campaign"],
        "columns": ["date", "campaignId", "campaignName", "campaignBudgetAmount",
                    "impressions", "clicks", "cost", "purchases7d", "sales7d"],
    },
}


def _fetch(rt, pid, kind: str, start: date, end: date) -> list:
    spec = _REPORTS[kind]
    body = {
        "name": f"ops_{kind}_{start}_{end}_{int(time.time())}",
        "startDate": start.isoformat(), "endDate": end.isoformat(),
        "configuration": {
            "adProduct": "SPONSORED_PRODUCTS",
            "groupBy": spec["groupBy"],
            "columns": spec["columns"],
            "reportTypeId": spec["reportTypeId"],
            "timeUnit": "DAILY",
            "format": "GZIP_JSON",
        },
    }
    rid = (amazon_ads._call(rt, "POST", "/reporting/reports", body, pid,
                            "application/vnd.createasyncreportrequest.v3+json")
           or {}).get("reportId")
    if not rid:
        raise amazon_ads.AdsError(f"広告レポート（{kind}）を頼めませんでした")
    for _ in range(120):          # 最大10分
        time.sleep(5)
        st = amazon_ads._call(rt, "GET", f"/reporting/reports/{rid}", None, pid) or {}
        if st.get("status") == "COMPLETED":
            with urllib.request.urlopen(st["url"], timeout=60) as r:
                raw = r.read()
            try:
                return json.loads(gzip.decompress(raw))
            except OSError:
                return json.loads(raw)
        if st.get("status") == "FAILURE":
            raise amazon_ads.AdsError(f"広告レポート（{kind}）が失敗：{st.get('failureReason')}")
    raise amazon_ads.AdsError(f"広告レポート（{kind}）が10分でできませんでした")


def _row(kind: str, x: dict) -> AdsReportDaily:
    tgt = x.get("keyword") or x.get("targeting") or ""
    return AdsReportDaily(
        kind=kind, day=date.fromisoformat(str(x.get("date"))[:10]),
        campaign_id=str(x.get("campaignId") or ""),
        campaign_name=x.get("campaignName") or "",
        ad_group_id=str(x.get("adGroupId") or ""),
        target_id=str(x.get("keywordId") or ""),
        target_text=tgt, match_type=x.get("matchType") or "",
        search_term=(x.get("searchTerm") or "") if kind == "term" else "",
        budget=x.get("campaignBudgetAmount"),
        impressions=int(x.get("impressions") or 0), clicks=int(x.get("clicks") or 0),
        cost=float(x.get("cost") or 0), orders=int(x.get("purchases7d") or 0),
        sales=float(x.get("sales7d") or 0))


def sync(db: Session, start: date, end: date) -> dict:
    """start〜end を取り直して入れ替える。31日ずつに分けて頼む（APIの上限）。"""
    from app.services.ads_auto_launch import get_conn
    conn = get_conn(db)
    if not (conn.refresh_token and conn.profile_id):
        raise amazon_ads.AdsError("広告APIがつながっていません")
    rt, pid = conn.refresh_token, conn.profile_id
    out = {}
    for kind in _REPORTS:
        n = 0
        s = start
        while s <= end:
            e = min(end, s + timedelta(days=30))
            rows = _fetch(rt, pid, kind, s, e)
            db.query(AdsReportDaily).filter(
                AdsReportDaily.kind == kind, AdsReportDaily.day >= s,
                AdsReportDaily.day <= e).delete(synchronize_session=False)
            for x in rows:
                try:
                    db.add(_row(kind, x))
                    n += 1
                except (ValueError, TypeError):
                    continue
            db.commit()
            s = e + timedelta(days=1)
        out[kind] = n
    return out


def first_day(db: Session):
    r = db.query(AdsReportDaily.day).order_by(AdsReportDaily.day.asc()).first()
    return r[0] if r else None


def daily(db: Session, today: date) -> dict:
    """毎朝。初回は60日、ふだんは直近14日を取り直す（帰属が遅れて増えるため）。"""
    end = today - timedelta(days=1)
    have = first_day(db)
    start = today - timedelta(days=60 if have is None else 14)
    return sync(db, start, end)
