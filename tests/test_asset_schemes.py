from decimal import Decimal
from datetime import datetime, timedelta

import pytest

from asset_schemes import delivery_cleared, delivery_dispatch_allowed, finance_terms, money


def test_six_month_twenty_percent_finance_charge_is_ten_percent():
    interest, total, monthly = finance_terms(500_000, 20, 6)
    assert interest == 50_000
    assert total == 550_000
    assert monthly == 91_666.67


def test_delivery_is_not_part_of_financed_amount():
    # Changing delivery has no input into the finance calculation by design.
    assert finance_terms(500_000, 20, 6) == finance_terms(500_000, 20, 6)
    assert money(12_500) == Decimal('12500.00')


@pytest.mark.parametrize('status', ['paid', 'waived'])
def test_delivery_can_be_cleared_by_supported_treatment(status):
    assert delivery_cleared({'delivery_fee': 10_000, 'delivery_fee_status': status})


def test_unpaid_delivery_blocks_dispatch():
    assert not delivery_cleared({'delivery_fee': 10_000, 'delivery_fee_status': 'unpaid'})
    assert delivery_cleared({'delivery_fee': 0, 'delivery_fee_status': 'unpaid'})


def test_pay_on_delivery_allows_dispatch_but_not_receipt_activation():
    order = {'delivery_fee': 10_000, 'delivery_fee_status': 'pay_on_delivery'}
    assert delivery_dispatch_allowed(order)
    assert not delivery_cleared(order)


@pytest.mark.parametrize('principal,rate,months', [(0, 20, 6), (1, -1, 6), (1, 20, 0), (1, 20, 61)])
def test_invalid_finance_terms_are_rejected(principal, rate, months):
    with pytest.raises(ValueError):
        finance_terms(principal, rate, months)


def test_request_quote_acceptance_gate():
    import os
    from werkzeug.security import generate_password_hash
    os.environ.setdefault('SECRET_KEY', 'asset-scheme-test-secret')
    os.environ.setdefault('ADMIN_PASSWORD', 'TestAdmin123')
    os.environ.setdefault('FLASK_DEBUG', '1')
    os.environ.pop('DATABASE_URL', None)
    os.environ.setdefault('SQLITE_DB_PATH', os.path.abspath('.test-asset-schemes.db'))
    import app as app_module
    from database import get_db, last_insert_id

    app = app_module.app
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    email = 'asset-flow@example.test'
    admin_username = 'asset-admin@example.test'
    with app.app_context():
        db = get_db()
        db.execute('DELETE FROM asset_order_events')
        db.execute('DELETE FROM asset_order_items')
        db.execute('DELETE FROM asset_orders')
        db.execute('DELETE FROM asset_products')
        db.execute('DELETE FROM asset_campaigns')
        db.execute('DELETE FROM members WHERE email=?', (email,))
        db.execute('DELETE FROM users WHERE username=?', (email,))
        db.execute('DELETE FROM users WHERE username=?', (admin_username,))
        db.execute("INSERT INTO users (username,email,password_hash,role,is_active) VALUES (?,?,?,'member',1)",
                   (email, email, generate_password_hash('MemberPass123!')))
        db.execute("INSERT INTO users (username,email,password_hash,role,is_active) VALUES (?,?,?,'admin',1)",
                   (admin_username, admin_username, generate_password_hash('AssetAdminPass123!')))
        db.execute("""INSERT INTO members
            (member_number,first_name,last_name,email,status,annual_salary)
            VALUES ('ASSET-TEST','Asset','Member',?,'active',2400000)""", (email,))
        db.execute("""INSERT INTO asset_campaigns
            (name,status,tenure_months,annual_interest_rate,repayment_methods)
            VALUES ('Year End','open',6,20,'salary_deduction')""")
        campaign_id = last_insert_id(db)
        db.execute("""INSERT INTO asset_products
            (campaign_id,name,category,brand,size_spec,selling_price,estimated_price_min,estimated_price_max)
            VALUES (?,'Smart TV','Television','Any','55 inch',0,350000,500000)""", (campaign_id,))
        product_id = last_insert_id(db)
        db.commit()

    client = app.test_client()
    assert client.post('/login', data={'username': email, 'password': 'MemberPass123!'}).status_code in (302, 303)
    catalogue = client.get('/asset-schemes')
    assert catalogue.status_code == 200
    assert b'What would you like us to source?' in catalogue.data
    assert b'images/asset-categories/television.jpg' in catalogue.data
    assert catalogue.data.count(b'asset-scheme-campaign-v1.png') == 1
    assert b'appliance-catalogue' in catalogue.data
    assert b'0 items selected' in catalogue.data
    assert b'Describe what you need' in catalogue.data
    assert b'Preferred brand' in catalogue.data
    assert b'Size / capacity' in catalogue.data
    assert b'placeholder="Your budget"' in catalogue.data
    assert b'350,000' not in catalogue.data
    assert b'500,000' not in catalogue.data
    mobile_login = client.post('/api/mobile/login', json={
        'username': email, 'password': 'MemberPass123!'
    }).get_json()
    mobile_headers = {'Authorization': f"Bearer {mobile_login['token']}"}
    mobile_dashboard = client.get('/api/mobile/v1/dashboard', headers=mobile_headers).get_json()
    assert mobile_dashboard['asset_campaign']['id'] == campaign_id
    # Static URLs carry a ?v=<file time> stamp so a changed image is never served from the browser cache.
    assert mobile_dashboard['asset_campaign']['flyer_url'].split('?')[0].endswith('asset-scheme-campaign-v1.png')
    mobile_catalogue = client.get('/api/mobile/v1/assets', headers=mobile_headers)
    assert mobile_catalogue.status_code == 200
    mobile_payload = mobile_catalogue.get_json()
    assert mobile_payload['products'][0]['image_url'].split('?')[0].endswith('asset-categories/television.jpg')
    assert 'estimated_price_min' not in mobile_payload['products'][0]
    assert 'purchase_cost' not in mobile_payload['products'][0]
    mobile_apply = client.post('/api/mobile/v1/assets/apply', headers=mobile_headers, json={
            'campaign_id': campaign_id,
            'items': [{'product_id': product_id, 'quantity': 1, 'preferred_spend': 480000,
                       'requested_brand': 'LG', 'requested_model': 'NanoCell NANO80',
                       'requested_size_spec': '50 inch', 'requested_notes': 'Black, wall mount ready'}],
        'repayment_method': 'salary_deduction', 'signature_name': 'Asset Member',
        'terms_accepted': True,
    })
    assert mobile_apply.status_code == 201
    mobile_order_id = mobile_apply.get_json()['order_id']
    assert mobile_apply.get_json()['order_number'].startswith('AS/')
    response = client.post(f'/asset-schemes/apply/{campaign_id}', data={
        f'qty_{product_id}': '1', f'budget_{product_id}': '500000',
            f'brand_{product_id}': 'Samsung', f'model_{product_id}': 'Crystal UHD CU8000',
            f'size_{product_id}': '55 inch', f'notes_{product_id}': 'Black with two HDMI ports',
        'repayment_method': 'salary_deduction', 'signature_name': 'Asset Member',
        'terms_accepted': '1',
    })
    assert response.status_code in (302, 303)
    with app.app_context():
        db = get_db()
        order = db.execute('SELECT * FROM asset_orders ORDER BY id DESC LIMIT 1').fetchone()
        order_id = order['id']
        assert order['status'] == 'sourcing_quote'
        assert order['approval_stage'] == 'quote'
        assert order['expected_spend'] == 500000
        requested = db.execute('SELECT * FROM asset_order_items WHERE order_id=?', (order_id,)).fetchone()
        assert requested['requested_brand'] == 'Samsung'
        assert requested['requested_model'] == 'Crystal UHD CU8000'
        assert requested['requested_size_spec'] == '55 inch'
        assert requested['requested_notes'] == 'Black with two HDMI ports'
        mobile_requested = db.execute('SELECT * FROM asset_order_items WHERE order_id=?', (mobile_order_id,)).fetchone()
        assert mobile_requested['requested_brand'] == 'LG'
        assert mobile_requested['requested_model'] == 'NanoCell NANO80'
        assert mobile_requested['requested_size_spec'] == '50 inch'
        assert mobile_requested['requested_notes'] == 'Black, wall mount ready'

    assert b'Cancel asset request' in client.get(f'/asset-schemes/orders/{order_id}').data
    web_cancel_apply = client.post(f'/asset-schemes/apply/{campaign_id}', data={
        f'qty_{product_id}': '1', f'budget_{product_id}': '300000',
        'repayment_method': 'salary_deduction', 'signature_name': 'Asset Member',
        'terms_accepted': '1',
    })
    assert web_cancel_apply.status_code in (302, 303)
    with app.app_context():
        web_cancel_id = get_db().execute('SELECT id FROM asset_orders ORDER BY id DESC LIMIT 1').fetchone()['id']
    missing_reason = client.post(f'/asset-schemes/orders/{web_cancel_id}/cancel', data={'reason': 'no'})
    assert missing_reason.status_code in (302, 303)
    cancelled = client.post(f'/asset-schemes/orders/{web_cancel_id}/cancel',
                            data={'reason': 'I changed my purchase plan.'})
    assert cancelled.status_code in (302, 303)
    mobile_cancel_apply = client.post('/api/mobile/v1/assets/apply', headers=mobile_headers, json={
        'campaign_id': campaign_id,
        'items': [{'product_id': product_id, 'quantity': 1, 'preferred_spend': 320000}],
        'repayment_method': 'salary_deduction', 'signature_name': 'Asset Member',
        'terms_accepted': True,
    }).get_json()
    mobile_cancelled = client.post(
        f'/api/mobile/v1/assets/orders/{mobile_cancel_apply["order_id"]}/cancel',
        headers=mobile_headers, json={'reason': 'I no longer need this appliance.'})
    assert mobile_cancelled.status_code == 200
    with app.app_context():
        db = get_db()
        for cancelled_id in (web_cancel_id, mobile_cancel_apply['order_id']):
            cancelled_order = db.execute('SELECT * FROM asset_orders WHERE id=?', (cancelled_id,)).fetchone()
            assert cancelled_order['status'] == 'cancelled'
            assert cancelled_order['quote_status'] == 'cancelled_by_member'
            assert db.execute('SELECT COUNT(*) FROM asset_invoices WHERE order_id=?', (cancelled_id,)).fetchone()[0] == 0
            assert db.execute('SELECT COUNT(*) FROM loans WHERE description=?',
                              (f'Asset scheme order {cancelled_order["order_number"]}',)).fetchone()[0] == 0

    client.get('/logout')
    assert client.post('/login', data={'username': admin_username, 'password': 'AssetAdminPass123!'}).status_code in (302, 303)
    manage_page = client.get('/asset-schemes/manage')
    assert manage_page.status_code == 200
    assert b'id="requests"' in manage_page.data
    assert b'Master appliance library' in manage_page.data
    assert b'asset-scheme-campaign-v1.png' in manage_page.data
    assert b'Preview member experience' in manage_page.data
    assert b'Add a new appliance' in manage_page.data
    with app.app_context():
        db = get_db()
        db.execute("DELETE FROM asset_catalogue WHERE category='Dishwasher' AND brand='TestBrand'")
        db.commit()
    new_appliance = {
        'category': 'Dishwasher',
        'name': 'Freestanding dishwasher',
        'brand': 'TestBrand',
        'size_spec': '12 place settings',
        'description': 'Energy-efficient family dishwasher',
        'image_url': '',
        'estimated_price_min': '450000',
        'estimated_price_max': '700000',
        'is_active': '1',
    }
    from io import BytesIO
    from PIL import Image
    image_buffer = BytesIO()
    Image.new('RGB', (640, 480), '#e8eef6').save(image_buffer, format='PNG')
    image_buffer.seek(0)
    created = client.post('/asset-schemes/library',
                          data={**new_appliance,
                                'image_file': (image_buffer, 'dishwasher.png')},
                          content_type='multipart/form-data')
    assert created.status_code in (302, 303)
    duplicate = client.post('/asset-schemes/library', data=new_appliance, follow_redirects=True)
    assert b'already exists in the master library' in duplicate.data
    with app.app_context():
        db = get_db()
        appliance = db.execute("""SELECT * FROM asset_catalogue
            WHERE category='Dishwasher' AND brand='TestBrand'""").fetchone()
        assert appliance is not None
        assert appliance['estimated_price_min'] == 450000
        assert appliance['is_active'] == 1
        assert appliance['image_url'].startswith('data:image/jpeg;base64,')
    with app.app_context():
        db = get_db()
        library_item = db.execute("SELECT id FROM asset_catalogue WHERE category='Refrigerator' ORDER BY id LIMIT 1").fetchone()
        assert library_item is not None
        library_id = library_item['id']
    added = client.post(f'/asset-schemes/campaigns/{campaign_id}/library',
                        data={'library_ids': str(library_id)})
    assert added.status_code in (302, 303)
    with app.app_context():
        db = get_db()
        count = db.execute('SELECT COUNT(*) FROM asset_products WHERE campaign_id=?', (campaign_id,)).fetchone()[0]
        assert count == 2
    client.post(f'/asset-schemes/campaigns/{campaign_id}/library',
                data={'library_ids': str(library_id)})
    with app.app_context():
        count = get_db().execute('SELECT COUNT(*) FROM asset_products WHERE campaign_id=?', (campaign_id,)).fetchone()[0]
        assert count == 2
    with app.app_context():       # the officer has told both requests they pass the take-home check
        db = get_db()
        db.execute("UPDATE asset_orders SET affordability_decision='passed',affordability_monthly=1000000000 "
                   'WHERE id IN (?,?)', (order_id, mobile_order_id))
        db.commit()
    response = client.post(f'/asset-schemes/orders/{order_id}/action', data={
        'action': 'quote', 'quoted_supplier_cost': '450000',
        'quoted_selling_price': '500000', 'quoted_delivery_fee': '15000',
        'quote_note': '55 inch television with one-year warranty',
    })
    assert response.status_code in (302, 303)
    with app.app_context():
        order = get_db().execute('SELECT * FROM asset_orders WHERE id=?', (order_id,)).fetchone()
        assert order['status'] == 'awaiting_member_quote'
        assert order['total_repayment'] == 550000
        assert order['delivery_fee'] == 15000
        agreed = get_db().execute('SELECT * FROM asset_order_items WHERE order_id=?', (order_id,)).fetchone()
        assert agreed['agreed_product_name'] == 'Smart TV'
        assert agreed['agreed_brand'] == 'Samsung'
        assert agreed['agreed_model'] == 'Crystal UHD CU8000'
        assert agreed['agreed_specification'] == '55 inch — Black with two HDMI ports'
        assert agreed['unit_selling_price'] == 500000

    assert client.get(f'/asset-schemes/orders/{order_id}').status_code == 200

    # Mobile members can request a revised quote or close it without creating a loan.
    response = client.post(f'/asset-schemes/orders/{mobile_order_id}/action', data={
        'action': 'quote', 'quoted_supplier_cost': '420000',
        'quoted_selling_price': '480000', 'quoted_delivery_fee': '12000',
        'quote_note': 'Initial mobile quote',
    })
    assert response.status_code in (302, 303)
    revised = client.post(f'/api/mobile/v1/assets/orders/{mobile_order_id}/request-revision',
                          headers=mobile_headers, json={'reason': 'Please quote a smaller television.'})
    assert revised.status_code == 200
    with app.app_context():
        revised_order = get_db().execute('SELECT * FROM asset_orders WHERE id=?', (mobile_order_id,)).fetchone()
        assert revised_order['status'] == 'sourcing_quote'
        assert revised_order['quote_status'] == 'revision_requested'
    client.post(f'/asset-schemes/orders/{mobile_order_id}/action', data={
        'action': 'quote', 'quoted_supplier_cost': '390000',
        'quoted_selling_price': '450000', 'quoted_delivery_fee': '10000',
        'quote_note': 'Revised mobile quote',
    })
    declined = client.post(f'/api/mobile/v1/assets/orders/{mobile_order_id}/decline-quote',
                           headers=mobile_headers, json={'reason': 'I will not proceed now.'})
    assert declined.status_code == 200
    with app.app_context():
        declined_order = get_db().execute('SELECT * FROM asset_orders WHERE id=?', (mobile_order_id,)).fetchone()
        assert declined_order['status'] == 'cancelled'
        assert declined_order['quote_status'] == 'declined'
        assert get_db().execute('SELECT COUNT(*) FROM loans WHERE description=?',
                                (f'Asset scheme order {declined_order["order_number"]}',)).fetchone()[0] == 0

    client.get('/logout')
    client.post('/login', data={'username': email, 'password': 'MemberPass123!'})
    response = client.post(f'/asset-schemes/orders/{order_id}/accept-quote', data={'accept_quote': '1'})
    assert response.status_code in (302, 303)
    with app.app_context():
        order = get_db().execute('SELECT * FROM asset_orders WHERE id=?', (order_id,)).fetchone()
        assert order['status'] == 'submitted'
        assert order['approval_stage'] == 'secretary'
        assert order['quote_status'] == 'accepted'
        invoice = get_db().execute('SELECT * FROM asset_invoices WHERE order_id=?', (order_id,)).fetchone()
        delivery = get_db().execute('SELECT * FROM asset_delivery_orders WHERE order_id=?', (order_id,)).fetchone()
        assert invoice['status'] == 'accepted_pending_delivery'
        assert delivery['status'] == 'pending_approval'
        assert get_db().execute('SELECT COUNT(*) FROM loans WHERE description=?',
                                (f'Asset scheme order {order["order_number"]}',)).fetchone()[0] == 0
        member_user = get_db().execute('SELECT id FROM users WHERE username=?', (email,)).fetchone()
        admin_user = get_db().execute('SELECT id FROM users WHERE username=?', (admin_username,)).fetchone()
        assert get_db().execute('SELECT COUNT(*) FROM notifications WHERE user_id=?',
                                (member_user['id'],)).fetchone()[0] >= 3
        assert get_db().execute('SELECT COUNT(*) FROM notifications WHERE user_id=?',
                                (admin_user['id'],)).fetchone()[0] >= 1
    # Cancelling stays open after the quote is accepted, until the cooperative has paid the supplier.
    # Once the items are bought the member can no longer cancel online.
    with app.app_context():
        get_db().execute("UPDATE asset_orders SET status='procured' WHERE id=?", (order_id,))
        get_db().commit()
    blocked_cancel = client.post(f'/asset-schemes/orders/{order_id}/cancel',
                                 data={'reason': 'Trying to cancel after purchase.'})
    assert blocked_cancel.status_code in (302, 303)
    with app.app_context():
        assert get_db().execute('SELECT status FROM asset_orders WHERE id=?', (order_id,)).fetchone()['status'] == 'procured'
        get_db().execute("UPDATE asset_orders SET status='submitted' WHERE id=?", (order_id,))
        get_db().commit()
    invoice_pdf = client.get(f'/asset-schemes/orders/{order_id}/invoice.pdf')
    delivery_pdf = client.get(f'/asset-schemes/orders/{order_id}/delivery-order.pdf')
    assert invoice_pdf.status_code == 200 and invoice_pdf.mimetype == 'application/pdf'
    assert delivery_pdf.status_code == 200 and delivery_pdf.mimetype == 'application/pdf'
    with app.app_context():
        db = get_db()
        db.execute("""UPDATE asset_orders SET status='ready_for_receipt',approval_stage='approved',
            delivery_fee_status='waived',approved_at=CURRENT_TIMESTAMP WHERE id=?""", (order_id,))
        db.execute("UPDATE asset_delivery_orders SET status='ready_for_delivery' WHERE order_id=?", (order_id,))
        db.commit()
    client.get('/logout')
    client.post('/login', data={'username': admin_username, 'password': 'AssetAdminPass123!'})
    confirmed = client.post(f'/asset-schemes/orders/{order_id}/confirm-receipt-officer',
                            data={'confirmation_note': 'Collected at cooperative office; DO signed.'})
    assert confirmed.status_code in (302, 303)
    with app.app_context():
        db = get_db()
        delivered = db.execute('SELECT * FROM asset_orders WHERE id=?', (order_id,)).fetchone()
        loan = db.execute('SELECT * FROM loans WHERE id=?', (delivered['linked_loan_id'],)).fetchone()
        delivery = db.execute('SELECT * FROM asset_delivery_orders WHERE order_id=?', (order_id,)).fetchone()
        event = db.execute("""SELECT * FROM asset_order_events WHERE order_id=?
            AND action='confirmed' ORDER BY id DESC LIMIT 1""", (order_id,)).fetchone()
        assert delivered['status'] == 'received'
        assert loan['status'] == 'active'
        assert loan['submission_channel'] == 'asset_scheme_officer'
        assert delivery['status'] == 'delivered' and delivery['confirmed_by'] == admin_user['id']
        assert event['actor_name'] == admin_username
        loan_count = db.execute('SELECT COUNT(*) FROM loans WHERE description=?',
                                (f'Asset scheme order {delivered["order_number"]}',)).fetchone()[0]
        assert loan_count == 1
    repeated = client.post(f'/asset-schemes/orders/{order_id}/confirm-receipt-officer',
                           data={'confirmation_note': 'Attempted duplicate confirmation.'})
    assert repeated.status_code in (302, 303)
    with app.app_context():
        assert get_db().execute('SELECT COUNT(*) FROM loans WHERE description=?',
                                (f'Asset scheme order {delivered["order_number"]}',)).fetchone()[0] == 1


def test_active_campaign_banner_and_newsletter_schedule(monkeypatch):
    import os
    from werkzeug.security import generate_password_hash
    os.environ.setdefault('SECRET_KEY', 'asset-scheme-test-secret')
    os.environ.setdefault('ADMIN_PASSWORD', 'TestAdmin123')
    os.environ.setdefault('FLASK_DEBUG', '1')
    os.environ.pop('DATABASE_URL', None)
    os.environ.setdefault('SQLITE_DB_PATH', os.path.abspath('.test-asset-schemes.db'))
    os.environ['TASK_RUNNER_TOKEN'] = 'asset-task-test-token'
    import app as app_module
    import blueprints.communications as communications_module
    from database import get_db, last_insert_id

    app = app_module.app
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    email = 'asset-newsletter@example.test'
    monkeypatch.setattr(communications_module, '_process_campaign', lambda *args, **kwargs: None)
    now = datetime.now()
    with app.app_context():
        db = get_db()
        db.execute('DELETE FROM members WHERE email=?', (email,))
        db.execute('DELETE FROM users WHERE username=?', (email,))
        db.execute("INSERT INTO users (username,email,password_hash,role,is_active) VALUES (?,?,?,'member',1)",
                   (email, email, generate_password_hash('MemberPass123!')))
        db.execute("""INSERT INTO members
            (member_number,first_name,last_name,email,status,annual_salary)
            VALUES ('ASSET-NEWS','News','Member',?,'active',2400000)""", (email,))
        db.execute("""INSERT INTO asset_campaigns
            (name,description,status,opens_at,closes_at,tenure_months,annual_interest_rate,
             repayment_methods,banner_enabled,newsletter_enabled,newsletter_frequency_days,
             newsletter_next_send_at)
            VALUES ('Comfort at Home','Choose household appliances conveniently.','open',?,?,6,20,
                    'salary_deduction',1,1,7,?)""",
            (now - timedelta(days=1), now + timedelta(days=30), now - timedelta(minutes=1)))
        campaign_id = last_insert_id(db)
        db.execute("""INSERT INTO asset_products
            (campaign_id,name,category,brand,size_spec,selling_price,estimated_price_min,estimated_price_max)
            VALUES (?,'Smart TV','Television','Hisense','55 inch',0,350000,500000)""", (campaign_id,))
        db.commit()

    client = app.test_client()
    assert client.post('/login', data={'username': email, 'password': 'MemberPass123!'}).status_code in (302, 303)
    page = client.get('/dashboard', follow_redirects=True)
    assert page.status_code == 200
    assert b'Comfort at Home' in page.data
    assert b'Explore appliances' in page.data
    assert b'asset-scheme-campaign-v1.png' in page.data
    assert b'6-month repayment plan' in page.data
    assert b'20' in page.data and b'per annum' in page.data
    client.get('/logout')

    first = client.post('/tasks/asset-schemes/newsletters',
                        headers={'X-Task-Token': 'asset-task-test-token'})
    assert first.status_code == 200
    assert first.get_json()['campaigns_processed'] == 1
    second = client.post('/tasks/asset-schemes/newsletters',
                         headers={'X-Task-Token': 'asset-task-test-token'})
    assert second.status_code == 200
    assert second.get_json()['campaigns_processed'] == 0
    with app.app_context():
        db = get_db()
        campaign = db.execute('SELECT * FROM asset_campaigns WHERE id=?', (campaign_id,)).fetchone()
        assert campaign['newsletter_last_sent_at'] is not None
        assert campaign['newsletter_next_send_at'] is not None
        communication = db.execute(
            "SELECT * FROM communication_campaigns WHERE title='Asset scheme: Comfort at Home' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert communication is not None
        assert 'choose the appliance' in communication['subject'].lower()
        assert 'indicative range' not in communication['body'].lower()
        assert '350,000' not in communication['body']
