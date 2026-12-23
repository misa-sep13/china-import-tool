"""倉庫の残数。タオタロウの一覧は注文した数しか返さないので、上書きする。"""
from app.models.warehouse_left import WarehouseLeft, WarehouseUse


def table(db) -> dict:
    """{注文番号: 行}"""
    return {int(r.oid): r for r in db.query(WarehouseLeft).all()}


def apply(db, items: list, replace: bool = False) -> list:
    """注文に left_quantity（残数）を足して返す。

    replace=True なら quantity も残数にする（倉庫の在庫を数える計算用）。
    注文した数は ordered_quantity に残す。元の一覧は書き換えない
    （一覧は少しの間使い回しているため）。
    """
    left = table(db)
    out = []
    for o in items or []:
        try:
            r = left.get(int(o.get("oid") or 0))
        except (TypeError, ValueError):
            r = None
        if r is not None:
            o = {**o, "ordered_quantity": o.get("quantity"),
                 "left_quantity": r.qty}
            if replace:
                o["quantity"] = r.qty
        out.append(o)
    return out


def save(db, oid: int, qty) -> None:
    """残数を入れる。qty が None なら控えを消して注文数に戻す。"""
    r = db.get(WarehouseLeft, int(oid))
    if qty is None:
        if r is not None:
            db.delete(r)
        return
    if r is None:
        r = WarehouseLeft(oid=int(oid))
        db.add(r)
    r.qty = int(qty)


def base_of(db, oid: int, ordered: int) -> int:
    """いま倉庫にある個数。控えが無ければ注文した個数。"""
    r = db.get(WarehouseLeft, int(oid))
    return int(r.qty) if r is not None else int(ordered)


def set_use(db, sid: int, oid: int, used: int, ordered: int, pack: int = 1) -> int:
    """便で使う数を控え、倉庫の残数から引く。残りの個数を返す。

    同じ便・同じ注文でもう一度呼ぶと、前の分を戻してから引き直す
    （送り直しで二重に引かないため）。ordered は注文した実物の個数。
    """
    row = db.get(WarehouseUse, (int(sid), int(oid)))
    left = base_of(db, oid, ordered) + (row.used if row else 0) - int(used)
    if int(used) < 0 or left < 0:
        raise ValueError(f"注文{oid} は {used}個も倉庫にありません")
    if row is None:
        row = WarehouseUse(sid=int(sid), oid=int(oid))
        db.add(row)
    row.used = int(used)
    row.units = int(used) // pack if int(used) % pack == 0 else None
    save(db, oid, left)
    return left


def undo(db, sid: int) -> int:
    """無効になった便で引いた分を、倉庫の残数に戻す。戻した件数を返す。"""
    rows = db.query(WarehouseUse).filter(WarehouseUse.sid == int(sid)).all()
    for r in rows:
        save(db, r.oid, base_of(db, r.oid, 0) + r.used)
        db.delete(r)
    return len(rows)


def units_in(sid: int) -> dict:
    """{注文番号: その便で実際に使う数（仕入先の単位）}。違うものだけ。"""
    from app.core.database import SessionLocal
    db = SessionLocal()
    try:
        return {int(r.oid): r.units for r in
                db.query(WarehouseUse).filter(WarehouseUse.sid == int(sid)).all()
                if r.units is not None}
    finally:
        db.close()
