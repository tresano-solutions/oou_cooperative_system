"""A dividend cannot be declared twice for the same period. Run separately: isolated database."""
import os
import tempfile
import unittest

_directory = tempfile.TemporaryDirectory(prefix='dividends-', dir=os.path.abspath('outputs'))
os.environ['SQLITE_DB_PATH'] = os.path.join(_directory.name, 'test.db')
os.environ.pop('DATABASE_URL', None)
os.environ['SECRET_KEY'] = 'dividend-test-key'
os.environ['ADMIN_PASSWORD'] = 'TestAdmin123'
os.environ['FLASK_DEBUG'] = '1'

from app import app
from database import get_db
from dividends import declare_dividends, overlapping_declaration


class DividendDeclarationTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()
        self.client.post('/login', data={'username': 'admin', 'password': 'TestAdmin123'})
        with app.app_context():
            db = get_db()
            db.execute('DELETE FROM dividend_allocations')
            db.execute('DELETE FROM dividend_declarations')
            db.execute("DELETE FROM revenue WHERE revenue_number LIKE 'DIV-T%'")
            for n, day in enumerate(('2031-02-10', '2031-08-10', '2032-02-10'), 1):
                db.execute("INSERT INTO revenue (revenue_number, category, source, amount, date) "
                           "VALUES (?, 'Other', 'Other', 1000, ?)", (f'DIV-T{n}', day))
            db.commit()

    def count(self):
        with app.app_context():
            return get_db().execute('SELECT COUNT(*) FROM dividend_declarations').fetchone()[0]

    def declare(self, start, end):
        return self.client.post('/accounting/dividends/declare', follow_redirects=True,
                                data={'from_date': start, 'to_date': end})

    def test_the_same_period_cannot_be_declared_twice(self):
        self.declare('2031-01-01', '2031-06-30')
        self.assertEqual(self.count(), 1)
        response = self.declare('2031-01-01', '2031-06-30')
        self.assertEqual(self.count(), 1)
        self.assertIn('would pay members twice', response.get_data(as_text=True))

    def test_an_overlapping_period_is_refused_too(self):
        self.declare('2031-01-01', '2031-06-30')
        self.declare('2031-06-30', '2031-12-31')
        self.declare('2030-12-01', '2031-01-01')
        self.assertEqual(self.count(), 1)

    def test_the_next_period_can_be_declared(self):
        self.declare('2031-01-01', '2031-06-30')
        self.declare('2031-07-01', '2031-12-31')
        self.assertEqual(self.count(), 2)

    def test_preview_warns_and_offers_no_declare_button(self):
        self.declare('2031-01-01', '2031-06-30')
        page = self.client.get('/accounting/dividends?preview=1&from_date=2031-03-01&to_date=2031-09-30'
                               ).get_data(as_text=True)
        self.assertIn('already declared', page)
        self.assertNotIn('Declare &amp; credit members', page)
        clear = self.client.get('/accounting/dividends?preview=1&from_date=2031-07-01&to_date=2031-12-31'
                                ).get_data(as_text=True)
        self.assertNotIn('already declared', clear)
        self.assertIn('Declare &amp; credit members', clear)

    def test_a_cancelled_declaration_does_not_block(self):
        self.declare('2031-01-01', '2031-06-30')
        with app.app_context():
            db = get_db()
            db.execute("UPDATE dividend_declarations SET status = 'cancelled'")
            db.commit()
            self.assertIsNone(overlapping_declaration(db, '2031-01-01', '2031-06-30'))

    def test_a_backwards_period_is_refused(self):
        self.declare('2031-06-30', '2031-01-01')
        self.assertEqual(self.count(), 0)


if __name__ == '__main__':
    unittest.main()
