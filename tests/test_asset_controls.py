"""Asset scheme controls, cancellation and loan set-up. Run separately: isolated database."""
import json
import os
import re
import tempfile
import unittest
import io
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

_directory = tempfile.TemporaryDirectory(prefix='asset-controls-', dir=os.path.abspath('outputs'))
os.environ['SQLITE_DB_PATH'] = os.path.join(_directory.name, 'test.db')
os.environ.pop('DATABASE_URL', None)
os.environ['SECRET_KEY'] = 'asset-controls-test-key'
os.environ['ADMIN_PASSWORD'] = 'TestAdmin123'
os.environ['FLASK_DEBUG'] = '1'

from werkzeug.security import generate_password_hash

import repayment_adapter
import repayment_start
from app import app
from asset_documents import ensure_asset_documents
import asset_eligibility
from database import get_db, last_insert_id
from ledger import get_postable_cash_accounts

PASSWORD = 'AssetControls123!'


class AssetControlTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()
        self.tag = uuid.uuid4().hex[:8]
        # The room for this test: a member (with a login), a treasurer and an admin.
        with app.app_context():
            db = get_db()
            self.member_email = f'member-{self.tag}@example.test'
            self.users = {}
            for role in ('member', 'treasurer', 'secretary'):
                username = f'{role}-{self.tag}@example.test'
                db.execute("INSERT INTO users (username,email,password_hash,role,is_active) VALUES (?,?,?,?,1)",
                           (username, self.member_email if role == 'member' else username,
                            generate_password_hash(PASSWORD), role))
                self.users[role] = (username, last_insert_id(db))
            db.execute("""INSERT INTO members (member_number,first_name,last_name,email,status,annual_salary,total_savings)
                VALUES (?,?,?,?,'active',3600000,500000)""", (f'AC-{self.tag}', 'Asset', 'Member', self.member_email))
            self.member_id = last_insert_id(db)
            db.execute("INSERT INTO asset_campaigns (name,status,tenure_months,annual_interest_rate,closes_at,repayment_methods) "
                       "VALUES (?, 'open', 6, 20, ?, 'salary_deduction,cash')",
                       (f'Campaign {self.tag}', datetime.now() + timedelta(days=30)))
            self.campaign_id = last_insert_id(db)
            db.execute("INSERT INTO asset_products (campaign_id,name,category,brand,size_spec,selling_price,estimated_price_min,estimated_price_max) "
                       "VALUES (?, 'Smart TV','Television','Any','55 inch',0,300000,600000)", (self.campaign_id,))
            self.product_id = last_insert_id(db)
            cash = get_postable_cash_accounts(db)
            self.cash_account = cash[0]['code']
            db.commit()

    # -- helpers -------------------------------------------------------------------------------
    def login(self, who):
        self.client.get('/logout')
        if who == 'admin':
            self.client.post('/login', data={'username': 'admin', 'password': 'TestAdmin123'})
        else:
            self.client.post('/login', data={'username': self.users[who][0], 'password': PASSWORD})

    def make_order(self, status, stage='approved', member_id=None, accepted=True, **columns):
        values = dict(selling_subtotal=500000, annual_interest_rate=20, tenure_months=6, interest_amount=50000,
                      total_repayment=550000, monthly_repayment=91666.67, repayment_method='salary_deduction',
                      expected_spend=500000, procurement_cost=450000, quote_status='accepted' if accepted else 'quoted',
                      delivery_fee=0, delivery_fee_status='unpaid', signature_name='Asset Member', terms_accepted=1,
                      affordability_decision='passed', affordability_monthly=1000000000)
        values.update(columns)
        with app.app_context():
            db = get_db()
            number = f'AS/T/{uuid.uuid4().hex[:10]}'
            db.execute(f"""INSERT INTO asset_orders (order_number,campaign_id,member_id,status,approval_stage,
                {','.join(values)}) VALUES (?,?,?,?,?,{','.join('?' for _ in values)})""",
                       (number, self.campaign_id, member_id or self.member_id, status, stage, *values.values()))
            order_id = last_insert_id(db)
            db.execute("""INSERT INTO asset_order_items (order_id,product_id,product_name,quantity,unit_selling_price,
                expected_unit_spend) VALUES (?,?,?,?,?,?)""", (order_id, self.product_id, 'Smart TV', 1, 500000, 500000))
            if accepted:
                ensure_asset_documents(db, order_id)
            db.commit()
        return order_id

    def order(self, order_id):
        with app.app_context():
            return dict(get_db().execute('SELECT * FROM asset_orders WHERE id=?', (order_id,)).fetchone())

    def act(self, order_id, **data):
        return self.client.post(f'/asset-schemes/orders/{order_id}/action', data=data)

    def journals(self, module, order_id):
        with app.app_context():
            return get_db().execute('SELECT COUNT(*) FROM journal_entries WHERE source_module=? AND source_id=?',
                                    (module, order_id)).fetchone()[0]

    def add_event(self, order_id, action, user_key):
        with app.app_context():
            db = get_db()
            db.execute("INSERT INTO asset_order_events (order_id,stage,action,actor_id,actor_name) VALUES (?,?,?,?,?)",
                       (order_id, 'delivery', action, self.users[user_key][1], user_key))
            db.commit()

    # -- an officer cannot act on their own request ----------------------------------------------
    def test_officer_cannot_act_on_their_own_request(self):
        with app.app_context():
            db = get_db()
            admin = db.execute("SELECT email FROM users WHERE username='admin'").fetchone()
            email = admin['email'] or f'admin-{self.tag}@example.test'
            db.execute("UPDATE users SET email=? WHERE username='admin'", (email,))
            db.execute("""INSERT INTO members (member_number,first_name,last_name,email,status)
                VALUES (?,?,?,?,'active')""", (f'OWN-{self.tag}', 'Own', 'Order', email))
            own_member = last_insert_id(db)
            db.commit()
        order_id = self.make_order('approved_for_procurement', member_id=own_member)
        self.login('admin')
        self.act(order_id, action='procured', procurement_account=self.cash_account, procurement_reference='SUP-1')
        self.assertEqual(self.order(order_id)['status'], 'approved_for_procurement')
        self.assertEqual(self.journals('asset_procurement', order_id), 0)
        self.act(order_id, action='cancel', comment='Cancelling my own request')
        self.assertEqual(self.order(order_id)['status'], 'approved_for_procurement')
        with app.app_context():
            get_db().execute("UPDATE users SET email=? WHERE username='admin'", (f'admin-{self.tag}@elsewhere.test',))
            get_db().commit()

    def test_officer_cannot_confirm_delivery_of_their_own_request(self):
        with app.app_context():
            db = get_db()
            email = self.users['treasurer'][0]
            db.execute("""INSERT INTO members (member_number,first_name,last_name,email,status)
                VALUES (?,?,?,?,'active')""", (f'OWN2-{self.tag}', 'Treasurer', 'Member', email))
            own_member = last_insert_id(db)
            db.commit()
        order_id = self.make_order('ready_for_receipt', member_id=own_member,
                                   dispatched_at=datetime.now() - timedelta(days=10))
        self.login('treasurer')
        self.client.post(f'/asset-schemes/orders/{order_id}/confirm-receipt-officer',
                         data={'confirmation_note': 'Collected from the office yesterday'})
        self.assertEqual(self.order(order_id)['status'], 'ready_for_receipt')

    # -- money steps happen once -----------------------------------------------------------------
    def test_procurement_is_posted_once_and_not_by_the_secretary(self):
        order_id = self.make_order('approved_for_procurement')
        data = dict(action='procured', procurement_account=self.cash_account, procurement_reference='SUP-100')
        self.login('secretary')
        self.act(order_id, **data)
        self.assertEqual(self.order(order_id)['status'], 'approved_for_procurement')
        self.login('treasurer')
        self.act(order_id, **data)
        self.act(order_id, **data)          # a second click, or a second officer
        self.assertEqual(self.order(order_id)['status'], 'procured')
        self.assertEqual(self.journals('asset_procurement', order_id), 1)

    def test_delivery_fee_is_recorded_once(self):
        order_id = self.make_order('procured', delivery_fee=15000)
        self.login('treasurer')
        data = dict(action='delivery_fee', delivery_fee_status='paid', delivery_fee_account=self.cash_account,
                    delivery_fee_reference='FEE-1')
        self.act(order_id, **data)
        self.act(order_id, **data)
        self.assertEqual(self.journals('asset_delivery_fee', order_id), 1)

    # -- confirming delivery on a member's behalf ------------------------------------------------
    def confirm_for_member(self, order_id, user='treasurer', note='Collected from the office; signed delivery note 55'):
        self.login(user)
        return self.client.post(f'/asset-schemes/orders/{order_id}/confirm-receipt-officer',
                                data={'confirmation_note': note})

    def test_officer_confirms_the_hand_over_straight_away_and_the_loan_starts(self):
        order_id = self.make_order('ready_for_receipt', dispatched_at=datetime.now())
        with patch.dict(os.environ, {'ENFORCE_SEGREGATION_OF_DUTIES': '0'}):
            self.login('treasurer')
            self.client.post(f'/asset-schemes/orders/{order_id}/confirm-receipt-officer', data={})   # no note needed
        order = self.order(order_id)
        self.assertEqual(order['status'], 'received')
        self.assertIsNotNone(order['linked_loan_id'])
        self.assertEqual(self.journals('asset_scheme', order_id), 1)
        page = self.client.get('/loans').text                             # visible in the loan register
        self.assertIn(f"<td>{order['linked_loan_id']}</td>", page)
        self.assertIn('Asset Purchase', page)

    def test_officer_can_confirm_hand_over_without_a_separate_dispatch_step(self):
        order_id = self.make_order('procured', procured_at=datetime.now())
        with patch.dict(os.environ, {'ENFORCE_SEGREGATION_OF_DUTIES': '0'}):
            self.login('treasurer')
            self.client.post(f'/asset-schemes/orders/{order_id}/confirm-receipt-officer', data={})
        self.assertEqual(self.order(order_id)['status'], 'received')
        self.assertIsNotNone(self.order(order_id)['linked_loan_id'])

    def test_a_cooperative_can_still_require_a_wait(self):
        order_id = self.make_order('ready_for_receipt', dispatched_at=datetime.now() - timedelta(hours=5))
        with app.app_context():
            db = get_db()
            db.execute("DELETE FROM settings WHERE key='asset_officer_confirm_days'")
            db.execute("INSERT INTO settings (key,value) VALUES ('asset_officer_confirm_days','3')")
            db.commit()
        try:
            with patch.dict(os.environ, {'ENFORCE_SEGREGATION_OF_DUTIES': '0'}):
                self.confirm_for_member(order_id)
            self.assertEqual(self.order(order_id)['status'], 'ready_for_receipt')
        finally:
            with app.app_context():
                get_db().execute("DELETE FROM settings WHERE key='asset_officer_confirm_days'")
                get_db().commit()

    def test_member_can_opt_out_of_delivery_and_pay_no_fee(self):
        order_id = self.make_order('awaiting_member_quote', stage='quote', accepted=False, delivery_fee=15000,
                                   quote_valid_until=datetime.now() + timedelta(days=5))
        self.login('member')
        self.assertIn('I will collect the items myself', self.client.get(f'/asset-schemes/orders/{order_id}').text)
        self.client.post(f'/asset-schemes/orders/{order_id}/accept-quote', data={'accept_quote': '1', 'collect_myself': '1'})
        order = self.order(order_id)
        self.assertEqual(order['status'], 'submitted')
        self.assertEqual((order['delivery_method'], order['delivery_fee'], order['delivery_fee_status']),
                         ('pickup', 0, 'not_required'))
        self.assertEqual(order['total_repayment'], 550000)              # the loan is unchanged
        self.assertNotIn('Delivery fee', self.client.get(f'/asset-schemes/orders/{order_id}').text)

    def test_delivery_stays_the_default_when_the_member_does_not_opt_out(self):
        order_id = self.make_order('awaiting_member_quote', stage='quote', accepted=False, delivery_fee=15000,
                                   quote_valid_until=datetime.now() + timedelta(days=5))
        self.login('member')
        self.client.post(f'/asset-schemes/orders/{order_id}/accept-quote', data={'accept_quote': '1'})
        self.assertEqual(self.order(order_id)['delivery_fee'], 15000)

    def test_officer_who_dispatched_cannot_also_confirm_for_the_member(self):
        order_id = self.make_order('ready_for_receipt', dispatched_at=datetime.now() - timedelta(days=10))
        self.add_event(order_id, 'dispatched', 'treasurer')
        with patch.dict(os.environ, {'ENFORCE_SEGREGATION_OF_DUTIES': '1'}):
            self.confirm_for_member(order_id, user='treasurer')
            self.assertEqual(self.order(order_id)['status'], 'ready_for_receipt')
            self.confirm_for_member(order_id, user='secretary')
            self.assertEqual(self.order(order_id)['status'], 'received')

    # -- the loan is set up so every other tool can follow it ------------------------------------
    def test_activated_loan_has_first_payment_date_schedule_and_tidy_number(self):
        snapshot = json.dumps(__import__('asset_schemes').schedule_snapshot(500000, 20, 6))
        order_id = self.make_order('ready_for_receipt', dispatched_at=datetime.now() - timedelta(days=10),
                                   repayment_schedule_snapshot=snapshot)
        with patch.dict(os.environ, {'ENFORCE_SEGREGATION_OF_DUTIES': '0'}):
            self.confirm_for_member(order_id)
        with app.app_context():
            loan = dict(get_db().execute('SELECT l.* FROM loans l JOIN asset_orders o ON o.linked_loan_id=l.id '
                                         'WHERE o.id=?', (order_id,)).fetchone())
        self.assertRegex(loan['loan_number'], r'^LOAN/AS/\d{8}/\d{5}$')
        first = datetime.fromisoformat(str(loan['first_payment_date'])[:19])
        # Tied to the monthly payroll run: the last day of the first payroll month, not "30 days on".
        with app.app_context():
            cutoff = repayment_start.cutoff_day(get_db())
        expected = repayment_start.first_repayment_date(datetime.now(), cutoff)
        self.assertEqual(first.date(), expected.date())
        saved = json.loads(loan['repayment_schedule_snapshot'])
        self.assertEqual(len(saved['schedule']), 6)
        self.assertAlmostEqual(sum(r['payment'] for r in saved['schedule']), 550000, places=2)
        self.assertEqual(loan['repayment_schedule_accepted'], 1)
        # The payroll adapter can now suggest the instalment for the month it falls due.
        due_month = f'{first:%Y-%m}'
        expected, basis = repayment_adapter.expected_payment(loan, due_month)
        self.assertEqual(str(expected), '91666.67')
        self.assertEqual(basis, 'Accepted repayment schedule')

    def test_orders_accepted_before_schedules_were_saved_still_get_one(self):
        order_id = self.make_order('ready_for_receipt', dispatched_at=datetime.now() - timedelta(days=10))
        with patch.dict(os.environ, {'ENFORCE_SEGREGATION_OF_DUTIES': '0'}):
            self.confirm_for_member(order_id)
        with app.app_context():
            loan = get_db().execute('SELECT l.repayment_schedule_snapshot s FROM loans l JOIN asset_orders o '
                                    'ON o.linked_loan_id=l.id WHERE o.id=?', (order_id,)).fetchone()
        self.assertEqual(len(json.loads(loan['s'])['schedule']), 6)

    def test_accepting_a_quote_saves_the_agreed_schedule(self):
        order_id = self.make_order('awaiting_member_quote', stage='quote', accepted=False)
        self.login('member')
        self.client.post(f'/asset-schemes/orders/{order_id}/accept-quote', data={'accept_quote': '1'})
        order = self.order(order_id)
        self.assertEqual(order['status'], 'submitted')
        saved = json.loads(order['repayment_schedule_snapshot'])
        self.assertEqual((saved['tenure'], len(saved['schedule'])), (6, 6))
        self.assertAlmostEqual(sum(r['payment'] for r in saved['schedule']), order['total_repayment'], places=2)

    # -- cancelling --------------------------------------------------------------------------------
    def test_member_can_cancel_until_the_supplier_is_paid(self):
        for status, stage in (('sourcing_quote', 'quote'), ('awaiting_member_quote', 'quote'),
                              ('submitted', 'treasurer'), ('approved_for_procurement', 'approved')):
            order_id = self.make_order(status, stage=stage, accepted=status in ('submitted', 'approved_for_procurement'))
            self.login('member')
            self.client.post(f'/asset-schemes/orders/{order_id}/cancel', data={'reason': 'I no longer need it'})
            self.assertEqual(self.order(order_id)['status'], 'cancelled', status)
            with app.app_context():
                invoice = get_db().execute('SELECT status FROM asset_invoices WHERE order_id=?', (order_id,)).fetchone()
            if status in ('submitted', 'approved_for_procurement'):
                self.assertEqual(invoice['status'], 'cancelled')

    def test_member_cannot_cancel_once_the_supplier_is_paid(self):
        for status in ('procured', 'ready_for_receipt', 'received'):
            order_id = self.make_order(status)
            self.login('member')
            self.client.post(f'/asset-schemes/orders/{order_id}/cancel', data={'reason': 'Changed my mind late'})
            self.assertEqual(self.order(order_id)['status'], status)

    def test_cooperative_can_cancel_before_purchase_with_a_reason(self):
        order_id = self.make_order('sourcing_quote', stage='quote', accepted=False)
        self.login('treasurer')
        self.act(order_id, action='cancel', comment='')
        self.assertEqual(self.order(order_id)['status'], 'sourcing_quote')          # reason required
        self.act(order_id, action='cancel', comment='Supplier cannot supply this model')
        order = self.order(order_id)
        self.assertEqual((order['status'], order['quote_status']), ('cancelled', 'cancelled_by_cooperative'))
        with app.app_context():
            event = get_db().execute("SELECT comment FROM asset_order_events WHERE order_id=? AND action='cancelled_by_cooperative'",
                                     (order_id,)).fetchone()
        self.assertIn('cannot supply', event['comment'])

    def test_secretary_cannot_cancel_and_cancel_is_closed_after_purchase(self):
        order_id = self.make_order('submitted', stage='secretary')
        self.login('secretary')
        self.act(order_id, action='cancel', comment='Secretary trying to cancel')
        self.assertEqual(self.order(order_id)['status'], 'submitted')
        paid = self.make_order('procured')
        self.login('treasurer')
        self.act(paid, action='cancel', comment='Trying the simple cancel after buying')
        self.assertEqual(self.order(paid)['status'], 'procured')
        self.act(paid, action='cancel_after_purchase', comment='Treasurer cannot do this one', purchase_outcome='retained')
        self.assertEqual(self.order(paid)['status'], 'procured')

    def test_cancel_after_purchase_returned_posts_the_refund(self):
        order_id = self.make_order('procured')
        self.login('admin')
        data = dict(action='cancel_after_purchase', comment='Member left the cooperative before delivery',
                    purchase_outcome='returned', refund_amount='450000', refund_account=self.cash_account,
                    refund_reference='REFUND-9')
        self.act(order_id, **{**data, 'refund_amount': '999999'})                   # more than was paid
        self.assertEqual(self.order(order_id)['status'], 'procured')
        self.act(order_id, **data)
        self.assertEqual(self.order(order_id)['status'], 'cancelled')
        self.assertEqual(self.journals('asset_procurement_refund', order_id), 1)
        self.act(order_id, **data)                                                  # a second click
        self.assertEqual(self.journals('asset_procurement_refund', order_id), 1)

    def test_cancel_after_purchase_retained_posts_nothing_and_needs_a_clear_reason(self):
        order_id = self.make_order('ready_for_receipt')
        self.login('admin')
        self.act(order_id, action='cancel_after_purchase', comment='short', purchase_outcome='retained')
        self.assertEqual(self.order(order_id)['status'], 'ready_for_receipt')
        self.act(order_id, action='cancel_after_purchase', comment='Member withdrew; cooperative keeps the stock',
                 purchase_outcome='retained')
        self.assertEqual(self.order(order_id)['status'], 'cancelled')
        self.assertEqual(self.journals('asset_procurement_refund', order_id), 0)

    # -- the order page offers the right controls -------------------------------------------------
    def test_order_page_shows_the_right_cancel_and_confirm_controls(self):
        submitted = self.make_order('submitted', stage='treasurer')
        procured = self.make_order('procured')
        early = self.make_order('ready_for_receipt', dispatched_at=datetime.now() - timedelta(hours=2))
        self.login('treasurer')
        page = self.client.get(f'/asset-schemes/orders/{submitted}').text
        self.assertIn('Cancel this request', page)
        self.assertNotIn('Cancel after purchase', page)
        self.login('admin')
        page = self.client.get(f'/asset-schemes/orders/{procured}').text
        self.assertIn('Cancel after purchase', page)
        self.assertNotIn('Cancel this request', page)
        self.login('secretary')
        page = self.client.get(f'/asset-schemes/orders/{submitted}').text
        self.assertNotIn('Cancel this request', page)
        with patch.dict(os.environ, {'ENFORCE_SEGREGATION_OF_DUTIES': '0'}):
            self.login('treasurer')
            page = self.client.get(f'/asset-schemes/orders/{early}').text
        self.assertIn('Confirm hand-over and start the loan', page)
        self.login('member')
        self.assertIn('Changed your mind?', self.client.get(f'/asset-schemes/orders/{submitted}').text)
        self.assertNotIn('Changed your mind?', self.client.get(f'/asset-schemes/orders/{procured}').text)

    # -- the money steps post the right journals ---------------------------------------------------
    def lines(self, module, order_id):
        with app.app_context():
            rows = get_db().execute("""SELECT l.account_code, l.debit, l.credit FROM journal_lines l
                JOIN journal_entries e ON e.id=l.entry_id WHERE e.source_module=? AND e.source_id=?""",
                                    (module, order_id)).fetchall()
        return [(r['account_code'], round(r['debit'] or 0, 2), round(r['credit'] or 0, 2)) for r in rows]

    def stock_order(self, status='procured', **columns):
        """An order bought under inventory accounting."""
        return self.make_order(status, procurement_treatment='inventory', inventory_status='bought',
                               procurement_journal_id=999001, **columns)

    def legacy_order(self, status='procured', **columns):
        """An order bought (and expensed) before inventory accounting began."""
        return self.make_order(status, procurement_journal_id=999002, **columns)

    def stock_status(self, order_id):
        return self.order(order_id)['inventory_status']

    def test_purchase_goes_to_inventory_and_the_fee_to_income(self):
        procured = self.make_order('approved_for_procurement')
        self.login('treasurer')
        self.act(procured, action='procured', procurement_account=self.cash_account, procurement_reference='SUP-J1')
        self.assertEqual(sorted(self.lines('asset_procurement', procured)),
                         sorted([('1300', 450000.0, 0.0), (self.cash_account, 0.0, 450000.0)]))
        order = self.order(procured)
        self.assertEqual((order['procurement_treatment'], order['inventory_status']), ('inventory', 'bought'))
        fee = self.make_order('procured', delivery_fee=15000)
        self.act(fee, action='delivery_fee', delivery_fee_status='paid', delivery_fee_account=self.cash_account,
                 delivery_fee_reference='FEE-J1')
        self.assertEqual(sorted(self.lines('asset_delivery_fee', fee)),
                         sorted([(self.cash_account, 15000.0, 0.0), ('4100', 0.0, 15000.0)]))

    def test_delivery_books_the_sale_and_moves_the_cost_from_inventory_to_cost_of_sales(self):
        order_id = self.stock_order('ready_for_receipt', dispatched_at=datetime.now() - timedelta(days=9))
        with patch.dict(os.environ, {'ENFORCE_SEGREGATION_OF_DUTIES': '0'}):
            self.confirm_for_member(order_id)
        self.assertEqual(sorted(self.lines('asset_scheme', order_id)),
                         sorted([('1100', 500000.0, 0.0), ('4050', 0.0, 500000.0),
                                 ('5200', 450000.0, 0.0), ('1300', 0.0, 450000.0)]))
        self.assertEqual(self.stock_status(order_id), 'sold')

    def test_an_order_bought_before_inventory_accounting_adds_no_second_cost_at_delivery(self):
        order_id = self.legacy_order('ready_for_receipt', dispatched_at=datetime.now() - timedelta(days=9))
        with patch.dict(os.environ, {'ENFORCE_SEGREGATION_OF_DUTIES': '0'}):
            self.confirm_for_member(order_id)
        self.assertEqual(sorted(self.lines('asset_scheme', order_id)),
                         sorted([('1100', 500000.0, 0.0), ('4050', 0.0, 500000.0)]))

    def test_returned_stock_leaves_inventory_and_unrecovered_cost_is_written_off(self):
        full = self.stock_order()
        partial = self.stock_order()
        legacy = self.legacy_order()
        self.login('admin')
        base = dict(action='cancel_after_purchase', comment='Member left before delivery', purchase_outcome='returned',
                    refund_account=self.cash_account)
        self.act(full, refund_amount='450000', refund_reference='R-FULL', **base)
        self.assertEqual(sorted(self.lines('asset_procurement_refund', full)),
                         sorted([(self.cash_account, 450000.0, 0.0), ('1300', 0.0, 450000.0)]))
        self.assertEqual(self.stock_status(full), 'returned')
        self.act(partial, refund_amount='400000', refund_reference='R-PART', **base)
        self.assertEqual(sorted(self.lines('asset_procurement_refund', partial)),
                         sorted([(self.cash_account, 400000.0, 0.0), ('5000', 50000.0, 0.0), ('1300', 0.0, 450000.0)]))
        self.act(legacy, refund_amount='450000', refund_reference='R-OLD', **base)    # was expensed: credit expenses
        self.assertEqual(sorted(self.lines('asset_procurement_refund', legacy)),
                         sorted([(self.cash_account, 450000.0, 0.0), ('5000', 0.0, 450000.0)]))

    def test_stock_the_cooperative_keeps_stays_in_inventory(self):
        kept = self.stock_order('ready_for_receipt')
        old = self.legacy_order('ready_for_receipt')
        self.login('admin')
        for order_id in (kept, old):
            self.act(order_id, action='cancel_after_purchase', comment='Member withdrew; cooperative keeps it',
                     purchase_outcome='retained')
            self.assertEqual(self.order(order_id)['status'], 'cancelled')
            self.assertEqual(self.journals('asset_procurement_refund', order_id), 0)
        self.assertEqual(self.stock_status(kept), 'held')
        self.assertIsNone(self.stock_status(old))

    # -- the one-off move of earlier purchases into inventory --------------------------------------
    def test_earlier_purchases_can_be_reclassified_once(self):
        waiting = self.legacy_order('procured')
        delivered = self.legacy_order('received')
        self.login('treasurer')
        page = self.client.get('/asset-schemes/inventory').text
        self.assertIn(self.order(waiting)['order_number'], page)
        self.assertNotIn(self.order(delivered)['order_number'], page)          # already sold: left as it was
        self.client.post('/asset-schemes/inventory/reclassify',
                         data={'order_ids': [str(waiting), str(delivered)], 'posting_date': datetime.now().strftime('%Y-%m-%d')})
        self.assertEqual(sorted(self.lines('asset_inventory_reclass', waiting)),
                         sorted([('1300', 450000.0, 0.0), ('5000', 0.0, 450000.0)]))
        self.assertEqual(self.journals('asset_inventory_reclass', delivered), 0)
        self.assertEqual((self.order(waiting)['procurement_treatment'], self.stock_status(waiting)), ('inventory', 'bought'))
        self.client.post('/asset-schemes/inventory/reclassify',
                         data={'order_ids': [str(waiting)], 'posting_date': datetime.now().strftime('%Y-%m-%d')})
        self.assertEqual(self.journals('asset_inventory_reclass', waiting), 1)   # a second post does nothing
        # after the move, delivery carries the cost to cost of sales
        with app.app_context():
            get_db().execute('UPDATE asset_orders SET status=?,dispatched_at=? WHERE id=?',
                             ('ready_for_receipt', datetime.now() - timedelta(days=9), waiting))
            get_db().commit()
        with patch.dict(os.environ, {'ENFORCE_SEGREGATION_OF_DUTIES': '0'}):
            self.confirm_for_member(waiting)
        self.assertIn(('5200', 450000.0, 0.0), self.lines('asset_scheme', waiting))

    def test_inventory_page_reconciles_stock_to_the_ledger_and_is_for_treasury_only(self):
        import asset_accounting
        with app.app_context():
            db = get_db()
            before = asset_accounting.ledger_balance(db, '1300') - asset_accounting.stock_on_hand(db)[1]
        order_id = self.make_order('approved_for_procurement')
        self.login('treasurer')
        self.act(order_id, action='procured', procurement_account=self.cash_account, procurement_reference='SUP-INV')
        with app.app_context():
            db = get_db()
            after = asset_accounting.ledger_balance(db, '1300') - asset_accounting.stock_on_hand(db)[1]
        self.assertAlmostEqual(before, after, places=2)           # a purchase adds the same to stock list and ledger
        page = self.client.get('/asset-schemes/inventory')
        self.assertEqual(page.status_code, 200)
        self.assertIn('Ledger balance', page.text)
        self.login('secretary')
        self.assertNotEqual(self.client.get('/asset-schemes/inventory').status_code, 200)

    def test_a_wrong_account_mapping_stops_the_purchase_with_a_clear_reason(self):
        order_id = self.make_order('approved_for_procurement')
        with app.app_context():
            db = get_db()
            db.execute("INSERT INTO settings (key,value) VALUES ('asset_inventory_account','9999') "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
            db.commit()
        try:
            self.login('treasurer')
            self.act(order_id, action='procured', procurement_account=self.cash_account, procurement_reference='SUP-BAD')
            self.assertEqual(self.order(order_id)['status'], 'approved_for_procurement')
            self.assertEqual(self.journals('asset_procurement', order_id), 0)
        finally:
            with app.app_context():
                get_db().execute("UPDATE settings SET value='1300' WHERE key='asset_inventory_account'")
                get_db().commit()

    # -- affordability: half of last month's pay must be left; officers decide ---------------------
    def member_row(self, db):
        return db.execute('SELECT * FROM members WHERE id=?', (self.member_id,)).fetchone()

    def test_half_of_net_pay_must_be_left_after_the_repayment(self):
        import asset_eligibility
        income = {'type': 'salary', 'net': 200000, 'take_home': 150000}
        with app.app_context():
            db = get_db()
            ok = asset_eligibility.affordability(db, self.member_row(db), 40000, income)
            too_much = asset_eligibility.affordability(db, self.member_row(db), 60000, income)
            status, reason = asset_eligibility.review(db, self.member_row(db), 60000, 120000, income=income)
        self.assertEqual((ok['passes'], ok['left'], ok['minimum'], ok['max_repayment']), (True, 110000, 100000, 50000))
        self.assertFalse(too_much['passes'])
        self.assertEqual(status, 'review')
        self.assertTrue(reason.startswith('Recommendation: decline'))

    def test_a_trader_is_assessed_on_what_they_made_and_loans_are_subtracted(self):
        import asset_eligibility
        income = {'type': 'other', 'net': 200000, 'take_home': 200000}
        with app.app_context():
            db = get_db()
            db.execute("""INSERT INTO loans (loan_number,member_id,amount,total_repayment,balance,tenure,status,
                purpose,first_payment_date,disbursement_date) VALUES (?,?,360000,360000,360000,6,'active','Regular',?,?)""",
                       (f'EL-{self.tag}', self.member_id, datetime.now() + timedelta(days=30), datetime.now()))
            db.commit()
            figures = asset_eligibility.affordability(db, self.member_row(db), 40000, income)
        self.assertEqual(figures['subtracted'], 60000)            # a trader has nothing taken at source
        self.assertEqual(figures['left'], 100000)
        self.assertTrue(figures['passes'])

    def test_missing_income_asks_for_it_and_a_confirmed_clean_case_recommends_approval(self):
        import asset_eligibility
        income = {'type': 'salary', 'net': 300000, 'take_home': 280000}
        with app.app_context():
            db = get_db()
            _, unknown = asset_eligibility.review(db, self.member_row(db), 20000, 120000)
            unconfirmed = asset_eligibility.review(db, self.member_row(db), 20000, 120000, income=income)
            confirmed = asset_eligibility.review(db, self.member_row(db), 20000, 120000, 'salary_deduction',
                                                 income=dict(income, verified=True))
        self.assertIn("get last month's income", unknown)
        self.assertEqual(unconfirmed[0], 'review')
        self.assertEqual(confirmed[0], 'eligible')
        self.assertIn('Recommendation: approve', confirmed[1])
        self.assertIn('confirm the deduction with HR', confirmed[1])

    def test_the_officer_confirms_the_figures_and_the_quote_uses_them(self):
        order_id = self.make_order('sourcing_quote', stage='quote', accepted=False, income_type='salary',
                                   net_monthly_pay=900000, take_home_pay=900000)
        with app.app_context():
            item = get_db().execute('SELECT id FROM asset_order_items WHERE order_id=?', (order_id,)).fetchone()['id']
        self.login('secretary')
        self.client.post(f'/asset-schemes/orders/{order_id}/income-check', data={
            'income_type': 'salary', 'verified_net_pay': '200000', 'verified_take_home': '150000',
            'income_check_note': 'Saw the March payslip'})
        self.assertEqual(float(self.order(order_id)['verified_take_home']), 150000)
        self.assertEqual(float(self.order(order_id)['take_home_pay']), 900000)     # the member's answer is kept
        self.login('treasurer')
        self.act(order_id, action='quote', quoted_supplier_cost='900000', quoted_delivery_fee='0',
                 **{f'item_unit_price_{item}': '1200000', f'agreed_product_name_{item}': 'Big TV',
                    f'agreed_brand_{item}': 'LG', f'agreed_specification_{item}': '85 inch'})
        order = self.order(order_id)
        self.assertEqual(order['status'], 'awaiting_member_quote')     # a recommendation never blocks
        self.assertIn('Recommendation: decline', order['eligibility_reason'])
        self.login('member')
        page = self.client.get(f'/asset-schemes/orders/{order_id}').text
        self.assertNotIn('Recommendation:', page)                      # officers' note, not the member's

    # -- money to the member, where more practicable than buying ---------------------------------
    def allow_cash(self):
        with app.app_context():
            db = get_db()
            db.execute('UPDATE asset_campaigns SET cash_option_enabled=1 WHERE id=?', (self.campaign_id,))
            db.commit()

    def quote_for_cash(self, order_id, reason='No supplier delivers to the village'):
        with app.app_context():
            item = get_db().execute('SELECT id FROM asset_order_items WHERE order_id=?', (order_id,)).fetchone()['id']
        self.login('treasurer')
        self.act(order_id, action='quote', fulfilment_route='cash', route_reason=reason,
                 **{f'item_unit_price_{item}': '300000', f'agreed_product_name_{item}': 'TV',
                    f'agreed_brand_{item}': 'LG', f'agreed_specification_{item}': '55 inch'})

    def test_cash_needs_the_scheme_to_allow_it_and_a_reason(self):
        order_id = self.make_order('sourcing_quote', stage='quote', accepted=False)
        self.quote_for_cash(order_id)
        self.assertEqual(self.order(order_id)['status'], 'sourcing_quote')
        self.allow_cash()
        self.quote_for_cash(order_id, reason='')
        self.assertEqual(self.order(order_id)['status'], 'sourcing_quote')

    def test_cash_goes_through_every_approval_then_pays_the_member_and_starts_the_loan(self):
        self.allow_cash()
        order_id = self.make_order('sourcing_quote', stage='quote', accepted=False)
        self.quote_for_cash(order_id)
        self.login('member')
        self.client.post(f'/asset-schemes/orders/{order_id}/accept-quote', data={'accept_quote': '1'})
        pay = dict(action='pay_member', cash_account=self.cash_account, cash_reference='TRF-1')
        self.login('treasurer')
        self.act(order_id, **pay)                                           # not yet approved
        self.assertEqual(self.journals('asset_cash', order_id), 0)
        for who in ('secretary', 'treasurer', 'admin'):
            self.login(who)
            self.act(order_id, action='approve')
        self.assertEqual(self.order(order_id)['status'], 'approved_for_procurement')
        self.login('treasurer')
        self.act(order_id, action='procured', procurement_account=self.cash_account, procurement_reference='X')
        self.assertEqual(self.order(order_id)['status'], 'approved_for_procurement')   # nothing to buy
        self.assertIn('Record payment to member', self.client.get(f'/asset-schemes/orders/{order_id}').text)
        self.assertNotIn('Transfer reference</', self.client.get(f'/asset-schemes/orders/{order_id}').text)
        pay['cash_reference'] = ''                                          # handed over in cash: no reference
        self.act(order_id, **pay)
        self.act(order_id, **pay)                                           # a second click pays once
        order = self.order(order_id)
        self.assertEqual(order['status'], 'received')
        self.assertEqual(self.journals('asset_cash', order_id), 1)
        with app.app_context():
            loan = get_db().execute('SELECT * FROM loans WHERE id=?', (order['linked_loan_id'],)).fetchone()
            self.assertEqual((loan['status'], float(loan['amount'])), ('active', 300000.0))
        self.act(order_id, action='purchase_receipt', receipt_note='Bought at Alaba, N300,000, today')
        self.assertIsNotNone(self.order(order_id)['purchase_receipt_at'])

    def test_the_request_form_asks_for_last_months_pay_and_the_preferred_route(self):
        self.allow_cash()
        self.login('member')
        page = self.client.get('/asset-schemes').text
        self.assertIn('Your pay last month', page)
        self.assertIn('Give me the money', page)
        self.client.post(f'/asset-schemes/apply/{self.campaign_id}', data={
            'income_type': 'other', 'take_home_pay': '250000', 'preferred_route': 'cash',
            'repayment_method': 'cash', 'signature_name': 'Asset Member', 'terms_accepted': '1',
            f'qty_{self.product_id}': '1', f'budget_{self.product_id}': '300000'})
        with app.app_context():
            order = get_db().execute('SELECT * FROM asset_orders WHERE member_id=? ORDER BY id DESC',
                                     (self.member_id,)).fetchone()
        self.assertEqual((order['income_type'], float(order['take_home_pay']), order['preferred_route']),
                         ('other', 250000.0, 'cash'))

    # -- the take-home decision and appeal ----------------------------------------------------------
    def verify_income(self, order_id, take_home, net=300000):
        self.login('treasurer')
        self.client.post(f'/asset-schemes/orders/{order_id}/income-check', data={
            'income_type': 'salary', 'verified_net_pay': net, 'verified_take_home': take_home,
            'income_check_note': 'Checked against the payslip.'})

    def decide(self, order_id, decision, note='Seen the payslip for last month.'):
        self.login('treasurer')
        return self.client.post(f'/asset-schemes/orders/{order_id}/affordability-decision',
                                data={'decision': decision, 'decision_note': note})

    def appeal(self, order_id, name='payslip.pdf', content=b'%PDF-1.4 proof'):
        self.login('member')
        return self.client.post(f'/asset-schemes/orders/{order_id}/appeal', content_type='multipart/form-data',
                                data={'appeal_note': 'My pay went up last month.',
                                      'proof': (io.BytesIO(content), name)})

    def test_nothing_is_quoted_until_the_member_is_told_they_qualify(self):
        order_id = self.make_order('sourcing_quote', stage='quote', accepted=False, affordability_decision='')
        quote = {'action': 'quote', 'quoted_supplier_cost': '400000', 'quoted_selling_price': '500000'}
        self.login('treasurer')
        self.act(order_id, **quote)
        self.assertEqual(self.order(order_id)['status'], 'sourcing_quote')
        self.decide(order_id, 'passed')                    # no verified figures yet
        self.assertFalse(self.order(order_id)['affordability_decision'])
        self.verify_income(order_id, 280000)
        self.decide(order_id, 'passed')
        self.assertEqual(self.order(order_id)['affordability_decision'], 'passed')
        self.act(order_id, **quote)
        self.assertEqual(self.order(order_id)['status'], 'awaiting_member_quote')
        self.login('member')
        page = self.client.get(f'/asset-schemes/orders/{order_id}').text
        self.assertIn('You pass the take-home check', page)
        self.assertNotIn('Recommendation:', page)

    def test_a_declined_member_appeals_with_proof_and_can_then_qualify(self):
        order_id = self.make_order('submitted', stage='secretary', affordability_decision='')
        self.verify_income(order_id, 160000)               # 160,000 less 91,667 is under half of 300,000
        self.decide(order_id, 'declined', note='')         # a reason is required
        self.assertFalse(self.order(order_id)['affordability_decision'])
        self.decide(order_id, 'declined')
        self.login('secretary')
        self.act(order_id, action='approve')
        self.assertEqual(self.order(order_id)['approval_stage'], 'secretary')
        self.appeal(order_id, name='payslip.exe')
        self.appeal(order_id, content=b'not really a pdf')
        self.assertEqual(self.order(order_id)['affordability_decision'], 'declined')
        self.appeal(order_id)
        self.assertEqual(self.order(order_id)['affordability_decision'], 'appealed')
        with app.app_context():
            files = get_db().execute('SELECT id FROM asset_appeal_files WHERE order_id=?', (order_id,)).fetchall()
        self.assertEqual(len(files), 1)
        proof = self.client.get(f'/asset-schemes/orders/{order_id}/proof/{files[0]["id"]}')
        self.assertEqual(proof.data, b'%PDF-1.4 proof')
        self.assertIn('attachment', proof.headers['Content-Disposition'])
        self.login('treasurer')
        self.assertIn(self.order(order_id)['order_number'], self.client.get('/asset-schemes/manage?view=appeal').text)
        self.verify_income(order_id, 260000)
        self.decide(order_id, 'passed')
        self.login('secretary')
        self.act(order_id, action='approve')
        self.assertEqual(self.order(order_id)['approval_stage'], 'treasurer')

    def test_declining_again_after_an_appeal_closes_the_request(self):
        order_id = self.make_order('sourcing_quote', stage='quote', accepted=False, affordability_decision='')
        self.verify_income(order_id, 160000)
        self.decide(order_id, 'declined')
        self.appeal(order_id)
        self.decide(order_id, 'declined', note='The slip shows the same take-home.')
        self.assertEqual(self.order(order_id)['status'], 'rejected')
        self.appeal(order_id)
        self.assertEqual(self.order(order_id)['status'], 'rejected')

    def test_the_check_can_use_a_confirmed_price_instead_of_the_budget(self):
        order_id = self.make_order('sourcing_quote', stage='quote', accepted=False, affordability_decision='')
        self.verify_income(order_id, 230000)          # budget repayment 91,667 leaves under half of 300,000
        self.assertIn('Dearest price that fits', self.client.get(f'/asset-schemes/orders/{order_id}').text)
        self.login('treasurer')
        self.client.post(f'/asset-schemes/orders/{order_id}/affordability-decision',
                         data={'decision': 'passed', 'assessed_price': '400000', 'decision_note': ''})
        order = self.order(order_id)
        self.assertEqual(order['affordability_decision'], 'passed')
        self.assertAlmostEqual(order['affordability_monthly'], 73333.33, places=2)
        self.assertIn('400,000.00', order['affordability_message'])
        self.act(order_id, action='quote', quoted_supplier_cost='300000', quoted_selling_price='400000')
        self.assertEqual(self.order(order_id)['status'], 'awaiting_member_quote')

    def test_a_dearer_price_needs_a_fresh_decision(self):
        order_id = self.make_order('submitted', stage='secretary', affordability_monthly=50000)
        self.login('secretary')
        self.act(order_id, action='approve')
        self.assertEqual(self.order(order_id)['approval_stage'], 'secretary')

    # -- several items on one request ---------------------------------------------------------------
    def test_several_items_on_one_request_become_one_loan_for_the_total(self):
        order_id = self.make_order('ready_for_receipt', selling_subtotal=740000, total_repayment=814000,
                                   monthly_repayment=135666.67, delivery_fee_status='paid')
        with app.app_context():
            db = get_db()
            db.execute("""INSERT INTO asset_order_items (order_id,product_id,product_name,quantity,unit_selling_price,
                expected_unit_spend) VALUES (?,?,?,2,120000,120000)""", (order_id, self.product_id, 'Standing fan'))
            db.commit()
        self.login('member')
        page = self.client.get(f'/asset-schemes/orders/{order_id}').text
        self.assertIn('All 2 items together (one loan)', page)
        self.client.post(f'/asset-schemes/orders/{order_id}/confirm-receipt')
        with app.app_context():
            loans = get_db().execute('SELECT amount,total_repayment FROM loans WHERE member_id=?',
                                     (self.member_id,)).fetchall()
        self.assertEqual([(l['amount'], l['total_repayment']) for l in loans], [(740000, 814000)])

    # -- several requests from one member -----------------------------------------------------------
    def test_a_request_the_member_passed_counts_against_their_next_one(self):
        first = self.make_order('sourcing_quote', stage='quote', accepted=False, affordability_decision='')
        second = self.make_order('sourcing_quote', stage='quote', accepted=False, affordability_decision='')
        with app.app_context():
            db = get_db()
            member = db.execute('SELECT * FROM members WHERE id=?', (self.member_id,)).fetchone()
            income = {'type': 'salary', 'net': 300000, 'take_home': 300000}
            before = asset_eligibility.affordability(db, member, 91666.67, income, second)
        self.verify_income(first, 300000)
        self.decide(first, 'passed')
        with app.app_context():
            after = asset_eligibility.affordability(get_db(), member, 91666.67, income, second)
        self.assertEqual((before['committed'], after['committed']), (0, 91666.67))
        self.assertTrue(before['passes'])
        self.assertFalse(after['passes'] and after['left'] >= before['left'])

    def test_untreated_requests_combine_into_one(self):
        kept = self.make_order('sourcing_quote', stage='quote', accepted=False, expected_spend=300000)
        other = self.make_order('sourcing_quote', stage='quote', accepted=False, expected_spend=200000)
        treated = self.make_order('submitted', stage='secretary', expected_spend=100000)
        self.login('treasurer')
        self.assertIn('2 requests to combine', self.client.get('/asset-schemes/manage').text)
        self.assertIn('requests from this member are waiting',
                      self.client.get(f'/asset-schemes/orders/{kept}').text)
        self.client.post(f'/asset-schemes/orders/{kept}/combine')
        one, gone = self.order(kept), self.order(other)
        self.assertEqual((one['expected_spend'], one['total_repayment']), (500000, 550000))
        self.assertFalse(one['affordability_decision'])          # must be decided again for the total
        self.assertEqual((gone['status'], gone['quote_status'], gone['total_repayment']), ('cancelled', 'combined', 0))
        self.assertEqual(self.order(treated)['status'], 'submitted')
        with app.app_context():
            items = get_db().execute('SELECT COUNT(*) FROM asset_order_items WHERE order_id=?', (kept,)).fetchone()[0]
        self.assertEqual(items, 2)

    # -- finding requests ---------------------------------------------------------------------------
    def test_the_request_list_filters_by_status_campaign_and_search(self):
        import re
        waiting = self.make_order('sourcing_quote', stage='quote', accepted=False)
        approval = self.make_order('submitted', stage='treasurer')
        dead = self.make_order('cancelled', stage='closed', accepted=False)
        number = {k: self.order(k)['order_number'] for k in (waiting, approval, dead)}
        self.login('treasurer')

        def listed(query):
            page = self.client.get(f'/asset-schemes/manage?campaign={self.campaign_id}{query}').text
            return {k for k, n in number.items() if n in page}, page

        shown, page = listed('')                                         # active is the default
        self.assertEqual(shown, {waiting, approval})
        self.assertIn('With Treasurer', page)
        self.assertLess(page.index('id="requests"'), page.index('id="campaigns"'))   # the list comes first
        self.assertRegex(page, r'Cancelled\s*<span class="badge bg-light text-dark">1</span>')
        self.assertEqual(listed('&view=cancelled')[0], {dead})
        self.assertEqual(listed('&view=quote')[0], {waiting})
        self.assertEqual(listed('&view=all')[0], {waiting, approval, dead})
        self.assertEqual(listed('&view=all&q=' + number[dead])[0], {dead})
        self.assertEqual(listed('&view=nonsense')[0], {waiting, approval})

    # -- quotes expire ------------------------------------------------------------------------------
    def test_an_expired_quote_cannot_be_accepted_but_a_revision_can_be_asked_for(self):
        order_id = self.make_order('awaiting_member_quote', stage='quote', accepted=False,
                                   quote_valid_until=datetime.now() - timedelta(days=1))
        self.login('member')
        page = self.client.get(f'/asset-schemes/orders/{order_id}').text
        self.assertIn('This quote has expired', page)
        self.assertNotIn('Accept and submit for approval', page)
        self.client.post(f'/asset-schemes/orders/{order_id}/accept-quote', data={'accept_quote': '1'})
        self.assertEqual(self.order(order_id)['status'], 'awaiting_member_quote')
        self.client.post(f'/asset-schemes/orders/{order_id}/request-revision', data={'reason': 'Please refresh the price'})
        self.assertEqual(self.order(order_id)['status'], 'sourcing_quote')

    def test_a_current_quote_shows_its_expiry_and_the_cost(self):
        order_id = self.make_order('awaiting_member_quote', stage='quote', accepted=False,
                                   quote_valid_until=datetime.now() + timedelta(days=5))
        self.login('member')
        page = self.client.get(f'/asset-schemes/orders/{order_id}').text
        self.assertIn('Quote valid until', page)
        self.assertIn('Cost to you:', page)
        self.assertIn('10% of the price', page)
        self.assertNotIn('yearly rate', page)
        self.assertIn('Accept and submit for approval', page)

    def test_missing_brand_or_model_is_never_shown_as_none(self):
        order_id = self.make_order('sourcing_quote', stage='quote', accepted=False)
        with app.app_context():
            db = get_db()
            db.execute("UPDATE asset_order_items SET model=NULL, agreed_model='None' WHERE order_id=?", (order_id,))
            db.commit()
        self.login('member')
        page = self.client.get(f'/asset-schemes/orders/{order_id}').text
        self.assertNotIn(' None<', page)

    def test_invoice_pdf_carries_the_schedule(self):
        order_id = self.make_order('submitted', stage='secretary')
        self.login('member')
        result = self.client.get(f'/asset-schemes/orders/{order_id}/invoice.pdf')
        self.assertEqual((result.status_code, result.mimetype), (200, 'application/pdf'))
        self.assertGreater(len(result.data), 2000)

    # -- web and mobile apply by the same rules -------------------------------------------------------
    def test_apply_needs_a_signature_and_a_sensible_budget_on_the_web_too(self):
        self.login('member')
        form = {f'qty_{self.product_id}': '1', 'repayment_method': 'salary_deduction', 'terms_accepted': '1'}
        url = f'/asset-schemes/apply/{self.campaign_id}'
        def count():
            with app.app_context():
                return get_db().execute('SELECT COUNT(*) FROM asset_orders WHERE member_id=?', (self.member_id,)).fetchone()[0]
        before = count()
        self.client.post(url, data={**form, f'budget_{self.product_id}': '500000', 'signature_name': ''})
        self.client.post(url, data={**form, f'budget_{self.product_id}': '500', 'signature_name': 'Asset Member'})
        self.assertEqual(count(), before)
        self.client.post(url, data={**form, f'budget_{self.product_id}': '500000', 'signature_name': 'Asset Member'})
        self.assertEqual(count(), before + 1)

    # -- housekeeping ---------------------------------------------------------------------------------
    def test_the_newsletter_task_ignores_a_token_in_the_address(self):
        with patch.dict(os.environ, {'TASK_RUNNER_TOKEN': 'secret-task-token'}):
            self.client.get('/logout')
            self.assertEqual(self.client.post('/tasks/asset-schemes/newsletters?token=secret-task-token').status_code, 403)
            self.assertEqual(self.client.post('/tasks/asset-schemes/newsletters',
                                              headers={'X-Task-Token': 'secret-task-token'}).status_code, 200)

    # -- requests are numbered safely and submitted once --------------------------------------------
    def test_requests_get_distinct_numbers_and_a_double_click_makes_one(self):
        self.login('member')
        form = {f'qty_{self.product_id}': '1', f'budget_{self.product_id}': '500000', 'repayment_method': 'salary_deduction',
                'terms_accepted': '1', 'signature_name': 'Asset Member'}
        url = f'/asset-schemes/apply/{self.campaign_id}'
        self.client.post(url, data={**form, 'submission_token': f'tok-{self.tag}-1'})
        self.client.post(url, data={**form, 'submission_token': f'tok-{self.tag}-1'})      # same token: a double click
        self.client.post(url, data={**form, 'submission_token': f'tok-{self.tag}-2'})
        with app.app_context():
            numbers = [r['order_number'] for r in get_db().execute(
                'SELECT order_number FROM asset_orders WHERE member_id=? ORDER BY id', (self.member_id,)).fetchall()]
        self.assertEqual(len(numbers), 2)
        self.assertEqual(len(set(numbers)), 2)
        for number in numbers:
            self.assertRegex(number, r'^AS/\d{8}/\d{5}$')


if __name__ == '__main__':
    unittest.main()
