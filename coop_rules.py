"""
coop_rules.py — the limits each cooperative sets for itself.

Bye-laws, regulators and price levels differ, so none of these may be written
into a route or a page. Everything that enforces or quotes one reads it here:

    rules().min_savings             smallest monthly contribution
    rules().min_savings_for_loan    savings needed before applying for a loan
    rules().min_membership_months   time in the cooperative before a loan
    rules().loan_multiplier         how many times savings may be borrowed
    rules().late_fee_percent        penalty on contributions after the due day
    rules().savings_due_day         day of the month contributions fall due
    rules().share_unit_price        value of one share unit
    rules().asset_min_budget        smallest spend per item on an asset request

The defaults are the values the system used before they could be changed.
A value of 0 switches the minimum or the fee off.
"""
import math
from types import SimpleNamespace

from money import cur_symbol

# key: (default, lowest allowed, highest allowed)
RULES = {
    'min_savings':           (5000,  0, None),
    'min_savings_for_loan':  (50000, 0, None),
    'min_membership_months': (6,     0, 120),
    'late_fee_percent':      (10,    0, 100),
    'savings_due_day':       (10,    1, 28),
    'share_unit_price':      (100,   0, None),
    'asset_min_budget':      (1000,  0, None),
    # Quoted on member pages; enforced where loans and dividends are processed.
    'max_interest_rate':     (11,    0, 100),
    'insurance_rate':        (1,     0, 100),
    'guarantors_required':   (2,     0, None),
    'dividend_rate':         (50,    0, 100),
    # How the year's surplus is shared out, with dividend_rate. Together they
    # may not exceed 100; anything left over stays in accumulated surplus.
    'surplus_reserve_pct':    (25,   0, 100),
    'surplus_honorarium_pct': (10,   0, 100),
    'surplus_other_pct':      (15,   0, 100),
}

# dividend schedule argument -> setting
SURPLUS_SHARES = {
    'dividend_pct':   'dividend_rate',
    'reserve_pct':    'surplus_reserve_pct',
    'honorarium_pct': 'surplus_honorarium_pct',
    'other_pct':      'surplus_other_pct',
}


def _plain(value):
    """5000.0 -> 5000, so form fields and messages do not sprout decimals."""
    return int(value) if value == int(value) else value


def _parse(key, raw):
    default, low, high = RULES[key]
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value) or value < low or (high is not None and value > high):
        return default
    return _plain(value)


def _ordinal(day):
    suffix = 'th' if 10 < day % 100 < 14 else {1: 'st', 2: 'nd', 3: 'rd'}.get(day % 10, 'th')
    return f'{day}{suffix}'


def amount_text(value) -> str:
    """A limit with the cooperative's currency: '₦50,000', 'GH₵250.50'."""
    decimals = 0 if value == int(value) else 2
    return f'{cur_symbol()}{value:,.{decimals}f}'


def rules(db=None):
    """This cooperative's limits. Cached for the current request."""
    from flask import g, has_app_context
    from database import get_db
    from loan_limits import multiplier

    in_context = has_app_context()
    if db is None and in_context and getattr(g, '_coop_rules', None):
        return g._coop_rules
    conn = db if db is not None else get_db()
    stored = {row['key']: row['value']
              for row in conn.execute('SELECT key, value FROM settings').fetchall()}
    values = {key: _parse(key, stored.get(key)) for key in RULES}
    values['loan_multiplier'] = _plain(multiplier(conn))
    values['savings_due_day'] = int(values['savings_due_day'])
    values['due_day_text'] = _ordinal(values['savings_due_day'])
    result = SimpleNamespace(**values)
    if db is None and in_context:
        g._coop_rules = result
    return result


def forget_cached_rules():
    """Call after settings are saved, so the same request sees the new values."""
    from flask import g, has_app_context
    if has_app_context():
        g.pop('_coop_rules', None)


def late_fee(amount, on_date, db=None) -> float:
    """The penalty for a contribution paid on `on_date`; 0 if it is on time."""
    current = rules(db)
    if on_date.day <= current.savings_due_day:
        return 0.0
    return round(amount * (current.late_fee_percent / 100), 2)


def surplus_shares(db=None) -> dict:
    """The cooperative's split of net surplus, as percentages."""
    current = rules(db)
    return {name: getattr(current, key) for name, key in SURPLUS_SHARES.items()}


def check_surplus_shares(shares):
    if any(not math.isfinite(v) or v < 0 for v in shares.values()):
        raise ValueError('Surplus percentages cannot be negative.')
    total = sum(shares.values())
    if total > 100.000001:
        raise ValueError(f'The surplus percentages add up to {total:g}%. They cannot exceed 100%.')


def validate_settings(values, current=None):
    for key, (_default, low, high) in RULES.items():
        raw = values.get(key)
        if raw is None or str(raw).strip() == '':
            continue
        label = key.replace('_', ' ')
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(f'Enter a number for {label}.')
        if not math.isfinite(value) or value < low or (high is not None and value > high):
            limit = f'between {low} and {high}' if high is not None else f'at least {low}'
            raise ValueError(f'The {label} must be {limit}.')
        if key in ('savings_due_day', 'min_membership_months') and value != int(value):
            raise ValueError(f'The {label} must be a whole number.')

    if any(str(values.get(key) or '').strip() for key in SURPLUS_SHARES.values()):
        check_surplus_shares({
            name: float(str(values.get(key) or '').strip() or getattr(current or rules(), key))
            for name, key in SURPLUS_SHARES.items()})


def init_app(app):
    app.jinja_env.globals.update(coop_rules=rules, amount_text=amount_text)
