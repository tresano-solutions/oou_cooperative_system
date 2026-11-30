"""Help desk: an officer makes requests for a member who cannot. Run separately: isolated database."""
import os
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta

_directory = tempfile.TemporaryDirectory(prefix='assisted-', dir=os.path.abspath('outputs'))
os.environ['SQLITE_DB_PATH'] = os.path.join(_directory.name, 'test.db')
os.environ.pop('DATABASE_URL', None)
os.environ['SECRET_KEY'] = 'assisted-test-key'
os.environ['ADMIN_PASSWORD'] = 'TestAdmin123'
os.environ['FLASK_DEBUG'] = '1'

from werkzeug.security import generate_password_hash

from app import app
from database import get_db, last_insert_id

PASSWORD = 'Desk-Officer-123!'


def make_user(db, role, tag):
    name = f'{role}-{tag}'
    db.execute("""INSERT INTO users (username, password_hash, role, full_name, email, is_active, must_change_password)
                  VALUES (?,?,?,?,?,1,0)""", (name, generate_password_hash(PASSWORD), role, name, f'{name}@example.test'))
    return name


class Base(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.tag = uuid.uuid4().hex[:8]
        with app.app_context():
            db = get_db()
            self.officer = make_user(db, 'member_services', self.tag)
            self.treasurer = make_user(db, 'treasurer', self.tag)
            self.secretary = make_user(db, 'secretary', self.tag)
            db.execute("""INSERT INTO members (member_number, first_name, last_name, email, phone, status, monthly_savings)
                          VALUES (?,?,?,?,?, 'active', 5000)""",
                       (f'AS-{self.tag}', 'Mama', f'Okafor{self.tag}', f'mama-{self.tag}@example.test', '08031112222'))
            self.member_id = last_insert_id(db)
            db.commit()

    def sign_in(self, username):
        client = app.test_client()
        client.post('/login', data={'username': username, 'password': PASSWORD})
        return client

    def start(self, client, agree=True):
        data = {'method': 'In person'}
        if agree:
            data['member_agrees'] = '1'
        return client.post(f'/help-desk/start/{self.member_id}', data=data)


class Access(Base):
    def test_the_desk_officer_can_use_the_desk_but_not_the_books(self):
        c = self.sign_in(self.officer)
        self.assertEqual(c.get('/help-desk').status_code, 200)
        for path in ('/members', '/loans', '/savings', '/reports', '/members/portal-access'):
            self.assertNotEqual(c.get(path).status_code, 200, path)

    def test_the_dashboard_sends_the_officer_to_the_desk(self):
        r = self.sign_in(self.officer).get('/dashboard')
        self.assertEqual(r.status_code, 302)
        self.assertIn('/help-desk', r.headers['Location'])

    def test_treasurer_and_the_public_are_kept_out(self):
        c = self.sign_in(self.treasurer)
        self.assertEqual(c.get('/help-desk').status_code, 302)
        self.start(c)
        self.assertEqual(c.get('/help-desk/member').status_code, 302)
        self.assertEqual(app.test_client().get('/help-desk').status_code, 302)

    def test_secretary_and_president_can_help_too(self):
        self.assertEqual(self.sign_in(self.secretary).get('/help-desk').status_code, 200)
        admin = app.test_client()
        admin.post('/login', data={'username': 'admin', 'password': 'TestAdmin123'})
        self.assertEqual(admin.get('/help-desk').status_code, 200)

    def test_the_search_finds_the_member_without_showing_the_full_email(self):
        page = self.sign_in(self.officer).get(f'/help-desk?q=Okafor{self.tag}')
        self.assertIn(b'Mama', page.data)
        self.assertNotIn(f'mama-{self.tag}@example.test'.encode(), page.data)


class Acting(Base):
    def test_starting_needs_the_members_agreement(self):
        c = self.sign_in(self.officer)
        self.start(c, agree=False)
        self.assertEqual(c.get('/help-desk/member').status_code, 302)       # nothing started

    def test_loan_screen_is_for_the_member_while_helping_and_not_after(self):
        c = self.sign_in(self.officer)
        self.assertEqual(c.get('/apply-loan-member').status_code, 302)     # an officer has no member profile
        self.start(c)
        self.assertEqual(c.get('/help-desk/member').status_code, 200)
        page = c.get('/apply-loan-member')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'You are acting for', page.data)
        c.post('/help-desk/finish')
        self.assertEqual(c.get('/apply-loan-member').status_code, 302)

    def test_a_savings_request_is_made_for_the_member_and_recorded_as_entered_by_the_officer(self):
        c = self.sign_in(self.officer)
        self.start(c)
        c.post('/change-savings-request', data={'new_amount': '12000', 'reason': 'Wants to save more'},
               follow_redirects=True)
        with app.app_context():
            db = get_db()
            req = db.execute('SELECT * FROM savings_change_requests WHERE member_id = ?', (self.member_id,)).fetchone()
            self.assertIsNotNone(req)
            self.assertEqual(float(req['requested_amount']), 12000.0)
            self.assertIn(f'Entered by {self.officer}', req['reason'])
            log = db.execute("SELECT description FROM audit_log WHERE action = 'SAVINGS_CHANGE_REQUEST' "
                             "ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIn('on behalf of the member', log['description'])
            started = db.execute("SELECT description FROM audit_log WHERE action = 'ASSIST_START' "
                                 "ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIn('present and agreed', started['description'])

    def test_other_screens_do_not_open_as_the_member(self):
        c = self.sign_in(self.officer)
        self.start(c)
        for path in ('/my-savings', '/my-guarantor-requests', '/profile'):
            page = c.get(path)
            self.assertNotIn(f'Okafor{self.tag}'.encode(), page.data, path)
        self.assertIn(c.post('/loan-detail/1/withdraw').status_code, (302, 403, 404))

    def test_an_idle_session_closes_itself(self):
        c = self.sign_in(self.officer)
        self.start(c)
        with c.session_transaction() as s:
            s['assist_at'] = (datetime.now() - timedelta(minutes=45)).isoformat(timespec='seconds')
        self.assertEqual(c.get('/help-desk/member').status_code, 302)
        self.assertEqual(c.get('/apply-loan-member').status_code, 302)

    def test_losing_the_duty_ends_the_session(self):
        c = self.sign_in(self.officer)
        self.start(c)
        with app.app_context():
            db = get_db()
            uid = db.execute('SELECT id FROM users WHERE username = ?', (self.officer,)).fetchone()['id']
            db.execute("INSERT INTO user_permissions (user_id, permission, allowed) VALUES (?, 'assist.requests', 0)", (uid,))
            db.commit()
        self.assertEqual(c.get('/apply-loan-member').status_code, 302)

    def test_logging_out_ends_it(self):
        c = self.sign_in(self.officer)
        self.start(c)
        c.get('/logout')
        with c.session_transaction() as s:
            self.assertNotIn('assist_member_id', s)


if __name__ == '__main__':
    unittest.main()
