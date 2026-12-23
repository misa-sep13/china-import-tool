"""倉庫の残数。タオタロウの一覧は注文した数しか返さないので、上書きする。"""
from app.models.warehouse_left import WarehouseLeft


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
