import re
from datetime import datetime
from html import escape
from urllib.parse import urlsplit

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from database import get_db, last_insert_id
from email_service import send_email, run_in_background
from utils import audit, member_savings_balance, role_required
from money import cur_code

communications = Blueprint('communications', __name__, url_prefix='/communications')


AUDIENCES = {
    'active': 'All active members',
    'incomplete_profile': 'Members with incomplete profile',
    'with_loan_balance': 'Members with active loan balance',
    'no_savings_this_month': 'Members with no savings this month',
    'selected': 'Selected members',
}


MESSAGE_PRESETS = {
    'profile_update': {
        'label': 'Profile update reminder',
        'audience': 'incomplete_profile',
        'title': 'Profile update reminder',
        'subject': 'Action required: complete your cooperative profile',
        'body': (
            'Dear {first_name},\n\n'
            'Please review your CoopMS member profile and complete any outstanding information required for your cooperative records.\n\n'
            'Member number: {member_number}\n'
            'Profile completion: {profile_completion}\n'
            'Current savings balance: {savings_balance}\n'
            'Loan balance: {loan_balance}\n'
            'Portal: {portal_link}\n\n'
            'Thank you,\n'
            'Cooperative Administration'
        ),
    },
    'savings_reminder': {
        'label': 'Monthly savings reminder',
        'audience': 'no_savings_this_month',
        'title': 'Monthly savings reminder',
        'subject': 'Reminder: monthly cooperative savings contribution',
        'body': (
            'Dear {first_name},\n\n'
            'This is a reminder to make or confirm your monthly cooperative savings contribution for the current period.\n\n'
            'Member number: {member_number}\n'
            'Monthly savings target: {monthly_savings}\n'
            'Savings due day: {savings_due_day}\n'
            'Current savings balance: {savings_balance}\n'
            'Portal: {portal_link}\n\n'
            'Thank you,\n'
            'Cooperative Administration'
        ),
    },
    'loan_repayment': {
        'label': 'Loan repayment reminder',
        'audience': 'with_loan_balance',
        'title': 'Loan repayment reminder',
        'subject': 'Reminder: cooperative loan repayment',
        'body': (
            'Dear {first_name},\n\n'
            'This is a reminder to review your cooperative loan repayment position and confirm that your repayment is up to date.\n\n'
            'Member number: {member_number}\n'
            'Loan balance: {loan_balance}\n'
            'Estimated monthly repayment: {loan_monthly_payment}\n'
            'Next repayment date: {loan_next_payment_date}\n'
            'Portal: {portal_link}\n\n'
            'Thank you,\n'
            'Cooperative Administration'
        ),
    },
    'balance_notice': {
        'label': 'Balance and statement notice',
        'audience': 'active',
        'title': 'Member balance and statement notice',
        'subject': 'Your cooperative account position is available',
        'body': (
            'Dear {first_name},\n\n'
            'Your cooperative account position is available for review in the member portal.\n\n'
            'Member number: {member_number}\n'
            'Current savings balance: {savings_balance}\n'
            'Loan balance: {loan_balance}\n'
            'Profile completion: {profile_completion}\n'
            'Portal: {portal_link}\n\n'
            'Thank you,\n'
            'Cooperative Administration'
        ),
    },
    'asset_how_to_apply': {
        'label': 'Asset scheme: how to request (with screenshots)',
        'audience': 'active',
        'title': 'How to request an asset through the app',
        'subject': 'Asset scheme: only requests made in the app will be treated',
        'body': (
            'Dear {first_name},\n'
            '\n'
            'Important: Asset requests are now treated ONLY when they are made in the app. We cannot take requests by phone call, email, text message, WhatsApp or in person. If you have already called or written to us, please send the request again in the app using the steps below. It only takes a few minutes.\n'
            '\n'
            'The asset scheme lets you choose home appliances and repay in instalments. Here is how to ask for one. In the pictures, the red numbers show where to tap or type.\n'
            '\n'
            'Step 1: Sign in\n'
            'Open the member portal ({portal_link}) and sign in with your username and password. If you have forgotten your password, tap "Forgot password?" on the same page.\n'
            'Image: {site_url}/static/help/asset-request/step-1-sign-in.png | The sign-in page | 340\n'
            '\n'
            'Step 2: Open Asset Schemes\n'
            'Tap "Asset Schemes" in the menu. On a phone, tap the menu button (three lines) at the top left first.\n'
            'Image: {site_url}/static/help/asset-request/step-2-open-asset-schemes.png | Asset Schemes in the menu | 280\n'
            '\n'
            'Step 3: Choose the appliance\n'
            'Look through the appliances and tap the one you want. A tick appears on it. You can narrow the list by type, brand or size, and you may choose more than one appliance.\n'
            'Image: {site_url}/static/help/asset-request/step-3-choose-appliance.jpg | The list of appliances | 520\n'
            '\n'
            'Step 4: Tell us what you prefer\n'
            'Enter how many you want and the amount you are ready to spend on each. Then describe what you need: preferred brand, model, size or capacity, and anything else that matters to you, such as colour or features. The more detail you give, the better we can find the right item.\n'
            'Image: {site_url}/static/help/asset-request/step-4-your-preferences.png | Quantity, budget and preferences | 440\n'
            '\n'
            'Step 5: Choose how you will repay, then send\n'
            'Choose your repayment method, type your full name, tick the box to confirm, and tap "Request supplier quote".\n'
            'Image: {site_url}/static/help/asset-request/step-5-agree-and-send.png | Repayment method, name and Send button | 520\n'
            '\n'
            'Step 6: Check that it was sent\n'
            'A green message shows your request number. Keep it for your records.\n'
            'Image: {site_url}/static/help/asset-request/step-6-request-sent.png | Confirmation message | 520\n'
            '\n'
            'Step 7: Follow your request\n'
            'Your requests are listed under "My requests" at the bottom of the Asset Schemes page, with the latest status. Tap "View" to see the details.\n'
            'Image: {site_url}/static/help/asset-request/step-7-my-requests.png | My requests | 520\n'
            '\n'
            'Step 8: Review the final quote\n'
            'When the cooperative has sourced your appliance, open your request to see the final price, the monthly repayment and the delivery fee. Tick the box and tap "Accept and submit for approval" if you are happy with it. Nothing is final until you accept. On the same page you can also ask for a changed quote.\n'
            'Image: {site_url}/static/help/asset-request/step-8-review-the-quote.png | Reviewing and accepting the quote | 300\n'
            '\n'
            'Important: Please do not phone or email your asset request. Only requests made in the app can be treated. If you have trouble signing in or using the app, contact the cooperative office for help with the app itself.\n'
            '\n'
            'Portal: {portal_link}\n'
            '\n'
            'Thank you,\n'
            'Cooperative Administration'
        ),
    },
    'general_notice': {
        'label': 'General cooperative notice',
        'audience': 'active',
        'title': 'Cooperative member notice',
        'subject': 'Cooperative member notice',
        'body': (
            'Dear {first_name},\n\n'
            'This is an official cooperative notice from the administration team.\n\n'
            'Member number: {member_number}\n'
            'Portal: {portal_link}\n\n'
            'Thank you,\n'
            'Cooperative Administration'
        ),
    },
}


def _profile_percent(member):
    required = [
        'first_name', 'last_name', 'email', 'phone', 'date_of_birth',
        'address', 'city', 'state', 'country', 'occupation',
        'bank_name', 'account_name', 'account_number',
        'emergency_contact_name', 'emergency_contact_phone',
        'nominee_name', 'nominee_relationship', 'nominee_phone',
    ]
    done = 0
    for field in required:
        value = member.get(field)
        if value is not None and str(value).strip():
            done += 1
    return round((done / len(required)) * 100) if required else 100


def _member_loan_balance(db, member_id):
    row = db.execute(
        "SELECT COALESCE(SUM(balance), 0) FROM loans WHERE member_id = ? AND status = 'active'",
        (member_id,),
    ).fetchone()
    return float(row[0] or 0) if row else 0.0


def _member_loan_summary(db, member_id):
    row = db.execute('''
        SELECT balance, tenure, total_repayment, next_payment_date
        FROM loans
        WHERE member_id = ? AND status = 'active' AND COALESCE(balance, 0) > 0
        ORDER BY COALESCE(next_payment_date, approved_at, date_applied) ASC
        LIMIT 1
    ''', (member_id,)).fetchone()
    if not row:
        return 0.0, 'Not scheduled'
    tenure = int(row['tenure'] or 0)
    total_repayment = float(row['total_repayment'] or 0)
    monthly_payment = (total_repayment / tenure) if tenure > 0 and total_repayment > 0 else 0.0
    return monthly_payment, (str(row['next_payment_date'])[:10] if row['next_payment_date'] else 'Not scheduled')


def _settings_value(db, key, default=''):
    row = db.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
    return str(row['value']) if row and row['value'] is not None else default


def _portal_link():
    """Absolute URL to the member portal.

    Building an external URL needs either a request context or SERVER_NAME.
    The background campaign sender has neither (it runs on a worker thread with
    only an app context), so guard against the RuntimeError url_for would raise
    there and fall back to a relative path. Route handlers call this inside a
    request and pass the absolute result into the background job.
    """
    try:
        return url_for('portal.member_portal', _external=True)
    except Exception:
        try:
            return url_for('portal.member_portal')
        except Exception:
            return ''


def _site_url(portal_url):
    """The site's root (scheme and host) taken from an absolute portal URL, or '' if it is not absolute."""
    parts = urlsplit(portal_url or '')
    return f'{parts.scheme}://{parts.netloc}' if parts.scheme and parts.netloc else ''


def _member_context(db, member, portal_url=None):
    savings_balance = member_savings_balance(db, member['id'])
    loan_balance = _member_loan_balance(db, member['id'])
    loan_monthly_payment, loan_next_payment_date = _member_loan_summary(db, member['id'])
    monthly_savings = float(member.get('monthly_savings') or 0)
    return {
        'first_name': member['first_name'] or '',
        'last_name': member['last_name'] or '',
        'full_name': f"{member['first_name'] or ''} {member['last_name'] or ''}".strip(),
        'member_number': member['member_number'] or '',
        'email': member['email'] or '',
        'phone': member['phone'] or '',
        'savings_balance': f"{cur_code()} {savings_balance:,.2f}",
        'monthly_savings': f"{cur_code()} {monthly_savings:,.2f}",
        'savings_due_day': _settings_value(db, 'savings_due_day', '10'),
        'loan_balance': f"{cur_code()} {loan_balance:,.2f}",
        'loan_monthly_payment': f"{cur_code()} {loan_monthly_payment:,.2f}",
        'loan_next_payment_date': loan_next_payment_date,
        'profile_completion': f"{_profile_percent(member)}%",
        'portal_link': portal_url if portal_url is not None else _portal_link(),
        'site_url': _site_url(portal_url if portal_url is not None else _portal_link()),
    }


def _render_message(template, context):
    rendered = template or ''
    for key, value in context.items():
        rendered = rendered.replace('{' + key + '}', str(value))
    return rendered


def _body_to_html(body, heading='Member Communication', site_url=''):
    paragraphs = []
    facts = []
    portal_url = ''
    fact_labels = {
        'current savings balance': 'Savings Balance',
        'monthly savings target': 'Monthly Savings Target',
        'savings due day': 'Savings Due Day',
        'loan balance': 'Loan Balance',
        'estimated monthly repayment': 'Estimated Monthly Repayment',
        'next repayment date': 'Next Repayment Date',
        'profile completion': 'Profile Completion',
        'member number': 'Member Number',
    }

    for raw_block in (body or '').splitlines():
        block = raw_block.strip()
        if not block:
            continue

        key, sep, value = block.partition(':')
        normalized_key = key.strip().lower()
        clean_value = value.strip()

        step = re.match(r'^step\s+(\d{1,2})\s*:\s*(.+)$', block, re.IGNORECASE)
        if step:
            # A numbered step heading, e.g. "Step 3: Choose the appliance".
            paragraphs.append(
                '<table role="presentation" cellspacing="0" cellpadding="0" style="margin:24px 0 8px;"><tr>'
                '<td width="34" height="34" style="width:34px;height:34px;background:#082b66;color:#ffffff;'
                'border-radius:17px;text-align:center;font-weight:800;font-size:16px;">'
                f'{escape(step.group(1))}</td>'
                '<td style="padding-left:12px;font-size:18px;font-weight:800;color:#0f172a;">'
                f'{escape(step.group(2))}</td></tr></table>'
            )
        elif sep and normalized_key == 'important':
            paragraphs.append(
                '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
                'style="margin:6px 0 18px;border:2px solid #f4b51c;background:#fff8e1;border-radius:8px;"><tr>'
                '<td style="padding:14px 16px;color:#5b3a00;font-size:15px;line-height:1.6;">'
                f'<strong>Important:</strong> {escape(clean_value)}</td></tr></table>'
            )
        elif sep and normalized_key == 'image':
            # "Image: <url> | <description> | <width>". Only this site's own /static/ files are
            # allowed, so a message can never pull in an outside (tracking) image.
            parts = [piece.strip() for piece in clean_value.split('|')]
            url = parts[0]
            alt = parts[1] if len(parts) > 1 else ''
            width = parts[2] if len(parts) > 2 and parts[2].isdigit() else '520'
            if (site_url and url.startswith(site_url.rstrip('/') + '/static/')
                    and '..' not in url and not re.search(r'[\s"\'<>\\]', url)):
                paragraphs.append(
                    '<p style="margin:6px 0 18px;">'
                    f'<img src="{escape(url, quote=True)}" alt="{escape(alt, quote=True)}" width="{int(width)}" '
                    'style="display:block;max-width:100%;height:auto;border:1px solid #cbd5e1;border-radius:8px;">'
                    '</p>'
                )
        elif sep and normalized_key == 'portal':
            portal_url = clean_value
            safe_url = escape(clean_value, quote=True)
            paragraphs.append(
                '<p style="margin:0 0 14px;color:#334155;font-size:15px;line-height:1.65;">'
                '<strong>Portal:</strong> '
                f'<a href="{safe_url}" style="color:#082b66;text-decoration:none;font-weight:600;">{escape(clean_value)}</a>'
                '</p>'
            )
        elif sep and normalized_key in fact_labels:
            facts.append((fact_labels[normalized_key], clean_value))
        else:
            paragraphs.append(
                '<p style="margin:0 0 14px;color:#334155;font-size:15px;line-height:1.65;">'
                f'{escape(block)}'
                '</p>'
            )

    fact_html = ''
    if facts:
        fact_items = ''.join(
            '<tr>'
            f'<td style="padding:10px 12px;color:#64748b;font-size:13px;border-bottom:1px solid #e2e8f0;">{escape(label)}</td>'
            f'<td style="padding:10px 12px;color:#0f172a;font-size:14px;font-weight:700;text-align:right;border-bottom:1px solid #e2e8f0;">{escape(value)}</td>'
            '</tr>'
            for label, value in facts
        )
        fact_html = (
            '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
            'style="border-collapse:collapse;margin:4px 0 18px;border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;">'
            f'{fact_items}'
            '</table>'
        )

    cta_html = ''
    if portal_url:
        safe_url = escape(portal_url, quote=True)
        # Table-based "bulletproof" button so Outlook renders the padding/fill.
        cta_html = (
            '<table role="presentation" cellspacing="0" cellpadding="0" style="margin:22px 0 6px;">'
            '<tr><td style="background:#082b66;border-radius:6px;padding:13px 26px;text-align:center;">'
            f'<a href="{safe_url}" style="color:#ffffff;text-decoration:none;font-weight:700;'
            'font-size:14px;display:inline-block;">Open Member Portal &rarr;</a>'
            '</td></tr></table>'
        )

    body_html = ''.join(paragraphs) or '<p style="margin:0;color:#334155;font-size:15px;"> </p>'
    # Table-based layout (not nested divs) so Outlook renders the header band
    # and spacing correctly instead of collapsing it.
    return (
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        'style="font-family:Arial,Helvetica,sans-serif;border:1px solid #e2e8f0;'
        'border-radius:8px;overflow:hidden;background:#ffffff;">'
        '<tr><td style="background:#082b66;padding:20px 22px;">'
        '<div style="font-size:12px;letter-spacing:.09em;text-transform:uppercase;'
        'color:#f4b51c;font-weight:700;margin-bottom:7px;">CoopMS Member Communication</div>'
        f'<div style="font-size:20px;font-weight:800;color:#ffffff;line-height:1.25;">{escape(heading)}</div>'
        '</td></tr>'
        '<tr><td style="padding:22px;">'
        f'{body_html}'
        f'{fact_html}'
        f'{cta_html}'
        '<div style="margin-top:22px;padding-top:16px;border-top:1px solid #e2e8f0;'
        'color:#64748b;font-size:12px;line-height:1.5;">'
        'This message was sent from CoopMS for cooperative administration, member records, and account servicing.'
        '</div>'
        '</td></tr>'
        '</table>'
    )


def _members_for_audience(db, audience, selected_ids=None):
    selected_ids = selected_ids or []
    if audience == 'selected':
        if not selected_ids:
            return []
        placeholders = ','.join('?' for _ in selected_ids)
        return db.execute(
            f"SELECT * FROM members WHERE id IN ({placeholders}) ORDER BY first_name, last_name",
            tuple(selected_ids),
        ).fetchall()
    if audience == 'incomplete_profile':
        rows = db.execute(
            "SELECT * FROM members WHERE status = 'active' ORDER BY first_name, last_name"
        ).fetchall()
        return [m for m in rows if _profile_percent(m) < 100]
    if audience == 'with_loan_balance':
        return db.execute('''
            SELECT DISTINCT m.*
            FROM members m
            JOIN loans l ON l.member_id = m.id
            WHERE m.status = 'active' AND l.status = 'active' AND COALESCE(l.balance, 0) > 0
            ORDER BY m.first_name, m.last_name
        ''').fetchall()
    if audience == 'no_savings_this_month':
        month = datetime.now().strftime('%Y-%m')
        return db.execute('''
            SELECT m.*
            FROM members m
            WHERE m.status = 'active'
              AND NOT EXISTS (
                SELECT 1 FROM savings s WHERE s.member_id = m.id AND s.month = ?
              )
            ORDER BY m.first_name, m.last_name
        ''', (month,)).fetchall()
    return db.execute(
        "SELECT * FROM members WHERE status = 'active' ORDER BY first_name, last_name"
    ).fetchall()


@communications.route('/')
@login_required
@role_required('admin', 'secretary')
def index():
    db = get_db()
    campaigns = db.execute(
        'SELECT * FROM communication_campaigns ORDER BY created_at DESC LIMIT 50'
    ).fetchall()
    return render_template('communications/index.html', campaigns=campaigns)


def _process_campaign(campaign_id, portal_url=None):
    """Send every queued recipient of a campaign and record the outcome.

    Runs in the background (see run_in_background) so a large member list never
    blocks the web request. Each recipient's status is committed as it is sent,
    so the campaign detail page shows delivery progress live on refresh.

    ``portal_url`` is built by the calling route (which has a request context)
    and passed in, because ``url_for(_external=True)`` cannot build a URL on the
    worker thread without SERVER_NAME configured.
    """
    db = get_db()
    if portal_url is None:
        portal_url = _portal_link()
    campaign = db.execute(
        'SELECT * FROM communication_campaigns WHERE id = ?', (campaign_id,)
    ).fetchone()
    if not campaign:
        return
    subject = campaign['subject']
    body = campaign['body']
    title = campaign['title'] or 'Member Communication'

    recipients = db.execute('''
        SELECT r.id AS recipient_id, r.destination AS destination, m.*
          FROM communication_recipients r
          JOIN members m ON m.id = r.member_id
         WHERE r.campaign_id = ? AND r.status = 'queued'
    ''', (campaign_id,)).fetchall()

    sent = failed = 0
    for r in recipients:
        destination = (r['destination'] or '').strip()
        ctx = _member_context(db, r, portal_url)
        member_subject = _render_message(subject, ctx)
        member_body = _render_message(body, ctx)
        member_heading = _render_message(title, ctx)
        ok = send_email(destination, member_subject,
                        _body_to_html(member_body, member_heading, ctx.get('site_url', '')))
        status = 'sent' if ok else 'failed'
        if ok:
            sent += 1
        else:
            failed += 1
        db.execute('''
            UPDATE communication_recipients
               SET status = ?, error = ?, sent_at = ?
             WHERE id = ?
        ''', (
            status,
            '' if ok else 'Email provider returned failure',
            datetime.now() if ok else None,
            r['recipient_id'],
        ))
        db.commit()

    # Derive final tallies from the whole recipient set (not just this run's
    # loop counters) so a resumed campaign keeps the sends from earlier runs.
    totals = db.execute('''
        SELECT
            SUM(CASE WHEN status = 'sent'    THEN 1 ELSE 0 END) AS sent,
            SUM(CASE WHEN status = 'failed'  THEN 1 ELSE 0 END) AS failed,
            SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skipped,
            SUM(CASE WHEN status = 'queued'  THEN 1 ELSE 0 END) AS queued
        FROM communication_recipients WHERE campaign_id = ?
    ''', (campaign_id,)).fetchone()
    sent_total = totals['sent'] or 0
    failed_total = totals['failed'] or 0
    skipped_total = totals['skipped'] or 0
    queued_total = totals['queued'] or 0
    # Anything still queued means the run was interrupted again; keep 'sending'
    # so the Retry action stays available.
    if queued_total:
        final_status = 'sending'
    else:
        final_status = 'sent' if failed_total == 0 else ('partial' if sent_total else 'failed')
    db.execute('''
        UPDATE communication_campaigns
           SET status = ?, sent_count = ?, failed_count = ?, skipped_count = ?, sent_at = ?
         WHERE id = ?
    ''', (final_status, sent_total, failed_total, skipped_total, datetime.now(), campaign_id))
    db.commit()
    audit(db, 'SEND_COMMUNICATION', 'communications',
          f'Campaign {campaign_id}: {sent} sent, {failed} failed this run '
          f'({sent_total}/{campaign["recipient_count"]} sent total)')


@communications.route('/new', methods=['GET', 'POST'])
@login_required
@role_required('admin', 'secretary')
def new_campaign():
    db = get_db()
    all_members = db.execute(
        "SELECT id, member_number, first_name, last_name, email, phone, status FROM members ORDER BY first_name, last_name"
    ).fetchall()
    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        audience = request.form.get('audience', 'active').strip()
        subject = request.form.get('subject', '').strip()
        body = request.form.get('body', '').strip()
        channel = request.form.get('channel', 'email').strip()
        selected_ids = [int(v) for v in request.form.getlist('member_ids') if str(v).isdigit()]

        if channel != 'email':
            flash('Only email sending is enabled in this phase. WhatsApp will be added after consent/template setup.', 'warning')
            return redirect(url_for('communications.new_campaign'))
        if audience not in AUDIENCES:
            flash('Choose a valid audience.', 'danger')
            return redirect(url_for('communications.new_campaign'))
        if not title or not subject or not body:
            flash('Title, subject, and message body are required.', 'danger')
            return redirect(url_for('communications.new_campaign'))

        members = _members_for_audience(db, audience, selected_ids)
        skipped = 0
        queued = 0
        campaign_id = None
        try:
            db.execute('''
                INSERT INTO communication_campaigns
                    (title, audience, channel, subject, body, status, recipient_count, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, 'sending', ?, ?, ?)
            ''', (title, audience, channel, subject, body, len(members), current_user.id, datetime.now()))
            campaign_id = last_insert_id(db)

            # Record each recipient up front. Members without an email are
            # skipped immediately; the rest are marked 'queued' and the actual
            # sending happens in the background so the request returns at once.
            for member in members:
                destination = (member['email'] or '').strip()
                if not destination:
                    skipped += 1
                    db.execute('''
                        INSERT INTO communication_recipients
                            (campaign_id, member_id, channel, destination, status, error, created_at)
                        VALUES (?, ?, 'email', '', 'skipped', 'Missing email address', ?)
                    ''', (campaign_id, member['id'], datetime.now()))
                    continue
                queued += 1
                db.execute('''
                    INSERT INTO communication_recipients
                        (campaign_id, member_id, channel, destination, status, error, created_at)
                    VALUES (?, ?, 'email', ?, 'queued', '', ?)
                ''', (campaign_id, member['id'], destination, datetime.now()))

            db.execute('''
                UPDATE communication_campaigns SET skipped_count = ? WHERE id = ?
            ''', (skipped, campaign_id))
            db.commit()
            audit(db, 'QUEUE_COMMUNICATION', 'communications',
                  f'Campaign {campaign_id}: {queued} queued, {skipped} skipped')

            # Hand the sending loop to a background worker (runs inline in tests).
            # Build the portal URL here, in the request, and pass it down — the
            # worker thread cannot build an external URL on its own.
            run_in_background(_process_campaign, campaign_id, _portal_link())

            if queued:
                flash(f'Campaign queued: sending to {queued} member(s) in the '
                      f'background{f", {skipped} skipped" if skipped else ""}. '
                      f'Refresh this page to watch delivery progress.', 'success')
            else:
                flash(f'Nothing to send — {skipped} member(s) had no email address.',
                      'warning')
            return redirect(url_for('communications.campaign_detail', campaign_id=campaign_id))
        except Exception as e:
            db.rollback()
            flash(f'Could not send campaign: {e}', 'danger')
            return redirect(url_for('communications.new_campaign'))

    return render_template('communications/new.html',
                           audiences=AUDIENCES, members=all_members,
                           presets=MESSAGE_PRESETS,
                           default_preset=MESSAGE_PRESETS['profile_update'])


@communications.route('/<int:campaign_id>')
@login_required
@role_required('admin', 'secretary')
def campaign_detail(campaign_id):
    db = get_db()
    campaign = db.execute(
        'SELECT * FROM communication_campaigns WHERE id = ?', (campaign_id,)
    ).fetchone()
    if not campaign:
        flash('Campaign not found.', 'danger')
        return redirect(url_for('communications.index'))
    recipients = db.execute('''
        SELECT cr.*, m.member_number, m.first_name, m.last_name
        FROM communication_recipients cr
        LEFT JOIN members m ON m.id = cr.member_id
        WHERE cr.campaign_id = ?
        ORDER BY cr.id
    ''', (campaign_id,)).fetchall()
    queued_count = sum(1 for r in recipients if r['status'] == 'queued')
    return render_template('communications/detail.html', campaign=campaign,
                           recipients=recipients, queued_count=queued_count)


@communications.route('/<int:campaign_id>/retry', methods=['POST'])
@login_required
@role_required('admin', 'secretary')
def retry_campaign(campaign_id):
    """Resume a campaign whose background sender never finished.

    A worker restart, redeploy, or OOM can kill the send loop mid-flight,
    stranding recipients at 'queued' with no way to recover from the UI.
    Re-dispatching _process_campaign is safe: it only ever picks up recipients
    still marked 'queued', so already-sent members are never emailed twice.
    """
    db = get_db()
    campaign = db.execute(
        'SELECT id FROM communication_campaigns WHERE id = ?', (campaign_id,)
    ).fetchone()
    if not campaign:
        flash('Campaign not found.', 'danger')
        return redirect(url_for('communications.index'))
    pending = db.execute(
        "SELECT COUNT(*) AS c FROM communication_recipients "
        "WHERE campaign_id = ? AND status = 'queued'", (campaign_id,)
    ).fetchone()['c']
    if not pending:
        flash('Nothing to retry — no recipients are still queued for this campaign.', 'info')
        return redirect(url_for('communications.campaign_detail', campaign_id=campaign_id))
    db.execute("UPDATE communication_campaigns SET status = 'sending' WHERE id = ?", (campaign_id,))
    db.commit()
    audit(db, 'RETRY_COMMUNICATION', 'communications',
          f'Campaign {campaign_id}: resuming {pending} queued recipient(s)')
    # Hand the sending loop to a background worker (runs inline in tests).
    # Build the portal URL here, in the request, and pass it down.
    run_in_background(_process_campaign, campaign_id, _portal_link())
    flash(f'Resuming delivery to {pending} queued member(s) in the background. '
          f'Refresh this page to watch progress.', 'success')
    return redirect(url_for('communications.campaign_detail', campaign_id=campaign_id))
