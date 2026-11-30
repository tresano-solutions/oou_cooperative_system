import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('vps_generate', ROOT / 'deploy/vps/generate.py')
generate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(generate)


class LandingSignInTests(unittest.TestCase):
    def test_landing_routes_only_exact_tenant_lookup_to_backend(self):
        with patch.object(generate, 'landing_domain', return_value='cooperativems.com'), patch.object(generate, 'landing_api_client', return_value='hq'):
            result = generate.render_caddyfile([])
        self.assertIn('@tenant_lookup path /api/mobile/v1/tenants/resolve', result)
        self.assertIn('reverse_proxy @tenant_lookup app-hq:8000', result)
        self.assertIn('try_files {path} {path}.html {path}/index.html', result)

    def test_affiliate_pages_are_served_on_the_public_domain_without_exposing_admin_routes(self):
        with patch.object(generate, 'landing_domain', return_value='cooperativems.com'), patch.object(generate, 'landing_api_client', return_value='hq'):
            result = generate.render_caddyfile([])
        site = result[result.index('cooperativems.com, www.cooperativems.com'):]
        site = site[:site.index('\n}\n')]
        self.assertIn('@affiliate_pages path /affiliates/statement /affiliates/accept/* /affiliates/statement/*', site)
        self.assertNotIn('/affiliates/apply', site)          # applicants use the public /partners page instead
        self.assertIn('@marketing_api path /api/marketing/*', site)    # which submits here
        self.assertIn('reverse_proxy @affiliate_pages app-hq:8000', site)
        self.assertIn('@app_assets path /static/css/* /static/js/* /static/icons/* /static/images/* /static/favicon.svg', site)
        # Nothing wider than that: no wildcard over the whole affiliate area, the whole static
        # folder (which can hold uploads), or the administration routes.
        for forbidden in ('path /affiliates/*', 'path /static/*', '/hq/', '/hq*', '/login', '/marketing/'):
            self.assertNotIn(forbidden, site.replace('@marketing_api path /api/marketing/*', ''))

    def test_the_public_site_links_to_the_application_page_without_naming_the_admin_host(self):
        html = (ROOT / 'deploy/vps/landing/index.html').read_text(encoding='utf-8')
        self.assertIn('<a href="/partners">Become a partner</a>', html)
        self.assertIn('<a href="/partners">Partners</a>', html)
        self.assertNotIn('hq.cooperativems.com', html)

    def test_the_partner_page_is_a_public_indexable_marketing_page(self):
        html = (ROOT / 'deploy/vps/landing/partners.html').read_text(encoding='utf-8')
        self.assertIn('<link rel="canonical" href="https://www.cooperativems.com/partners">', html)
        self.assertIn('<meta name="robots" content="index, follow', html)
        self.assertNotIn('noindex', html)
        self.assertIn('<title>Become a CoopMS Partner', html)
        sitemap = (ROOT / 'deploy/vps/landing/sitemap.xml').read_text(encoding='utf-8')
        self.assertIn('https://www.cooperativems.com/partners', sitemap)

    def test_the_partner_page_does_not_publish_rates_or_the_admin_host(self):
        import re
        html = (ROOT / 'deploy/vps/landing/partners.html').read_text(encoding='utf-8')
        visible = re.sub(r'<(style|script)\b.*?</\1>', '', html, flags=re.S | re.I)
        self.assertNotRegex(visible, r'\d\s*%')                      # no percentages anywhere in the text
        for word in ('per cent', 'percent', 'commission rate', 'override', 'pool', 'team lead share'):
            self.assertNotIn(word, visible.lower())
        self.assertNotIn('hq.cooperativems.com', html)
        self.assertIn('not published on this page', html)            # says the terms are private

    def test_the_partner_form_submits_to_the_public_endpoint_with_the_fields_it_expects(self):
        import re
        html = (ROOT / 'deploy/vps/landing/partners.html').read_text(encoding='utf-8')
        self.assertIn('data-endpoint="/api/marketing/affiliate-applications"', html)
        for field in ('full_name', 'email', 'phone', 'role', 'referrer_code', 'about', 'consent_accepted', 'company_website'):
            self.assertRegex(html, rf'name="{field}"')
        # The endpoint must sit under the one prefix the public site forwards to the app.
        self.assertTrue(re.search(r'data-endpoint="(/api/marketing/[^"]+)"', html))

    def test_the_partner_page_offers_whatsapp_chat_safely(self):
        import re
        html = (ROOT / 'deploy/vps/landing/partners.html').read_text(encoding='utf-8')
        links = re.findall(r'<a [^>]*href="https://wa\.me/2348071090281\?text=[^"]+"[^>]*>', html)
        self.assertGreaterEqual(len(links), 3)                      # the floating button, the form note and the footer
        for tag in links:
            self.assertIn('target="_blank"', tag)
            self.assertIn('rel="noopener noreferrer"', tag)
        self.assertIn('aria-label="Chat with the CoopMS partner team on WhatsApp"', html)
        self.assertIn('<symbol id="i-chat"', html)                  # the icon the button uses is defined on the page

    def test_the_partner_form_asks_exactly_the_questions_in_the_question_list(self):
        import html as htmllib
        import sys
        sys.path.insert(0, str(ROOT))
        import affiliate_application as form
        page = (ROOT / 'deploy/vps/landing/partners.html').read_text(encoding='utf-8')
        for q in form.QUESTIONS:
            self.assertIn(f'name="{q["key"]}"', page, q['key'])
            self.assertIn(htmllib.escape(q['label'], quote=True), page, q['key'])
            for option in q.get('options', ()):
                self.assertIn(htmllib.escape(option, quote=True), page, (q['key'], option))
        self.assertIn('name="declaration_accepted"', page)

    def test_the_partner_form_asks_for_no_bank_or_identity_details(self):
        import re
        page = (ROOT / 'deploy/vps/landing/partners.html').read_text(encoding='utf-8')
        names = {n.lower() for n in re.findall(r'<(?:input|select|textarea)[^>]*\bname="([^"]+)"', page)}
        self.assertIn('full_name', names)
        for forbidden in ('bank', 'account', 'bvn', 'nin', 'birth', 'dob', 'password', 'passport', 'id_number', 'salary'):
            self.assertFalse([n for n in names if forbidden in n], forbidden)

    def test_the_committed_partner_page_is_up_to_date_with_its_source_and_questions(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('build_partners_page', ROOT / 'scripts/build_partners_page.py')
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        committed = (ROOT / 'deploy/vps/landing/partners.html').read_text(encoding='utf-8').replace('\r\n', '\n')
        self.assertEqual(builder.build(), committed,
                         'partners.html is out of date: run python scripts/build_partners_page.py')

    def test_the_partner_page_shows_the_consent_wording_that_is_recorded(self):
        import html as htmllib
        import sys
        sys.path.insert(0, str(ROOT))
        import affiliate_application as form
        page = (ROOT / 'deploy/vps/landing/partners.html').read_text(encoding='utf-8')
        self.assertIn(htmllib.escape(form.CONSENT_APPLICANT, quote=True), page)
        self.assertIn(htmllib.escape(form.DECLARATION_APPLICANT, quote=True), page)
        self.assertIn('href="/privacy#partners"', page)
        self.assertIn('name="consent_accepted"', page)

    def test_the_privacy_policy_covers_partner_applicants(self):
        import re
        policy = (ROOT / 'deploy/vps/landing/privacy.html').read_text(encoding='utf-8')
        self.assertIn('<section id="partners">', policy)
        self.assertIn('href="#partners"', policy)                    # in the contents list
        for phrase in ('withdraw your consent', 'privacy@cooperativems.com', 'When someone applies for you',
                       'do not ask for bank details'):
            self.assertIn(phrase, policy)
        self.assertEqual(re.findall(r'<h2>(\d+)\.', policy), [str(n) for n in range(1, 16)])   # sections 1 to 15, in order

    def test_the_partner_page_structured_data_is_valid_json_and_matches_the_visible_faq(self):
        import json, re
        html = (ROOT / 'deploy/vps/landing/partners.html').read_text(encoding='utf-8')
        block = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S).group(1)
        data = json.loads(block)
        questions = [e['name'] for e in data['@graph'][1]['mainEntity']]
        self.assertEqual(len(questions), 8)
        for question in questions:
            self.assertIn(f'<summary>{question}</summary>', html)

    def test_home_signin_is_not_an_email_link(self):
        html = (ROOT / 'deploy/vps/landing/index.html').read_text(encoding='utf-8')
        self.assertIn('href="/sign-in">Sign in</a>', html)
        self.assertNotIn('CoopMS%20sign-in%20help', html)

    def test_no_public_client_directory_or_tracking_on_signin(self):
        html = (ROOT / 'deploy/vps/landing/sign-in.html').read_text(encoding='utf-8')
        for forbidden in ('smtcoop', 'ooucoop', 'googletagmanager', 'type="password"'):
            self.assertNotIn(forbidden, html)
        self.assertIn('noindex, nofollow', html)


if __name__ == '__main__':
    unittest.main()
