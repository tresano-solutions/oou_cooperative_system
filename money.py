"""
money.py — the cooperative's currency, in one place.

Each installation keeps its books in ONE currency, chosen in Settings. There are
no exchange rates and no mixed-currency accounts: the setting only decides how
an amount is labelled.

    cur_symbol()      '₦', 'GH₵', 'KSh ' …   web pages, emails, notifications
    cur_code()        'NGN', 'GHS', 'KES' …  PDFs, plain text, SMS, the mobile app
    money(1500)       '₦1,500.00'
    money_code(1500)  'NGN 1,500.00'

Use the code wherever the font may not be able to draw the symbol: reportlab's
built-in Helvetica has no glyph for ₦ or ₵.

HQ billing (the vendor's own invoices and subscription fees) is always in Naira
and deliberately does not use this module.
"""

DEFAULT_CURRENCY = 'NGN'

# code: (name, symbol, word used in "… Only" wording)
# A symbol made of letters carries its own trailing space so "KSh 5,000" reads
# properly. Add a country by adding a line here; nothing else needs to change.
CURRENCIES = {
    'NGN': ('Nigerian Naira',            '₦',    'Naira'),
    'GHS': ('Ghanaian Cedi',             'GH₵',  'Cedis'),
    'KES': ('Kenyan Shilling',           'KSh ', 'Shillings'),
    'UGX': ('Ugandan Shilling',          'USh ', 'Shillings'),
    'TZS': ('Tanzanian Shilling',        'TSh ', 'Shillings'),
    'RWF': ('Rwandan Franc',             'FRw ', 'Francs'),
    'ZAR': ('South African Rand',        'R ',   'Rand'),
    'ZMW': ('Zambian Kwacha',            'K ',   'Kwacha'),
    'BWP': ('Botswana Pula',             'P ',   'Pula'),
    'MWK': ('Malawian Kwacha',           'MK ',  'Kwacha'),
    'SLE': ('Sierra Leonean Leone',      'Le ',  'Leones'),
    'LRD': ('Liberian Dollar',           'L$',   'Dollars'),
    'GMD': ('Gambian Dalasi',            'D ',   'Dalasis'),
    'XOF': ('West African CFA Franc',    'CFA ', 'Francs'),
    'XAF': ('Central African CFA Franc', 'FCFA ', 'Francs'),
    'USD': ('US Dollar',                 '$',    'Dollars'),
    'GBP': ('Pound Sterling',            '£',    'Pounds'),
    'EUR': ('Euro',                      '€',    'Euros'),
    'CAD': ('Canadian Dollar',           'CA$',  'Dollars'),
}

# Any row in one of these means the books already hold amounts in the current
# currency, so relabelling them would silently change what they are worth.
_TRANSACTION_TABLES = (
    'journal_entries', 'savings', 'loans', 'repayments', 'vouchers',
    'member_receipts', 'investments', 'expenses', 'revenue', 'honorarium',
    'asset_orders', 'ctas_subscriptions', 'virtual_account_receipts',
    'dividend_declarations',
)


def _read_code(db):
    row = db.execute("SELECT value FROM settings WHERE key = 'currency'").fetchone()
    value = (row[0] if row else '') or ''
    value = value.strip().upper()
    return value if value in CURRENCIES else DEFAULT_CURRENCY


def cur_code() -> str:
    """ISO code of this cooperative's currency. Cached for the current request."""
    from flask import g, has_app_context
    from database import get_db

    in_context = has_app_context()
    if in_context:
        cached = getattr(g, '_currency', None)
        if cached:
            return cached
    try:
        db = get_db()
        try:
            code = _read_code(db)
        finally:
            if not in_context:
                db.close()
    except Exception:
        return DEFAULT_CURRENCY
    if in_context:
        g._currency = code
    return code


def forget_cached_currency():
    """Call after the setting is saved, so the same request sees the new value."""
    from flask import g, has_app_context
    if has_app_context():
        g.pop('_currency', None)


def cur_symbol() -> str:
    return CURRENCIES[cur_code()][1]


def cur_word() -> str:
    return CURRENCIES[cur_code()][2]


def _number(value, decimals):
    try:
        return f'{float(value or 0):,.{decimals}f}'
    except (TypeError, ValueError):
        return f'{0:,.{decimals}f}'


def money(value, decimals=2) -> str:
    return cur_symbol() + _number(value, decimals)


def money_code(value, decimals=2) -> str:
    return f'{cur_code()} {_number(value, decimals)}'


def currency_locked(db) -> bool:
    """True once money has been recorded: the currency can no longer be switched."""
    for table in _TRANSACTION_TABLES:
        if db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone():
            return True
    row = db.execute(
        'SELECT 1 FROM members WHERE COALESCE(total_savings, 0) <> 0 LIMIT 1').fetchone()
    return bool(row)


def init_app(app):
    app.jinja_env.globals.update(
        cur_symbol=cur_symbol, cur_code=cur_code, cur_word=cur_word)
    app.jinja_env.filters.update(money=money, money_code=money_code)
