"""Affordability review for an asset request.

It never decides: it works out the figures an approver needs (what the member earned last month, what
they would be left with, what they already repay) and recommends a course of action. The officers
still approve or decline.

The cooperative's rule: after the new repayment, the member must still have at least half of their
monthly net pay (or, for someone without a salary, half of what they made last month).
"""
import delinquency
import loan_limits
from money import cur_symbol

MIN_LEFT_SHARE = 0.5
CLOSED_REQUESTS = ('cancelled', 'rejected', 'received')
# Accepted by the member and heading towards a loan, so the repayment is already spoken for.
COMMITTED_REQUESTS = ('submitted', 'approved_for_procurement', 'procured', 'ready_for_receipt')
SALARY, OTHER = 'salary', 'other'


def _num(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def income_from_order(order):
    """The income figures to assess on: the officer's confirmed ones where given, else the member's."""
    keys = order.keys()
    if 'income_type' not in keys:
        return None
    verified = _num(order['verified_take_home']) > 0
    return {
        'type': order['income_type'] or SALARY,
        'net': _num(order['verified_net_pay'] if verified else order['net_monthly_pay']),
        'take_home': _num(order['verified_take_home'] if verified else order['take_home_pay']),
        'deductions_included': bool(order['deductions_included']),
        'verified': verified,
    }


def promised_elsewhere(db, member_id, exclude_order_id=None):
    """(a month, in total) already spoken for by the member's other asset requests: those heading to a
    loan, and those the member has been told they qualify for but that are not yet accepted. Without the
    second, two requests could each pass alone and fail together."""
    marks = ','.join('?' for _ in COMMITTED_REQUESTS)
    row = db.execute(
        f"""SELECT COALESCE(SUM(CASE WHEN status='sourcing_quote' THEN affordability_monthly
                                     ELSE monthly_repayment END),0) AS monthly,
                   COALESCE(SUM(total_repayment),0) AS total
            FROM asset_orders WHERE member_id=? AND id<>? AND (status IN ({marks})
              OR (status IN ('sourcing_quote','awaiting_member_quote') AND affordability_decision='passed'))""",
        (member_id, exclude_order_id or 0, *COMMITTED_REQUESTS)).fetchone()
    return _num(row['monthly']), _num(row['total'])


def affordability(db, member, new_monthly, income, exclude_order_id=None):
    """The take-home figures for one request. `passes` is None when income is not known."""
    loans = db.execute("SELECT * FROM loans WHERE member_id=? AND status='active' AND balance>0",
                       (member['id'],)).fetchall()
    loan_monthly = sum(_num(l['total_repayment']) / max(int(l['tenure'] or 1), 1) for l in loans)
    committed, _ = promised_elsewhere(db, member['id'], exclude_order_id)
    income = income or {}
    kind = income.get('type') or SALARY
    take_home = _num(income.get('take_home'))
    base = _num(income.get('net')) if kind == SALARY else take_home
    # Repayments already taken off the pay before it reaches the member must not be counted twice.
    to_subtract = committed + (0 if kind == SALARY and income.get('deductions_included') else loan_monthly)
    known = take_home > 0 and base > 0
    minimum = round(base * MIN_LEFT_SHARE, 2) if known else 0
    left = round(take_home - to_subtract - _num(new_monthly), 2) if known else 0
    return {
        'type': kind, 'base': base, 'take_home': take_home, 'new_monthly': _num(new_monthly),
        'loan_monthly': round(loan_monthly, 2), 'committed': round(committed, 2),
        'subtracted': round(to_subtract, 2), 'left': left, 'minimum': minimum,
        'max_repayment': max(round(take_home - to_subtract - minimum, 2), 0) if known else 0,
        'passes': (left >= minimum) if known else None, 'verified': bool(income.get('verified')),
        'loans': loans,
    }


def review(db, member, new_monthly, new_total, repayment_method='', exclude_order_id=None, income=None):
    """(status, reason): status is 'eligible' or 'review'; reason starts with the recommendation and
    lists every point to look at, separated by ' | '."""
    figures = affordability(db, member, new_monthly, income, exclude_order_id)
    flags = []
    if figures['passes'] is None:
        flags.append("Last month's income was not given, so affordability cannot be checked.")
    elif not figures['passes']:
        flags.append(f'The member would be left with {cur_symbol()}{figures["left"]:,.2f}, below the minimum of '
                     f'{cur_symbol()}{figures["minimum"]:,.2f} (half of monthly {"net pay" if figures["type"] == SALARY else "income"}). '
                     f'The largest repayment that fits is {cur_symbol()}{figures["max_repayment"]:,.2f} a month.')
    loans = figures['loans']
    arrears = sum(delinquency.loan_delinquency(l)['arrears'] for l in loans)
    if arrears > 0.005:
        flags.append(f'Existing loans are {cur_symbol()}{arrears:,.2f} in arrears.')
    outstanding = sum(_num(l['balance']) for l in loans)
    savings_limit = loan_limits.eligible_amount(db, member['total_savings'] if 'total_savings' in member.keys() else 0)
    promised = promised_elsewhere(db, member['id'], exclude_order_id)[1]
    if outstanding + promised + _num(new_total) > savings_limit:
        flags.append(f'Owing {cur_symbol()}{outstanding:,.2f} now plus {cur_symbol()}{promised + _num(new_total):,.2f} on asset requests is above what the member\'s '
                     f'savings support ({cur_symbol()}{savings_limit:,.2f}).')
    placeholders = ','.join('?' for _ in CLOSED_REQUESTS)
    others = db.execute(f'''SELECT COUNT(*) FROM asset_orders WHERE member_id=? AND status NOT IN ({placeholders})
        AND id <> ?''', (member['id'], *CLOSED_REQUESTS, exclude_order_id or 0)).fetchone()[0]
    if others:
        flags.append(f'{others} other asset request(s) are already open for this member.')

    if figures['passes'] is None:
        advice = "Recommendation: get last month's income before deciding."
    elif not figures['passes']:
        advice = 'Recommendation: decline, or reduce the amount.'
    elif flags:
        advice = 'Recommendation: look more closely before approving.'
    else:
        advice = 'Recommendation: approve. Within the take-home, arrears and savings checks.'
    if figures['passes'] is not None and not figures['verified']:
        flags.append("Income is the member's own figure; confirm it before deciding.")
    if repayment_method == 'salary_deduction':
        flags.append('Repayment is by salary deduction: confirm the deduction with HR before the loan starts.')
    clean = figures['passes'] is True and figures['verified'] and advice.startswith('Recommendation: approve')
    return ('eligible' if clean else 'review'), ' | '.join([advice] + flags)


def decision_covers(order):
    """True when the member has been told they qualify, for a repayment at least as large as the
    one now on the order. A dearer quote needs a fresh decision."""
    return (order['affordability_decision'] == 'passed'
            and _num(order['monthly_repayment']) <= _num(order['affordability_monthly']) + 0.01)


def decision_message(figures, passed, officer_note, price=None):
    """What the member is told. Their own figures only, never the officers' recommendation."""
    on = f' (a price of {cur_symbol()}{price:,.2f})' if price else ''
    if passed:
        text = (f'You pass the take-home check for a repayment of {cur_symbol()}{figures["new_monthly"]:,.2f} a month{on}. '
                'Your request can now go ahead.')
    else:
        text = (f'Your request does not pass the take-home check. With a repayment of '
                f'{cur_symbol()}{figures["new_monthly"]:,.2f} a month{on} you would have {cur_symbol()}{figures["left"]:,.2f} left, and at '
                f'least {cur_symbol()}{figures["minimum"]:,.2f} (half of your monthly pay) is needed.')
    return f'{text} {officer_note}'.strip()

