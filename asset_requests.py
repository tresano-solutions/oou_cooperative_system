"""Creating an asset request. The web form and the mobile app both come through here, so the rules
cannot drift apart (they had: one required a signature and a minimum spend, the other did not)."""
import uuid
from datetime import datetime

import asset_categories
import asset_eligibility
from utils import finite_float
from asset_notifications import notify_asset_member, notify_asset_roles
from asset_schemes import finance_terms
from database import last_insert_id
from coop_rules import amount_text, rules
from money import cur_symbol

MAX_QUANTITY = 20
PREFERENCE_LIMITS = {'requested_brand': 100, 'requested_model': 100,
                     'requested_size_spec': 160, 'requested_notes': 500}


class AssetRequestError(ValueError):
    """A request the member can fix; `code` lets the mobile app tell the cases apart."""

    def __init__(self, message, code='invalid_request'):
        super().__init__(message)
        self.code = code


def check_terms(campaign, repayment_method, terms_accepted):
    if not terms_accepted:
        raise AssetRequestError('Accept the scheme terms before submitting.', 'terms_required')
    allowed = {x.strip() for x in (campaign['repayment_methods'] or '').split(',') if x.strip()}
    if (repayment_method or '').strip() not in allowed:
        raise AssetRequestError('Choose an available repayment method.', 'invalid_repayment_method')
    return repayment_method.strip()


def clean_preferences(get):
    """The member's brand/model/size/notes, from `get(field)` (a form or a JSON item)."""
    values = {}
    for key, limit in PREFERENCE_LIMITS.items():
        value = str(get(key) or '').strip()
        if len(value) > limit:
            raise AssetRequestError('One of the appliance preference fields is too long.', 'invalid_items')
        values[key] = value
    return values


def read_income(form):
    """What the member says they were paid or made last month, from the request form.
    None when nothing was filled in (the officer then has to ask)."""
    kind = form.get('income_type') or asset_eligibility.SALARY
    if kind not in (asset_eligibility.SALARY, asset_eligibility.OTHER):
        raise AssetRequestError('Say whether you earn a salary or earn from business or other work.', 'income_invalid')
    raw_take_home = (form.get('take_home_pay') or '').strip()
    raw_net = (form.get('net_monthly_pay') or '').strip() if kind == asset_eligibility.SALARY else raw_take_home
    if not raw_take_home and not raw_net:
        return None
    try:
        take_home, net = finite_float(raw_take_home), finite_float(raw_net)
    except ValueError:
        raise AssetRequestError("Enter last month's income as numbers.", 'income_invalid')
    if take_home <= 0 or net <= 0:
        raise AssetRequestError("Enter both figures for last month's pay.", 'income_invalid')
    return {'type': kind, 'net': net, 'take_home': take_home,
            'deductions_included': form.get('deductions_included') == '1'}


def check_item(product, quantity, expected):
    if quantity < 1 or quantity > MAX_QUANTITY or expected <= 0 or expected < rules().asset_min_budget:
        raise AssetRequestError(
            f'Check the quantity (1 to {MAX_QUANTITY}) and expected spend (at least {amount_text(rules().asset_min_budget)}) '
            f'for {product["name"]}.', 'invalid_items')


UNLISTED_STATUS = 'member_request'   # a product row that exists only for one member's request, never listed


def clean_unlisted(db, get):
    """An item the member wants that is not in the campaign list, from `get(field)` (a form or a JSON
    item). Returns None when the member left it blank, else the cleaned details and the quantity and
    expected spend. Raises AssetRequestError when it is started but not usable."""
    name = asset_categories.tidy(get('name'))
    category = asset_categories.tidy(get('category'))
    other = asset_categories.tidy(get('category_other'))
    if category.lower() == asset_categories.OTHER.lower() and other:
        category = other
    raw_qty, raw_spend = str(get('quantity') or '').strip(), str(get('expected_spend') or '').strip()
    if not (name or raw_qty not in ('', '0') or raw_spend):
        return None
    if len(name) < 3 or len(name) > 120 or len(category) > 60:
        raise AssetRequestError('Say what the item is (3 to 120 characters) and pick its category.', 'invalid_unlisted')
    try:
        quantity, expected = int(raw_qty or 0), finite_float(raw_spend or 0)
    except ValueError:
        raise AssetRequestError('Enter a whole quantity and the amount you expect to spend on the unlisted item.',
                                'invalid_unlisted')
    return {'name': name, 'category': asset_categories.canonical(db, category) if category else asset_categories.OTHER,
            'quantity': quantity, 'expected': expected,
            'preferences': clean_preferences(lambda key: get({'requested_brand': 'brand', 'requested_model': 'model',
                                                              'requested_size_spec': 'size',
                                                              'requested_notes': 'notes'}[key]))}


def unlisted_product(db, campaign, spec):
    """A product row for the member's own item. It is not 'active', so no catalogue shows it, but the
    order item has something to point at and the request then flows exactly like a listed one."""
    prefs = spec['preferences']
    db.execute('''INSERT INTO asset_products
        (campaign_id,name,brand,model,category,size_spec,description,purchase_cost,selling_price,
         estimated_price_min,estimated_price_max,delivery_fee,stock_limit,status)
        VALUES (?,?,?,?,?,?,?,0,0,0,0,0,0,?)''',
               (campaign['id'], spec['name'], prefs['requested_brand'], prefs['requested_model'], spec['category'],
                prefs['requested_size_spec'], prefs['requested_notes'], UNLISTED_STATUS))
    return db.execute('SELECT * FROM asset_products WHERE id=?', (last_insert_id(db),)).fetchone()


def create_request(db, *, campaign, member, selected, repayment_method, signature, user_id, username, portal_url,
                   income=None, preferred_route='purchase'):
    """Store the request, its items and its first event, and tell the member and the sourcing officers.

    `selected` is a list of (product row, quantity, expected spend per item, preferences)."""
    if not selected:
        raise AssetRequestError('Select at least one appliance.', 'items_required')
    signature = (signature or '').strip()
    if not signature:
        raise AssetRequestError('Type your full name as confirmation.', 'signature_required')
    subtotal = round(sum(expected * quantity for _, quantity, expected, _ in selected), 2)
    interest, total, monthly = finance_terms(subtotal, campaign['annual_interest_rate'], campaign['tenure_months'])
    status, reason = asset_eligibility.review(db, member, monthly, total, repayment_method, income=income)
    db.execute('''INSERT INTO asset_orders
        (order_number,campaign_id,member_id,status,approval_stage,expected_spend,quote_status,
         selling_subtotal,annual_interest_rate,tenure_months,interest_amount,total_repayment,
         monthly_repayment,delivery_fee,repayment_method,eligibility_status,eligibility_reason,
         terms_accepted,signature_name,created_by)
        VALUES (?,?,?,'sourcing_quote','quote',?,'not_quoted',?,?,?,?,?,?,0,?,?,?,1,?,?)''',
               (f'AS/TMP/{uuid.uuid4().hex}', campaign['id'], member['id'], subtotal, subtotal,
                campaign['annual_interest_rate'], campaign['tenure_months'], interest, total, monthly,
                repayment_method, status, reason, signature, user_id))
    order_id = last_insert_id(db)
    income = income or {}
    db.execute('''UPDATE asset_orders SET income_type=?,net_monthly_pay=?,take_home_pay=?,deductions_included=?,
        preferred_route=?,fulfilment_route=? WHERE id=?''',
               (income.get('type'), income.get('net'), income.get('take_home'),
                1 if income.get('deductions_included') else 0, preferred_route, preferred_route, order_id))
    # Numbered from the order's own id, so two requests on one day can never collide.
    order_number = f'AS/{datetime.now():%Y%m%d}/{order_id:05d}'
    db.execute('UPDATE asset_orders SET order_number=? WHERE id=?', (order_number, order_id))
    summary = []
    for product, quantity, expected, preferences in selected:
        db.execute('''INSERT INTO asset_order_items
            (order_id,product_id,product_name,brand,model,size_spec,quantity,unit_purchase_cost,
             unit_selling_price,unit_delivery_fee,expected_unit_spend,requested_brand,requested_model,
             requested_size_spec,requested_notes,category,unlisted) VALUES (?,?,?,?,?,?,?,?,0,0,?,?,?,?,?,?,?)''',
                   (order_id, product['id'], product['name'], product['brand'], product['model'],
                    product['size_spec'], quantity, product['purchase_cost'], expected,
                    preferences['requested_brand'], preferences['requested_model'],
                    preferences['requested_size_spec'], preferences['requested_notes'], product['category'],
                    1 if product['status'] == UNLISTED_STATUS else 0))
        details = ', '.join(v for v in (preferences['requested_brand'], preferences['requested_model'],
                                        preferences['requested_size_spec']) if v)
        summary.append(f'{product["name"]}{" (not in the catalogue)" if product["status"] == UNLISTED_STATUS else ""}: '
                       f'{details or "open specification"}')
    db.execute('''INSERT INTO asset_order_events (order_id,stage,action,actor_id,actor_name,comment)
        VALUES (?,'quote','sourcing_requested',?,?,?)''',
               (order_id, user_id, username,
                f'Member budget {cur_symbol()}{subtotal:,.2f}. Requested: {"; ".join(summary)}. {reason}'))
    order = db.execute('''SELECT o.*,c.name campaign_name,m.first_name,m.last_name,m.email
        FROM asset_orders o JOIN asset_campaigns c ON c.id=o.campaign_id
        JOIN members m ON m.id=o.member_id WHERE o.id=?''', (order_id,)).fetchone()
    notify_asset_member(db, order, 'Asset request received',
                        'Your interest has been recorded. The cooperative is sourcing suitable options and will '
                        'send you a final quote.', 'success', portal_url)
    notify_asset_roles(db, order, ('admin', 'treasurer'), 'New asset request to source',
                       f'{member["first_name"]} {member["last_name"]} submitted an asset request requiring a '
                       'supplier quote.', 'info', portal_url)
    return order_id, order_number
