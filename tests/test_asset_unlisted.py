"""Asking for an item that is not in the campaign list, and asset categories. Run separately: isolated database."""
import os
import re
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta

_directory = tempfile.TemporaryDirectory(prefix='asset-unlisted-', dir=os.path.abspath('outputs'))
os.environ['SQLITE_DB_PATH'] = os.path.join(_directory.name, 'test.db')
os.environ.pop('DATABASE_URL', None)
os.environ['SECRET_KEY'] = 'asset-unlisted-test-key'
os.environ['ADMIN_PASSWORD'] = 'TestAdmin123'
os.environ['FLASK_DEBUG'] = '1'

from werkzeug.security import generate_password_hash

from app import app
import asset_categories
from database import get_db, last_insert_id

PASSWORD = 'AssetUnlisted123!'


class UnlistedItemTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()
        self.tag = uuid.uuid4().hex[:8]
        with app.app_context():
            db = get_db()
            self.member_email = f'member-{self.tag}@example.test'
            self.treasurer = f'treasurer-{self.tag}@example.test'
            for username, email, role in ((self.member_email, self.member_email, 'member'),
                                          (self.treasurer, self.treasurer, 'treasurer')):
                db.execute("INSERT INTO users (username,email,password_hash,role,is_active) VALUES (?,?,?,?,1)",
                           (username, email, generate_password_hash(PASSWORD), role))
            db.execute("""INSERT INTO members (member_number,first_name,last_name,email,status,annual_salary,total_savings)
                VALUES (?,?,?,?,'active',3600000,500000)""", (f'UN-{self.tag}', 'Una', 'Member', self.member_email))
            self.member_id = last_insert_id(db)
            db.execute("INSERT INTO asset_campaigns (name,status,tenure_months,annual_interest_rate,closes_at,repayment_methods) "
                       "VALUES (?, 'open', 6, 20, ?, 'salary_deduction,cash')",
                       (f'Campaign {self.tag}', datetime.now() + timedelta(days=30)))
            self.campaign_id = last_insert_id(db)
            db.execute("INSERT INTO asset_products (campaign_id,name,category,brand,size_spec,selling_price,estimated_price_min,estimated_price_max) "
                       "VALUES (?, 'Smart TV','Television','Any','55 inch',0,300000,600000)", (self.campaign_id,))
            self.product_id = last_insert_id(db)
            db.commit()

    def login(self, who):
        self.client.get('/logout')
        if who == 'admin':
            self.client.post('/login', data={'username': 'admin', 'password': 'TestAdmin123'})
        else:
            self.client.post('/login', data={'username': self.member_email if who == 'member' else self.treasurer,
                                             'password': PASSWORD})

    def apply(self, **extra):
        form = {'repayment_method': 'salary_deduction', 'terms_accepted': '1', 'signature_name': 'Una Member',
                'take_home_pay': '400000', 'net_monthly_pay': '420000', 'income_type': 'salary',
                'submission_token': uuid.uuid4().hex}
        form.update(extra)
        self.login('member')
        return self.client.post(f'/asset-schemes/apply/{self.campaign_id}', data=form)

    def orders(self):
        with app.app_context():
            return [dict(r) for r in get_db().execute('SELECT * FROM asset_orders WHERE member_id=? ORDER BY id',
                                                      (self.member_id,)).fetchall()]

    def items(self, order_id):
        with app.app_context():
            return [dict(r) for r in get_db().execute('SELECT * FROM asset_order_items WHERE order_id=? ORDER BY id',
                                                      (order_id,)).fetchall()]

    UNLISTED = {'unlisted_name': 'Industrial sewing machine', 'unlisted_category': 'Other',
                'unlisted_category_other': 'Sewing', 'unlisted_quantity': '2', 'unlisted_expected_spend': '150000',
                'unlisted_brand': 'Singer', 'unlisted_notes': 'Heavy duty'}

    def test_the_catalogue_offers_the_request_form_with_the_cooperative_minimum(self):
        self.login('member')
        page = self.client.get('/asset-schemes').get_data(as_text=True)
        self.assertIn('Item not listed? Request it', page)
        self.assertIn('name="unlisted_name"', page)
        self.assertRegex(page, r'name="unlisted_expected_spend" type="number" min="1000"')

    def test_an_unlisted_item_alone_becomes_a_request_for_the_officers_to_quote(self):
        response = self.apply(**self.UNLISTED)
        self.assertEqual(response.status_code, 302)
        orders = self.orders()
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]['status'], 'sourcing_quote')
        self.assertEqual(orders[0]['expected_spend'], 300000)
        item, = self.items(orders[0]['id'])
        self.assertEqual((item['product_name'], item['category'], item['unlisted'], item['quantity']),
                         ('Industrial sewing machine', 'Sewing', 1, 2))
        self.assertEqual((item['requested_brand'], item['requested_notes']), ('Singer', 'Heavy duty'))
        # the member's own item never shows up as a catalogue choice, for them or anyone else
        page = self.client.get('/asset-schemes').get_data(as_text=True)
        self.assertNotIn('qty_%d' % self.items(orders[0]['id'])[0]['product_id'], page)

    def test_it_joins_listed_items_in_one_request_and_one_loan_total(self):
        self.apply(**{f'qty_{self.product_id}': '1', f'budget_{self.product_id}': '500000'}, **self.UNLISTED)
        orders = self.orders()
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]['expected_spend'], 800000)
        self.assertEqual(sorted(i['unlisted'] for i in self.items(orders[0]['id'])), [0, 1])
        self.assertEqual(orders[0]['total_repayment'], 880000)

    def test_it_obeys_the_cooperative_minimum_spend_and_quantity_limits(self):
        self.apply(**{**self.UNLISTED, 'unlisted_expected_spend': '500'})
        self.apply(**{**self.UNLISTED, 'unlisted_quantity': '99'})
        self.apply(**{**self.UNLISTED, 'unlisted_name': 'ab'})
        self.assertEqual(self.orders(), [])
        with app.app_context():
            db = get_db()
            db.execute("UPDATE settings SET value='200000' WHERE key='asset_min_budget'")
            db.commit()
        try:
            self.apply(**self.UNLISTED)           # 150,000 is now below the cooperative's own minimum
            self.assertEqual(self.orders(), [])
        finally:
            with app.app_context():
                db = get_db()
                db.execute("UPDATE settings SET value='1000' WHERE key='asset_min_budget'")
                db.commit()

    def test_an_empty_unlisted_section_changes_nothing(self):
        self.apply(**{f'qty_{self.product_id}': '1', f'budget_{self.product_id}': '500000',
                      'unlisted_name': '', 'unlisted_quantity': '0', 'unlisted_expected_spend': ''})
        order, = self.orders()
        self.assertEqual([i['unlisted'] for i in self.items(order['id'])], [0])

    def test_officers_can_see_it_is_not_a_catalogue_item_and_price_it(self):
        self.apply(**self.UNLISTED)
        order, = self.orders()
        self.login('treasurer')
        page = self.client.get(f'/asset-schemes/orders/{order["id"]}').get_data(as_text=True)
        self.assertIn('Not in catalogue', page)
        self.assertIn('Industrial sewing machine', page)
        self.assertIn('Sewing', page)
        self.assertIn(f'item_unit_price_{self.items(order["id"])[0]["id"]}', page)     # the same quote form as listed items
        queue = self.client.get('/asset-schemes/manage').get_data(as_text=True)
        self.assertIn('Not in catalogue', queue)

    def test_the_mobile_app_can_request_an_unlisted_item_by_the_same_rules(self):
        login = self.client.post('/api/mobile/login', json={'username': self.member_email, 'password': PASSWORD})
        headers = {'Authorization': 'Bearer ' + login.get_json()['token']}
        body = {'campaign_id': self.campaign_id, 'items': [], 'repayment_method': 'salary_deduction',
                'signature_name': 'Una Member', 'terms_accepted': True,
                'unlisted_item': {'name': 'Water dispenser', 'category': 'Other', 'category_other': 'Kitchen',
                                  'quantity': 1, 'expected_spend': 500}}
        rejected = self.client.post('/api/mobile/v1/assets/apply', json=body, headers=headers)
        self.assertEqual((rejected.status_code, rejected.get_json()['code']), (400, 'invalid_items'))
        body['unlisted_item']['expected_spend'] = 90000
        accepted = self.client.post('/api/mobile/v1/assets/apply', json=body, headers=headers)
        self.assertEqual(accepted.status_code, 201, accepted.get_data(as_text=True))
        order, = self.orders()
        item, = self.items(order['id'])
        self.assertEqual((item['unlisted'], item['category'], order['expected_spend']), (1, 'Kitchen', 90000))
        listing = self.client.get('/api/mobile/v1/assets', headers=headers).get_json()
        self.assertTrue(listing['orders'][0]['items'][0]['unlisted'])
        self.assertNotIn('Water dispenser', [p['name'] for p in listing['products']])

    def test_it_is_shown_in_the_cooperatives_own_currency(self):
        with app.app_context():
            db = get_db()
            db.execute("INSERT INTO settings (key,value) VALUES ('currency','GHS') ON CONFLICT(key) DO UPDATE SET value='GHS'")
            db.commit()
        try:
            self.login('member')
            page = self.client.get('/asset-schemes').get_data(as_text=True)
            block = page.split('Item not listed?')[1].split('combined-total')[0]
            self.assertIn('GH', block)
            self.assertNotIn('₦', block)
        finally:
            with app.app_context():
                db = get_db()
                db.execute("DELETE FROM settings WHERE key='currency'")
                db.commit()


class CategoryTests(UnlistedItemTests):
    """A category an admin has just created must be offered wherever categories are chosen or filtered."""
    @property
    def CAT(self):                       # one category per test: the database is shared by the whole class
        return f'Standing Fan {self.tag}'

    @property
    def LIBRARY(self):
        return {'category': self.CAT, 'name': 'Pedestal fan', 'brand': 'Binatone', 'size_spec': '18 inch',
                'estimated_price_min': '30000', 'estimated_price_max': '60000', 'is_active': '1'}

    def create(self, **over):
        self.login('admin')
        return self.client.post('/asset-schemes/library', data={**self.LIBRARY, **over}, follow_redirects=True)

    def datalist(self):
        html = self.client.get('/asset-schemes/manage').get_data(as_text=True)
        return re.findall(r'<option value="([^"]*)">', re.search(
            r'<datalist id="applianceCategories">(.*?)</datalist>', html, re.S).group(1))

    def test_a_new_category_is_offered_everywhere_it_is_chosen(self):
        self.login('admin')
        self.assertNotIn(self.CAT, self.datalist())
        self.create()
        names = self.datalist()
        self.assertEqual(names.count(self.CAT), 1)
        manage = self.client.get('/asset-schemes/manage').get_data(as_text=True)
        self.assertIn('<option value="%s">%s</option>' % (self.CAT, self.CAT) + '', manage)    # the type filter on the library picker
        self.login('member')
        catalogue = self.client.get('/asset-schemes').get_data(as_text=True)
        self.assertIn('<option value="%s">%s</option>' % (self.CAT, self.CAT) + '', catalogue)  # where a member names an unlisted item

    def test_each_category_is_listed_once_whatever_its_capitals_or_spacing(self):
        self.create()
        self.create(category=f'  {self.CAT.lower().replace(" ", "   ")} ', name='Ceiling fan', brand='Orl')
        with app.app_context():
            cats = [r['category'] for r in get_db().execute(
                "SELECT category FROM asset_catalogue WHERE LOWER(category) LIKE ?", (f'%{self.tag}',)).fetchall()]
        self.assertEqual(set(cats), {self.CAT})
        self.assertEqual(self.datalist().count(self.CAT), 1)
        self.assertEqual([n for n in self.datalist() if n.lower() == 'television'], ['Television'])

    def test_a_switched_off_category_is_not_offered_to_members(self):
        self.create(is_active='')
        self.assertIn(self.CAT, self.datalist())          # the admin still sees it
        self.login('member')
        self.assertNotIn('<option value="%s">' % self.CAT + '', self.client.get('/asset-schemes').get_data(as_text=True))

    def test_renaming_a_library_category_updates_the_choices(self):
        self.create()
        with app.app_context():
            item = get_db().execute("SELECT id FROM asset_catalogue WHERE category=?", (self.CAT,)).fetchone()
        self.login('admin')
        self.client.post(f'/asset-schemes/library/{item["id"]}', data={**self.LIBRARY, 'category': f'Fans {self.tag}'})
        names = self.datalist()
        self.assertIn(f'Fans {self.tag}', names)
        self.assertNotIn(self.CAT, names)

    def test_a_category_a_member_typed_does_not_become_a_library_category(self):
        self.apply(**self.UNLISTED)
        self.login('admin')
        self.assertNotIn('Sewing', self.datalist())
        with app.app_context():
            self.assertNotIn('Sewing', asset_categories.all_categories(get_db()))


# The inherited member tests would run twice; keep them in the first class only.
for _name in [n for n in dir(UnlistedItemTests) if n.startswith('test_')]:
    setattr(CategoryTests, _name, None)

if __name__ == '__main__':
    unittest.main()
