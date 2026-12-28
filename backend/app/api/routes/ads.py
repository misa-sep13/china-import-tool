from fastapi import APIRouter, Query, HTTPException
from pydantic import BaseModel
from typing import Optional
from app.core.database import SessionLocal
from app.models.ads import (
    AdsCampaign, AdsAdGroup, AdsKeyword, AdsTarget, AdsSearchTerm, AdsSyncLog,
)
from datetime import date, datetime, timezone, timedelta
import threading, uuid, logging
import re
import csv
import io

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ads", tags=["ads"])

_jobs: dict = {}
_jobs_lock = threading.Lock()


class AdsBudgetCsvRequest(BaseModel):
    csv_text: str


def _update_job(job_id: str, **kw):
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id].update(kw)


def _parse_report_date(value: str, field_name: str):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{field_name}はYYYY-MM-DDで指定してください")


def _resolve_report_range(days: int, start_date: str = None, end_date: str = None):
    if start_date or end_date:
        if not start_date or not end_date:
            raise HTTPException(status_code=400, detail="start_dateとend_dateは両方指定してください")
        start = _parse_report_date(start_date, "start_date")
        end = _parse_report_date(end_date, "end_date")
        if end < start:
            raise HTTPException(status_code=400, detail="end_dateはstart_date以降にしてください")
        report_days = (end - start).days + 1
        if report_days > 90:
            raise HTTPException(status_code=400, detail="取得期間は90日以内にしてください")
        return start.isoformat(), end.isoformat(), report_days

    end = (datetime.utcnow() - timedelta(days=1)).date()
    start = end - timedelta(days=days - 1)
    return start.isoformat(), end.isoformat(), days


def _report_metric(row: dict, name: str, attribution_days: int):
    for key in (f"{name}{attribution_days}d", f"{name}30d", f"{name}14d", f"{name}7d"):
        value = row.get(key)
        if value is not None and value != "":
            return value
    return 0


def _run_ads_sync(
    job_id: str,
    days: int,
    report_start_date: str,
    report_end_date: str,
    attribution_days: int,
):
    with _jobs_lock:
        _jobs[job_id] = {
            "status": "running",
            "progress": f"{report_start_date}〜{report_end_date} 開始",
            "error": None,
        }

    db = SessionLocal()
    sync_log = AdsSyncLog(
        job_id=job_id,
        sync_type=f"full:{report_start_date}:{report_end_date}:attr{attribution_days}d",
        status="started",
    )
    db.add(sync_log)
    db.commit()
    db.refresh(sync_log)

    total_fetched = 0
    total_upserted = 0
    skipped = 0

    try:
        from app.services.amazon_api import (
            fetch_sp_campaigns, fetch_sp_ad_groups, fetch_sp_keywords,
            fetch_sp_targets, fetch_campaign_report, fetch_targeting_report,
            fetch_search_term_report, parse_campaign_name,
        )

        now = datetime.now(timezone.utc)

        # 1. キャンペーン取得・保存
        _update_job(job_id, progress="キャンペーン取得中")
        campaigns = fetch_sp_campaigns()
        total_fetched += len(campaigns)
        for c in campaigns:
            cid = str(c.get("campaignId", ""))
            if not cid:
                logger.warning("Skipping campaign with empty campaignId: %s", c.get("name", "?"))
                skipped += 1
                continue
            name = c.get("name", "")
            campaign_type, parent_asin = parse_campaign_name(name)
            existing = db.query(AdsCampaign).filter(AdsCampaign.campaign_id == cid).first()
            if existing:
                existing.name = name
                existing.campaign_type = campaign_type
                existing.parent_asin = parent_asin
                existing.state = c.get("state")
                existing.targeting_type = c.get("targetingType")
                existing.budget_amount = c.get("budget", {}).get("budget")
                existing.budget_type = c.get("budget", {}).get("budgetType")
                existing.start_date = c.get("startDate")
                existing.end_date = c.get("endDate")
                existing.bidding_strategy = c.get("dynamicBidding", {}).get("strategy")
                existing.synced_at = now
            else:
                db.add(AdsCampaign(
                    campaign_id=cid, name=name,
                    campaign_type=campaign_type, parent_asin=parent_asin,
                    state=c.get("state"),
                    targeting_type=c.get("targetingType"),
                    budget_amount=c.get("budget", {}).get("budget"),
                    budget_type=c.get("budget", {}).get("budgetType"),
                    start_date=c.get("startDate"),
                    end_date=c.get("endDate"),
                    bidding_strategy=c.get("dynamicBidding", {}).get("strategy"),
                    synced_at=now,
                ))
                total_upserted += 1
        db.commit()
        logger.info("Campaigns: fetched=%d, skipped=%d", len(campaigns), skipped)

        # 2. 広告グループ取得・保存
        _update_job(job_id, progress="広告グループ取得中")
        ad_groups = fetch_sp_ad_groups()
        total_fetched += len(ad_groups)
        ag_skipped = 0
        for ag in ad_groups:
            agid = str(ag.get("adGroupId", ""))
            if not agid:
                logger.warning("Skipping adGroup with empty adGroupId")
                ag_skipped += 1
                continue
            existing = db.query(AdsAdGroup).filter(AdsAdGroup.ad_group_id == agid).first()
            if existing:
                existing.campaign_id = str(ag.get("campaignId", ""))
                existing.name = ag.get("name", "")
                existing.state = ag.get("state")
                existing.default_bid = ag.get("defaultBid")
                existing.synced_at = now
            else:
                db.add(AdsAdGroup(
                    ad_group_id=agid,
                    campaign_id=str(ag.get("campaignId", "")),
                    name=ag.get("name", ""),
                    state=ag.get("state"),
                    default_bid=ag.get("defaultBid"),
                    synced_at=now,
                ))
                total_upserted += 1
        skipped += ag_skipped
        db.commit()
        logger.info("AdGroups: fetched=%d, skipped=%d", len(ad_groups), ag_skipped)

        # 3. キーワード取得・保存
        _update_job(job_id, progress="キーワード取得中")
        keywords = fetch_sp_keywords()
        total_fetched += len(keywords)
        kw_skipped = 0
        for kw in keywords:
            kwid = str(kw.get("keywordId", ""))
            if not kwid:
                logger.warning("Skipping keyword with empty keywordId")
                kw_skipped += 1
                continue
            existing = db.query(AdsKeyword).filter(AdsKeyword.keyword_id == kwid).first()
            if existing:
                existing.campaign_id = str(kw.get("campaignId", ""))
                existing.ad_group_id = str(kw.get("adGroupId", ""))
                existing.keyword_text = kw.get("keywordText", "")
                existing.match_type = kw.get("matchType")
                existing.state = kw.get("state")
                existing.bid = kw.get("bid")
                existing.synced_at = now
            else:
                db.add(AdsKeyword(
                    keyword_id=kwid,
                    campaign_id=str(kw.get("campaignId", "")),
                    ad_group_id=str(kw.get("adGroupId", "")),
                    keyword_text=kw.get("keywordText", ""),
                    match_type=kw.get("matchType"),
                    state=kw.get("state"),
                    bid=kw.get("bid"),
                    synced_at=now,
                ))
                total_upserted += 1
        skipped += kw_skipped
        db.commit()
        logger.info("Keywords: fetched=%d, skipped=%d", len(keywords), kw_skipped)

        # 4. ターゲット取得・保存
        _update_job(job_id, progress="ターゲット取得中")
        targets = fetch_sp_targets()
        total_fetched += len(targets)
        tgt_skipped = 0
        for t in targets:
            tid = str(t.get("targetId", ""))
            if not tid:
                logger.warning("Skipping target with empty targetId")
                tgt_skipped += 1
                continue
            expression_list = t.get("expression", [])
            expression_type = expression_list[0].get("type") if expression_list else None
            expression_val = expression_list[0].get("value") if expression_list else None
            resolved_asin = expression_val if expression_type == "asinSameAs" else None

            existing = db.query(AdsTarget).filter(AdsTarget.target_id == tid).first()
            if existing:
                existing.campaign_id = str(t.get("campaignId", ""))
                existing.ad_group_id = str(t.get("adGroupId", ""))
                existing.expression_type = expression_type
                existing.expression = str(expression_list)
                existing.resolved_asin = resolved_asin
                existing.state = t.get("state")
                existing.bid = t.get("bid")
                existing.synced_at = now
            else:
                db.add(AdsTarget(
                    target_id=tid,
                    campaign_id=str(t.get("campaignId", "")),
                    ad_group_id=str(t.get("adGroupId", "")),
                    expression_type=expression_type,
                    expression=str(expression_list),
                    resolved_asin=resolved_asin,
                    state=t.get("state"),
                    bid=t.get("bid"),
                    synced_at=now,
                ))
                total_upserted += 1
        skipped += tgt_skipped
        db.commit()
        logger.info("Targets: fetched=%d, skipped=%d", len(targets), tgt_skipped)

        # 期間指定を切り替えた時に前回同期の実績が混ざらないようにする。
        db.query(AdsCampaign).update({
            AdsCampaign.impressions: 0,
            AdsCampaign.clicks: 0,
            AdsCampaign.cost: 0,
            AdsCampaign.orders: 0,
            AdsCampaign.sales: 0,
        }, synchronize_session=False)
        db.query(AdsKeyword).update({
            AdsKeyword.impressions: 0,
            AdsKeyword.clicks: 0,
            AdsKeyword.cost: 0,
            AdsKeyword.orders: 0,
            AdsKeyword.sales: 0,
            AdsKeyword.acos: None,
            AdsKeyword.cpc: None,
            AdsKeyword.report_days: days,
        }, synchronize_session=False)
        db.query(AdsTarget).update({
            AdsTarget.impressions: 0,
            AdsTarget.clicks: 0,
            AdsTarget.cost: 0,
            AdsTarget.orders: 0,
            AdsTarget.sales: 0,
            AdsTarget.acos: None,
            AdsTarget.cpc: None,
            AdsTarget.report_days: days,
        }, synchronize_session=False)
        db.commit()

        # 5. キャンペーンレポート → パフォーマンス列更新
        _update_job(job_id, progress="キャンペーンレポート取得中")
        camp_report = fetch_campaign_report(
            days=days,
            start_date=report_start_date,
            end_date=report_end_date,
            attribution_days=attribution_days,
        )
        rpt_skipped = 0
        for row in camp_report:
            cid = str(row.get("campaignId", ""))
            if not cid:
                rpt_skipped += 1
                continue
            camp = db.query(AdsCampaign).filter(AdsCampaign.campaign_id == cid).first()
            if camp:
                camp.impressions = int(row.get("impressions") or 0)
                camp.clicks = int(row.get("clicks") or 0)
                camp.cost = float(row.get("cost") or 0)
                camp.orders = int(_report_metric(row, "purchases", attribution_days) or 0)
                camp.sales = float(_report_metric(row, "sales", attribution_days) or 0)
        db.commit()
        logger.info("Campaign report: rows=%d, skipped=%d", len(camp_report), rpt_skipped)

        # 6. ターゲティングレポート → KW/ターゲットのパフォーマンス列更新
        # レポートにkeywordId/targetIdは含まれない。keyword_text + campaign_id + ad_group_idでマッチ
        _update_job(job_id, progress="ターゲティングレポート取得中")
        targeting_report = fetch_targeting_report(
            days=days,
            start_date=report_start_date,
            end_date=report_end_date,
            attribution_days=attribution_days,
        )
        tgt_matched = 0
        tgt_unmatched = 0
        for row in targeting_report:
            impressions = int(row.get("impressions") or 0)
            clicks = int(row.get("clicks") or 0)
            cost = float(row.get("cost") or 0)
            orders = int(_report_metric(row, "purchases", attribution_days) or 0)
            sales = float(_report_metric(row, "sales", attribution_days) or 0)
            acos = (cost / sales * 100) if sales > 0 else None
            cpc = (cost / clicks) if clicks > 0 else None

            cid = str(row.get("campaignId", ""))
            agid = str(row.get("adGroupId", ""))
            kw_type = row.get("keywordType", "")
            targeting_text = row.get("targeting", "")

            matched = False
            if kw_type == "BROAD" or kw_type == "PHRASE" or kw_type == "EXACT":
                kw = db.query(AdsKeyword).filter(
                    AdsKeyword.campaign_id == cid,
                    AdsKeyword.ad_group_id == agid,
                    AdsKeyword.keyword_text == targeting_text,
                ).first()
                if kw:
                    kw.impressions = impressions
                    kw.clicks = clicks
                    kw.cost = cost
                    kw.orders = orders
                    kw.sales = sales
                    kw.acos = acos
                    kw.cpc = cpc
                    kw.report_days = days
                    matched = True
            else:
                tgts = db.query(AdsTarget).filter(
                    AdsTarget.campaign_id == cid,
                    AdsTarget.ad_group_id == agid,
                ).all()
                for tgt in tgts:
                    expr_list = tgt.expression or ""
                    if targeting_text in expr_list or tgt.expression_type == targeting_text:
                        tgt.impressions = (tgt.impressions or 0) + impressions
                        tgt.clicks = (tgt.clicks or 0) + clicks
                        tgt.cost = (tgt.cost or 0) + cost
                        tgt.orders = (tgt.orders or 0) + orders
                        tgt.sales = (tgt.sales or 0) + sales
                        total_cost = tgt.cost or 0
                        total_sales = tgt.sales or 0
                        total_clicks = tgt.clicks or 0
                        tgt.acos = (total_cost / total_sales * 100) if total_sales > 0 else None
                        tgt.cpc = (total_cost / total_clicks) if total_clicks > 0 else None
                        tgt.report_days = days
                        matched = True
                        break

            if matched:
                tgt_matched += 1
            else:
                tgt_unmatched += 1
        db.commit()
        logger.info("Targeting report: rows=%d, matched=%d, unmatched=%d", len(targeting_report), tgt_matched, tgt_unmatched)

        # 7. 検索語句レポート → 入れ替え保存
        _update_job(job_id, progress="検索語句レポート取得中")
        search_terms = fetch_search_term_report(
            days=days,
            start_date=report_start_date,
            end_date=report_end_date,
            attribution_days=attribution_days,
        )
        db.query(AdsSearchTerm).filter(
            AdsSearchTerm.report_start_date == report_start_date,
            AdsSearchTerm.report_end_date == report_end_date,
        ).delete(synchronize_session=False)
        st_skipped = 0
        for row in search_terms:
            cid = str(row.get("campaignId", ""))
            if not cid:
                st_skipped += 1
                continue
            clicks = int(row.get("clicks") or 0)
            cost = float(row.get("cost") or 0)
            sales = float(_report_metric(row, "sales", attribution_days) or 0)
            db.add(AdsSearchTerm(
                campaign_id=cid,
                ad_group_id=str(row.get("adGroupId", "")),
                keyword_id=str(row.get("keyword", "")),
                search_term=row.get("searchTerm", ""),
                match_type=row.get("matchType"),
                impressions=int(row.get("impressions") or 0),
                clicks=clicks,
                cost=cost,
                orders=int(_report_metric(row, "purchases", attribution_days) or 0),
                sales=sales,
                acos=(cost / sales * 100) if sales > 0 else None,
                cpc=(cost / clicks) if clicks > 0 else None,
                report_start_date=report_start_date,
                report_end_date=report_end_date,
                synced_at=now,
            ))
            total_upserted += 1
        total_fetched += len(search_terms)
        skipped += st_skipped
        db.commit()
        logger.info("Search terms: rows=%d, skipped=%d", len(search_terms), st_skipped)

        sync_log.status = "completed"
        sync_log.records_fetched = total_fetched
        sync_log.records_upserted = total_upserted
        sync_log.completed_at = datetime.now(timezone.utc)
        db.commit()

        _update_job(job_id, status="done", progress=f"完了 (取得{total_fetched}, skip{skipped})")

    except Exception as e:
        logger.exception("ads sync failed")
        sync_log.status = "failed"
        sync_log.error_message = str(e)[:500]
        sync_log.completed_at = datetime.now(timezone.utc)
        try:
            db.commit()
        except Exception:
            db.rollback()
        _update_job(job_id, status="error", error=str(e)[:300])
    finally:
        db.close()


@router.post("/sync/start")
def start_ads_sync(
    days: int = Query(default=30, ge=1, le=90),
    start_date: str = Query(default=None),
    end_date: str = Query(default=None),
    attribution_days: int = Query(default=30),
):
    if attribution_days not in (1, 7, 14, 30):
        raise HTTPException(status_code=400, detail="attribution_daysは1, 7, 14, 30のいずれかを指定してください")
    report_start_date, report_end_date, report_days = _resolve_report_range(days, start_date, end_date)
    job_id = str(uuid.uuid4())
    t = threading.Thread(
        target=_run_ads_sync,
        args=(job_id, report_days, report_start_date, report_end_date, attribution_days),
        daemon=True,
    )
    t.start()
    return {
        "job_id": job_id,
        "start_date": report_start_date,
        "end_date": report_end_date,
        "days": report_days,
        "attribution_days": attribution_days,
    }


@router.get("/sync/status/{job_id}")
def ads_sync_status(job_id: str):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job:
        return job
    db = SessionLocal()
    try:
        log = db.query(AdsSyncLog).filter(AdsSyncLog.job_id == job_id).first()
        if not log:
            return {"status": "not_found"}
        return {
            "status": "done" if log.status == "completed" else ("error" if log.status == "failed" else "running"),
            "progress": log.status,
            "error": log.error_message,
        }
    finally:
        db.close()


@router.get("/sync-logs")
def get_sync_logs():
    db = SessionLocal()
    try:
        logs = db.query(AdsSyncLog).order_by(AdsSyncLog.id.desc()).limit(20).all()
        return [
            {
                "id": l.id,
                "job_id": l.job_id,
                "sync_type": l.sync_type,
                "status": l.status,
                "records_fetched": l.records_fetched,
                "records_upserted": l.records_upserted,
                "error_message": l.error_message,
                "started_at": l.started_at.isoformat() if l.started_at else None,
                "completed_at": l.completed_at.isoformat() if l.completed_at else None,
            }
            for l in logs
        ]
    finally:
        db.close()


def _round_yen(value):
    return int(float(value) + 0.5)


def _clamp_bid(value, bid_min=4, bid_max=100):
    return max(bid_min, min(bid_max, _round_yen(value)))


def _clamp_bid_decimal(value, bid_min=4, bid_max=100):
    return round(max(bid_min, min(bid_max, float(value or 0))), 2)


def _acos(cost, sales):
    cost = float(cost or 0)
    sales = float(sales or 0)
    return (cost / sales * 100) if sales > 0 else None


def _cpc(cost, clicks):
    clicks = int(clicks or 0)
    return (float(cost or 0) / clicks) if clicks > 0 else 0


def _campaign_sku(name: str):
    parts = (name or "").split("_")
    if len(parts) >= 3 and parts[0] in ("A", "P", "G", "E"):
        return parts[2]
    return None


def _is_asin(value: str):
    return bool(re.fullmatch(r"B0[A-Z0-9]{8}", (value or "").strip().upper()))


def _keyword_exists(keywords, campaign_id, keyword_text, match_type):
    text = (keyword_text or "").strip().lower()
    mt = (match_type or "").upper()
    return any(
        kw.campaign_id == campaign_id
        and (kw.keyword_text or "").strip().lower() == text
        and (kw.match_type or "").upper() == mt
        for kw in keywords
    )


def _target_exists(targets, campaign_id, asin):
    needle = (asin or "").strip().upper()
    return any(
        t.campaign_id == campaign_id
        and (
            (t.resolved_asin or "").strip().upper() == needle
            or needle in (t.expression or "").upper()
        )
        for t in targets
    )


def _bid_rule(current_bid, clicks, orders, acos, cpc):
    if current_bid is None or current_bid <= 0:
        return None

    if orders > 0:
        if acos is not None and acos <= 15:
            new_bid = cpc + 1
            rule = "ACoS<=15%: CPC+1"
        elif acos is not None and acos <= 25:
            new_bid = cpc * 1.05
            rule = "ACoS15-25%: CPCx1.05"
        elif acos is not None:
            new_bid = cpc * (25 / acos) if acos > 0 else current_bid
            rule = "ACoS>=25%: CPCx(25/ACoS)"
        else:
            return None
    else:
        if clicks == 0:
            new_bid = current_bid + 1
            rule = "clicks=0: +1円"
        elif clicks <= 2:
            new_bid = current_bid * 1.2
            rule = "clicks 1-2: x1.2"
        elif clicks <= 5:
            new_bid = current_bid * 1.1
            rule = "clicks 3-5: x1.1"
        elif clicks <= 10:
            return None
        elif clicks <= 15:
            new_bid = current_bid * 0.85
            rule = "clicks 11-15: x0.85"
        elif clicks <= 20:
            new_bid = current_bid * 0.65
            rule = "clicks 16-20: x0.65"
        else:
            new_bid = current_bid * 0.5
            rule = "clicks 21+: x0.5"

    clamped = _clamp_bid_decimal(new_bid)
    if clamped == round(float(current_bid or 0), 2):
        return None
    return clamped, rule


def _proposal_payload(items):
    return sorted(items, key=lambda x: (x.get("sort_score", 0), x.get("campaign") or ""), reverse=True)


def _number(value):
    text = str(value or "").replace(",", "").replace("¥", "").replace("%", "").strip()
    if not text:
        return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


def _budget_rule(current_budget, budget_time, clicks, orders, acos):
    if current_budget <= 0:
        return None

    target = None
    rule = ""
    if orders == 0 and clicks >= 14:
        target = current_budget * 0.5
        rule = "CV=0かつClick>=14: x0.5"
    elif acos < 30:
        if budget_time >= 100:
            return None
        target = current_budget / max(budget_time / 100, 0.01)
        rule = "ACoS<30%: 100%到達予算"
    elif acos <= 35:
        if budget_time >= 100:
            target = current_budget * 0.9
            rule = "ACoS30-35%かつ時間100%: x0.9"
        else:
            target = current_budget / max(budget_time / 100, 0.01) * 0.95
            rule = "ACoS30-35%: 95%到達予算"
    elif acos <= 40:
        if budget_time >= 100:
            target = current_budget * 0.8
            rule = "ACoS36-40%かつ時間100%: x0.8"
        else:
            target = current_budget / max(budget_time / 100, 0.01) * 0.90
            rule = "ACoS36-40%: 90%到達予算"
    elif acos <= 45:
        if budget_time >= 100:
            target = current_budget * 0.7
            rule = "ACoS41-45%かつ時間100%: x0.7"
        else:
            target = current_budget / max(budget_time / 100, 0.01) * 0.85
            rule = "ACoS41-45%: 85%到達予算"
    else:
        if budget_time >= 100:
            target = current_budget * 0.6
            rule = "ACoS>=46%かつ時間100%: x0.6"
        else:
            target = current_budget / max(budget_time / 100, 0.01) * 0.80
            rule = "ACoS>=46%: 80%到達予算"

    if target is None:
        return None
    if target > current_budget:
        target = min(target, current_budget * 3)
    new_budget = _round_yen(max(100, min(3000, target)))
    if abs(new_budget - current_budget) < 10:
        return None
    return new_budget, rule


@router.get("/proposals")
def ads_proposals(
    include_excluded: bool = Query(default=True),
    auto_create_campaigns: bool = Query(default=True),
):
    db = SessionLocal()
    try:
        campaigns = db.query(AdsCampaign).all()
        keywords = db.query(AdsKeyword).all()
        targets = db.query(AdsTarget).all()
        campaign_by_id = {c.campaign_id: c for c in campaigns}
        campaign_by_name = {c.name: c for c in campaigns}

        rows = db.query(AdsSearchTerm, AdsCampaign.name.label("campaign_name"), AdsCampaign.campaign_type)\
            .outerjoin(AdsCampaign, AdsSearchTerm.campaign_id == AdsCampaign.campaign_id)\
            .all()

        p_promotions = []
        g_promotions = []
        e_promotions = []
        excluded = []
        new_campaigns = {}

        def target_campaign(prefix, source_campaign):
            if not source_campaign or not source_campaign.parent_asin:
                return None
            return f"{prefix}{source_campaign.parent_asin}"

        def add_new_campaign(prefix, target_name, source_campaign, bid):
            if not auto_create_campaigns or not target_name or target_name in campaign_by_name:
                return
            key = target_name
            sku = _campaign_sku(source_campaign.name) if source_campaign else None
            item = new_campaigns.setdefault(key, {
                "create_type": prefix,
                "campaign": target_name,
                "sku": sku,
                "budget": source_campaign.budget_amount if source_campaign else None,
                "initial_bid": bid,
                "strategy": "動的な入札 - ダウンのみ",
                "related_count": 0,
            })
            item["related_count"] += 1
            item["initial_bid"] = max(item["initial_bid"] or 0, bid or 0)

        for st, campaign_name, campaign_type in rows:
            source = campaign_by_id.get(st.campaign_id)
            if not source:
                continue

            search_term = (st.search_term or "").strip()
            if not search_term:
                continue

            clicks = int(st.clicks or 0)
            orders = int(st.orders or 0)
            cost = float(st.cost or 0)
            sales = float(st.sales or 0)
            acos = _acos(cost, sales)
            cpc = st.cpc if st.cpc is not None else _cpc(cost, clicks)
            bid = _clamp_bid((cpc or 0) * 1.1, bid_min=2)
            source_badge = campaign_type or "other"
            is_asin = _is_asin(search_term)

            if is_asin:
                target_name = target_campaign("G_", source)
                target = campaign_by_name.get(target_name)
                if orders >= 1 and (acos is not None and acos <= 30):
                    if target and _target_exists(targets, target.campaign_id, search_term):
                        if include_excluded:
                            excluded.append({
                                "source_campaign": campaign_name,
                                "search_term": search_term,
                                "destination": target_name,
                                "orders": orders,
                                "acos": round(acos, 1) if acos is not None else None,
                                "reason": f"{target_name} に既に登録済み",
                                "sort_score": orders * 1000 - (acos or 0),
                            })
                    else:
                        g_promotions.append({
                            "source_type": source_badge,
                            "campaign": target_name,
                            "source_campaign": campaign_name,
                            "target_asin": search_term.upper(),
                            "bid": bid,
                            "source_cpc": round(cpc or 0, 1),
                            "orders": orders,
                            "acos": round(acos, 1) if acos is not None else None,
                            "needs_campaign": target is None,
                            "sort_score": orders * 1000 - (acos or 0),
                        })
                        add_new_campaign("G_", target_name, source, bid)
                elif include_excluded and orders > 0:
                    excluded.append({
                        "source_campaign": campaign_name,
                        "search_term": search_term,
                        "destination": target_name,
                        "orders": orders,
                        "acos": round(acos, 1) if acos is not None else None,
                        "reason": f"条件未達（CV {orders} / ACoS {round(acos, 1) if acos is not None else '-'}%）",
                        "sort_score": orders * 1000 - (acos or 0),
                    })
                continue

            p_name = target_campaign("P_", source)
            p_target = campaign_by_name.get(p_name)
            if orders >= 1 and (acos is not None and acos <= 30):
                if p_target and _keyword_exists(keywords, p_target.campaign_id, search_term, "PHRASE"):
                    if include_excluded:
                        excluded.append({
                            "source_campaign": campaign_name,
                            "search_term": search_term,
                            "destination": p_name,
                            "orders": orders,
                            "acos": round(acos, 1) if acos is not None else None,
                            "reason": f"{p_name} にフレーズ一致で既に登録済み",
                            "sort_score": orders * 1000 - (acos or 0),
                        })
                else:
                    p_promotions.append({
                        "source_type": source_badge,
                        "campaign": p_name,
                        "source_campaign": campaign_name,
                        "keyword": search_term,
                        "match_type": "フレーズ一致",
                        "bid": bid,
                        "source_cpc": round(cpc or 0, 1),
                        "orders": orders,
                        "acos": round(acos, 1) if acos is not None else None,
                        "needs_campaign": p_target is None,
                        "sort_score": orders * 1000 - (acos or 0),
                    })
                    add_new_campaign("P_", p_name, source, bid)
            elif include_excluded and orders > 0:
                excluded.append({
                    "source_campaign": campaign_name,
                    "search_term": search_term,
                    "destination": p_name,
                    "orders": orders,
                    "acos": round(acos, 1) if acos is not None else None,
                    "reason": f"条件未達（CV {orders} / ACoS {round(acos, 1) if acos is not None else '-'}%）",
                    "sort_score": orders * 1000 - (acos or 0),
                })

            e_name = target_campaign("E_", source)
            e_target = campaign_by_name.get(e_name)
            if orders >= 3 and (acos is not None and acos <= 25):
                if e_target and _keyword_exists(keywords, e_target.campaign_id, search_term, "EXACT"):
                    if include_excluded:
                        excluded.append({
                            "source_campaign": campaign_name,
                            "search_term": search_term,
                            "destination": e_name,
                            "orders": orders,
                            "acos": round(acos, 1) if acos is not None else None,
                            "reason": f"{e_name} に完全一致で既に登録済み",
                            "sort_score": orders * 1000 - (acos or 0),
                        })
                else:
                    e_promotions.append({
                        "source_type": source_badge,
                        "campaign": e_name,
                        "source_campaign": campaign_name,
                        "keyword": search_term,
                        "match_type": "完全一致",
                        "bid": bid,
                        "source_cpc": round(cpc or 0, 1),
                        "orders": orders,
                        "acos": round(acos, 1) if acos is not None else None,
                        "needs_campaign": e_target is None,
                        "sort_score": orders * 1000 - (acos or 0),
                    })
                    add_new_campaign("E_", e_name, source, bid)

        bid_adjustments = []
        for kw in keywords:
            camp = campaign_by_id.get(kw.campaign_id)
            if not camp or camp.campaign_type not in ("A_", "P_", "G_", "E_"):
                continue
            clicks = int(kw.clicks or 0)
            orders = int(kw.orders or 0)
            acos = kw.acos
            cpc = kw.cpc if kw.cpc is not None else _cpc(kw.cost, clicks)
            rule = _bid_rule(float(kw.bid or 0), clicks, orders, acos, cpc)
            if not rule:
                continue
            new_bid, rule_text = rule
            bid_adjustments.append({
                "campaign": camp.name,
                "kind": "KW",
                "target": kw.keyword_text,
                "current_bid": kw.bid,
                "new_bid": new_bid,
                "delta": round(new_bid - float(kw.bid or 0), 2),
                "clicks": clicks,
                "orders": orders,
                "acos": round(acos, 1) if acos is not None else None,
                "cpc": round(cpc or 0, 1),
                "rule": rule_text,
                "sort_score": abs(new_bid - float(kw.bid or 0)),
            })

        for tgt in targets:
            camp = campaign_by_id.get(tgt.campaign_id)
            if not camp or camp.campaign_type not in ("A_", "P_", "G_", "E_"):
                continue
            clicks = int(tgt.clicks or 0)
            orders = int(tgt.orders or 0)
            acos = tgt.acos
            cpc = tgt.cpc if tgt.cpc is not None else _cpc(tgt.cost, clicks)
            rule = _bid_rule(float(tgt.bid or 0), clicks, orders, acos, cpc)
            if not rule:
                continue
            new_bid, rule_text = rule
            bid_adjustments.append({
                "campaign": camp.name,
                "kind": "PT",
                "target": tgt.resolved_asin or tgt.expression_type or tgt.expression,
                "current_bid": tgt.bid,
                "new_bid": new_bid,
                "delta": round(new_bid - float(tgt.bid or 0), 2),
                "clicks": clicks,
                "orders": orders,
                "acos": round(acos, 1) if acos is not None else None,
                "cpc": round(cpc or 0, 1),
                "rule": rule_text,
                "sort_score": abs(new_bid - float(tgt.bid or 0)),
            })

        budget_adjustments = []
        return {
            "summary": {
                "p_add": len(p_promotions),
                "g_add": len(g_promotions),
                "e_add": len(e_promotions),
                "bid_adjust": len(bid_adjustments),
                "bid_up": sum(1 for x in bid_adjustments if x["delta"] > 0),
                "bid_down": sum(1 for x in bid_adjustments if x["delta"] < 0),
                "budget_adjust": len(budget_adjustments),
                "new_campaigns": len(new_campaigns),
                "excluded": len(excluded),
            },
            "phrase_promotions": _proposal_payload(p_promotions),
            "product_promotions": _proposal_payload(g_promotions),
            "exact_promotions": _proposal_payload(e_promotions),
            "bid_adjustments": _proposal_payload(bid_adjustments),
            "budget_adjustments": budget_adjustments,
            "new_campaigns": sorted(new_campaigns.values(), key=lambda x: x["campaign"]),
            "excluded": _proposal_payload(excluded)[:300],
            "notes": [
                "この一覧は読み取り専用です。広告APIでの追加・入札変更は実行しません。",
                "予算調整は提案一覧画面で予算CSVを読み込んだ時に計算します。",
            ],
        }
    finally:
        db.close()


@router.post("/proposals/budget-csv")
def ads_budget_csv_proposals(payload: AdsBudgetCsvRequest):
    reader = csv.DictReader(io.StringIO(payload.csv_text.lstrip("\ufeff")))
    adjustments = []
    for row in reader:
        campaign = row.get("キャンペーン名") or row.get("Campaign Name") or ""
        current_budget = _number(row.get("予算") or row.get("Budget"))
        budget_time = _number(row.get("予算内に収まっていた平均時間") or row.get("Average time in budget"))
        clicks = int(_number(row.get("クリック数") or row.get("Clicks")))
        orders = int(_number(
            row.get("広告がクリックされてから7日間の合計注文数")
            or row.get("7 Day Total Orders (#)")
            or row.get("Orders")
        ))
        acos = _number(
            row.get("広告費売上高比率（ACOS）合計")
            or row.get("Total Advertising Cost of Sales (ACOS)")
            or row.get("ACOS")
        )
        result = _budget_rule(current_budget, budget_time, clicks, orders, acos)
        if not result:
            continue
        new_budget, rule = result
        adjustments.append({
            "campaign": campaign,
            "current_budget": current_budget,
            "new_budget": new_budget,
            "delta": round(new_budget - current_budget, 2),
            "budget_time": round(budget_time, 2),
            "clicks": clicks,
            "orders": orders,
            "acos": round(acos, 1),
            "rule": rule,
        })

    adjustments.sort(key=lambda x: abs(x["delta"]), reverse=True)
    return {
        "summary": {
            "budget_adjust": len(adjustments),
            "budget_up": sum(1 for x in adjustments if x["delta"] > 0),
            "budget_down": sum(1 for x in adjustments if x["delta"] < 0),
        },
        "budget_adjustments": adjustments,
    }


# ---------- ダッシュボードAPI（読み取り専用） ----------

def _product_of_campaigns(db, camps: list) -> dict:
    """キャンペーン → どの商品か。画面に商品名で出すために引く。

    「A_オート_a028_1」のような名前は中の人にしか読めない。どの商品に
    いくら出ているのかが分からないと、画面を見ても判断できない。

    引き方は3つ。上から順に当たったものを使う。
      1. Vineのあとの広告で作ったもの（campaign_id で商品が分かる）
      2. 名前の末尾の呼び名（a019 なら a019_230235 などの前方一致）
      3. 親ASIN（子ASINが商品マスタにある）
    """
    from app.models.ads_auto import AdsLaunch
    from app.models.product import Product

    prods = db.query(Product).filter(Product.is_active == True).all()  # noqa: E712
    by_sku = {(p.sku or ""): p for p in prods if p.sku}
    by_asin = {(p.asin or ""): p for p in prods if p.asin}
    launched = {(r.campaign_id or ""): r for r in db.query(AdsLaunch).all()
                if r.campaign_id}

    def _out(p):
        return {"sku": p.sku or "", "product_name": p.name or "",
                "photo_url": p.photo_url or ""}

    out = {}
    for c in camps:
        cid = str(c.campaign_id or "")
        r = launched.get(cid)
        if r and by_sku.get(r.sku or ""):
            out[cid] = _out(by_sku[r.sku])
            continue
        # 「A_オート_a019」の後ろを呼び名として使う。複数の子をまとめた
        # キャンペーンは前方一致で先頭の子を代表に出す（色違いは同じ商品）
        name = str(c.name or "")
        label = name.rsplit("_", 1)[-1] if "_" in name else name
        for key in (label, name.split("_", 2)[-1] if name.count("_") >= 2 else ""):
            if not key:
                continue
            if by_sku.get(key):
                out[cid] = _out(by_sku[key])
                break
            hit = sorted([p for p in prods if (p.sku or "").startswith(key + "_")],
                         key=lambda p: p.sku or "")
            if hit:
                out[cid] = _out(hit[0])
                break
        if cid in out:
            continue
        p = by_asin.get(str(c.parent_asin or ""))
        if p:
            out[cid] = _out(p)
    return out


@router.get("/campaigns")
def list_campaigns(
    campaign_type: str = Query(default=None),
    state: str = Query(default=None),
):
    db = SessionLocal()
    try:
        q = db.query(AdsCampaign)
        if campaign_type:
            q = q.filter(AdsCampaign.campaign_type == campaign_type)
        if state:
            q = q.filter(AdsCampaign.state == state)
        camps = q.order_by(AdsCampaign.campaign_type, AdsCampaign.name).all()
        who = _product_of_campaigns(db, camps)
        return [
            {
                "id": c.id,
                "campaign_id": c.campaign_id,
                "name": c.name,
                # 画面に出す商品名。引けなければ空（名前だけ出る）
                "sku": who.get(str(c.campaign_id or ""), {}).get("sku", ""),
                "product_name": who.get(str(c.campaign_id or ""), {}).get("product_name", ""),
                "photo_url": who.get(str(c.campaign_id or ""), {}).get("photo_url", ""),
                "campaign_type": c.campaign_type,
                "parent_asin": c.parent_asin,
                "state": c.state,
                "targeting_type": c.targeting_type,
                "budget_amount": c.budget_amount,
                "budget_type": c.budget_type,
                "bidding_strategy": c.bidding_strategy,
                "impressions": c.impressions or 0,
                "clicks": c.clicks or 0,
                "cost": round(c.cost or 0, 1),
                "orders": c.orders or 0,
                "sales": round(c.sales or 0, 1),
                "acos": round((c.cost or 0) / c.sales * 100, 1) if (c.sales or 0) > 0 else None,
                "roas": round((c.sales or 0) / c.cost, 2) if (c.cost or 0) > 0 else None,
                "ctr": round((c.clicks or 0) / c.impressions * 100, 2) if (c.impressions or 0) > 0 else None,
                "cvr": round((c.orders or 0) / c.clicks * 100, 1) if (c.clicks or 0) > 0 else None,
                "cpc": round((c.cost or 0) / c.clicks, 1) if (c.clicks or 0) > 0 else None,
                "synced_at": c.synced_at.isoformat() if c.synced_at else None,
            }
            for c in camps
        ]
    finally:
        db.close()


@router.get("/keywords")
def list_keywords(
    campaign_type: str = Query(default=None),
    match_type: str = Query(default=None),
    search: str = Query(default=None),
):
    db = SessionLocal()
    try:
        q = db.query(AdsKeyword, AdsCampaign.name.label("campaign_name"), AdsCampaign.campaign_type)\
            .outerjoin(AdsCampaign, AdsKeyword.campaign_id == AdsCampaign.campaign_id)
        if campaign_type:
            q = q.filter(AdsCampaign.campaign_type == campaign_type)
        if match_type:
            q = q.filter(AdsKeyword.match_type == match_type)
        if search:
            q = q.filter(AdsKeyword.keyword_text.contains(search))

        rows = q.order_by(AdsKeyword.cost.desc()).all()
        return [
            {
                "id": kw.id,
                "keyword_id": kw.keyword_id,
                "keyword_text": kw.keyword_text,
                "match_type": kw.match_type,
                "state": kw.state,
                "bid": kw.bid,
                "campaign_name": cname,
                "campaign_type": ctype,
                "impressions": kw.impressions or 0,
                "clicks": kw.clicks or 0,
                "cost": round(kw.cost or 0, 1),
                "orders": kw.orders or 0,
                "sales": round(kw.sales or 0, 1),
                "acos": round(kw.acos, 1) if kw.acos is not None else None,
                "cpc": round(kw.cpc, 1) if kw.cpc is not None else None,
                "cvr": round((kw.orders or 0) / kw.clicks * 100, 1) if (kw.clicks or 0) > 0 else None,
            }
            for kw, cname, ctype in rows
        ]
    finally:
        db.close()


@router.get("/targets")
def list_targets(
    campaign_type: str = Query(default=None),
    search: str = Query(default=None),
):
    db = SessionLocal()
    try:
        q = db.query(AdsTarget, AdsCampaign.name.label("campaign_name"), AdsCampaign.campaign_type)\
            .outerjoin(AdsCampaign, AdsTarget.campaign_id == AdsCampaign.campaign_id)
        if campaign_type:
            q = q.filter(AdsCampaign.campaign_type == campaign_type)
        if search:
            q = q.filter(AdsTarget.expression.contains(search))

        rows = q.order_by(AdsTarget.cost.desc()).all()
        return [
            {
                "id": t.id,
                "target_id": t.target_id,
                "expression_type": t.expression_type,
                "expression": t.expression,
                "resolved_asin": t.resolved_asin,
                "state": t.state,
                "bid": t.bid,
                "campaign_name": cname,
                "campaign_type": ctype,
                "impressions": t.impressions or 0,
                "clicks": t.clicks or 0,
                "cost": round(t.cost or 0, 1),
                "orders": t.orders or 0,
                "sales": round(t.sales or 0, 1),
                "acos": round(t.acos, 1) if t.acos is not None else None,
                "cpc": round(t.cpc, 1) if t.cpc is not None else None,
            }
            for t, cname, ctype in rows
        ]
    finally:
        db.close()


@router.get("/search-terms")
def list_search_terms(
    min_clicks: int = Query(default=None),
    min_orders: int = Query(default=None),
    search: str = Query(default=None),
):
    db = SessionLocal()
    try:
        q = db.query(AdsSearchTerm, AdsCampaign.name.label("campaign_name"))\
            .outerjoin(AdsCampaign, AdsSearchTerm.campaign_id == AdsCampaign.campaign_id)
        if min_clicks is not None:
            q = q.filter(AdsSearchTerm.clicks >= min_clicks)
        if min_orders is not None:
            q = q.filter(AdsSearchTerm.orders >= min_orders)
        if search:
            q = q.filter(AdsSearchTerm.search_term.contains(search))

        rows = q.order_by(AdsSearchTerm.cost.desc()).limit(500).all()
        return [
            {
                "id": st.id,
                "search_term": st.search_term,
                "match_type": st.match_type,
                "campaign_name": cname,
                "impressions": st.impressions or 0,
                "clicks": st.clicks or 0,
                "cost": round(st.cost or 0, 1),
                "orders": st.orders or 0,
                "sales": round(st.sales or 0, 1),
                "acos": round(st.acos, 1) if st.acos is not None else None,
                "cpc": round(st.cpc, 1) if st.cpc is not None else None,
            }
            for st, cname in rows
        ]
    finally:
        db.close()


@router.get("/dashboard")
def ads_dashboard():
    db = SessionLocal()
    try:
        camps = db.query(AdsCampaign).all()
        summary = {}
        for c in camps:
            ct = c.campaign_type or "other"
            if ct not in summary:
                summary[ct] = {"count": 0, "cost": 0, "sales": 0, "orders": 0, "clicks": 0, "impressions": 0}
            s = summary[ct]
            s["count"] += 1
            s["cost"] += c.cost or 0
            s["sales"] += c.sales or 0
            s["orders"] += c.orders or 0
            s["clicks"] += c.clicks or 0
            s["impressions"] += c.impressions or 0

        for ct, s in summary.items():
            s["cost"] = round(s["cost"], 1)
            s["sales"] = round(s["sales"], 1)
            s["acos"] = round(s["cost"] / s["sales"] * 100, 1) if s["sales"] > 0 else None
            s["roas"] = round(s["sales"] / s["cost"], 2) if s["cost"] > 0 else None

        last_sync = db.query(AdsSyncLog).filter(
            AdsSyncLog.status == "completed"
        ).order_by(AdsSyncLog.id.desc()).first()

        return {
            "summary": summary,
            "last_synced_at": last_sync.completed_at.isoformat() if last_sync and last_sync.completed_at else None,
        }
    finally:
        db.close()


# ===== Vineのあとの広告（レビューが付いたらオートで始める） =====

class AdsAutoSettingsIn(BaseModel):
    mode: str = "propose"          # off / propose / auto
    daily_budget: int = 200
    default_bid: int = 16


class AdsLaunchIn(BaseModel):
    dry_run: bool = True


def _ads_auto_status(db):
    from app.models.ads_auto import AdsLaunch
    from app.services import amazon_ads
    from app.services.ads_auto_launch import get_conn
    conn = get_conn(db)
    order = {"ready": 0, "error": 1, "waiting": 2, "launched": 3,
             "existing": 4, "skipped": 5}
    rows = sorted(db.query(AdsLaunch).all(),
                  key=lambda r: (order.get(r.status, 9), r.sku or ""))
    iso = lambda d: d.isoformat() if d else None
    return {
        "has_client": amazon_ads.has_client(),
        "connected": bool(conn.refresh_token and conn.profile_id),
        "profile_name": conn.profile_name,
        "connected_at": iso(conn.connected_at),
        "redirect_uri": amazon_ads.REDIRECT_URI,
        "mode": conn.mode or "propose",
        "daily_budget": conn.daily_budget or 200,
        "default_bid": conn.default_bid or 16,
        "last_check_at": iso(conn.last_check_at),
        "rows": [{
            "asin": r.asin, "sku": r.sku, "name": r.name, "status": r.status,
            "rating": r.rating, "vine_since": iso(r.vine_since),
            "review_seen_at": iso(r.review_seen_at),
            "vine_reviews": r.vine_reviews,
            "vine_enrollment": r.vine_enrollment,
            "vine_reviews_at": iso(r.vine_reviews_at),
            "campaign_id": r.campaign_id, "launched_at": iso(r.launched_at),
            "note": r.note,
        } for r in rows],
    }


@router.get("/auto")
def ads_auto_status():
    db = SessionLocal()
    try:
        return _ads_auto_status(db)
    finally:
        db.close()


@router.post("/auto/settings")
def ads_auto_settings(body: AdsAutoSettingsIn):
    if body.mode not in ("off", "propose", "auto"):
        raise HTTPException(400, "mode は off / propose / auto のどれかです")
    if not (1 <= body.default_bid <= 500) or not (100 <= body.daily_budget <= 100000):
        raise HTTPException(400, "入札は1〜500円、予算は100円以上にしてください")
    from app.services.ads_auto_launch import get_conn
    db = SessionLocal()
    try:
        conn = get_conn(db)
        conn.mode, conn.daily_budget, conn.default_bid = (
            body.mode, body.daily_budget, body.default_bid)
        db.commit()
        return _ads_auto_status(db)
    finally:
        db.close()


@router.get("/connect-url")
def ads_connect_url():
    """「広告をつなぐ」ボタン。Amazonの許可画面のURLを返す。"""
    import secrets
    from app.services import amazon_ads
    from app.services.ads_auto_launch import get_conn
    if not amazon_ads.has_client():
        raise HTTPException(400, "RenderにADS_API_CLIENT_ID と ADS_API_CLIENT_SECRET を入れてください")
    db = SessionLocal()
    try:
        conn = get_conn(db)
        conn.oauth_state = secrets.token_urlsafe(24)
        db.commit()
        return {"url": amazon_ads.auth_url(conn.oauth_state)}
    finally:
        db.close()


@router.get("/callback")
def ads_callback(code: str = "", state: str = "", error: str = "",
                 error_description: str = ""):
    """Amazonの許可画面から戻ってくるところ（ログイン不要で開く）。"""
    from fastapi.responses import HTMLResponse
    from app.services import amazon_ads
    from app.services.ads_auto_launch import get_conn, _now

    def page(title, msg, ok):
        color = "#15803d" if ok else "#b91c1c"
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<body style='font-family:sans-serif;padding:24px'>"
            f"<h2 style='color:{color}'>{title}</h2><p>{msg}</p>"
            "<p><a href='https://misa-sep13.github.io/china-import-tool/#/ads'>広告の画面へ戻る</a></p>")

    if error:
        return page("つなげませんでした", f"{error} {error_description}", False)
    db = SessionLocal()
    try:
        conn = get_conn(db)
        if not code or not state or state != (conn.oauth_state or ""):
            return page("つなげませんでした",
                        "合言葉が合いません。画面の「広告をつなぐ」からやり直してください。", False)
        try:
            rt = amazon_ads.exchange_code(code)
            prof = amazon_ads.jp_profile(rt)
        except Exception as e:
            return page("つなげませんでした", str(e)[:300], False)
        conn.refresh_token = rt
        conn.profile_id = prof["profile_id"]
        conn.profile_name = prof["name"]
        conn.connected_at = _now()
        conn.oauth_state = None
        db.commit()
        return page("広告APIとつながりました",
                    f"広告アカウント：{prof['name'] or prof['profile_id']}。この画面は閉じて大丈夫です。", True)
    finally:
        db.close()


@router.post("/auto/check")
def ads_auto_check():
    """今すぐ見回る（Vineの商品を集める・レビューを見る・設定どおりに進める）。"""
    from app.services.ads_auto_launch import daily_tick
    db = SessionLocal()
    try:
        out = daily_tick(db, force=True)
        return {"result": out, **_ads_auto_status(db)}
    except Exception as e:
        raise HTTPException(500, f"見回りに失敗しました: {e}")
    finally:
        db.close()


@router.post("/auto/vine-watch")
def ads_auto_vine_watch(reset: bool = False):
    """今すぐ見回る（新商品が届いていたら「Vineに出すか決める」を立てる）。

    ふだんは1時間ごとに勝手に走る。入れたばかりのときや、納品が
    届いた直後に確かめたいときのために、押せる口も出しておく。
    """
    from app.services.vine_watch import daily_tick
    db = SessionLocal()
    try:
        if reset:
            # 判断の決まりを変えたときに、一度まっさらから見直す
            from app.models.product import Product
            db.query(Product).update({Product.vine_done_at: None},
                                     synchronize_session=False)
            db.commit()
        return {"result": daily_tick(db)}
    except Exception as e:
        raise HTTPException(500, f"見回りに失敗しました: {e}")
    finally:
        db.close()


class VineVariationsIn(BaseModel):
    items: list = []


@router.get("/auto/vine-targets")
def ads_auto_vine_targets():
    """拡張機能が聞く：どのASINをVineの画面に問い合わせればよいか。"""
    from app.services.vine_watch import targets
    db = SessionLocal()
    try:
        return targets(db)
    finally:
        db.close()


@router.post("/auto/vine-variations")
def ads_auto_vine_variations(body: VineVariationsIn):
    """拡張機能が聞いてきた、商品ごとのバリエーションと在庫を受け取る。"""
    from app.services.vine_watch import save_variations, daily_tick
    db = SessionLocal()
    try:
        out = save_variations(db, body.items)
        return {**out, "watch": daily_tick(db)}
    finally:
        db.close()


@router.get("/auto/vine-needed")
def ads_auto_vine_needed():
    """拡張機能が聞く：Vineの画面を見に行く必要があるか。

    前は「レビュー待ちがあるときだけ」だった。いまは出し忘れの見張りが
    「出せる商品の一覧」を毎日欲しがるので、いつでも見に行ってもらう。
    1日1回に絞るのは拡張機能の側でやっている。
    """
    from app.models.ads_auto import AdsLaunch
    db = SessionLocal()
    try:
        n = db.query(AdsLaunch).filter(AdsLaunch.status == "waiting").count()
        return {"needed": True, "waiting": n}
    finally:
        db.close()


class VineReviewsIn(BaseModel):
    items: list = []


@router.post("/auto/vine-reviews")
def ads_auto_vine_reviews(body: VineReviewsIn):
    """拡張機能が、セラーセントラルのVineの画面のレビュー数を送ってくる。"""
    from app.services.ads_auto_launch import apply_vine_reviews
    db = SessionLocal()
    try:
        out = apply_vine_reviews(db, body.items)
        return {**out, **_ads_auto_status(db)}
    finally:
        db.close()


@router.get("/auto/debug-reviews")
def ads_auto_debug_reviews():
    """レビューの取り先（tool4seller・カタログ）に何が来ているかを見る。"""
    from app.models.ads_auto import AdsLaunch
    from app.services import tool4seller
    from app.services.amazon_api import fetch_catalog_info
    db = SessionLocal()
    try:
        asins = [r.asin for r in db.query(AdsLaunch).all()]
    finally:
        db.close()
    out = {"asins": len(asins), "t4s": {}, "t4s_error": None, "catalog": {}}
    try:
        tool4seller._data_cache.clear()
        resp = tool4seller._call_t4s("/profitInfo/multi/list", {
            "pageSize": 100, "currentPage": 1, "type": "asin", "topSort": True,
            "startDate": (date.today() - timedelta(days=60)).isoformat(),
            "endDate": date.today().isoformat(),
            "sortColumn": "totalQuantity", "sortType": "desc"})
        items = (resp.get("content") or {}).get("result") or []
        out["t4s_status"] = resp.get("status")
        out["t4s_count"] = len(items)
        out["t4s_keys"] = sorted(items[0].keys()) if items else []
        for it in items:
            if it.get("asin") in asins or it.get("parentAsin") in asins or True:
                out["t4s"][it.get("asin") or "?"] = {
                    k: it.get(k) for k in ("parentAsin", "sku", "rating",
                                           "reviewCount", "reviewNum",
                                           "ratingCount", "totalQuantity")}
    except Exception as e:
        out["t4s_error"] = str(e)[:300]
    try:
        cat = fetch_catalog_info(asins[:15])
        out["catalog"] = {k: {"rating": v.get("rating"), "n": v.get("rating_count"),
                              "parent": v.get("parent_asin")} for k, v in cat.items()}
    except Exception as e:
        out["catalog_error"] = str(e)[:300]
    return out


@router.post("/auto/{asin}/launch")
def ads_auto_launch(asin: str, body: AdsLaunchIn):
    """1商品の広告を始める。dry_run=true なら送らずに中身だけ返す。"""
    from app.models.ads_auto import AdsLaunch
    from app.services.ads_auto_launch import launch
    db = SessionLocal()
    try:
        row = db.query(AdsLaunch).filter(AdsLaunch.asin == asin).first()
        if not row:
            raise HTTPException(404, "その商品はVineのあとの広告の一覧にありません")
        try:
            return launch(db, row, dry_run=body.dry_run)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(400, str(e)[:500])
    finally:
        db.close()


class AdsStartByIn(BaseModel):
    on: str       # この日までにレビューが付かなければ始める（YYYY-MM-DD）
    until: str    # うまくいかないとき、この日までやり直す
    why: str = ""


@router.post("/auto/{asin}/start-by")
def ads_auto_start_by(asin: str, body: AdsStartByIn):
    from datetime import date
    from app.models.ads_auto import AdsLaunch
    from app.services.ads_auto_launch import DONE, reserve
    try:
        if date.fromisoformat(body.on) > date.fromisoformat(body.until):
            raise ValueError
    except ValueError:
        raise HTTPException(400, "日付が正しくありません")
    db = SessionLocal()
    try:
        row = db.get(AdsLaunch, asin)
        if not row or row.status in DONE:
            raise HTTPException(400, "レビュー待ちの商品ではありません")
        return {"ok": True, "sku": row.sku, **reserve(db, row, body.on, body.until, body.why)}
    finally:
        db.close()


@router.post("/auto/{asin}/status")
def ads_auto_set_status(asin: str, status: str = Query(...)):
    """手で状態を変える（レビューが付いた・広告を出さない・待ちに戻す）。"""
    from app.models.ads_auto import AdsLaunch
    from app.services.ads_auto_launch import _now
    if status not in ("waiting", "ready", "skipped"):
        raise HTTPException(400, "waiting / ready / skipped のどれかです")
    db = SessionLocal()
    try:
        row = db.query(AdsLaunch).filter(AdsLaunch.asin == asin).first()
        if not row:
            raise HTTPException(404, "見つかりません")
        if row.status in ("launched",):
            raise HTTPException(400, "もう広告を始めた商品です")
        row.status = status
        if status == "ready" and not row.review_seen_at:
            row.review_seen_at = _now()
        db.commit()
        return _ads_auto_status(db)
    finally:
        db.close()


# ===================== 自動運用（ads_ops） =====================
# 友人の店の運用をもとにした毎日の自動調整。処理ごとに
# 止める（off）/ 送らない試し（dry）/ 送る（live）。初めは全部 dry。

_OPS_JOBS: dict = {}


def _ops_bg(key: str, fn):
    """時間のかかるもの（レポートの取り込み）を裏で動かす。"""
    def run():
        _OPS_JOBS[key] = {"status": "running", "started": datetime.now(timezone.utc).isoformat()}
        db = SessionLocal()
        try:
            _OPS_JOBS[key] = {"status": "done", "result": fn(db)}
        except Exception as e:
            logger.exception("ads ops bg failed")
            _OPS_JOBS[key] = {"status": "error", "error": str(e)[:500]}
        finally:
            db.close()
    threading.Thread(target=run, daemon=True).start()


def _ops_change(r):
    return {"id": r.id, "run_id": r.run_id, "job": r.job, "rule": r.rule, "entity": r.entity,
            "entity_id": r.entity_id, "campaign_id": r.campaign_id, "product": r.product,
            "text": r.text, "before": r.before, "after": r.after, "why": r.why, "mode": r.mode,
            "status": r.status, "error": r.error,
            "at": r.created_at.isoformat() if r.created_at else None,
            "reverted_at": r.reverted_at.isoformat() if r.reverted_at else None}


@router.get("/ops")
def ads_ops_status():
    from app.services import ads_ops
    from app.models.ads_ops import AdsChange, AdsControl, AdsReportDaily
    from app.models.daily_sales import SaleWindow
    from sqlalchemy import func as F
    db = SessionLocal()
    try:
        rng = db.query(F.min(AdsReportDaily.day), F.max(AdsReportDaily.day)).first()
        runs = (db.query(AdsChange.run_id, AdsChange.job, AdsChange.mode,
                         F.min(AdsChange.created_at), F.count(AdsChange.id))
                .group_by(AdsChange.run_id, AdsChange.job, AdsChange.mode)
                .order_by(F.min(AdsChange.created_at).desc()).limit(40).all())
        tacos = None
        try:
            ctx = ads_ops.Ctx(db, live_lists=False)
            tacos = ads_ops.shop_tacos(ctx)
        except Exception as e:
            tacos = {"error": str(e)[:200]}
        return {
            "jobs": [{"id": k, "name": v["name"],
                      "at": f"{v['at'][0]}:{v['at'][1]:02d}" if v["at"] else "毎時"}
                     for k, v in ads_ops.JOBS.items()],
            "switches": ads_ops.switches(db),
            "params": ads_ops.params(db),
            "defaults": ads_ops.PARAMS,
            "last_run": ads_ops._get(db, "last_run", {}),
            "weekly_pause_until": ads_ops._get(db, "weekly_pause_until"),
            "reports": {"from": rng[0].isoformat() if rng and rng[0] else None,
                        "to": rng[1].isoformat() if rng and rng[1] else None},
            "tacos": tacos,
            "control": [{"product": c.product, "is_control": c.is_control, "pair": c.pair_no,
                         "spend": c.spend_at_assign} for c in db.query(AdsControl).all()],
            "sales": [{"id": w.id, "name": w.name, "start": w.start_date.isoformat(),
                       "end": w.end_date.isoformat(),
                       "participate": bool(getattr(w, "ads_participate", True))}
                      for w in db.query(SaleWindow).order_by(SaleWindow.start_date.desc()).limit(10).all()],
            "runs": [{"run_id": r[0], "job": r[1], "mode": r[2],
                      "at": r[3].isoformat() if r[3] else None, "count": r[4]} for r in runs],
            "bg": _OPS_JOBS,
            "serving_alert": ads_ops._get(db, "serving_alert"),
            "serving_ja": ads_ops._SERVING_JA,
        }
    finally:
        db.close()


class OpsSwitchIn(BaseModel):
    job: str
    mode: str


@router.put("/ops/switch")
def ads_ops_switch(body: OpsSwitchIn):
    from app.services import ads_ops
    if body.job not in ads_ops.JOBS or body.mode not in ("off", "dry", "live"):
        raise HTTPException(400, "job か mode が違います（mode は off / dry / live）")
    db = SessionLocal()
    try:
        s = ads_ops._get(db, "switches", {}) or {}
        s[body.job] = body.mode
        ads_ops._set(db, "switches", s)
        return ads_ops.switches(db)
    finally:
        db.close()


@router.put("/ops/params")
def ads_ops_params(body: dict):
    from app.services import ads_ops
    db = SessionLocal()
    try:
        cur = ads_ops._get(db, "params", {}) or {}
        for k, v in body.items():
            if k not in ads_ops.PARAMS:
                raise HTTPException(400, f"{k} というつまみはありません")
            try:
                cur[k] = float(v)
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} は数字で入れてください")
        ads_ops._set(db, "params", cur)
        return ads_ops.params(db)
    finally:
        db.close()


@router.post("/ops/run/{job}")
def ads_ops_run(job: str, mode: str = Query(default="dry")):
    """手で1回動かす。既定は送らない試し（dry）。live は画面で確かめてから。"""
    from app.services import ads_ops
    from app.models.ads_ops import AdsChange
    if job not in ads_ops.JOBS or job == "watch":
        raise HTTPException(400, "その処理は手で動かせません")
    if mode not in ("dry", "live"):
        raise HTTPException(400, "mode は dry か live です")
    db = SessionLocal()
    try:
        out = ads_ops.run_job(db, job, mode=mode, force=True)
        rows = db.query(AdsChange).filter(AdsChange.run_id == out["run_id"]).all()
        out["changes"] = [_ops_change(r) for r in rows]
        return out
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    finally:
        db.close()


@router.post("/ops/reports")
def ads_ops_reports(days: int = Query(default=60, ge=1, le=90)):
    from app.services import ads_reports, ads_ops
    today = ads_ops.now_jst().date()
    _ops_bg("reports", lambda db: ads_reports.sync(db, today - timedelta(days=days),
                                                   today - timedelta(days=1)))
    return {"started": True}


@router.get("/ops/changes")
def ads_ops_changes(run_id: str = None, limit: int = Query(default=300, le=2000)):
    from app.models.ads_ops import AdsChange
    db = SessionLocal()
    try:
        q = db.query(AdsChange)
        if run_id:
            q = q.filter(AdsChange.run_id == run_id)
        return [_ops_change(r) for r in q.order_by(AdsChange.id.desc()).limit(limit).all()]
    finally:
        db.close()


@router.get("/ops/line-preview")
def ads_ops_line_preview(run_id: str, limit: int = Query(default=8, le=30)):
    """その回のお知らせが、LINEでどう見えるかの見本。送りはしない。

    どの商品に何が起きたのかを出すようにしたので、実際に送る前に
    文面を確かめられるようにしておく。
    """
    from app.services import ads_ops
    db = SessionLocal()
    try:
        lines = ads_ops._change_lines(db, run_id, max_lines=limit,
                                      statuses=("sent", "planned"))
        return {"run_id": run_id, "lines": lines, "text": "\n".join(lines)}
    finally:
        db.close()


@router.post("/ops/revert/{run_id}")
def ads_ops_revert(run_id: str):
    from app.services import ads_ops
    from app.models.ads_ops import AdsChange
    db = SessionLocal()
    try:
        rows = db.query(AdsChange).filter(AdsChange.run_id == run_id).all()
        if not rows:
            raise HTTPException(404, "その回が見つかりません")
        ctx = ads_ops.Ctx(db)
        n = ads_ops.revert_rows(ctx, rows, why="画面から戻した")
        return {"reverted": n}
    finally:
        db.close()


@router.post("/ops/control/assign")
def ads_ops_control_assign():
    from app.services import ads_ops
    db = SessionLocal()
    try:
        ctx = ads_ops.Ctx(db)
        ads_ops.assign_control(ctx, force=True)
        return ads_ops_status()["control"]
    finally:
        db.close()


@router.put("/ops/sale/{sale_id}")
def ads_ops_sale(sale_id: int, participate: bool = Query(...)):
    from app.models.daily_sales import SaleWindow
    db = SessionLocal()
    try:
        w = db.query(SaleWindow).get(sale_id)
        if not w:
            raise HTTPException(404, "そのセールがありません")
        w.ads_participate = participate
        db.commit()
        return {"ok": True}
    finally:
        db.close()


@router.get("/ops/baseline")
def ads_ops_baseline(days: int = Query(default=60, ge=7, le=90)):
    """今の基準：語を「強い／黒字／赤字（注文あり）／注文0」に分け、広告費と広告経由売上の割合を出す。"""
    from app.services import ads_ops
    db = SessionLocal()
    try:
        ctx = ads_ops.Ctx(db)
        prof = ctx.profit()
        agg = ads_ops._agg(ctx.rows("target", days), lambda r: r.target_id)
        cat = {k: {"n": 0, "cost": 0.0, "sales": 0.0, "orders": 0} for k in ("強い", "黒字", "赤字", "注文0", "クリックなし")}
        for tid, v in agg.items():
            row = next((r for r in ctx.rows("target", days) if r.target_id == tid), None)
            prod = ctx.cproduct.get(row.campaign_id) if row else None
            rate = (prof.get(prod) or {}).get("rate") or 0
            ac = ads_ops._acos(v["cost"], v["sales"])
            if v["clicks"] == 0:
                k = "クリックなし"
            elif v["orders"] == 0:
                k = "注文0"
            elif ac is not None and ac <= rate / 2 and v["orders"] >= ctx.p["strong_orders"]:
                k = "強い"
            elif ac is not None and ac <= rate:
                k = "黒字"
            else:
                k = "赤字"
            c = cat[k]
            c["n"] += 1
            c["cost"] += v["cost"] * ads_ops.TAX
            c["sales"] += v["sales"]
            c["orders"] += v["orders"]
        tot_c = sum(c["cost"] for c in cat.values()) or 1
        tot_s = sum(c["sales"] for c in cat.values()) or 1
        for c in cat.values():
            c["cost_share"] = round(c["cost"] / tot_c * 100, 1)
            c["sales_share"] = round(c["sales"] / tot_s * 100, 1)
        return {"days": days, "categories": cat, "tacos": ads_ops.shop_tacos(ctx),
                "profit": {k: {"rate": round(v["rate"] * 100, 1), "unit": round(v["unit"]), "src": v["src"]}
                           for k, v in prof.items()}}
    finally:
        db.close()


@router.get("/ops/why/newprod")
def ads_ops_why_newprod():
    """新商品の入札を上げなかった理由（商品ごと）。"""
    from app.services import ads_ops
    db = SessionLocal()
    try:
        ctx = ads_ops.Ctx(db)
        notes = []
        acts = ads_ops.job_newprod(ctx, notes)
        serving = [{"sku": a.get("sku"), "campaign": ctx.cproduct.get(str(a.get("campaignId"))),
                    "state": a.get("state"), "serving": (a.get("extendedData") or {}).get("servingStatus")}
                   for a in ctx.pads]
        return {"notes": notes, "bids": [a for a in acts if a["entity"] != "campaign_create"],
                "product_ads": serving}
    finally:
        db.close()


class SetBidIn(BaseModel):
    sku: Optional[str] = None
    campaign_id: Optional[str] = None
    bid: float
    apply: bool = False


@router.post("/set-bid")
def ads_set_bid(body: SetBidIn):
    """1キャンペーンの入札（ターゲットとグループの既定）をまとめて変える。

    自動運用の「予算」「週次」は1回に10%までしか動かさないので、
    16円を10円にするような大きな直しが手でできなかった。
    apply=false（既定）は今の入札を見せるだけで、Amazonへは何も送らない。
    """
    from app.services import ads_sp
    from app.services.ads_ops import Ctx
    db = SessionLocal()
    try:
        cid = (body.campaign_id or "").strip()
        if not cid:
            if not body.sku:
                raise HTTPException(400, "skuかcampaign_idを指定してください")
            # SKUは列ではなく、名前「A_オート_a018_1」の末尾に入っている
            cands = [c for c in db.query(AdsCampaign).all()
                     if (c.name or "").endswith("_" + body.sku)
                     and (c.campaign_type or "") == "A_"]
            if not cands:
                raise HTTPException(404, f"{body.sku} のオートキャンペーンがありません")
            if len(cands) > 1:
                raise HTTPException(400, f"{body.sku} のオートキャンペーンが"
                                         f"{len(cands)}件あります。campaign_idで指定してください")
            cid = cands[0].campaign_id
        ctx = Ctx(db)
        tgts = [t for t in ctx.targets.values() if str(t.get("campaignId")) == str(cid)]
        grps = [g for g in ctx.ad_groups.values() if str(g.get("campaignId")) == str(cid)]
        before = {
            "campaign_id": cid,
            "ターゲット": [{"id": str(t.get("targetId")), "入札": t.get("bid"),
                            "状態": t.get("state")} for t in tgts],
            "グループ既定": [{"id": str(g.get("adGroupId")),
                              "入札": g.get("defaultBid")} for g in grps],
        }
        if not body.apply:
            return {"確認のみ": True, "新しい入札": body.bid, **before}

        bid = round(float(body.bid), 2)
        out = {"確認のみ": False, "新しい入札": bid, **before, "結果": {}}
        if grps:
            out["結果"]["グループ既定"] = ads_sp.update_ad_groups(
                ctx.rt, ctx.pid,
                [{"adGroupId": str(g.get("adGroupId")), "defaultBid": bid} for g in grps])
        live = [t for t in tgts if t.get("bid") is not None]
        if live:
            out["結果"]["ターゲット"] = ads_sp.update_targets(
                ctx.rt, ctx.pid,
                [{"targetId": str(t.get("targetId")), "bid": bid} for t in live])
        return out
    finally:
        db.close()


class ProductStateIn(BaseModel):
    sku: str
    state: str            # PAUSED / ENABLED
    types: list[str] = []  # A/P/G/E のうち動かすもの。空なら全部
    apply: bool = False


@router.post("/set-state")
def ads_set_state(body: ProductStateIn):
    """1商品の広告（A/P/G/E）を一時停止・再開する。

    自動運用は ENABLED のキャンペーンだけを触るので、止めたものが
    勝手に再開されることはない。apply=false（既定）は対象を見せるだけ。
    """
    from app.services import ads_sp
    from app.services.ads_ops import Ctx
    if body.state not in ("PAUSED", "ENABLED"):
        raise HTTPException(400, "state は PAUSED か ENABLED です")
    if set(body.types) - {"A", "P", "G", "E"}:
        raise HTTPException(400, "types は A / P / G / E です")
    types = body.types or ["A", "P", "G", "E"]
    db = SessionLocal()
    try:
        ctx = Ctx(db)
        hit = [c for cid, c in ctx.campaigns.items()
               if ctx.cproduct.get(cid) == body.sku and ctx.ctype.get(cid) in types]
        if not hit:
            raise HTTPException(404, f"{body.sku} の広告がありません")
        before = [{"id": str(c["campaignId"]), "名前": c.get("name"), "状態": c.get("state")}
                  for c in hit]
        if not body.apply:
            return {"確認のみ": True, "新しい状態": body.state, "対象": before}
        res = ads_sp.update_campaigns(ctx.rt, ctx.pid, [
            {"campaignId": str(c["campaignId"]), "state": body.state} for c in hit])
        ng = {(e.get("index")) for e in res.get("error") or []}
        ok = [b["id"] for i, b in enumerate(before) if i not in ng]
        if ok:
            db.query(AdsCampaign).filter(AdsCampaign.campaign_id.in_(ok)).update(
                {"state": body.state}, synchronize_session=False)
            db.commit()
        return {"確認のみ": False, "新しい状態": body.state, "対象": before, "結果": res}
    finally:
        db.close()
