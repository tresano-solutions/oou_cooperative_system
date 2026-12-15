"""Each cooperative's own savings and loan limits. Run separately: isolated database."""
import os
import tempfile
import unittest
import uuid
from datetime import datetime

_directory = tempfile.TemporaryDirectory(prefix='rules-', dir=os.path.abspath('outputs'))
os.environ['SQLITE_DB_PATH'] = os.path.join(_directory.name, 'test.db')
os.environ.pop('DATABASE_URL', None)
os.environ['SECRET_KEY'] = 'coop-rules-test-key'
os.environ['ADMIN_PASSWORD'] = 'TestAdmin123'
os.environ['FLASK_DEBUG'] = '1'

from werkzeug.security import generate_password_hash

import coop_rules
from app import app
from database import get_db, last_insert_id

PASSWORD = 'CoopRules123!'


class CoopRuleTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()
        with app.app_context():
            db = get_db()
            self.before = {r['key']: r['value'] for r in db.execute('SELECT key, value FROM settings')}
        self.client.post('/login', data={'username': 'admin', 'password': 'TestAdmin123'})

    def tearDown(self):
        with app.app_context():
            db = get_db()
            for key in coop_rules.RULES:
                if key in self.before:
                    db.execute('UPDATE settings SET value = ? WHERE key = ?', (self.before[key], key))
            db.commit()

    def save(self, **values):
        return self.client.post('/settings/update', data=values, follow_redirects=True)

    def rules(self):
        with app.app_context():
            return coop_rules.rules()

    def page(self, url):
        response = self.client.get(url, follow_redirects=True)
        self.assertEqual(response.status_code, 200, url)
        return response.get_data(as_text=True)

    def member(self):
        """A member with a login, signed in."""
        tag = uuid.uuid4().hex[:8]
        with app.app_context():
            db = get_db()
            email = f'rules-{tag}@example.test'
            db.execute("INSERT INTO users (username,email,password_hash,role,is_active) VALUES (?,?,?,'member',1)",
                       (email, email, generate_password_hash(PASSWORD)))
            db.execute("""INSERT INTO members (member_number,first_name,last_name,email,status,date_joined,monthly_savings)
                VALUES (?,'Rule','Member',?,'active','2020-01-01',900)""", (f'RU-{tag}', email))
            member_id = last_insert_id(db)
            db.commit()
        self.client.get('/logout')
        self.client.post('/login', data={'username': email, 'password': PASSWORD})
        return member_id

    def test_defaults_are_what_the_system_always_used(self):
        current = self.rules()
        self.assertEqual((current.min_savings, current.min_savings_for_loan, current.min_membership_months,
                          current.late_fee_percent, current.savings_due_day, current.share_unit_price),
                         (5000, 50000, 6, 10, 10, 100))

    def test_the_cooperative_sets_its_own(self):
        self.save(min_savings='200', min_savings_for_loan='1500', min_membership_months='0',
                  late_fee_percent='2.5', savings_due_day='25')
        current = self.rules()
        self.assertEqual((current.min_savings, current.min_savings_for_loan, current.min_membership_months,
                          current.late_fee_percent, current.due_day_text), (200, 1500, 0, 2.5, '25th'))

    def test_late_fee_follows_the_rules(self):
        self.save(late_fee_percent='5', savings_due_day='20')
        with app.app_context():
            self.assertEqual(coop_rules.late_fee(1000, datetime(2026, 1, 20)), 0)
            self.assertEqual(coop_rules.late_fee(1000, datetime(2026, 1, 21)), 50)

    def test_nonsense_is_refused(self):
        response = self.save(min_savings='-5')
        self.assertIn('at least 0', response.get_data(as_text=True))
        self.assertEqual(self.rules().min_savings, 5000)

    def test_staff_pages_quote_the_configured_minimum(self):
        self.save(min_savings='750')
        self.assertIn('min="750"', self.page('/members'))
        self.assertIn('750', self.page('/members/add'))

    def test_surplus_split_is_one_set_of_figures(self):
        self.save(dividend_rate='40', surplus_reserve_pct='35', surplus_honorarium_pct='5', surplus_other_pct='12.5')
        report = self.page('/reports/financial')
        dividends = self.page('/accounting/dividends')
        for name, value in (('dividend_pct', '40'), ('reserve_pct', '35'),
                            ('honorarium_pct', '5'), ('other_pct', '12.5')):
            self.assertIn(f'name="{name}" value="{value}"', dividends)
        with app.app_context():
            self.assertEqual(coop_rules.surplus_shares(),
                             {'dividend_pct': 40, 'reserve_pct': 35, 'honorarium_pct': 5, 'other_pct': 12.5})
        self.assertNotIn('Statutory reserve (30%)', report)

    def test_a_split_over_one_hundred_per_cent_is_refused(self):
        response = self.save(dividend_rate='80', surplus_reserve_pct='30')
        self.assertIn('cannot exceed 100%', response.get_data(as_text=True))
        self.assertEqual(self.rules().dividend_rate, 50)
        page = self.page('/accounting/dividends?preview=1&dividend_pct=90')
        self.assertIn('cannot exceed 100%', page)

    def test_report_and_declaration_agree(self):
        with app.app_context():
            db = get_db()
            db.execute("INSERT INTO revenue (revenue_number, category, source, amount, date) VALUES ('RULE-1','Other','Other',1000,?)",
                       (datetime.now().strftime('%Y-%m-%d'),))
            db.commit()
        try:
            self.save(surplus_reserve_pct='20')
            report = self.page('/reports/financial')
            preview = self.page('/accounting/dividends?preview=1')
            self.assertIn('Statutory reserve (20%)', report)
            for page in (report, preview):
                self.assertIn('₦200.00', page)
        finally:
            with app.app_context():
                db = get_db()
                db.execute("DELETE FROM revenue WHERE revenue_number = 'RULE-1'")
                db.commit()

    def test_every_page_that_quotes_a_rule_renders(self):
        self.save(share_unit_price='25', asset_min_budget='40')
        for url in ('/settings', '/members', '/savings/salary-upload', '/loans/apply'):
            self.page(url)
        member_id = self.member()
        for url in ('/support', '/my-savings', '/apply-loan-member', '/loan-calculator', '/asset-schemes', '/help/'):
            self.page(url)
        self.client.get('/logout')
        self.client.post('/login', data={'username': 'admin', 'password': 'TestAdmin123'})
        for url in (f'/members/{member_id}', f'/members/edit/{member_id}'):
            self.page(url)

    def test_member_may_save_at_the_cooperative_minimum(self):
        self.save(min_savings='800')
        member_id = self.member()
        page = self.page('/change-savings-request')
        self.assertIn('val >= 800', page)
        self.assertNotIn('5,000', page)
        for amount, accepted in (('799', False), ('850', True)):
            self.client.post('/change-savings-request', data={'new_amount': amount, 'reason': 'x'})
            with app.app_context():
                found = get_db().execute('SELECT COUNT(*) FROM savings_change_requests WHERE member_id = ?',
                                         (member_id,)).fetchone()[0]
            self.assertEqual(bool(found), accepted, amount)

    def test_member_pages_and_help_quote_the_loan_rules(self):
        self.save(min_savings_for_loan='1500', min_membership_months='3', loan_multiplier='3')
        self.member()
        for url in ('/loan-calculator', '/help/article/apply-loan'):
            page = self.page(url)
            self.assertIn('1,500', page, url)
            self.assertNotIn('50,000', page, url)
            self.assertNotIn('[[', page, url)


if __name__ == '__main__':
    unittest.main()
