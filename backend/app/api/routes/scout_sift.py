"""セラースカウトの商品を、クロコがふるう（2026-12-30 社長の指示）。

月の販売数・レビュー数・写真はもう手元にあるので、Amazonを読まずにふるえる。
  1. GET  /amazon-research/scout-next   まだ見ていない商品を、売れている順に返す
  2. GET  /amazon-research/scout-sheet  その写真を1枚に並べて返す（写真で外す）
  3. POST /amazon-research/scout-check  見た結果を残す（同じ物を2回見ない）
       drop＝外す／wait＝1ページ目を見てから決める／done＝候補に入れた
  4. wait の物だけ1ページ目を読み、通れば POST /amazon-research/candidates
"""
import re
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.amazon_candidate import AmazonCandidate, ScoutCheck
from app.models.amazon_research import AmazonResearchSheet
from app.models.scout import ScoutProduct, ScoutSeller

router = APIRouter(prefix="/amazon-research", tags=["amazon-research"])

# 2027-01-01 社長：中心は1,800〜5,000円。500円台は扱わない。749円・999円の薄い物は良ければ続ける。
# 2,000円以上は、レビュー100件までの相手なら狙う
SALES_MIN, REV_MAX, PRICE_MIN, PRICE_MAX, RATING_MIN = 50, 50, 600, 5000, 3.8
HIGH_PRICE, REV_MAX_HIGH = 2000, 100


def rev_max(price) -> int:
    return REV_MAX_HIGH if (price or 0) >= HIGH_PRICE else REV_MAX


# 売れた個数だけで並べると安い物ばかりになる（最初の回は残した4件が全部900円以下）。
# 値段の帯ごとに売れている順で並べ、1件ずつ順に取る（2026-12-30 社長「バランスよく」）
BANDS = (1000, 1800, 3000)           # 1,000円未満／1,000〜1,799円／1,800〜2,999円／3,000円以上


def balanced(rows: list) -> list:
    groups = [[] for _ in range(len(BANDS) + 1)]
    for r in rows:
        groups[sum((r.price or 0) >= b for b in BANDS)].append(r)
    for g in groups:
        g.sort(key=lambda r: -(r.sales_min or 0))    # 同じ販売数なら元の順（新しく見た順）のまま
    return [g[i] for i in range(max(map(len, groups))) for g in groups if i < len(g)]


# 商品名だけで扱えないと分かる物。写真を見る手間を減らすためのふるいなので、
# 迷う言葉（ケース・ライトなど）は入れない。残りは写真を見て外す
NG = re.compile("|".join([
    # 口や肌に入る・触れる物
    "食品", "サプリ", "プロテイン", "化粧水", "美容液", "シャンプー", "トリートメント",
    "ファンデーション", "口紅", "香水", "アロマオイル", "ペットフード", "ドッグフード", "キャットフード",
    "入浴剤", "洗剤", "殺虫", "農薬", "医薬", "医療機器", "コンタクトレンズ", "サージカルマスク",
    # 電気・電波・電池
    "充電", "電池", "バッテリー", "USB", "LED", "Bluetooth", "ブルートゥース", "ワイヤレス", "イヤホン",
    "ヘッドホン", "スピーカー", "ACアダプタ", "モバイルバッテリー", "電動", "加湿器", "扇風機", "ヒーター",
    "スマートウォッチ", "ドライブレコーダー", "カメラ", "リモコン", "メモリ", "SSD",
    # 食器・乳幼児・刃物・危険物
    "マグカップ", "弁当箱", "食器", "哺乳瓶", "おしゃぶり", "ベビー用", "赤ちゃん用", "知育玩具",
    "ナイフ", "包丁", "カミソリ", "花火", "ライター", "モデルガン", "エアガン",
    # ブランド・作品・消耗品の互換
    "ポケモン", "ポケットモンスター", "ディズニー", "Disney", "サンリオ", "ちいかわ", "鬼滅", "ワンピース フィギュア",
    "ジブリ", "ガンダム", "トナー", "互換インク", "純正", "DVD", "Blu-ray", "Nintendo", "任天堂",
]), re.I)


def _sheet_asins(db: Session) -> set:
    """シートに入っているASIN。1MBあるので、JSONに直さず文字のまま拾う。"""
    out = set()
    for (raw,) in db.query(AmazonResearchSheet.data).all():
        out.update(a.upper() for a in re.findall(r'"asin"\s*:\s*"\s*([A-Za-z0-9]{10})\s*"', raw or ""))
    return out


def _known(db: Session) -> set:
    return (_sheet_asins(db)
            | {a for (a,) in db.query(AmazonCandidate.asin).all()}
            | {a for (a,) in db.query(ScoutCheck.asin).all()})


def _iso(t):
    return t.isoformat() if t else None


@router.get("/scout-next")
def scout_next(limit: int = 36, db: Session = Depends(get_db)):
    """まだ見ていない商品を、値段の帯ごとに売れている順で返す。waiting は1ページ目を待っている物。"""
    P = ScoutProduct
    # 同じASINを何社も売っていることがあるので、いちばん新しく見た行を使う
    rows = (db.query(P.asin, P.seller_id, P.title, P.price, P.sales_min, P.reviews, P.rating, P.last_seen)
            .filter(P.sales_min >= SALES_MIN, P.reviews >= 1,
                    or_(P.reviews <= REV_MAX,
                        and_(P.price >= HIGH_PRICE, P.reviews <= REV_MAX_HIGH)),
                    P.price >= PRICE_MIN, P.price <= PRICE_MAX, P.rating >= RATING_MIN)
            .order_by(P.last_seen.desc()).all())
    known, seen, left = _known(db), set(), []
    for r in rows:
        a = (r.asin or "").upper()
        if not a or a in seen or a in known:
            continue
        seen.add(a)
        if not NG.search(r.title or ""):
            left.append(r)
    left = balanced(left)
    pick = left[:max(1, min(limit, 60))]
    names = dict(db.query(ScoutSeller.seller_id, ScoutSeller.name)
                 .filter(ScoutSeller.seller_id.in_([r.seller_id for r in pick])).all()) if pick else {}
    waiting = (db.query(ScoutCheck).filter(ScoutCheck.state == "wait")
               .order_by(ScoutCheck.checked_at).all())
    info = {}
    if waiting:
        for p in (db.query(P).filter(P.asin.in_([w.asin for w in waiting]))
                  .order_by(P.last_seen).all()):
            info[p.asin] = p
    return {
        "left": len(left), "left_100": sum(1 for r in left if (r.sales_min or 0) >= 100),
        "checked": dict(db.query(ScoutCheck.state, func.count()).group_by(ScoutCheck.state).all()),
        "items": [{"asin": r.asin, "seller": names.get(r.seller_id) or r.seller_id, "title": r.title,
                   "price": r.price, "bought": r.sales_min, "reviews": r.reviews, "rating": r.rating,
                   "last_seen": _iso(r.last_seen)} for r in pick],
        "waiting": [{"asin": w.asin, "keyword": w.keyword, "note": w.note, "since": _iso(w.checked_at),
                     **({"title": p.title, "image": p.image, "price": p.price, "bought": p.sales_min,
                         "reviews": p.reviews, "rating": p.rating} if (p := info.get(w.asin)) else {})}
                    for w in waiting],
    }


@router.get("/scout-sheet")
async def scout_sheet(asins: str, db: Session = Depends(get_db)):
    """写真を1枚に並べる。写真の下は「番号 値段 rレビュー数」。番号は asins の順。"""
    from app.api.routes.amazon_serp import photo_sheet
    want = list(dict.fromkeys(a.strip().upper() for a in asins.split(",") if a.strip()))[:60]
    got = {p.asin: p for p in db.query(ScoutProduct).filter(ScoutProduct.asin.in_(want)).all()}
    if not got:
        raise HTTPException(404, "商品がありません")
    return await photo_sheet([{"pos": i + 1, "asin": a, "image": got[a].image if a in got else "",
                               "price": str((got[a].price if a in got else "") or ""),
                               "reviews": got[a].reviews if a in got else 0}
                              for i, a in enumerate(want)], set(), 6)


class CheckIn(BaseModel):
    asin: str
    state: str                       # drop / wait / done
    keyword: Optional[str] = None    # 1ページ目を見る語（wait のとき）
    note: Optional[str] = None       # 外した理由など


class ChecksIn(BaseModel):
    items: List[CheckIn]


@router.post("/scout-check")
def scout_check(body: ChecksIn, db: Session = Depends(get_db)):
    for x in body.items:
        if x.state not in ("drop", "wait", "done"):
            raise HTTPException(400, "state は drop / wait / done のどれか")
        if x.state == "wait" and not (x.keyword or "").strip():
            raise HTTPException(400, f"{x.asin}：wait には1ページ目を見る語（keyword）が要ります")
        if not re.fullmatch(r"[A-Za-z0-9]{10}", x.asin.strip()):
            raise HTTPException(400, f"{x.asin}：ASINの形ではありません")
    now, n = datetime.now(timezone.utc), 0
    # 同じASINが2回来ても、あとのほうで上書きする
    for a, x in {x.asin.strip().upper(): x for x in body.items}.items():
        row = db.get(ScoutCheck, a)
        if not row:
            row = ScoutCheck(asin=a)
            db.add(row)
        row.state, row.checked_at = x.state, now
        if x.keyword is not None:
            row.keyword = x.keyword.strip()
        if x.note is not None:
            row.note = x.note
        n += 1
    db.commit()
    return {"saved": n}
