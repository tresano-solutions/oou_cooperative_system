"""Portal access report: who can sign in, one-click invites, and the add/edit gaps.
Run separately: isolated database."""
import os
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

_directory = tempfile.TemporaryDirectory(prefix='portal-access-', dir=os.path.abspath('outputs'))
os.environ['SQLITE_DB_PATH'] = os.path.join(_directory.name, 'test.db')
os.environ.pop('DATABASE_URL', None)
os.environ['SECRET_KEY'] = 'portal-access-test-key'
os.environ['ADMIN_PASSWORD'] = 'TestAdmin123'
os.environ['FLASK_DEBUG'] = '1'

from app import app
import portal_access
from database import get_db, last_insert_id
from utils import member_for_user


def make_member(db, tag, label, email, status='active'):
    db.execute("""INSERT INTO members (member_number, first_name, last_name, email, status)
                  VALUES (?,?,?,?,?)""", (f'PA-{tag}-{label}', label.title(), tag, email, status))
    return last_insert_id(db)


def make_user(db, email, active=1, must_change=0, last_login=None, username=None, role='member'):
    db.execute("""INSERT INTO users (username, password_hash, role, full_name, email, is_active,
                  must_change_password, last_login) VALUES (?,?,?,?,?,?,?,?)""",
               (username or email.lower(), 'x', role, 'Login', email, active, must_change, last_login))
    return last_insert_id(db)


def add_token(db, user_id, expires):
    db.execute("""INSERT INTO account_setup_tokens (user_id, token_hash, purpose, expires_at)
                  VALUES (?,?, 'member_onboarding', ?)""", (user_id, uuid.uuid4().hex, expires))


class Base(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()
        self.tag = uuid.uuid4().hex[:8]
        self.client.post('/login', data={'username': 'admin', 'password': 'TestAdmin123'})

    def email(self, label):
        return f'{label}-{self.tag}@example.test'

    def mine(self, rows):
        return {r['member_number'].split('-')[-1]: r for r in rows if f'-{self.tag}-' in r['member_number']}


class Report(Base):
    def test_every_state_is_told_apart(self):
        future = datetime.now() + timedelta(days=3)
        past = datetime.now() - timedelta(days=3)
        with app.app_context():
            db = get_db()
            make_member(db, self.tag, 'noemail', None)
            make_member(db, self.tag, 'nologin', self.email('nologin'))
            make_member(db, self.tag, 'active', self.email('active'))
            make_user(db, self.email('active'), last_login=datetime.now())
            make_member(db, self.tag, 'invited', self.email('invited'))
            uid = make_user(db, self.email('invited'), must_change=1)
            add_token(db, uid, future)
            make_member(db, self.tag, 'expired', self.email('expired'))
            uid = make_user(db, self.email('expired'), must_change=1)
            add_token(db, uid, past)
            make_member(db, self.tag, 'inactive', self.email('inactive'))
            make_user(db, self.email('inactive'), active=0)
            make_member(db, self.tag, 'conflict', self.email('conflict'))
            make_user(db, 'someone-else@example.test', username=self.email('conflict'))
            make_member(db, self.tag, 'former', self.email('former'), status='former')
            db.commit()
            rows, _ = portal_access.access_report(db)
        got = {k: v['access'] for k, v in self.mine(rows).items()}
        self.assertEqual(got, {'noemail': 'no_email', 'nologin': 'no_login', 'active': 'active',
                               'invited': 'invited', 'expired': 'expired',
                               'inactive': 'inactive', 'conflict': 'conflict'})   # former is left out

    def test_a_login_matching_no_member_is_listed(self):
        with app.app_context():
            db = get_db()
            make_member(db, self.tag, 'typo', self.email('typo'))
            make_user(db, self.email('typoo'))             # the login's email has a typo
            db.commit()
            _, orphans = portal_access.access_report(db)
        self.assertIn(self.email('typoo'), [o['email'] for o in orphans])

    def test_page_filters_downloads_and_is_staff_only(self):
        with app.app_context():
            db = get_db()
            make_member(db, self.tag, 'nologin', self.email('nologin'))
            db.commit()
        page = self.client.get('/members/portal-access?status=no_login')
        self.assertEqual(page.status_code, 200)
        self.assertIn(self.email('nologin').encode(), page.data)
        csv = self.client.get('/members/portal-access?format=csv')
        self.assertIn('text/csv', csv.headers['Content-Type'])
        self.assertIn(self.email('nologin').encode(), csv.data)
        anonymous = app.test_client().get('/members/portal-access')
        self.assertIn(anonymous.status_code, (301, 302, 401, 403))
        self.assertNotIn(b'Portal access', anonymous.data)


class Invites(Base):
    def test_one_click_creates_the_login_and_it_links_to_the_member(self):
        with app.app_context():
            db = get_db()
            mid = make_member(db, self.tag, 'nologin', self.email('nologin'))
            db.commit()
        with patch('blueprints.members.send_member_onboarding_email') as send:
            self.client.post(f'/members/portal-access/invite/{mid}')
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.kwargs['valid_hours'], 168)       # a week, not a day
        with app.app_context():
            db = get_db()
            user = db.execute('SELECT id, role, must_change_password FROM users WHERE lower(email)=?',
                              (self.email('nologin'),)).fetchone()
            self.assertIsNotNone(user)
            self.assertEqual(user['role'], 'member')
            self.assertEqual(member_for_user(db, user['id'])['id'], mid)

    def test_resending_replaces_the_old_link(self):
        with app.app_context():
            db = get_db()
            mid = make_member(db, self.tag, 'expired', self.email('expired'))
            uid = make_user(db, self.email('expired'), must_change=1)
            add_token(db, uid, datetime.now() - timedelta(days=1))
            db.commit()
        with patch('blueprints.members.send_member_onboarding_email'):
            self.client.post(f'/members/portal-access/invite/{mid}')
            self.client.post(f'/members/portal-access/invite/{mid}')
        with app.app_context():
            open_links = get_db().execute(
                'SELECT COUNT(*) FROM account_setup_tokens WHERE user_id = ? AND used_at IS NULL',
                (uid,)).fetchone()[0]
            self.assertEqual(open_links, 1)

    def test_no_email_inactive_and_former_are_refused(self):
        with app.app_context():
            db = get_db()
            a = make_member(db, self.tag, 'noemail', None)
            b = make_member(db, self.tag, 'inactive', self.email('inactive'))
            make_user(db, self.email('inactive'), active=0)
            c = make_member(db, self.tag, 'former', self.email('former'), status='former')
            db.commit()
        with patch('blueprints.members.send_member_onboarding_email') as send:
            for mid in (a, b, c):
                self.client.post(f'/members/portal-access/invite/{mid}')
        send.assert_not_called()

    def test_bulk_invites_only_those_who_need_it(self):
        with app.app_context():
            db = get_db()
            make_member(db, self.tag, 'nologin', self.email('nologin'))
            make_member(db, self.tag, 'expired', self.email('expired'))
            uid = make_user(db, self.email('expired'), must_change=1)
            add_token(db, uid, datetime.now() - timedelta(days=1))
            make_member(db, self.tag, 'active', self.email('active'))
            make_user(db, self.email('active'), last_login=datetime.now())
            make_member(db, self.tag, 'invited', self.email('invited'))
            uid2 = make_user(db, self.email('invited'), must_change=1)
            add_token(db, uid2, datetime.now() + timedelta(days=2))
            db.commit()
        sent_to = []
        with patch('blueprints.members.send_member_onboarding_email',
                   side_effect=lambda to, *a, **k: sent_to.append(to)):
            self.client.post('/members/portal-access/invite-all')
        mine = [e for e in sent_to if self.tag in e]
        self.assertCountEqual(mine, [self.email('nologin'), self.email('expired')])


class AddAndEdit(Base):
    def test_adding_without_email_warns_that_there_is_no_login(self):
        resp = self.client.post('/members/add', data={
            'first_name': 'No', 'last_name': self.tag, 'phone': '08000000000', 'email': ''},
            follow_redirects=True)
        self.assertIn(b'no login', resp.data.lower())

    def test_two_members_can_be_added_without_an_email(self):
        for n in (1, 2):
            resp = self.client.post('/members/add', data={
                'first_name': f'Blank{n}', 'last_name': self.tag, 'phone': '08000000000', 'email': ''},
                follow_redirects=True)
            self.assertNotIn(b'Error adding member', resp.data)

    def test_adding_an_email_later_creates_the_login_and_invites(self):
        with app.app_context():
            db = get_db()
            mid = make_member(db, self.tag, 'later', None)
            db.commit()
        with patch('blueprints.members.send_member_onboarding_email') as send:
            self.client.post(f'/members/edit/{mid}', data={
                'first_name': 'Later', 'last_name': self.tag, 'phone': '08000000000',
                'email': self.email('later'), 'status': 'active'}, follow_redirects=True)
        self.assertEqual(send.call_count, 1)
        with app.app_context():
            db = get_db()
            self.assertIsNotNone(db.execute('SELECT id FROM users WHERE lower(email)=?',
                                            (self.email('later'),)).fetchone())

    def test_editing_a_member_who_already_has_a_login_sends_nothing(self):
        with app.app_context():
            db = get_db()
            mid = make_member(db, self.tag, 'has', self.email('has'))
            make_user(db, self.email('has'), last_login=datetime.now())
            db.commit()
        with patch('blueprints.members.send_member_onboarding_email') as send:
            self.client.post(f'/members/edit/{mid}', data={
                'first_name': 'Has', 'last_name': self.tag, 'phone': '08000000000',
                'email': self.email('has'), 'status': 'active'}, follow_redirects=True)
        send.assert_not_called()


if __name__ == '__main__':
    unittest.main()
