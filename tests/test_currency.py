"""One currency per cooperative. Run separately: isolated database."""
import os
import re
import tempfile
import unittest
from pathlib import Path

_directory = tempfile.TemporaryDirectory(prefix='currency-', dir=os.path.abspath('outputs'))
os.environ['SQLITE_DB_PATH'] = os.path.join(_directory.name, 'test.db')
os.environ.pop('DATABASE_URL', None)
os.environ['SECRET_KEY'] = 'currency-test-key'
os.environ['ADMIN_PASSWORD'] = 'TestAdmin123'
os.environ['FLASK_DEBUG'] = '1'

import money
import report_export
from app import app
from database import get_db, init_db
from payments import FlutterwaveGateway, PaystackGateway

# Pages that bill on the vendor's behalf stay in Naira.
VENDOR_TEMPLATES = ('templates/hq/', 'templates/affiliates/', 'templates/index.html')


class CurrencyTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()
        self.client.post('/login', data={'username': 'admin', 'password': 'TestAdmin123'})
        self._clear_money()
        self._set('NGN')

    def tearDown(self):
        self._clear_money()
        self._set('NGN')

    def _set(self, code):
        with app.app_context():
            db = get_db()
            db.execute("UPDATE settings SET value = ? WHERE key = 'currency'", (code,))
            db.commit()

    def _setting(self):
        with app.app_context():
            return get_db().execute("SELECT value FROM settings WHERE key = 'currency'").fetchone()[0]

    def _clear_money(self):
        with app.app_context():
            db = get_db()
            db.execute('DELETE FROM expenses')
            db.commit()

    def _record_money(self):
        with app.app_context():
            db = get_db()
            db.execute("INSERT INTO expenses (expense_number, category, amount, date) VALUES ('CUR-1','Other',10,'2026-01-01')")
            db.commit()

    def _save(self, code):
        return self.client.post('/settings/update', data={'currency': code}, follow_redirects=True)

    def test_naira_is_unchanged(self):
        with app.app_context():
            self.assertEqual(money.money(1234.5), '₦1,234.50')
            self.assertEqual(money.money_code(1234.5), 'NGN 1,234.50')

    def test_other_currency_labels(self):
        self._set('GHS')
        with app.app_context():
            self.assertEqual(money.money(1234.5), 'GH₵1,234.50')
            self.assertEqual(money.money_code(None), 'GHS 0.00')

    def test_unknown_code_falls_back_to_naira(self):
        self._set('ZZZ')
        with app.app_context():
            self.assertEqual(money.cur_code(), 'NGN')

    def test_pages_show_the_cooperative_currency(self):
        self._set('KES')
        for url in ('/dashboard', '/loans', '/savings', '/members', '/accounting/journal',
                    '/accounting/journal/new', '/accounting/vouchers/new', '/reports', '/help/'):
            response = self.client.get(url, follow_redirects=True)
            self.assertEqual(response.status_code, 200, url)
            page = response.get_data(as_text=True)
            self.assertNotIn('₦', page.replace("||'₦'", '').replace('[₦$£€', ''), url)
            self.assertNotIn('&#8358;', page, url)
        self.assertIn('content="KSh "', self.client.get('/dashboard', follow_redirects=True).get_data(as_text=True))

    def test_currency_can_be_chosen_before_any_money(self):
        self._save('GHS')
        self.assertEqual(self._setting(), 'GHS')

    def test_unsupported_currency_is_refused(self):
        self._save('XXX')
        self.assertEqual(self._setting(), 'NGN')

    def test_currency_is_fixed_once_money_is_recorded(self):
        self._record_money()
        response = self._save('GHS')
        self.assertEqual(self._setting(), 'NGN')
        self.assertIn('cannot be changed', response.get_data(as_text=True))
        self.assertIn('name="currency" disabled', self.client.get('/settings').get_data(as_text=True))

    def test_old_unused_choice_is_reset_for_books_already_in_naira(self):
        self._record_money()
        with app.app_context():
            db = get_db()
            db.execute("DELETE FROM settings WHERE key = 'currency_adopted'")
            db.execute("UPDATE settings SET value = 'USD' WHERE key = 'currency'")
            db.commit()
        init_db()
        self.assertEqual(self._setting(), 'NGN')

    def test_pdf_uses_the_iso_code(self):
        self._set('GHS')
        with app.app_context():
            self.assertEqual(report_export._fmt(5.0), 'GHS 5.00')

    def test_mobile_tenant_reports_the_currency(self):
        self._set('UGX')
        self.assertEqual(self.client.get('/api/mobile/v1/tenant').get_json()['currency'], 'UGX')

    def test_card_gateways_refuse_a_non_naira_cooperative(self):
        self._set('GHS')
        with app.app_context():
            for gateway in (PaystackGateway(), FlutterwaveGateway()):
                with self.assertRaisesRegex(RuntimeError, 'Naira'):
                    gateway.initialize('a@example.test', 10, 'ref', 'https://example.test')
            with self.assertRaisesRegex(RuntimeError, 'Naira'):
                PaystackGateway().charge_authorization('a@example.test', 10, 'ref', 'AUTH')

    def test_no_template_hard_codes_naira(self):
        offenders = []
        for path in Path('templates').rglob('*.html'):
            name = path.as_posix()
            if name.startswith(VENDOR_TEMPLATES) or name == 'templates/admin/settings.html':
                continue
            if re.search(r'₦|&#8358;|\bNGN\b|\\u20[aA]6', path.read_text(encoding='utf-8')):
                offenders.append(name)
        self.assertEqual(offenders, [])


if __name__ == '__main__':
    unittest.main()
