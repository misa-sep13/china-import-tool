"""スポンサープロダクト（v3）の読み書き。自動運用（ads_ops）から使う。

amazon_ads._call の上に、一覧・入札の変更・作成・アーカイブを並べただけ。
判断はここではしない（ads_ops がする）。
"""
from app.services import amazon_ads as A

M_CAMPAIGN = A.M_CAMPAIGN
M_ADGROUP = A.M_ADGROUP
M_PRODUCTAD = A.M_PRODUCTAD
M_KEYWORD = "application/vnd.spKeyword.v3+json"
M_TARGET = "application/vnd.spTargetingClause.v3+json"
M_NEG_KW = "application/vnd.spNegativeKeyword.v3+json"
M_NEG_TGT = "application/vnd.spNegativeTargetingClause.v3+json"
M_BUDGET_USAGE = "application/vnd.spcampaignbudgetusage.v1+json"

ACTIVE = {"include": ["ENABLED", "PAUSED"]}
ALL = {"include": ["ENABLED", "PAUSED", "ARCHIVED"]}


def _list(rt, pid, path, media, key, state=ACTIVE, extra=None):
    body = {"stateFilter": state, "includeExtendedDataFields": True}
    body.update(extra or {})
    return A._list_all(rt, pid, path, media, key, body)


def campaigns(rt, pid, state=ACTIVE):
    return _list(rt, pid, "/sp/campaigns/list", M_CAMPAIGN, "campaigns", state)


def ad_groups(rt, pid, state=ACTIVE):
    return _list(rt, pid, "/sp/adGroups/list", M_ADGROUP, "adGroups", state)


def product_ads(rt, pid, state=ACTIVE):
    return _list(rt, pid, "/sp/productAds/list", M_PRODUCTAD, "productAds", state)


def keywords(rt, pid, state=ALL):
    return _list(rt, pid, "/sp/keywords/list", M_KEYWORD, "keywords", state)


def targets(rt, pid, state=ALL):
    return _list(rt, pid, "/sp/targets/list", M_TARGET, "targetingClauses", state)


def negative_keywords(rt, pid, state=ACTIVE):
    return _list(rt, pid, "/sp/negativeKeywords/list", M_NEG_KW, "negativeKeywords", state)


def budget_usage(rt, pid, campaign_ids: list) -> list:
    out = []
    for i in range(0, len(campaign_ids), 100):
        res = A._call(rt, "POST", "/sp/campaigns/budget/usage",
                      {"campaignIds": campaign_ids[i:i + 100]}, pid, M_BUDGET_USAGE) or {}
        out += res.get("success") or []
    return out


# ---- 書き込み。どれも「Amazonの返事」をそのまま返す（成否は呼び手が見る）

def _put(rt, pid, path, media, key, rows):
    res = {}
    for i in range(0, len(rows), 500):
        r = A._call(rt, "PUT", path, {key: rows[i:i + 500]}, pid, media) or {}
        part = r.get(key) or {}
        res.setdefault("success", []).extend(part.get("success") or [])
        res.setdefault("error", []).extend(part.get("error") or [])
    return res


def _post(rt, pid, path, media, key, rows):
    res = {}
    for i in range(0, len(rows), 500):
        r = A._call(rt, "POST", path, {key: rows[i:i + 500]}, pid, media) or {}
        part = r.get(key) or {}
        res.setdefault("success", []).extend(part.get("success") or [])
        res.setdefault("error", []).extend(part.get("error") or [])
    return res


def update_campaigns(rt, pid, rows):
    return _put(rt, pid, "/sp/campaigns", M_CAMPAIGN, "campaigns", rows)


def update_ad_groups(rt, pid, rows):
    return _put(rt, pid, "/sp/adGroups", M_ADGROUP, "adGroups", rows)


def update_keywords(rt, pid, rows):
    return _put(rt, pid, "/sp/keywords", M_KEYWORD, "keywords", rows)


def update_targets(rt, pid, rows):
    return _put(rt, pid, "/sp/targets", M_TARGET, "targetingClauses", rows)


def create_campaigns(rt, pid, rows):
    return _post(rt, pid, "/sp/campaigns", M_CAMPAIGN, "campaigns", rows)


def create_ad_groups(rt, pid, rows):
    return _post(rt, pid, "/sp/adGroups", M_ADGROUP, "adGroups", rows)


def create_product_ads(rt, pid, rows):
    return _post(rt, pid, "/sp/productAds", M_PRODUCTAD, "productAds", rows)


def create_keywords(rt, pid, rows):
    return _post(rt, pid, "/sp/keywords", M_KEYWORD, "keywords", rows)


def create_targets(rt, pid, rows):
    return _post(rt, pid, "/sp/targets", M_TARGET, "targetingClauses", rows)


def create_negative_keywords(rt, pid, rows):
    return _post(rt, pid, "/sp/negativeKeywords", M_NEG_KW, "negativeKeywords", rows)


def create_negative_targets(rt, pid, rows):
    return _post(rt, pid, "/sp/negativeTargets", M_NEG_TGT, "negativeTargetingClauses", rows)


def delete_negative_keywords(rt, pid, ids):
    r = A._call(rt, "POST", "/sp/negativeKeywords/delete",
                {"negativeKeywordIdFilter": {"include": ids}}, pid, M_NEG_KW) or {}
    return r.get("negativeKeywords") or {}


def delete_negative_targets(rt, pid, ids):
    r = A._call(rt, "POST", "/sp/negativeTargets/delete",
                {"negativeTargetIdFilter": {"include": ids}}, pid, M_NEG_TGT) or {}
    return r.get("negativeTargetingClauses") or {}
