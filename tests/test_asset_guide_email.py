"""The 'how to request an asset' email: step layout, safe images, and the real send path.
Run separately: isolated database."""
import os
import re
import tempfile
import unittest
import uuid
from unittest.mock import patch

_directory = tempfile.TemporaryDirectory(prefix='asset-guide-email-', dir=os.path.abspath('outputs'))
os.environ['SQLITE_DB_PATH'] = os.path.join(_directory.name, 'test.db')
os.environ.pop('DATABASE_URL', None)
os.environ['SECRET_KEY'] = 'asset-guide-email-test-key'
os.environ['ADMIN_PASSWORD'] = 'TestAdmin123'
os.environ['FLASK_DEBUG'] = '1'

from app import app
from blueprints import communications as comms
from database import get_db, last_insert_id

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = 'https://coop.example.test'
PRESET = comms.MESSAGE_PRESETS['asset_how_to_apply']


def render(body, site=SITE):
    return comms._body_to_html(comms._render_message(body, {'site_url': site, 'portal_link': site + '/member/portal',
                                                            'first_name': 'Ada'}), 'Heading', site)


class Content(unittest.TestCase):
    def test_the_message_says_only_requests_made_in_the_app_are_treated(self):
        text = PRESET['body'].lower()
        self.assertIn('only when they are made in the app', text)
        for channel in ('phone call', 'email', 'whatsapp', 'in person'):
            self.assertIn(channel, text)
        self.assertIn('only requests made in the app', text.split('step 8')[1])      # said again at the end
        self.assertIn('only requests made in the app', PRESET['subject'].lower())
        self.assertEqual(PRESET['audience'], 'active')

    def test_every_picture_the_email_uses_exists(self):
        urls = re.findall(r'Image: \{site_url\}(/static/\S+)', PRESET['body'])
        self.assertEqual(len(urls), 8)
        for path in urls:
            self.assertTrue(os.path.isfile(os.path.join(ROOT, path.lstrip('/'))), path)

    def test_pictures_are_light_enough_for_mobile_data(self):
        folder = os.path.join(ROOT, 'static', 'help', 'asset-request')
        total = sum(os.path.getsize(os.path.join(folder, name)) for name in os.listdir(folder))
        self.assertLess(total, 1_000_000)


class Rendering(unittest.TestCase):
    def test_steps_important_box_and_images_render(self):
        html = render(PRESET['body'])
        self.assertEqual(html.count('border-radius:17px'), 8)            # eight numbered steps
        self.assertIn('<strong>Important:</strong>', html)
        self.assertEqual(html.count('<img'), 8)
        self.assertIn(f'src="{SITE}/static/help/asset-request/step-1-sign-in.png"', html)
        self.assertIn('alt="The sign-in page"', html)
        self.assertNotIn('{', html)                                       # no placeholder left unfilled

    def test_an_image_from_another_site_or_folder_is_dropped(self):
        for url in ('https://evil.example/pixel.png', SITE + '/uploads/secret.png', SITE + '/static/../x.png',
                    SITE + '/static/a.png"onerror="x'):
            html = render(f'Image: {url} | alt | 300')
            self.assertNotIn('<img', html, url)
        self.assertIn('<img', render(f'Image: {SITE}/static/help/asset-request/step-6-request-sent.png | ok | 300'))

    def test_no_site_address_means_no_images(self):
        self.assertNotIn('<img', render(f'Image: {SITE}/static/a.png | x', site=''))

    def test_text_in_these_lines_is_escaped(self):
        html = render('Step 1: <script>alert(1)</script>\nImportant: <b>hi</b>')
        self.assertNotIn('<script>', html)
        self.assertNotIn('<b>hi</b>', html)

    def test_older_messages_look_exactly_as_before(self):
        html = render(comms.MESSAGE_PRESETS['general_notice']['body'])
        self.assertNotIn('<img', html)
        self.assertNotIn('border-radius:17px', html)
        self.assertIn('Open Member Portal', html)

    def test_site_address_is_taken_from_the_portal_link(self):
        self.assertEqual(comms._site_url('https://coop.example.test/member/portal'), 'https://coop.example.test')
        self.assertEqual(comms._site_url('/member/portal'), '')
        self.assertEqual(comms._site_url(''), '')


class Sending(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.client = app.test_client()
        self.tag = uuid.uuid4().hex[:8]
        with app.app_context():
            db = get_db()
            db.execute("""INSERT INTO members (member_number,first_name,last_name,email,status)
                VALUES (?,?,?,?,'active')""", (f'AG-{self.tag}', 'Ada', 'Guide', f'ada-{self.tag}@example.test'))
            self.member_id = last_insert_id(db)
            db.commit()
        self.client.post('/login', data={'username': 'admin', 'password': 'TestAdmin123'})

    def test_the_guide_is_offered_and_goes_out_with_working_picture_links(self):
        composer = self.client.get('/communications/new')
        self.assertIn(b'Asset scheme: how to request', composer.data)
        sent = []
        with patch('blueprints.communications.send_email', side_effect=lambda to, subject, html, text='': sent.append((to, subject, html)) or True):
            self.client.post('/communications/new', data={
                'title': PRESET['title'], 'audience': 'selected', 'channel': 'email', 'member_ids': [str(self.member_id)],
                'subject': PRESET['subject'], 'body': PRESET['body']}, follow_redirects=True)
        self.assertEqual(len(sent), 1)
        to, subject, html = sent[0]
        self.assertEqual(to, f'ada-{self.tag}@example.test')
        self.assertIn('only requests made in the app', subject.lower())
        self.assertIn('Dear Ada', html)
        self.assertEqual(html.count('<img'), 8)
        for path in re.findall(r'src="https?://[^/"]+(/static/[^"]+)"', html):
            served = self.client.get(path)
            self.assertEqual(served.status_code, 200, path)                     # the picture is really served
            served.close()


if __name__ == '__main__':
    unittest.main()
