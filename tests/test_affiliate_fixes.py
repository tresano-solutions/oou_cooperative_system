"""Affiliate programme fixes: refunds, held commission, attribution lock, self-referral signals,
team validation, public-route protection. Run separately (own isolated database)."""
import json
import os
import re
import tempfile
import unittest

_directory = tempfile.TemporaryDirectory(prefix='affiliate-fixes-', dir=os.path.abspath('outputs'))
os.environ['SQLITE_DB_PATH'] = os.path.join(_directory.name, 'test.db')
os.environ.pop('DATABASE_URL', None)
os.environ['SECRET_KEY'] = 'affiliate-fixes-test-key'
os.environ['ADMIN_PASSWORD'] = 'TestAdmin123'
os.environ['FLASK_DEBUG'] = '1'
os.environ.setdefault('FIELD_ENCRYPTION_KEY', '05SmPJhNFMKwg9NysnBdQjKtqn3VwWDl1IiPIMAg2as=')

import app as app_module  # noqa: E402
import affiliate_application as application_form  # noqa: E402
from blueprints import affiliates as aff_mod  # noqa: E402
from database import get_db  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class AffiliateFixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = app_module.app
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)

    def setUp(self):
        os.environ['MARKETING_HQ'] = '1'
        self.client = self.app.test_client()
        with self.app.app_context():
            db = get_db()
            db.execute("DELETE FROM throttle_hits WHERE bucket LIKE 'lead:%' OR bucket LIKE 'affiliate_%'")
            # Other test modules change the commission rates in the shared database; start from the defaults.
            db.execute("DELETE FROM settings WHERE key IN ('affiliate_member_rate', 'affiliate_lead_rate', 'affiliate_pool_rate')")
            db.commit()
        self.login_admin()

    def tearDown(self):
        os.environ.pop('MARKETING_HQ', None)

    # -- helpers ---------------------------------------------------------------------------
    def login_admin(self):
        self.client.post('/login', data={'username': 'admin', 'password': 'TestAdmin123'})

    def db_row(self, sql, *args):
        with self.app.app_context():
            return get_db().execute(sql, args).fetchone()

    def db_rows(self, sql, *args):
        with self.app.app_context():
            return get_db().execute(sql, args).fetchall()

    def apply(self, name, email, referrer_code='', phone='08000000000'):
        """Enter an application as HQ staff (the form on the affiliate register), with a full set of valid answers."""
        data = {'full_name': name, 'email': email, 'phone': phone, 'referrer_code': referrer_code,
                'consent_on_behalf': '1', 'declaration_accepted': '1', **self.valid_answers()}
        self.client.post('/affiliates/apply', data=data, follow_redirects=True)
        return self.db_row('SELECT * FROM affiliates WHERE email = ?', email)

    def approve(self, aff_id, tier='member', parent_id=''):
        self.client.post(f'/hq/affiliates/{aff_id}/review',
                         data={'action': 'approve', 'tier': tier, 'parent_id': str(parent_id)}, follow_redirects=True)
        return self.db_row('SELECT * FROM affiliates WHERE id = ?', aff_id)

    def accept(self, aff):
        page = self.client.get(f"/affiliates/accept/{aff['accept_token']}")
        version = re.search(rb'name="terms_version" value="([^"]+)"', page.data)
        return self.client.post(f"/affiliates/accept/{aff['accept_token']}", data={
            'terms_version': version[1].decode() if version else '', 'accept_terms': '1',
            'signature_name': aff['full_name']}, follow_redirects=True)

    def onboard(self, name, email, tier='member', parent_id='', phone='08000000000'):
        aff = self.approve(self.apply(name, email, phone=phone)['id'], tier=tier, parent_id=parent_id)
        self.accept(aff)
        return self.db_row('SELECT * FROM affiliates WHERE id = ?', aff['id'])

    # Every society and client these tests create carries this prefix, because the whole test
    # suite shares one database and other modules look rows up by name.
    PREFIX = 'FX '

    def lead(self, society, code, email=None, phone=None):
        society = self.PREFIX + society
        payload = {'full_name': 'Sec Gen', 'email': email or f"{society.lower().replace(' ', '')}@example.test",
                   'society_name': society, 'consent_accepted': '1', 'affiliate_code': code}
        if phone:
            payload['phone'] = phone
        self.assertEqual(self.client.post('/api/marketing/leads', json=payload).status_code, 200)
        return self.db_row('SELECT * FROM marketing_leads WHERE society_name = ?', society)

    def make_client(self, name, lead, billing_email='x@y.com'):
        name = self.PREFIX + name
        self.client.post('/hq/clients', data={'name': name, 'code': name.lower().replace(' ', ''),
                                              'billing_email': billing_email, 'user_count': '200',
                                              'rate_per_user': '5000', 'billing_cycle': 'annual'}, follow_redirects=True)
        cid = self.db_row('SELECT id FROM hq_clients WHERE name = ?', name)['id']
        self.client.post(f'/hq/affiliates/clients/{cid}/link', data={'lead_id': str(lead['id'])}, follow_redirects=True)
        return cid

    def bill(self, cid, setup=300000, pay=True):
        self.client.post('/hq/invoices/new', data={'client_id': cid, 'sub_mode': 'none', 'setup_amount': str(setup)},
                         follow_redirects=True)
        inv = self.db_row('SELECT id FROM hq_invoices WHERE client_id = ? ORDER BY id DESC', cid)['id']
        if pay:
            self.client.post(f'/hq/invoices/{inv}/mark-paid', data={'paid_method': 'transfer'}, follow_redirects=True)
        return inv

    def pay(self, inv):
        self.client.post(f'/hq/invoices/{inv}/mark-paid', data={'paid_method': 'transfer'}, follow_redirects=True)

    def closed_deal(self, affiliate, name, pay=True):
        cid = self.make_client(name, self.lead(name, affiliate['code']))
        return cid, self.bill(cid, pay=pay)

    def commissions(self, inv):
        return self.db_rows('SELECT * FROM affiliate_commissions WHERE invoice_id = ? ORDER BY id', inv)

    def balances(self, aff_id):
        with self.app.app_context():
            db = get_db()
            return aff_mod.affiliate_balance(db, aff_id), aff_mod.held_balance(db, aff_id)

    def team(self, aff_id, **data):
        return self.client.post(f'/hq/affiliates/{aff_id}/team', data=data, follow_redirects=True)

    # -- refunds ---------------------------------------------------------------------------
    def test_a_refund_keeps_the_invoice_and_reverses_the_commission(self):
        member = self.onboard('Refund Member', 'refund.member@example.test')
        cid, inv = self.closed_deal(member, 'Refund Coop')
        self.assertEqual(self.balances(member['id'])[0], 45000.0)
        self.client.post(f'/hq/invoices/{inv}/refund', data={'reason': 'Client cancelled before go-live',
                                                              'reference': 'BANK-77'}, follow_redirects=True)
        invoice = self.db_row('SELECT * FROM hq_invoices WHERE id = ?', inv)
        self.assertEqual(invoice['status'], 'refunded')                     # the record is kept, unlike delete
        self.assertEqual((invoice['refund_reason'], invoice['refund_reference']),
                         ('Client cancelled before go-live', 'BANK-77'))
        self.assertIsNotNone(invoice['refunded_at'])
        rows = self.commissions(inv)
        self.assertEqual(sorted(r['status'] for r in rows), ['clawback', 'reversed'])
        self.assertEqual(self.balances(member['id'])[0], 0.0)
        with self.app.app_context():
            from blueprints.hq_billing import setup_paid
            self.assertEqual(setup_paid(get_db(), cid), 0.0)

    def test_a_refund_needs_a_reason_a_paid_invoice_and_only_happens_once(self):
        member = self.onboard('Once Member', 'once.member@example.test')
        _, paid = self.closed_deal(member, 'Once Coop')
        self.client.post(f'/hq/invoices/{paid}/refund', data={'reason': ''}, follow_redirects=True)
        self.assertEqual(self.db_row('SELECT status FROM hq_invoices WHERE id = ?', paid)['status'], 'paid')
        _, unpaid = self.closed_deal(member, 'Unpaid Coop', pay=False)
        self.client.post(f'/hq/invoices/{unpaid}/refund', data={'reason': 'not paid at all'}, follow_redirects=True)
        self.assertNotEqual(self.db_row('SELECT status FROM hq_invoices WHERE id = ?', unpaid)['status'], 'refunded')
        for _ in range(2):
            self.client.post(f'/hq/invoices/{paid}/refund', data={'reason': 'Duplicate payment returned'}, follow_redirects=True)
        self.assertEqual(len(self.commissions(paid)), 2)                    # one earning, one clawback, not two clawbacks
        self.assertEqual(self.balances(member['id'])[0], 0.0)

    def test_refunded_invoices_are_listed_and_left_out_of_billed_totals(self):
        member = self.onboard('Totals Member', 'totals.member@example.test')
        _, inv = self.closed_deal(member, 'Totals Coop')
        self.client.post(f'/hq/invoices/{inv}/refund', data={'reason': 'Returned in full'}, follow_redirects=True)
        page = self.client.get('/hq/invoices?status=refunded')
        self.assertEqual(page.status_code, 200)
        self.assertIn(self.db_row('SELECT invoice_number FROM hq_invoices WHERE id = ?', inv)['invoice_number'], page.text)
        detail = self.client.get(f'/hq/invoices/{inv}')
        self.assertIn('Returned in full', detail.text)
        self.assertEqual(self.client.get('/hq/clients').status_code, 200)

    # -- held commission -------------------------------------------------------------------
    def test_commission_earned_while_suspended_is_held_and_released_on_restore(self):
        member = self.onboard('Held Member', 'held.member@example.test')
        _, inv = self.closed_deal(member, 'Held Coop', pay=False)       # introduced while in good standing
        self.team(member['id'], action='suspend')                       # suspended before the cooperative pays
        self.pay(inv)
        self.assertEqual([r['status'] for r in self.commissions(inv)], ['held'])
        self.assertEqual(self.balances(member['id']), (0.0, 45000.0))
        token = None
        with self.app.app_context():
            db = get_db()
            token = aff_mod.issue_portal_token(db, member['id'])
            db.commit()
        page = self.client.get(f'/affiliates/statement/{token}')
        self.assertIn('on hold', page.text)
        self.team(member['id'], action='restore')
        self.assertEqual([r['status'] for r in self.commissions(inv)], ['earned'])
        self.assertEqual(self.balances(member['id']), (45000.0, 0.0))

    def test_forfeiting_held_commission_needs_a_reason_and_a_suspended_affiliate(self):
        member = self.onboard('Forfeit Member', 'forfeit.member@example.test')
        _, inv = self.closed_deal(member, 'Forfeit Coop', pay=False)
        self.team(member['id'], action='forfeit', reason='trying while active')
        self.assertEqual(self.db_row('SELECT status FROM affiliates WHERE id = ?', member['id'])['status'], 'active')
        self.team(member['id'], action='suspend')
        self.pay(inv)
        self.team(member['id'], action='forfeit', reason='')
        self.assertEqual(self.balances(member['id']), (0.0, 45000.0))        # no reason: nothing happens
        self.team(member['id'], action='forfeit', reason='Misrepresented the product to officers')
        self.assertEqual([r['status'] for r in self.commissions(inv)], ['forfeited'])
        self.assertEqual(self.balances(member['id']), (0.0, 0.0))
        self.team(member['id'], action='restore')
        self.assertEqual(self.balances(member['id']), (0.0, 0.0))            # forfeited stays forfeited

    def test_a_refund_while_commission_is_held_closes_it_without_a_clawback(self):
        member = self.onboard('Held Refund', 'held.refund@example.test')
        _, inv = self.closed_deal(member, 'Held Refund Coop', pay=False)
        self.team(member['id'], action='suspend')
        self.pay(inv)
        self.client.post(f'/hq/invoices/{inv}/refund', data={'reason': 'Client withdrew'}, follow_redirects=True)
        self.assertEqual([r['status'] for r in self.commissions(inv)], ['cancelled'])
        self.assertEqual(self.balances(member['id']), (0.0, 0.0))

    def test_a_suspended_leads_override_is_not_paid_and_the_members_own_commission_is(self):
        boss = self.onboard('Boss One', 'boss.one@example.test', tier='lead')
        member = self.onboard('Under Boss', 'under.boss@example.test', parent_id=boss['id'])
        self.team(boss['id'], action='suspend')
        _, inv = self.closed_deal(member, 'Boss Coop')
        self.assertEqual([r['role'] for r in self.commissions(inv)], ['direct'])
        self.assertEqual(self.balances(member['id'])[0], 45000.0)

    # -- attribution lock and self-referral ------------------------------------------------
    def test_who_introduced_a_cooperative_cannot_change_once_commission_is_earned(self):
        first = self.onboard('First Intro', 'first.intro@example.test')
        second = self.onboard('Second Intro', 'second.intro@example.test')
        cid, inv = self.closed_deal(first, 'Locked Coop')
        other = self.lead('Locked Coop Again', second['code'])
        self.client.post(f'/hq/affiliates/clients/{cid}/link', data={'lead_id': ''}, follow_redirects=True)       # clear
        self.assertEqual(self.db_row('SELECT affiliate_id FROM hq_clients WHERE id = ?', cid)['affiliate_id'], first['id'])
        self.client.post(f'/hq/affiliates/clients/{cid}/link', data={'lead_id': str(other['id'])}, follow_redirects=True)
        self.assertEqual(self.db_row('SELECT affiliate_id FROM hq_clients WHERE id = ?', cid)['affiliate_id'], first['id'])
        # Refunding reverses the commission, which unlocks the correction.
        self.client.post(f'/hq/invoices/{inv}/refund', data={'reason': 'Wrong cooperative billed'}, follow_redirects=True)
        self.client.post(f'/hq/affiliates/clients/{cid}/link', data={'lead_id': ''}, follow_redirects=True)
        self.assertIsNone(self.db_row('SELECT affiliate_id FROM hq_clients WHERE id = ?', cid)['affiliate_id'])

    def test_a_non_numeric_enquiry_choice_is_refused_not_a_server_error(self):
        member = self.onboard('Typo Member', 'typo.member@example.test')
        cid = self.make_client('Typo Coop', self.lead('Typo Coop', member['code']))
        self.assertEqual(self.client.post(f'/hq/affiliates/clients/{cid}/link', data={'lead_id': 'abc'}).status_code, 302)

    def test_self_referral_signals_compare_email_and_phone(self):
        affiliate = {'email': 'me@example.test', 'phone': '0803 111 2222'}
        same = {'email': 'ME@example.test', 'phone': '0803-111-2222'}
        self.assertEqual(len(aff_mod.self_referral_signals(affiliate, same)), 2)
        other = {'email': 'someone@else.test', 'phone': '08099998888'}
        self.assertEqual(aff_mod.self_referral_signals(affiliate, other), [])
        client = {'billing_email': 'me@example.test', 'phone': ''}
        self.assertEqual(len(aff_mod.self_referral_signals(affiliate, other, client)), 1)

    def test_the_attribution_page_flags_an_affiliate_crediting_themselves(self):
        member = self.onboard('Self Dealer', 'self.dealer@example.test', phone='08031112222')
        lead = self.lead('Self Dealer Coop', member['code'], email='self.dealer@example.test', phone='08031112222')
        cid = self.make_client('Self Dealer Coop', lead)
        page = self.client.get('/hq/affiliates/attribution')
        self.assertIn('Check FX Self Dealer Coop', page.text)
        self.assertIn('own email address', page.text)

    # -- teams -----------------------------------------------------------------------------
    def test_only_accepted_recruits_count_towards_promotion(self):
        climber = self.onboard('Climber Two', 'climber.two@example.test')
        for i in range(5):                                                # approved, never accepted
            self.approve(self.apply(f'Idle {i}', f'idle{i}@example.test', referrer_code=climber['code'])['id'])
        with self.app.app_context():
            self.assertEqual(aff_mod.recruit_count(get_db(), climber['id']), 0)
        self.team(climber['id'], action='promote')
        self.assertEqual(self.db_row('SELECT tier FROM affiliates WHERE id = ?', climber['id'])['tier'], 'member')

    def test_overriding_the_promotion_threshold_is_recorded(self):
        climber = self.onboard('Pushed Up', 'pushed.up@example.test')
        self.team(climber['id'], action='promote', force='1')
        self.assertEqual(self.db_row('SELECT tier FROM affiliates WHERE id = ?', climber['id'])['tier'], 'lead')
        entry = self.db_row("SELECT description FROM audit_log WHERE action = 'AFFILIATE_PROMOTED' ORDER BY id DESC")
        self.assertIn('threshold overridden', entry['description'])

    def test_a_team_can_only_be_led_by_an_active_team_lead(self):
        boss = self.onboard('Real Lead', 'real.lead@example.test', tier='lead')
        plain = self.onboard('Plain Member', 'plain.member@example.test')
        mover = self.onboard('Mover', 'mover.move@example.test', parent_id=boss['id'])
        for bad in (str(plain['id']), 'abc', '99999', str(mover['id'])):
            response = self.team(mover['id'], action='move', parent_id=bad)
            self.assertEqual(response.status_code, 200)                    # a message, never a server error
            self.assertEqual(self.db_row('SELECT parent_id FROM affiliates WHERE id = ?', mover['id'])['parent_id'], boss['id'])
        self.team(boss['id'], action='suspend')
        self.team(mover['id'], action='move', parent_id=str(boss['id']))
        self.assertEqual(self.db_row('SELECT parent_id FROM affiliates WHERE id = ?', mover['id'])['parent_id'], boss['id'])
        self.team(mover['id'], action='move', parent_id='')                # no lead is allowed
        self.assertIsNone(self.db_row('SELECT parent_id FROM affiliates WHERE id = ?', mover['id'])['parent_id'])

    def test_a_team_lead_cannot_be_placed_under_another_and_approval_checks_the_lead(self):
        boss = self.onboard('Top Lead', 'top.lead@example.test', tier='lead')
        other = self.onboard('Other Lead', 'other.lead@example.test', tier='lead')
        self.team(other['id'], action='move', parent_id=str(boss['id']))
        self.assertIsNone(self.db_row('SELECT parent_id FROM affiliates WHERE id = ?', other['id'])['parent_id'])
        plain = self.onboard('Plain Two', 'plain.two@example.test')
        applicant = self.apply('Wants In', 'wants.in@example.test')
        self.approve(applicant['id'], parent_id=plain['id'])               # a member is not a lead
        self.assertEqual(self.db_row('SELECT status FROM affiliates WHERE id = ?', applicant['id'])['status'], 'applied')

    def test_promotion_moves_member_recruits_but_not_other_team_leads(self):
        climber = self.onboard('Mover Up', 'mover.up@example.test')
        member = self.onboard('Recruit M', 'recruit.m@example.test')
        lead = self.onboard('Recruit L', 'recruit.l@example.test', tier='lead')
        with self.app.app_context():
            db = get_db()
            db.execute('UPDATE affiliates SET recruited_by = ? WHERE id IN (?, ?)', (climber['id'], member['id'], lead['id']))
            db.commit()
        self.team(climber['id'], action='promote', force='1')
        self.assertEqual(self.db_row('SELECT parent_id FROM affiliates WHERE id = ?', member['id'])['parent_id'], climber['id'])
        self.assertIsNone(self.db_row('SELECT parent_id FROM affiliates WHERE id = ?', lead['id'])['parent_id'])

    # -- public routes ---------------------------------------------------------------------
    def test_an_expired_acceptance_link_stops_working_and_a_resend_issues_a_new_one(self):
        aff = self.approve(self.apply('Slow Signer', 'slow.signer@example.test')['id'])
        self.assertIsNotNone(aff['accept_token_expires_at'])
        with self.app.app_context():
            get_db().execute("UPDATE affiliates SET accept_token_expires_at = '2020-01-01 00:00:00' WHERE id = ?", (aff['id'],))
            get_db().commit()
        self.assertEqual(self.client.get(f"/affiliates/accept/{aff['accept_token']}").status_code, 410)
        self.accept(aff)
        self.assertEqual(self.db_row('SELECT status FROM affiliates WHERE id = ?', aff['id'])['status'], 'approved')
        self.client.post(f"/hq/affiliates/{aff['id']}/resend", follow_redirects=True)
        fresh = self.db_row('SELECT * FROM affiliates WHERE id = ?', aff['id'])
        self.assertNotEqual(fresh['accept_token'], aff['accept_token'])
        self.assertEqual(self.client.get(f"/affiliates/accept/{aff['accept_token']}").status_code, 404)
        self.accept(fresh)
        self.assertEqual(self.db_row('SELECT status FROM affiliates WHERE id = ?', aff['id'])['status'], 'active')

    def test_statement_requests_are_limited_in_the_database_not_in_memory(self):
        for _ in range(6):
            self.client.post('/affiliates/statement', data={'email': 'nobody@example.test'})
        over = self.client.post('/affiliates/statement', data={'email': 'nobody@example.test'})
        self.assertEqual(over.status_code, 429)
        hits = self.db_row("SELECT COUNT(*) AS n FROM throttle_hits WHERE bucket LIKE 'affiliate_statement:%'")['n']
        self.assertEqual(hits, 6)
        self.assertFalse(hasattr(aff_mod, '_STATEMENT_REQUESTS'))

    # -- the affiliate's own pages ---------------------------------------------------------
    def test_the_statement_shows_a_ready_made_referral_link(self):
        member = self.onboard('Linker', 'linker@example.test')
        with self.app.app_context():
            db = get_db()
            token = aff_mod.issue_portal_token(db, member['id'])
            db.commit()
        page = self.client.get(f'/affiliates/statement/{token}')
        self.assertIn(f"/?ref={member['code']}", page.text)

    def test_the_public_site_links_to_the_partner_page(self):
        text = open(os.path.join(ROOT, 'deploy', 'vps', 'landing', 'index.html'), encoding='utf-8').read()
        self.assertIn('href="/partners"', text)
        self.assertNotIn('hq.cooperativems.com', text)
        self.assertTrue(os.path.isfile(os.path.join(ROOT, 'deploy', 'vps', 'landing', 'partners.html')))

    # -- the partner page's application endpoint -------------------------------------------
    @staticmethod
    def valid_answers(**overrides):
        """A complete, valid set of application answers: the first choice for every question."""
        answers = {}
        for q in application_form.QUESTIONS:
            if not q['required']:
                continue
            answers[q['key']] = ([q['options'][0]] if q['type'] == 'checkbox'
                                 else q['options'][0] if q['type'] in ('select', 'radio') else 'Test answer')
        answers['role'] = 'Auditor or accountant'
        answers.update(overrides)
        return answers

    def api_apply(self, **fields):
        body = {'full_name': 'Api Applicant', 'email': 'api.applicant@example.test', 'phone': '08011112222',
                'consent_accepted': '1', 'declaration_accepted': '1', **self.valid_answers()}
        body.update(fields)
        return self.client.post('/api/marketing/affiliate-applications', json=body)

    def test_the_partner_page_creates_an_application_that_waits_for_review(self):
        response = self.api_apply()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()['ok'])
        row = self.db_row("SELECT * FROM affiliates WHERE email = 'api.applicant@example.test'")
        self.assertEqual((row['status'], row['tier']), ('applied', 'member'))     # nothing is granted by applying
        self.assertIsNone(row['code'])
        self.assertIn('Auditor or accountant', row['notes'])

    def test_an_application_through_a_partners_code_joins_that_partners_team(self):
        boss = self.onboard('Code Lead', 'code.lead@example.test', tier='lead')
        self.api_apply(email='via.code@example.test', referrer_code=boss['code'])
        row = self.db_row("SELECT * FROM affiliates WHERE email = 'via.code@example.test'")
        self.assertEqual((row['recruited_by'], row['parent_id']), (boss['id'], boss['id']))

    def test_the_endpoint_needs_a_name_a_real_email_and_consent(self):
        mine = 'validation.check@example.test'
        for bad in ({'full_name': ''}, {'email': 'not-an-email'}, {'email': 'a@b'}, {'consent_accepted': ''}):
            response = self.api_apply(**{'email': mine, **bad})
            self.assertEqual(response.status_code, 400, bad)
            self.assertFalse(response.get_json()['ok'])
        self.assertEqual(len(self.db_rows('SELECT id FROM affiliates WHERE email = ? OR email IN (?, ?)', mine, 'not-an-email', 'a@b')), 0)

    def test_the_endpoint_gives_the_same_answer_for_a_repeat_email_and_ignores_scripts(self):
        first = self.api_apply().get_json()
        again = self.api_apply(full_name='Someone Else').get_json()
        self.assertEqual(first, again)                                         # nothing reveals who has applied
        self.assertEqual(len(self.db_rows("SELECT id FROM affiliates WHERE email = 'api.applicant@example.test'")), 1)
        robot = self.api_apply(email='robot.api@example.test', company_website='http://spam.example').get_json()
        self.assertTrue(robot['ok'])
        self.assertIsNone(self.db_row("SELECT id FROM affiliates WHERE email = 'robot.api@example.test'"))

    def test_the_endpoint_is_limited_per_connection_and_exists_only_on_the_hq_app(self):
        for i in range(aff_mod.APPLY_LIMIT):
            self.assertEqual(self.api_apply(email=f'limit{i}@example.test').status_code, 200)
        self.assertEqual(self.api_apply(email='limit-over@example.test').status_code, 429)
        os.environ.pop('MARKETING_HQ', None)
        self.assertEqual(self.api_apply(email='elsewhere@example.test').status_code, 404)    # a tenant app never takes applications

    def test_emails_to_affiliates_point_at_the_public_site_never_the_admin_host(self):
        from unittest.mock import patch
        sent = []
        with patch.dict(os.environ, {'MARKETING_HQ_BASE_URL': 'https://hq.private.example',
                                     'MARKETING_SITE_URL': 'https://www.public.example'}), \
             patch('blueprints.affiliates.send_email', side_effect=lambda to, subject, html, *a, **k: sent.append(html) or True):
            applicant = self.apply('Letter Reader', 'letter.reader@example.test')
            aff = self.approve(applicant['id'])
            self.assertTrue(sent, 'the appointment letter was not sent')
            letter = sent[-1]
            self.assertIn(f"https://www.public.example/affiliates/accept/{aff['accept_token']}", letter)
            self.assertIn('https://www.public.example/affiliates/statement', letter)
            self.accept(aff)
            sent.clear()
            self.client.post('/affiliates/statement', data={'email': 'letter.reader@example.test'})
            self.assertTrue(sent, 'the statement link was not sent')
            self.assertIn('https://www.public.example/affiliates/statement/', sent[-1])
            for html in sent + [letter]:
                self.assertNotIn('hq.private.example', html)
                self.assertNotIn('/hq/', html)

    def test_the_hq_register_page_shows_acceptance_links_on_the_public_site(self):
        from unittest.mock import patch
        with patch.dict(os.environ, {'MARKETING_SITE_URL': 'https://www.public.example'}):
            aff = self.approve(self.apply('Copy Link', 'copy.link@example.test')['id'])
            page = self.client.get('/hq/affiliates')
        self.assertIn(f"https://www.public.example/affiliates/accept/{aff['accept_token']}", page.text)

    # -- notifications ---------------------------------------------------------------------
    def captured_mail(self, **env):
        """Patch the affiliate mailer and return the list it fills with (to, subject, html)."""
        from unittest.mock import patch
        sent = []
        environment = {'MARKETING_LEAD_NOTIFY_EMAIL': 'ops@example.test', 'MARKETING_HQ_BASE_URL': 'https://hq.private.example',
                       'MARKETING_SITE_URL': 'https://www.public.example', **env}
        self._patches = [patch.dict(os.environ, environment),
                         patch('blueprints.affiliates.send_email',
                               side_effect=lambda to, subject, html, *a, **k: sent.append((to, subject, html)) or True)]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        return sent

    def test_applying_confirms_to_the_applicant_and_asks_hq_to_review(self):
        sent = self.captured_mail()
        boss = self.onboard('Referrer Lead', 'referrer.lead@example.test', tier='lead')
        sent.clear()
        self.api_apply(email='notify.me@example.test', full_name='Notify Me', referrer_code=boss['code'])
        by_recipient = {to: (subject, html) for to, subject, html in sent}
        self.assertEqual(set(by_recipient), {'notify.me@example.test', 'ops@example.test'})
        subject, html = by_recipient['notify.me@example.test']
        self.assertIn('We received your CoopMS partner application', subject)
        self.assertIn('Notify Me', html)
        self.assertNotIn('hq.private.example', html)                       # the applicant never sees the admin host
        subject, html = by_recipient['ops@example.test']
        self.assertIn('Affiliate application to review: Notify Me', subject)
        self.assertIn('Approval is required', html)
        self.assertIn(f"Referrer Lead ({boss['code']})", html)               # who introduced them
        self.assertIn('https://hq.private.example/hq/affiliates', html)     # the review link may use the admin host

    def test_a_repeat_a_script_or_a_bad_form_sends_nothing(self):
        sent = self.captured_mail()
        self.api_apply(email='once.only@example.test')
        count = len(sent)
        self.assertGreater(count, 0)
        self.api_apply(email='once.only@example.test')                       # repeat: the same reply, no more mail
        self.api_apply(email='robot.mail@example.test', company_website='http://spam.example')
        self.api_apply(email='no-consent@example.test', consent_accepted='')
        self.assertEqual(len(sent), count)

    def test_a_mail_failure_never_loses_the_application(self):
        from unittest.mock import patch
        with patch.dict(os.environ, {'MARKETING_LEAD_NOTIFY_EMAIL': 'ops@example.test'}), \
             patch('blueprints.affiliates.send_email', side_effect=RuntimeError('mail provider down')):
            response = self.api_apply(email='mail.down@example.test')
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(self.db_row("SELECT id FROM affiliates WHERE email = 'mail.down@example.test'"))

    def test_accepting_welcomes_the_affiliate_and_tells_hq(self):
        sent = self.captured_mail()
        boss = self.onboard('Welcome Lead', 'welcome.lead@example.test', tier='lead')
        applicant = self.apply('Welcome Member', 'welcome.member@example.test')
        approved = self.approve(applicant['id'], parent_id=boss['id'])
        sent.clear()
        self.accept(approved)
        active = self.db_row('SELECT * FROM affiliates WHERE id = ?', applicant['id'])
        by_recipient = {to: (subject, html) for to, subject, html in sent}
        subject, html = by_recipient['welcome.member@example.test']
        self.assertIn('Welcome to the CoopMS partner programme', subject)
        self.assertIn(active['code'], html)
        self.assertIn(f"https://www.public.example/?ref={active['code']}", html)         # the shareable link
        self.assertIn('https://www.public.example/affiliates/statement', html)
        self.assertIn('Welcome Lead', html)                                                # their team lead
        self.assertNotIn('hq.private.example', html)
        subject, html = by_recipient['ops@example.test']
        self.assertIn('Affiliate accepted their appointment: Welcome Member', subject)

    def test_declining_sends_a_short_neutral_note_without_the_reason(self):
        sent = self.captured_mail()
        applicant = self.apply('Declined Person', 'declined.person@example.test')
        sent.clear()
        self.client.post(f"/hq/affiliates/{applicant['id']}/review",
                         data={'action': 'decline', 'reason': 'Internal note: failed the reference check'}, follow_redirects=True)
        to, subject, html = next(m for m in sent if m[0] == 'declined.person@example.test')
        self.assertIn('Update on your CoopMS partner application', subject)
        self.assertIn('not able to take your application forward', html)
        self.assertNotIn('reference check', html)
        self.assertNotIn('Internal note', html)

    def test_every_affiliate_page_tells_people_where_to_get_help(self):
        self.captured_mail(MARKETING_SUPPORT_EMAIL='partners@example.test')
        member = self.onboard('Help Seeker', 'help.seeker@example.test')
        with self.app.app_context():
            db = get_db()
            token = aff_mod.issue_portal_token(db, member['id'])
            db.commit()
        pages = [f'/affiliates/statement/{token}', '/affiliates/statement', '/affiliates/statement/unknown-token']
        pending = self.approve(self.apply('Help Pending', 'help.pending@example.test')['id'])
        pages.append(f"/affiliates/accept/{pending['accept_token']}")
        for path in pages:
            self.assertIn('partners@example.test', self.client.get(path).text, path)

    # -- WhatsApp support ------------------------------------------------------------------
    def test_the_whatsapp_link_uses_a_configurable_number_and_starts_the_question(self):
        from unittest.mock import patch
        default = aff_mod.support_whatsapp_url()
        self.assertTrue(default.startswith('https://wa.me/2348071090281?text='))
        self.assertIn('CoopMS%20partner%20programme', default)
        with patch.dict(os.environ, {'MARKETING_SUPPORT_WHATSAPP': '+234 800 000 0000'}):
            self.assertTrue(aff_mod.support_whatsapp_url().startswith('https://wa.me/2348000000000?text='))

    def test_affiliate_pages_offer_whatsapp_chat(self):
        from unittest.mock import patch
        member = self.onboard('Chat Seeker', 'chat.seeker@example.test')
        with self.app.app_context():
            db = get_db()
            token = aff_mod.issue_portal_token(db, member['id'])
            db.commit()
        with patch.dict(os.environ, {'MARKETING_SUPPORT_WHATSAPP': '2348000000000'}):
            for path in (f'/affiliates/statement/{token}', '/affiliates/statement'):
                page = self.client.get(path).text
                self.assertIn('https://wa.me/2348000000000?text=', page, path)
                self.assertIn('noopener', page)

    def test_the_confirmation_and_welcome_emails_offer_whatsapp(self):
        sent = self.captured_mail(MARKETING_SUPPORT_WHATSAPP='2348000000000')
        self.api_apply(email='chat.apply@example.test', full_name='Chat Apply')
        confirmation = next(html for to, _, html in sent if to == 'chat.apply@example.test')
        self.assertIn('https://wa.me/2348000000000', confirmation)
        applicant = self.db_row("SELECT id FROM affiliates WHERE email = 'chat.apply@example.test'")
        approved = self.approve(applicant['id'])
        sent.clear()
        self.accept(approved)
        welcome = next(html for to, _, html in sent if to == 'chat.apply@example.test')
        self.assertIn('https://wa.me/2348000000000', welcome)

    # -- the application questions ---------------------------------------------------------
    def reset_apply_throttle(self):
        with self.app.app_context():
            get_db().execute("DELETE FROM throttle_hits WHERE bucket LIKE 'affiliate_apply:%'")
            get_db().commit()

    def test_the_answers_are_stored_with_the_application(self):
        response = self.api_apply(email='answers.kept@example.test', state='Lagos', years_with_coops='5 to 10 years',
                                  decision_access='Yes, directly')
        self.assertEqual(response.status_code, 200)
        saved = json.loads(self.db_row("SELECT application_answers FROM affiliates WHERE email = 'answers.kept@example.test'")
                           ['application_answers'])
        self.assertEqual((saved['state'], saved['years_with_coops'], saved['decision_access']),
                         ('Lagos', '5 to 10 years', 'Yes, directly'))

    def test_every_required_question_must_be_answered_and_is_named_in_the_reply(self):
        required = [q for q in application_form.QUESTIONS if q['required']]
        self.assertEqual(len(required), 10)
        for q in required:
            self.reset_apply_throttle()
            blank = [] if q['type'] == 'checkbox' else ''
            response = self.api_apply(email=f"missing.{q['key']}@example.test", **{q['key']: blank})
            self.assertEqual(response.status_code, 400, q['key'])
            self.assertIn(q['label'], response.get_json()['error'])
            self.assertIsNone(self.db_row('SELECT id FROM affiliates WHERE email = ?', f"missing.{q['key']}@example.test"))

    def test_an_answer_that_is_not_one_of_the_choices_is_refused(self):
        for bad in ({'state': 'Atlantis'}, {'years_with_coops': 'Forever'}, {'decision_access': 'Maybe'},
                    {'hours_per_week': 'All day'}, {'role': 'Astronaut'}):
            self.reset_apply_throttle()
            self.assertEqual(self.api_apply(email='bad.choice@example.test', **bad).status_code, 400, bad)
        self.assertIsNone(self.db_row("SELECT id FROM affiliates WHERE email = 'bad.choice@example.test'"))

    def test_the_declaration_and_a_reachable_phone_are_required(self):
        for bad in ({'declaration_accepted': ''}, {'phone': '123'}):
            self.reset_apply_throttle()
            self.assertEqual(self.api_apply(email='declare.check@example.test', **bad).status_code, 400, bad)
        self.assertIsNone(self.db_row("SELECT id FROM affiliates WHERE email = 'declare.check@example.test'"))

    def test_validation_keeps_known_questions_only_and_trims_text(self):
        answers, problem = application_form.validate({**self.valid_answers(), 'unknown_field': 'x',
                                                      'profile_link': '  ' + 'y' * 500})
        self.assertIsNone(problem)
        self.assertNotIn('unknown_field', answers)
        self.assertEqual(len(answers['profile_link']), 200)

    def test_flags_point_at_the_answers_worth_a_second_look(self):
        clean = self.valid_answers(years_with_coops='5 to 10 years', societies_known='6 to 20', coop_office='No')
        self.assertEqual(application_form.flags(clean), [])
        risky = {**clean, 'competing_interest': 'Yes', 'previous_removal': 'Yes', 'coop_office': 'Yes, I hold office now'}
        self.assertEqual(len(application_form.flags(risky)), 3)
        newcomer = {**clean, 'years_with_coops': 'Not yet', 'societies_known': 'None yet'}
        self.assertEqual(len(application_form.flags(newcomer)), 1)                   # no experience and no network

    def test_hq_sees_the_answers_and_the_things_to_check(self):
        self.api_apply(email='risky.applicant@example.test', full_name='Risky Applicant', state='Oyo',
                       years_with_coops='5 to 10 years', societies_known='6 to 20',
                       competing_interest='Yes', previous_removal='Yes', coop_office='Yes, I hold office now')
        page = self.client.get('/hq/affiliates').text
        self.assertIn('Application answers', page)
        self.assertIn('Oyo', page)
        self.assertIn('Check before approving', page)
        self.assertIn('another cooperative software or accounting product', page)
        self.assertIn('3 to check', page)

    def test_the_hq_alert_carries_the_answers_and_flags_but_the_applicants_email_does_not(self):
        sent = self.captured_mail()
        self.api_apply(email='alert.answers@example.test', full_name='Alert Answers', state='Kano', competing_interest='Yes')
        alert = next(html for to, subject, html in sent if to == 'ops@example.test' and 'Alert Answers' in subject)
        for expected in ('Check before approving', 'Their answers', 'Kano', 'another cooperative software or accounting product'):
            self.assertIn(expected, alert)
        confirmation = next(html for to, subject, html in sent if to == 'alert.answers@example.test')
        for private in ('Check before approving', 'Their answers', 'another cooperative software'):
            self.assertNotIn(private, confirmation)

    # -- consent, and the ways an application can arrive ------------------------------------
    def active_lead_with_link(self, name='Team Lead'):
        lead = self.onboard(name, f"{name.lower().replace(' ', '.')}@example.test", tier='lead')
        with self.app.app_context():
            db = get_db()
            token = aff_mod.issue_portal_token(db, lead['id'])
            db.commit()
        return lead, token

    def team_post(self, token, **fields):
        body = {'full_name': 'Assisted Person', 'email': 'assisted.person@example.test', 'phone': '08033334444',
                'consent_on_behalf': '1', 'declaration_accepted': '1', **self.valid_answers(), **fields}
        return self.client.post(f'/affiliates/statement/{token}/onboard', data=body)

    def assert_waiting_for_review(self, row):
        """Whatever the route, a new application is only ever 'applied': no code, no acceptance link, not credited."""
        self.assertEqual(row['status'], 'applied')
        self.assertIsNone(row['code'])
        self.assertIsNone(row['accept_token'])
        self.assertFalse(aff_mod.attributable(row))

    def test_every_application_records_the_consent_and_how_it_arrived(self):
        self.api_apply(email='consent.web@example.test')
        row = self.db_row("SELECT * FROM affiliates WHERE email = 'consent.web@example.test'")
        self.assertEqual((row['privacy_consent_by'], row['submitted_via']), ('applicant', 'website'))
        self.assertEqual(row['privacy_consent_version'], application_form.PRIVACY_NOTICE_VERSION)
        self.assertIsNotNone(row['privacy_consent_at'])
        self.assert_waiting_for_review(row)

    def test_the_website_will_not_take_an_application_without_the_data_protection_consent(self):
        response = self.api_apply(email='no.consent@example.test', consent_accepted='')
        self.assertEqual(response.status_code, 400)
        self.assertIn('Privacy Policy', response.get_json()['error'])
        self.assertIsNone(self.db_row("SELECT id FROM affiliates WHERE email = 'no.consent@example.test'"))

    def test_a_team_lead_can_fill_the_form_in_for_someone_and_it_still_waits_for_review(self):
        sent = self.captured_mail()
        lead, token = self.active_lead_with_link()
        page = self.client.get(f'/affiliates/statement/{token}/onboard')
        self.assertEqual(page.status_code, 200)
        self.assertIn('Privacy Policy', page.text)
        for q in application_form.QUESTIONS:
            self.assertIn(q['label'], page.text, q['key'])                       # the same questions as the public page
        sent.clear()
        self.assertEqual(self.team_post(token).status_code, 302)
        row = self.db_row("SELECT * FROM affiliates WHERE email = 'assisted.person@example.test'")
        self.assert_waiting_for_review(row)
        self.assertEqual((row['submitted_via'], row['submitted_by_affiliate_id'], row['privacy_consent_by']),
                         ('team', lead['id'], f"affiliate:{lead['id']}"))
        self.assertEqual((row['recruited_by'], row['parent_id']), (lead['id'], lead['id']))
        mails = {to: html for to, subject, html in sent}
        self.assertIn('entered for you by', mails['assisted.person@example.test'])        # the applicant is told who did it
        self.assertIn(lead['full_name'], mails['assisted.person@example.test'])
        self.assertIn('/privacy#partners', mails['assisted.person@example.test'])
        self.assertIn(f"Entered by {lead['full_name']}", mails['ops@example.test'])       # and HQ can see it too

    def test_a_team_application_follows_the_same_rules_as_the_website(self):
        lead, token = self.active_lead_with_link('Rules Lead')
        for bad in ({'consent_on_behalf': ''}, {'declaration_accepted': ''}, {'state': 'Atlantis'},
                    {'hours_per_week': ''}, {'phone': '12'}):
            self.assertEqual(self.team_post(token, email='rules.broken@example.test', **bad).status_code, 400, bad)
        self.assertIsNone(self.db_row("SELECT id FROM affiliates WHERE email = 'rules.broken@example.test'"))

    def test_a_team_lead_cannot_credit_the_application_to_someone_else(self):
        lead, token = self.active_lead_with_link('Honest Lead')
        other = self.onboard('Other Partner', 'other.partner@example.test')
        self.team_post(token, email='credit.me@example.test', referrer_code=other['code'])
        row = self.db_row("SELECT * FROM affiliates WHERE email = 'credit.me@example.test'")
        self.assertEqual(row['recruited_by'], lead['id'])

    def test_only_an_active_partner_with_a_live_link_can_onboard_someone(self):
        self.assertEqual(self.client.get('/affiliates/statement/unknown-token/onboard').status_code, 404)
        lead, token = self.active_lead_with_link('Link Lead')
        with self.app.app_context():
            get_db().execute("UPDATE affiliate_portal_tokens SET expires_at = '2020-01-01 00:00:00' WHERE token = ?", (token,))
            get_db().commit()
        self.assertEqual(self.client.get(f'/affiliates/statement/{token}/onboard').status_code, 410)
        self.team(lead['id'], action='suspend')
        with self.app.app_context():
            db = get_db()
            fresh = aff_mod.issue_portal_token(db, lead['id'])
            db.commit()
        self.assertEqual(self.client.get(f'/affiliates/statement/{fresh}/onboard').status_code, 404)
        self.assertEqual(self.team_post(fresh, email='suspended.helper@example.test').status_code, 404)
        self.assertIsNone(self.db_row("SELECT id FROM affiliates WHERE email = 'suspended.helper@example.test'"))
        self.assertNotIn('Onboard a new partner', self.client.get(f'/affiliates/statement/{fresh}').text)

    def test_the_statement_offers_onboarding_to_active_partners(self):
        lead, token = self.active_lead_with_link('Offer Lead')
        page = self.client.get(f'/affiliates/statement/{token}').text
        self.assertIn('Onboard a new partner', page)
        self.assertIn(f'/affiliates/statement/{token}/onboard', page)

    def test_team_onboarding_is_limited_per_partner(self):
        lead, token = self.active_lead_with_link('Busy Lead')
        for i in range(aff_mod.ONBOARD_LIMIT):
            self.assertEqual(self.team_post(token, email=f'busy{i}@example.test').status_code, 302)
        self.assertEqual(self.team_post(token, email='busy-over@example.test').status_code, 429)

    def test_hq_staff_can_enter_an_application_and_it_waits_for_review_like_any_other(self):
        sent = self.captured_mail()
        body = {'full_name': 'Staff Entered', 'email': 'staff.entered@example.test', 'phone': '08055556666',
                'consent_on_behalf': '1', 'declaration_accepted': '1', **self.valid_answers()}
        self.assertEqual(self.client.post('/affiliates/apply', data={**body, 'consent_on_behalf': ''}).status_code, 400)
        self.assertIsNone(self.db_row("SELECT id FROM affiliates WHERE email = 'staff.entered@example.test'"))
        self.assertEqual(self.client.post('/affiliates/apply', data=body).status_code, 302)
        row = self.db_row("SELECT * FROM affiliates WHERE email = 'staff.entered@example.test'")
        self.assert_waiting_for_review(row)
        self.assertEqual(row['submitted_via'], 'staff')
        self.assertIsNotNone(row['submitted_by_user_id'])
        self.assertTrue(row['privacy_consent_by'].startswith('staff:'))
        applicant = next(html for to, subject, html in sent if to == 'staff.entered@example.test')
        self.assertIn('a member of the CoopMS team', applicant)

    def test_the_staff_form_is_for_hq_staff_only(self):
        self.client.get('/logout')
        self.assertIn(self.client.get('/affiliates/apply').status_code, (301, 302, 401, 403, 404))
        body = {'full_name': 'Sneaky', 'email': 'sneaky@example.test', 'phone': '08077778888',
                'consent_on_behalf': '1', 'declaration_accepted': '1', **self.valid_answers()}
        self.assertIn(self.client.post('/affiliates/apply', data=body).status_code, (301, 302, 401, 403, 404))
        self.assertIsNone(self.db_row("SELECT id FROM affiliates WHERE email = 'sneaky@example.test'"))

    def test_hq_register_shows_how_each_application_arrived_and_the_consent(self):
        lead, token = self.active_lead_with_link('Arrival Lead')
        self.team_post(token, full_name='Arrival Team', email='arrival.team@example.test')
        self.api_apply(full_name='Arrival Web', email='arrival.web@example.test')
        page = self.client.get('/hq/affiliates').text
        self.assertIn(f"Entered by {lead['full_name']}", page)
        self.assertIn('Submitted by the applicant on the website', page)
        self.assertIn('Consent to process personal data recorded', page)
        self.assertIn(f"confirmed for the applicant by {lead['full_name']}", page)
        self.assertIn('given by the applicant', page)

    def test_an_application_entered_before_consent_was_recorded_is_labelled_as_such(self):
        route, consent = aff_mod.describe_submission({'submitted_via': None, 'privacy_consent_at': None,
                                                      'privacy_consent_by': None, 'privacy_consent_version': None})
        self.assertIn('website', route)
        self.assertIn('before consent was recorded', consent)


if __name__ == '__main__':
    unittest.main()
