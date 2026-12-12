"""Helping a member make a request they cannot make for themselves.

Some members cannot use the app on their own. A Member Services Officer (or the
President or General Secretary) can sit with them and make the request on their
behalf. Rather than copy the loan, savings and asset forms, the officer *acts as*
the member for a short time, and only on the request screens listed below.

What keeps this safe:
  * only an officer holding the 'assist.requests' duty can start it;
  * the officer confirms the member is present and agrees, and says how;
  * it works only on the endpoints in ENDPOINTS, which create requests. The member
    must still accept a quote, confirm receipt, withdraw or answer a guarantor
    request for themselves;
  * it ends by itself after SESSION_MINUTES without activity, and at logout;
  * every request is recorded as entered by the officer, and still goes through the
    normal approval chain.
"""
from datetime import datetime, timedelta

from flask import has_request_context, request, session

SESSION_MINUTES = 30
METHODS = ('In person', 'By phone')

# Screens the officer may use while acting for the member.
ENDPOINTS = frozenset({
    'portal.member_portal',
    'portal.apply_loan_member', 'portal.loan_schedule_preview', 'portal.loan_calculator',
    'portal.my_loans', 'portal.loan_detail',
    'portal.change_savings_request',
    'asset_schemes.catalogue', 'asset_schemes.apply', 'asset_schemes.order_detail',
    'asset_schemes.appeal_affordability',
})

_KEYS = ('assist_member_id', 'assist_method', 'assist_at')


def start(member_id, method):
    session['assist_member_id'] = int(member_id)
    session['assist_method'] = method if method in METHODS else METHODS[0]
    session['assist_at'] = datetime.now().isoformat(timespec='seconds')


def stop():
    for key in _KEYS:
        session.pop(key, None)


def _fresh():
    try:
        at = datetime.fromisoformat(session.get('assist_at', ''))
    except (TypeError, ValueError):
        return False
    return datetime.now() - at <= timedelta(minutes=SESSION_MINUTES)


def active_member_id():
    """The member being helped, or None. Ends the session if it has gone stale
    or the officer no longer holds the duty."""
    if not has_request_context() or not session.get('assist_member_id'):
        return None
    if not _fresh():
        stop()
        return None
    import permissions as perms
    if not perms.user_can('assist.requests'):
        stop()
        return None
    return session['assist_member_id']


def member_for_request(db):
    """The member row to act as on THIS request, or None.

    Only on the whitelisted request screens; anywhere else the officer is just
    themselves, so nothing else in the app can be reached as the member."""
    if request.endpoint not in ENDPOINTS:
        return None
    member_id = active_member_id()
    if not member_id:
        return None
    member = db.execute("SELECT * FROM members WHERE id = ? AND COALESCE(status, 'active') = 'active'",
                        (member_id,)).fetchone()
    if member is None:
        stop()
        return None
    session['assist_at'] = datetime.now().isoformat(timespec='seconds')      # activity keeps it open
    return member


def acting():
    """True while this request is made on a member's behalf."""
    return bool(has_request_context() and request.endpoint in ENDPOINTS and active_member_id())


def note():
    """A sentence for the record of anything created on the member's behalf, or ''."""
    if not acting():
        return ''
    from flask_login import current_user
    return (f' Entered by {current_user.username} on behalf of the member, who was '
            f'{"present" if session.get("assist_method") != "By phone" else "on the phone"} and agreed.')
