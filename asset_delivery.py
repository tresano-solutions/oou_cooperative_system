"""Delivery is the member's choice: they can collect the items themselves, and an officer records the
hand-over, which is what starts the loan."""

from datetime import datetime

from asset_documents import update_asset_documents
from asset_schemes import delivery_dispatch_allowed
from money import cur_symbol


def opt_out(db, order, actor_id, actor_name):
    """The member will collect the items: no delivery fee. Called as the quote is accepted."""
    fee = float(order['delivery_fee'] or 0)
    db.execute("""UPDATE asset_orders SET delivery_method='pickup',delivery_fee=0,delivery_fee_status='not_required'
        WHERE id=?""", (order['id'],))
    db.execute("""INSERT INTO asset_order_events (order_id,stage,action,actor_id,actor_name,comment)
        VALUES (?,'delivery','pickup_chosen',?,?,?)""", (
        order['id'], actor_id, actor_name,
        'Member will collect the items; delivery not needed' + (f' ({cur_symbol()}{fee:,.2f} fee removed)' if fee else '')))


def hand_over(db, order, actor_id, actor_name):
    """Mark purchased items as ready for the member so the hand-over can be recorded straight away."""
    if not delivery_dispatch_allowed(order):
        raise ValueError('Delivery fee must be paid, waived, or marked pay-on-delivery.')
    moved = db.execute("UPDATE asset_orders SET status='ready_for_receipt',dispatched_at=? "
                       "WHERE id=? AND status='procured'", (datetime.now(), order['id'])).rowcount
    if moved != 1:
        raise ValueError('This request has already been handed over.')
    update_asset_documents(db, order['id'], delivery_status='ready_for_delivery', ready=True)
    db.execute("""INSERT INTO asset_order_events (order_id,stage,action,actor_id,actor_name,comment)
        VALUES (?,'delivery','dispatched',?,?,'Ready for the member')""", (order['id'], actor_id, actor_name))
