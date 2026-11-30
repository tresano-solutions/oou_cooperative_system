"""
Affiliate channel — the two-tier partner network that introduces cooperatives.

A team member closes a cooperative; a team lead recruits and supports members.
This module covers recruitment, attribution, setup-fee commissions and
read-only affiliate statements. Payout processing remains separate.

Operator-only, like hq_billing: it lives on the HQ instance and is guarded by
the same hq_admin_required, so it never appears in a tenant's duty catalogue.
The two public routes (apply, accept appointment) are deliberately open.
"""
import os
import re
import json
import hashlib
import logging
import secrets
from markupsafe import escape
from datetime import datetime, timedelta
from functools import wraps

from flask import (Blueprint, abort, flash, jsonify, redirect, render_template, request,
                   url_for, current_app)
from flask_login import current_user

from database import get_db, last_insert_id
from extensions import csrf
from email_service import send_email, run_in_background
from blueprints.marketing import marketing_hq_enabled
from blueprints.hq_billing import (hq_admin_required, setup_paid, setup_charged,
                                   SETUP_ITEM_TYPE)
from utils import audit, client_ip, throttle
import affiliate_application as application_form
from affiliate_application import APPLICANT_ROLES

affiliates_bp = Blueprint('affiliates', __name__)

# How long the acceptance link in an appointment letter keeps working.
APPOINTMENT_LINK_DAYS = 14
APPLY_LIMIT, APPLY_WINDOW = 10, 60 * 60         # applications per connection per hour


def _as_datetime(value):
    """A timestamp as a datetime, whether the database handed back one or a string."""
    if hasattr(value, 'year'):
        return value
    try:
        return datetime.fromisoformat(str(value).replace('T', ' ').split('.')[0])
    except ValueError:
        return None

TIER_MEMBER, TIER_LEAD = 'member', 'lead'

# applied -> approved (code issued, letter sent) -> active (MOU accepted).
# Only an active affiliate can be attributed a lead.
STATUS_APPLIED = 'applied'
STATUS_APPROVED = 'approved'
STATUS_ACTIVE = 'active'
STATUS_DECLINED = 'declined'
STATUS_SUSPENDED = 'suspended'
ATTRIBUTABLE = (STATUS_ACTIVE,)

# How many people a member must have introduced before they may apply to lead.
PROMOTION_THRESHOLD = 5


def _require_hq():
    if not marketing_hq_enabled():
        abort(404)


def public_route(f):
    """Open to the world, but only on the HQ instance."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        _require_hq()
        return f(*args, **kwargs)
    return wrapper


# ── Codes ────────────────────────────────────────────────────────────────────

def _initials(full_name):
    parts = [p for p in re.split(r'\s+', (full_name or '').strip()) if p]
    letters = ''.join(p[0] for p in parts[:2]).upper()
    return re.sub(r'[^A-Z]', '', letters) or 'AF'


def generate_code(db, full_name, tier):
    """A short human-quotable code: CMA-<initials><4 digits>.

    Affiliates read these down the phone and write them on paper forms, so it
    avoids look-alike characters and stays short enough to dictate.
    """
    prefix = 'CML' if tier == TIER_LEAD else 'CMA'
    stem = _initials(full_name)
    for _ in range(40):
        code = f"{prefix}-{stem}{secrets.randbelow(9000) + 1000}"
        if not db.execute('SELECT 1 FROM affiliates WHERE code = ?', (code,)).fetchone():
            return code
    # Pathological fallback — still unique, just less pretty.
    return f"{prefix}-{secrets.token_hex(4).upper()}"


def resolve_code(db, code):
    """The affiliate a referral code belongs to, or None.

    Matching is case- and space-insensitive because the code is typed by the
    cooperative, not by the affiliate.
    """
    cleaned = re.sub(r'\s+', '', (code or '')).upper()
    if not cleaned:
        return None
    return db.execute(
        "SELECT * FROM affiliates WHERE UPPER(REPLACE(code, ' ', '')) = ?", (cleaned,)
    ).fetchone()


def attributable(affiliate):
    return bool(affiliate) and affiliate['status'] in ATTRIBUTABLE


# ── Tree ─────────────────────────────────────────────────────────────────────

def team_of(db, lead_id):
    return db.execute('SELECT * FROM affiliates WHERE parent_id = ? ORDER BY full_name',
                      (lead_id,)).fetchall()


def recruit_count(db, affiliate_id):
    """People this affiliate introduced to the programme and who made it in.

    Counted on recruited_by, which never moves, so a member does not lose credit
    for a recruit who is later reassigned to another team.
    """
    return db.execute(
        "SELECT COUNT(*) FROM affiliates WHERE recruited_by = ? AND status = 'active'",
        (affiliate_id,)).fetchone()[0]


def checked_team_lead(db, raw_id, member_id=None):
    """Validate a team-lead choice from a form. Returns (lead_id or None, error or None).

    No lead is allowed (a member may be unattached). Otherwise the lead must exist,
    be an active team lead, and not be the member themselves, so the structure
    stays two levels deep with no loops.
    """
    if raw_id in (None, ''):
        return None, None
    try:
        lead_id = int(raw_id)
    except (TypeError, ValueError):
        return None, 'Choose a team lead from the list.'
    if member_id is not None and lead_id == member_id:
        return None, 'An affiliate cannot lead themselves.'
    lead = db.execute('SELECT tier, status FROM affiliates WHERE id = ?', (lead_id,)).fetchone()
    if not lead or lead['tier'] != TIER_LEAD or lead['status'] != STATUS_ACTIVE:
        return None, 'A team can only be led by an active team lead.'
    return lead_id, None


def may_apply_for_promotion(db, affiliate):
    if not affiliate or affiliate['tier'] != TIER_MEMBER or affiliate['status'] != STATUS_ACTIVE:
        return False
    return recruit_count(db, affiliate['id']) >= PROMOTION_THRESHOLD


# ── Terms of reference (stated in the appointment letter) ────────────────────
# Deliberately explicit that earnings come only from cooperatives that sign and
# pay: an affiliate scheme that pays for recruitment is a pyramid scheme, and
# the cooperatives we sell to cannot be seen dealing with one.
MOU_TERMS = [
    ('What you do',
     'You introduce cooperative societies to CoopMS, explain the product honestly, and '
     'support them through onboarding. You are an independent contractor, not an employee, '
     'and you may not hold yourself out as one.'),
    ('How you are paid',
     'You earn a percentage of the one-off setup fee of each cooperative you introduce that '
     'signs and pays. Commission is calculated on money the cooperative has actually paid, so '
     'a part-paid setup fee earns its part and the balance is earned as it is collected.'),
    ('What you are not paid for',
     'Nothing is paid for recruiting other affiliates, and you are never asked to pay anything '
     'to join or to be promoted. Earnings come only from cooperatives that buy the product.'),
    ('Attribution',
     'A cooperative is credited to you when your affiliate code is recorded on their enquiry or '
     'onboarding form. Where two affiliates claim the same cooperative, the first recorded '
     'introduction stands.'),
    ('Teams',
     'If you are placed under a team lead, a share of your commission goes to that lead in '
     'return for their support and supervision. Your own rate is unchanged by whether you are '
     'in a team.'),
    ('Payment and deductions',
     'Earnings accumulate and are paid once they pass the payout threshold. Withholding tax and '
     'any other statutory deduction is applied at payment.'),
    ('Honest selling',
     'You may not misrepresent the product, its price, or its regulatory standing, promise '
     'features that do not exist, or register a cooperative without the knowledge and consent '
     'of its officers. Doing so ends your appointment and forfeits unpaid commission.'),
    ('Confidentiality and data',
     'Information about cooperatives, their members and their finances that you learn through '
     'this appointment is confidential, and you will handle personal data lawfully and only for '
     'the purpose of the introduction.'),
    ('Ending the appointment',
     'Either side may end this appointment in writing at any time. Commission already earned on '
     'cooperatives that have paid remains payable; commission is reversed where a cooperative '
     'is refunded.'),
]


# ── Public: apply to join ────────────────────────────────────────────────────

THANKS = ('Thank you. Your application has been received. Our team will review it and contact '
          'you to arrange an interview.')
ONBOARD_LIMIT, ONBOARD_WINDOW = 20, 60 * 60      # applications one affiliate may enter for others per hour


def submit_application(db, data, via='website', helper=None, staff_user_id=None):
    """Check and store one application, whichever way it arrived.

    Every route follows the same rules: the same questions, the same consent and the same outcome,
    which is that the application waits as 'applied' until HQ reviews it. Filling the form in for
    someone (a team lead, or HQ staff) changes who gives the consent on their behalf, never whether
    HQ checks and approves it.

    via: 'website' (the applicant), 'team' (an active affiliate, `helper`, onboarding someone) or
    'staff' (an HQ user, `staff_user_id`). Returns (result, problem): result is 'created' or
    'duplicate'; problem is a sentence to show the person filling the form in.
    """
    assisted = via != 'website'
    whose = "the applicant's" if assisted else 'your'
    full_name = str(data.get('full_name') or '').strip()[:200]
    email = str(data.get('email') or '').strip().lower()[:200]
    if not full_name or not email or '@' not in email or '.' not in email.split('@')[-1]:
        return None, f'Please give {whose} full name and a valid email address.'
    phone = str(data.get('phone') or '').strip()[:40]
    if len(re.sub(r'\D', '', phone)) < 7:
        return None, f'Please give a phone or WhatsApp number we can reach {"the applicant" if assisted else "you"} on.'
    if assisted:
        if not data.get('consent_on_behalf'):
            return None, 'Please confirm that the applicant has read the Privacy Policy and agreed to share their information.'
    elif not data.get('consent_accepted'):
        return None, 'Please tick the box to agree to CoopMS using your personal information as described in the Privacy Policy.'
    if not data.get('declaration_accepted'):
        return None, ('Please confirm that these are the answers the applicant gave.' if assisted
                      else 'Please confirm that your answers are true to the best of your knowledge.')
    answers, problem = application_form.validate(data)
    if problem:
        return None, problem
    consent_by = ('applicant' if via == 'website'
                  else f"affiliate:{helper['id']}" if via == 'team' else f"staff:{staff_user_id}")
    # A team lead's introductions are credited to the lead, whatever else was typed.
    referrer = helper['code'] if helper is not None else str(data.get('referrer_code') or '')
    result = record_application(db, full_name, email, phone, referrer, str(data.get('about') or ''),
                                role=answers.get('role', ''), answers=answers, via=via,
                                submitted_by_affiliate=helper['id'] if helper is not None else None,
                                submitted_by_user=staff_user_id, consent_by=consent_by)
    return result, None


def _form_context(mode, values):
    """What the shared application form needs, for the HQ-staff and team-onboarding pages."""
    return {'mode': mode, 'values': values, 'questions': application_form.QUESTIONS,
            'sections': application_form.SECTIONS,
            'consent_text': application_form.CONSENT_ON_BEHALF,
            'declaration_text': application_form.DECLARATION_ON_BEHALF,
            'privacy_url': f"{_public_site()}/privacy#partners"}


@affiliates_bp.route('/affiliates/apply', methods=['GET', 'POST'])
@hq_admin_required
def apply():
    """HQ staff entering an application on someone's behalf, for example after a phone call.

    The same questions, consent and review as every other route. Nothing here grants membership.
    """
    from werkzeug.datastructures import MultiDict
    db = get_db()
    if request.method == 'POST':
        result, problem = submit_application(db, request.form, via='staff', staff_user_id=current_user.id)
        if problem:
            flash(problem, 'danger')
            return render_template('affiliates/apply.html', **_form_context('staff', request.form)), 400
        flash('Application recorded. It now waits for review like any other, and the applicant has been '
              'emailed a copy of the confirmation.', 'success')
        return redirect(url_for('affiliates.apply'))
    return render_template('affiliates/apply.html', **_form_context('staff', MultiDict()))


def describe_submission(aff, submitter_name=None):
    """(how it arrived, the consent record) as sentences, for HQ."""
    via = aff['submitted_via'] or 'website'
    if via == 'team':
        route = f"Entered by {submitter_name or 'a partner'} on the applicant's behalf"
    elif via == 'staff':
        route = "Entered by CoopMS staff on the applicant's behalf"
    else:
        route = 'Submitted by the applicant on the website'
    if not aff['privacy_consent_at']:
        return route, 'No consent record: this application was entered before consent was recorded'
    given = aff['privacy_consent_by'] or ''
    if given.startswith('affiliate:'):
        by = f"confirmed for the applicant by {submitter_name or 'the partner who entered it'}"
    elif given.startswith('staff:'):
        by = 'confirmed for the applicant by CoopMS staff'
    else:
        by = 'given by the applicant'
    return route, (f"Consent to process personal data recorded {str(aff['privacy_consent_at'])[:10]} "
                   f"(notice {aff['privacy_consent_version'] or 'unknown'}), {by}")


def application_view(aff):
    """What HQ reads when deciding: the answers, in form order, and anything worth a second look."""
    try:
        answers = json.loads(aff['application_answers']) if aff['application_answers'] else {}
    except (TypeError, ValueError):
        answers = {}
    try:
        submitter = aff['submitter_name']
    except (KeyError, IndexError):
        submitter = None
    route, consent = describe_submission(aff, submitter)
    return {'rows': application_form.summary(answers), 'flags': application_form.flags(answers),
            'route': route, 'consent': consent}


def record_application(db, full_name, email, phone='', referrer_code='', about='', role='', answers=None,
                       via='website', submitted_by_affiliate=None, submitted_by_user=None, consent_by='applicant'):
    """Store one application and report whether it was new.

    Nothing here grants membership: compliance reviews and interviews every applicant,
    and only an accepted appointment activates them, whichever route the application took.
    An email that has already applied is not stored twice, and the caller must reply exactly
    as for a new one so a form cannot be used to find out who has applied.

    The consent to process the applicant's personal data is recorded with the exact notice
    version agreed, who gave it (the applicant, or the person filling the form in for them)
    and how the application arrived.
    """
    email = (email or '').strip().lower()[:200]
    if db.execute('SELECT 1 FROM affiliates WHERE email = ?', (email,)).fetchone():
        return 'duplicate'
    referrer_code = (referrer_code or '').strip()[:60]
    recruiter = resolve_code(db, referrer_code) if referrer_code else None
    about = (about or '').strip()[:2000]
    if role in APPLICANT_ROLES:
        about = (f'Describes themselves as: {role}. ' + about).strip()
    db.execute(
        'INSERT INTO affiliates (full_name, email, phone, tier, status, recruited_by, '
        ' parent_id, notes, application_answers, privacy_consent_at, privacy_consent_by, '
        ' privacy_consent_version, submitted_via, submitted_by_affiliate_id, submitted_by_user_id) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        ((full_name or '').strip()[:200], email, (phone or '').strip()[:40], TIER_MEMBER, STATUS_APPLIED,
         recruiter['id'] if recruiter else None,
         # A member's recruit joins that member's own team lead until the
         # recruiter is promoted and forms a team of their own.
         (recruiter['id'] if recruiter and recruiter['tier'] == TIER_LEAD
          else (recruiter['parent_id'] if recruiter else None)),
         about, json.dumps(answers, ensure_ascii=False) if answers else None,
         datetime.now(), consent_by, application_form.PRIVACY_NOTICE_VERSION, via,
         submitted_by_affiliate, submitted_by_user))
    new_id = last_insert_id(db)
    db.commit()
    try:
        notify_application(db, new_id)
    except Exception:                                   # never let a mail problem lose an application
        log.exception('Could not send the application notifications for affiliate %s', new_id)
    return 'created'


@affiliates_bp.route('/api/marketing/affiliate-applications', methods=['POST'])
@public_route
@csrf.exempt
def apply_api():
    """The partner page on the public site submits here (JSON, like the demo form).

    Answers are deliberately uniform: success looks the same for a new and a repeat
    email, a hidden field quietly absorbs scripts, and a connection that applies too
    often is turned away.
    """
    db = get_db()
    data = request.get_json(silent=True) or request.form.to_dict()
    if throttle(f'affiliate_apply:{client_ip()}', APPLY_LIMIT, APPLY_WINDOW):
        return jsonify(ok=False, error='Too many applications from this connection. Please try again later.'), 429
    if str(data.get('company_website') or data.get('website') or '').strip():
        return jsonify(ok=True, message=THANKS)          # a script filled the hidden field; keep nothing
    result, problem = submit_application(db, data, via='website')
    if problem:
        return jsonify(ok=False, error=problem), 400
    return jsonify(ok=True, message=THANKS)


# ── Public: accept the appointment ───────────────────────────────────────────

@affiliates_bp.route('/affiliates/accept/<token>', methods=['GET', 'POST'])
@public_route
@csrf.exempt
def accept_appointment(token):
    """The link in the appointment letter. Acceptance of the terms of reference
    is what puts an approved affiliate into the programme."""
    db = get_db()
    aff = db.execute('SELECT * FROM affiliates WHERE accept_token = ?', (token,)).fetchone()
    if not aff:
        abort(404)
    if aff['status'] == STATUS_ACTIVE:
        return render_template('affiliates/accepted.html', affiliate=aff, already=True)
    if aff['status'] != STATUS_APPROVED:
        flash('This appointment is no longer open for acceptance.', 'warning')
        return render_template('affiliates/accepted.html', affiliate=aff, already=False,
                               closed=True)
    expires = _as_datetime(aff['accept_token_expires_at']) if aff['accept_token_expires_at'] else None
    if expires and expires < datetime.now():
        return render_template('affiliates/accepted.html', affiliate=aff, already=False,
                               expired=True), 410

    snapshot = json.dumps(MOU_TERMS, ensure_ascii=False)
    version = hashlib.sha256(snapshot.encode('utf-8')).hexdigest()

    if request.method == 'GET':
        return render_template('affiliates/accept.html', affiliate=aff, terms=MOU_TERMS, terms_version=version)

    if request.form.get('terms_version') != version:
        flash('Please review the current terms before signing.', 'warning')
        return render_template('affiliates/accept.html', affiliate=aff, terms=MOU_TERMS, terms_version=version), 400

    if not request.form.get('accept_terms'):
        flash('Please tick to confirm you accept the terms of reference.', 'danger')
        return render_template('affiliates/accept.html', affiliate=aff, terms=MOU_TERMS, terms_version=version), 400
    signature = (request.form.get('signature_name') or '').strip()
    if not signature or len(signature) > 200:
        flash('Type your full name to sign.', 'danger')
        return render_template('affiliates/accept.html', affiliate=aff, terms=MOU_TERMS, terms_version=version), 400

    db.execute("UPDATE affiliates SET status = ?, accepted_at = ?, accepted_ip = ?, "
               "signature_name = ?, accepted_terms = ?, accepted_terms_version = ?, "
               "updated_at = ? WHERE id = ? AND status = ?",
               (STATUS_ACTIVE, datetime.now(),
                (request.remote_addr or '')[:60], signature, snapshot, version,
                datetime.now(), aff['id'], STATUS_APPROVED))
    audit(db, 'AFFILIATE_ACCEPTED', 'affiliates',
          f"Affiliate {aff['id']} accepted terms {version}")
    db.commit()
    try:
        notify_accepted(db, aff['id'])
    except Exception:
        log.exception('Could not send the acceptance notifications for affiliate %s', aff['id'])
    aff = db.execute('SELECT * FROM affiliates WHERE id = ?', (aff['id'],)).fetchone()
    return render_template('affiliates/accepted.html', affiliate=aff, already=False)


# ── Appointment letter ───────────────────────────────────────────────────────

def _base_url():
    """Where affiliates are sent from emails: the public marketing site, never the
    private administration host. The site forwards the affiliate pages to this app."""
    from blueprints.marketing import _public_site_url
    return _public_site_url()


def _public_site():
    from blueprints.marketing import _public_site_url
    return _public_site_url()


# ── Notifications ────────────────────────────────────────────────────────────
# Who is told what, and when:
#   applicant applies ........ the applicant (we got it, what happens next) and HQ (review needed)
#   HQ approves .............. the applicant (appointment letter, below)
#   HQ declines .............. the applicant (a short, neutral note)
#   affiliate accepts ........ the affiliate (welcome, code, link) and HQ (now active)
# Mail is sent off the request thread; a mail problem is logged and never stops the action.

log = logging.getLogger(__name__)


def support_email():
    """Where affiliates are told to write for help."""
    return (os.environ.get('MARKETING_SUPPORT_EMAIL') or 'hello@cooperativems.com').strip()


def support_whatsapp_url(topic='the CoopMS partner programme'):
    """A WhatsApp chat link with the question started for them, or '' if no number is set.

    The number is MARKETING_SUPPORT_WHATSAPP (digits with the country code, no plus). It defaults
    to the onboarding line already shown on the public site.
    """
    from urllib.parse import quote
    number = re.sub(r'\D', '', os.environ.get('MARKETING_SUPPORT_WHATSAPP') or '2348071090281')
    if not number:
        return ''
    return f'https://wa.me/{number}?text=' + quote(f'Hello, I have a question about {topic}.')


@affiliates_bp.app_context_processor
def _affiliate_template_context():
    return {'affiliate_support_email': support_email(), 'affiliate_support_whatsapp': support_whatsapp_url()}


def _deliver(to, subject, html):
    """Send one email without making anyone wait for it."""
    if not to:
        return

    def _go(address, subject_line, body):
        try:
            send_email(address, subject_line, body)
        except Exception as exc:                       # pragma: no cover - network
            log.warning('Affiliate email to %s failed: %s', address, exc)

    run_in_background(_go, to, subject, html)


def _alert_hq(db, subject, html):
    """Tell whoever receives HQ alerts (the same people who get demo-request alerts)."""
    from blueprints.marketing import _notification_recipients
    for address in _notification_recipients(db):
        _deliver(address, subject, html)


def _hq_register_url():
    from blueprints.marketing import _hq_base_url
    return f"{_hq_base_url()}{url_for('affiliates.register')}"


def _button(url, label):
    return (f'<p style="margin:22px 0"><a href="{escape(url)}" style="background:#082b66;color:#fff;'
            f'padding:12px 20px;border-radius:6px;text-decoration:none;display:inline-block">{escape(label)}</a></p>')


def notify_application(db, affiliate_id):
    """A new application: confirm it to the applicant and ask HQ to review it."""
    aff = db.execute('SELECT * FROM affiliates WHERE id = ?', (affiliate_id,)).fetchone()
    if not aff:
        return
    name = escape(aff['full_name'])
    helper = (db.execute('SELECT full_name FROM affiliates WHERE id = ?', (aff['submitted_by_affiliate_id'],)).fetchone()
              if aff['submitted_by_affiliate_id'] else None)
    assisted_html = ''
    if (aff['submitted_via'] or '') == 'team' and helper:
        assisted_html = (f'<p style="background:#fff8e1;border:1px solid #f4b51c;border-radius:8px;padding:12px 16px">'
                         f'This application was entered for you by <strong>{escape(helper["full_name"])}</strong>, a CoopMS '
                         'partner, with your agreement. If that is not right, or you would like your information removed, '
                         f'please write to <a href="mailto:{escape(support_email())}">{escape(support_email())}</a> and '
                         'we will act on it.</p>')
    elif (aff['submitted_via'] or '') == 'staff':
        assisted_html = ('<p style="background:#fff8e1;border:1px solid #f4b51c;border-radius:8px;padding:12px 16px">'
                         'This application was entered for you by a member of the CoopMS team, with your agreement. If that '
                         'is not right, or you would like your information removed, please write to '
                         f'<a href="mailto:{escape(support_email())}">{escape(support_email())}</a>.</p>')
    privacy_url = f"{_public_site()}/privacy#partners"
    _deliver(aff['email'], 'We received your CoopMS partner application', f"""
      <p>Hello {name},</p>
      <p>Thank you for applying to become a CoopMS partner. We have received your application.</p>
      {assisted_html}
      <p><strong>What happens next</strong></p>
      <ol>
        <li>Our team reviews your application.</li>
        <li>We contact you to arrange a short interview.</li>
        <li>If you are approved, you receive an appointment letter with your partner code and the
            terms. You join the programme once you accept them.</li>
      </ol>
      <p>There is no fee at any stage. If you have a question, <a href="{escape(support_whatsapp_url())}">message us
         on WhatsApp</a> or write to <a href="mailto:{escape(support_email())}">{escape(support_email())}</a>.</p>
      <p style="color:#475569;font-size:13px">We use the information in your application only to assess it and, if you
         are approved, to run the partner programme, as set out in our
         <a href="{escape(privacy_url)}">Privacy Policy</a>. You can withdraw your consent at any time by writing to us.</p>
      <p>Regards,<br><strong>The CoopMS Team</strong></p>""")

    recruiter = (db.execute('SELECT full_name, code FROM affiliates WHERE id = ?', (aff['recruited_by'],)).fetchone()
                 if aff['recruited_by'] else None)
    route_text, consent_text = describe_submission(aff, helper['full_name'] if helper else None)
    view = application_view(aff)
    flags_html = ''
    if view['flags']:
        flags_html = ('<div style="background:#fff8e1;border:1px solid #f4b51c;border-radius:8px;padding:12px 16px;margin:16px 0">'
                      '<strong>Check before approving</strong><ul style="margin:6px 0 0">'
                      + ''.join(f'<li>{escape(f)}</li>' for f in view['flags']) + '</ul></div>')
    answers_html = ''
    if view['rows']:
        answers_html = ('<p><strong>Their answers</strong></p><table cellpadding="5" cellspacing="0" '
                        'style="border-collapse:collapse;font-size:14px">'
                        + ''.join(f'<tr><td style="color:#475569;border-bottom:1px solid #e2e8f0">{escape(q)}</td>'
                                  f'<td style="border-bottom:1px solid #e2e8f0"><strong>{escape(a)}</strong></td></tr>'
                                  for q, a in view['rows']) + '</table>')
    _alert_hq(db, f"Affiliate application to review: {aff['full_name']}", f"""
      <h2>New partner application</h2>
      <p>Someone has applied to join the CoopMS affiliate programme. <strong>Approval is required</strong>
         before a partner code can be issued.</p>
      <table cellpadding="6" cellspacing="0" style="border-collapse:collapse;">
        <tr><td><strong>Name</strong></td><td>{name}</td></tr>
        <tr><td><strong>Email</strong></td><td>{escape(aff['email'])}</td></tr>
        <tr><td><strong>Phone</strong></td><td>{escape(aff['phone'] or '')}</td></tr>
        <tr><td><strong>Referred by</strong></td><td>{escape(recruiter['full_name'] + ' (' + recruiter['code'] + ')') if recruiter else 'Nobody recorded'}</td></tr>
        <tr><td><strong>How it arrived</strong></td><td>{escape(route_text)}</td></tr>
        <tr><td><strong>Consent</strong></td><td>{escape(consent_text)}</td></tr>
      </table>
      {flags_html}
      {answers_html}
      <p><strong>In their own words</strong><br>{escape(aff['notes'] or 'Nothing written.')}</p>
      <p><strong>Next:</strong> review the application, arrange the interview, then approve or decline it.</p>
      {_button(_hq_register_url(), 'Review in HQ')}""")


def notify_declined(aff):
    """A short, neutral note. No reason is given by email; the team can follow up in person."""
    _deliver(aff['email'], 'Update on your CoopMS partner application', f"""
      <p>Hello {escape(aff['full_name'])},</p>
      <p>Thank you for your interest in becoming a CoopMS partner and for the time you took to apply.
         After review, we are not able to take your application forward at this time.</p>
      <p>If you would like to talk about it, write to
         <a href="mailto:{escape(support_email())}">{escape(support_email())}</a>.</p>
      <p>Regards,<br><strong>The CoopMS Team</strong></p>""")


def notify_accepted(db, affiliate_id):
    """The affiliate accepted: welcome them, and let HQ know they are now active."""
    aff = db.execute('SELECT * FROM affiliates WHERE id = ?', (affiliate_id,)).fetchone()
    if not aff:
        return
    lead = (db.execute('SELECT full_name FROM affiliates WHERE id = ?', (aff['parent_id'],)).fetchone()
            if aff['parent_id'] else None)
    guide = (f"Your team lead is <strong>{escape(lead['full_name'])}</strong>, who will walk you through how the "
             'programme works.' if lead else 'The CoopMS partner team will walk you through how the programme works.')
    statement_url = f"{_base_url()}{url_for('affiliates.request_statement')}"
    _deliver(aff['email'], 'Welcome to the CoopMS partner programme', f"""
      <p>Dear {escape(aff['full_name'])},</p>
      <p>Welcome aboard. You have accepted your appointment and are now part of the CoopMS partner programme.</p>
      <p style="font-size:18px">Your partner code is
         <strong style="font-family:monospace">{escape(aff['code'] or '')}</strong></p>
      <p>Quote it on every cooperative enquiry you bring in, or share your personal link:<br>
         <a href="{escape(_public_site())}/?ref={escape(aff['code'] or '')}">{escape(_public_site())}/?ref={escape(aff['code'] or '')}</a></p>
      <p>{guide}</p>
      <p>You can follow your introductions at any time on your private statement. No password is needed:
         we email you a fresh link whenever you ask.</p>
      {_button(statement_url, 'Open my statement')}
      <p style="color:#475569;font-size:13px">Questions? <a href="{escape(support_whatsapp_url())}">Message us on
         WhatsApp</a> or write to <a href="mailto:{escape(support_email())}">{escape(support_email())}</a>.</p>""")
    _alert_hq(db, f"Affiliate accepted their appointment: {aff['full_name']}", f"""
      <h2>New active partner</h2>
      <p><strong>{escape(aff['full_name'])}</strong> ({escape(aff['email'])}) accepted their appointment and is now
         active with the code <strong style="font-family:monospace">{escape(aff['code'] or '')}</strong>.</p>
      {_button(_hq_register_url(), 'Open the affiliate register')}""")


def _send_appointment(db, aff):
    """The congratulatory letter: states the code, sets out the MOU, and carries
    the acceptance link. Best-effort — approval still stands if mail is down, and
    the link can be copied from the affiliate's row."""
    link = f"{_base_url()}{url_for('affiliates.accept_appointment', token=aff['accept_token'])}"
    terms_html = ''.join(
        f"<p style='margin:0 0 10px'><strong>{title}</strong><br>{body}</p>"
        for title, body in MOU_TERMS)
    html = f"""
      <p>Dear {escape(aff['full_name'])},</p>
      <p>Congratulations — your application to join the CoopMS affiliate channel has been
         approved following compliance review.</p>
      <p style="font-size:18px"><strong>Your affiliate code is
         <span style="font-family:monospace">{aff['code']}</span></strong></p>
      <p>Quote this code on every cooperative enquiry and onboarding form you complete. It is
         how each introduction is credited to you.</p>
      <h3 style="margin-top:22px">Terms of reference</h3>
      {terms_html}
      <p style="margin-top:22px">
        <a href="{link}" style="background:#082b66;color:#fff;padding:12px 20px;
           border-radius:6px;text-decoration:none;display:inline-block">
           Accept the appointment</a></p>
      <p style="color:#475569;font-size:13px">You join the programme only once you accept.
         If the button does not work, open this link:<br>{link}</p>
      <p style="color:#475569;font-size:13px">Once you have accepted, you can see your
         introductions and earnings any time at
         <a href="{_base_url()}{url_for('affiliates.request_statement')}">your affiliate
         statement</a> — no password needed, we email you a link.</p>
    """
    try:
        return bool(send_email(aff['email'], 'Your CoopMS affiliate appointment', html))
    except Exception as exc:                      # pragma: no cover - network
        current_app.logger.warning('Affiliate appointment email failed for %s: %s',
                                   aff['email'], exc)
        return False


# ── HQ: the affiliate register ───────────────────────────────────────────────

@affiliates_bp.route('/hq/affiliates')
@hq_admin_required
def register():
    db = get_db()
    status = (request.args.get('status') or '').strip()
    where, params = '', []
    if status in (STATUS_APPLIED, STATUS_APPROVED, STATUS_ACTIVE, STATUS_DECLINED, STATUS_SUSPENDED):
        where, params = 'WHERE a.status = ?', [status]
    rows = db.execute(f'''
        SELECT a.*, p.full_name AS lead_name, p.code AS lead_code,
               r.full_name AS recruiter_name, h.full_name AS submitter_name
        FROM affiliates a
        LEFT JOIN affiliates p ON p.id = a.parent_id
        LEFT JOIN affiliates r ON r.id = a.recruited_by
        LEFT JOIN affiliates h ON h.id = a.submitted_by_affiliate_id
        {where}
        ORDER BY CASE a.status WHEN 'applied' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END,
                 a.full_name
    ''', params).fetchall()
    counts = {r['status']: r['n'] for r in db.execute(
        'SELECT status, COUNT(*) AS n FROM affiliates GROUP BY status').fetchall()}
    leads = db.execute("SELECT * FROM affiliates WHERE tier = 'lead' AND status = 'active' "
                       'ORDER BY full_name').fetchall()
    promotable = {a['id'] for a in rows if may_apply_for_promotion(db, a)}
    recruits = {a['id']: recruit_count(db, a['id']) for a in rows}
    return render_template('affiliates/register.html', affiliates=rows, counts=counts,
                           applications={a['id']: application_view(a) for a in rows},
                           leads=leads, active_status=status, promotable=promotable,
                           recruits=recruits, threshold=PROMOTION_THRESHOLD,
                           base_url=_base_url())


@affiliates_bp.route('/hq/affiliates/<int:aff_id>/review', methods=['POST'])
@hq_admin_required
def review(aff_id):
    """Compliance outcome. Approving issues the code and sends the appointment
    letter; the affiliate is still not in the programme until they accept."""
    db = get_db()
    aff = db.execute('SELECT * FROM affiliates WHERE id = ?', (aff_id,)).fetchone()
    if not aff:
        abort(404)
    action = (request.form.get('action') or '').strip()

    if action == 'decline':
        reason = (request.form.get('reason') or '').strip()
        db.execute('UPDATE affiliates SET status = ?, declined_reason = ?, reviewed_at = ?, '
                   'reviewed_by = ?, updated_at = ? WHERE id = ?',
                   (STATUS_DECLINED, reason, datetime.now(), current_user.id,
                    datetime.now(), aff_id))
        audit(db, 'AFFILIATE_DECLINED', 'affiliates', f"{aff['full_name']}: {reason}")
        db.commit()
        try:
            notify_declined(aff)
        except Exception:
            log.exception('Could not send the decline notice for affiliate %s', aff_id)
        flash(f"{aff['full_name']} declined; they have been sent a short note.", 'info')
        return redirect(url_for('affiliates.register'))

    if action != 'approve':
        flash('Choose approve or decline.', 'warning')
        return redirect(url_for('affiliates.register'))
    if aff['status'] not in (STATUS_APPLIED, STATUS_DECLINED):
        flash('Only an applicant can be approved.', 'warning')
        return redirect(url_for('affiliates.register'))

    tier = TIER_LEAD if (request.form.get('tier') or '') == TIER_LEAD else TIER_MEMBER
    parent_id = None
    if tier == TIER_MEMBER:
        parent_id, problem = checked_team_lead(db, request.form.get('parent_id'), aff_id)
        if problem:
            flash(problem, 'danger')
            return redirect(url_for('affiliates.register'))
    # (a lead sits at the top of their own team, so parent_id stays empty for them)
    code = aff['code'] or generate_code(db, aff['full_name'], tier)
    token = secrets.token_urlsafe(24)
    db.execute('UPDATE affiliates SET status = ?, tier = ?, parent_id = ?, code = ?, '
               'accept_token = ?, accept_token_expires_at = ?, approved_at = ?, reviewed_at = ?, '
               'reviewed_by = ?, updated_at = ? WHERE id = ?',
               (STATUS_APPROVED, tier, parent_id, code, token,
                datetime.now() + timedelta(days=APPOINTMENT_LINK_DAYS), datetime.now(),
                datetime.now(), current_user.id, datetime.now(), aff_id))
    db.commit()
    aff = db.execute('SELECT * FROM affiliates WHERE id = ?', (aff_id,)).fetchone()
    sent = _send_appointment(db, aff)
    audit(db, 'AFFILIATE_APPROVED', 'affiliates',
          f"{aff['full_name']} approved as {tier}, code {code}")
    db.commit()
    flash(f"{aff['full_name']} approved — code {code}. "
          + ('Appointment letter sent.' if sent else
             'Could not send the letter; copy the acceptance link from their row.'),
          'success' if sent else 'warning')
    return redirect(url_for('affiliates.register'))


@affiliates_bp.route('/hq/affiliates/<int:aff_id>/resend', methods=['POST'])
@hq_admin_required
def resend_appointment(aff_id):
    db = get_db()
    aff = db.execute('SELECT * FROM affiliates WHERE id = ?', (aff_id,)).fetchone()
    if not aff or aff['status'] != STATUS_APPROVED:
        flash('Only an approved affiliate who has not yet accepted can be re-sent.', 'warning')
        return redirect(url_for('affiliates.register'))
    # A re-sent letter carries a new link; the old one stops working.
    db.execute('UPDATE affiliates SET accept_token = ?, accept_token_expires_at = ?, updated_at = ? '
               'WHERE id = ?',
               (secrets.token_urlsafe(24), datetime.now() + timedelta(days=APPOINTMENT_LINK_DAYS),
                datetime.now(), aff_id))
    db.commit()
    aff = db.execute('SELECT * FROM affiliates WHERE id = ?', (aff_id,)).fetchone()
    ok = _send_appointment(db, aff)
    audit(db, 'AFFILIATE_LETTER_RESENT', 'affiliates', aff['full_name'])
    db.commit()
    flash('Appointment letter re-sent.' if ok else 'Could not send the letter.',
          'success' if ok else 'danger')
    return redirect(url_for('affiliates.register'))


@affiliates_bp.route('/hq/affiliates/<int:aff_id>/team', methods=['POST'])
@hq_admin_required
def set_team(aff_id):
    """Move a member to another lead, promote, suspend, or restore."""
    db = get_db()
    aff = db.execute('SELECT * FROM affiliates WHERE id = ?', (aff_id,)).fetchone()
    if not aff:
        abort(404)
    action = (request.form.get('action') or 'move').strip()

    if action in ('suspend', 'restore'):
        new_status = STATUS_SUSPENDED if action == 'suspend' else STATUS_ACTIVE
        if action == 'restore' and not aff['accepted_at']:
            flash('They have not accepted their appointment, so there is nothing to restore.',
                  'warning')
            return redirect(url_for('affiliates.register'))
        if action == 'suspend' and aff['status'] != STATUS_ACTIVE:
            flash('Only an active affiliate can be suspended.', 'warning')
            return redirect(url_for('affiliates.register'))
        if action == 'restore' and aff['status'] != STATUS_SUSPENDED:
            flash('Only a suspended affiliate can be restored.', 'warning')
            return redirect(url_for('affiliates.register'))
        db.execute('UPDATE affiliates SET status = ?, updated_at = ? WHERE id = ?',
                   (new_status, datetime.now(), aff_id))
        released = release_held(db, aff_id) if action == 'restore' else 0
        audit(db, 'AFFILIATE_STATUS', 'affiliates',
              f"{aff['full_name']} -> {new_status}" + (f"; {released} held earning(s) released" if released else ''))
        db.commit()
        if action == 'suspend':
            flash(f"{aff['full_name']} suspended. Commission earned from now on is held, not paid.", 'info')
        else:
            flash(f"{aff['full_name']} restored." + (f' {released} held earning(s) released.' if released else ''),
                  'info')
        return redirect(url_for('affiliates.register'))

    if action == 'forfeit':
        # The terms say misconduct ends the appointment and forfeits unpaid commission.
        reason = (request.form.get('reason') or '').strip()
        if aff['status'] != STATUS_SUSPENDED:
            flash('Suspend the affiliate first; only a suspended affiliate has commission on hold.', 'warning')
            return redirect(url_for('affiliates.register'))
        if len(reason) < 5:
            flash('Say why the held commission is being forfeited.', 'danger')
            return redirect(url_for('affiliates.register'))
        gone = forfeit_held(db, aff_id, reason[:300])
        audit(db, 'AFFILIATE_FORFEIT', 'affiliates',
              f"{aff['full_name']}: {gone} held earning(s) forfeited. {reason[:300]}")
        db.commit()
        flash(f'{gone} held earning(s) forfeited.', 'info')
        return redirect(url_for('affiliates.register'))

    if action == 'promote':
        if aff['tier'] == TIER_LEAD:
            flash('Already a team lead.', 'info')
            return redirect(url_for('affiliates.register'))
        if aff['status'] != STATUS_ACTIVE:
            flash('Only an active affiliate can be promoted.', 'warning')
            return redirect(url_for('affiliates.register'))
        n = recruit_count(db, aff['id'])
        forced = n < PROMOTION_THRESHOLD
        if forced and not request.form.get('force'):
            flash(f"{aff['full_name']} has introduced {n} active affiliate(s); "
                  f"{PROMOTION_THRESHOLD} are needed. Tick override to promote anyway.",
                  'warning')
            return redirect(url_for('affiliates.register'))
        # They leave their old lead, and the members they introduced follow them
        # into the new team. (Other team leads they introduced keep their own teams.)
        db.execute('UPDATE affiliates SET tier = ?, parent_id = NULL, promoted_at = ?, '
                   'updated_at = ? WHERE id = ?',
                   (TIER_LEAD, datetime.now(), datetime.now(), aff_id))
        moved = db.execute("SELECT COUNT(*) FROM affiliates WHERE recruited_by = ? AND tier = 'member'",
                           (aff_id,)).fetchone()[0]
        db.execute("UPDATE affiliates SET parent_id = ?, updated_at = ? WHERE recruited_by = ? AND tier = 'member'",
                   (aff_id, datetime.now(), aff_id))
        audit(db, 'AFFILIATE_PROMOTED', 'affiliates',
              f"{aff['full_name']} promoted to team lead; {moved} recruit(s) moved across"
              + (f' (threshold overridden: {n} of {PROMOTION_THRESHOLD})' if forced else ''))
        db.commit()
        flash(f"{aff['full_name']} is now a team lead. {moved} recruit(s) moved into their team.",
              'success')
        return redirect(url_for('affiliates.register'))

    if aff['tier'] == TIER_LEAD:
        flash('A team lead sits at the top of their own team and cannot be placed under another.', 'warning')
        return redirect(url_for('affiliates.register'))
    parent_id, problem = checked_team_lead(db, request.form.get('parent_id'), aff_id)
    if problem:
        flash(problem, 'danger')
        return redirect(url_for('affiliates.register'))
    db.execute('UPDATE affiliates SET parent_id = ?, updated_at = ? WHERE id = ?',
               (parent_id, datetime.now(), aff_id))
    audit(db, 'AFFILIATE_TEAM', 'affiliates', f"{aff['full_name']} moved team")
    db.commit()
    flash('Team updated.', 'success')
    return redirect(url_for('affiliates.register'))


# ── Attribution ──────────────────────────────────────────────────────────────

def attach_code_to_lead(db, lead_id, code):
    """Record the referral code on a lead and resolve it to an affiliate.

    The code is stored exactly as it arrived even when it resolves to nobody, so
    a mistyped or retired code shows up as unresolved and can be corrected,
    rather than the introduction silently going unpaid.
    """
    raw = (code or '').strip()
    if not raw:
        return None
    aff = resolve_code(db, raw)
    db.execute('UPDATE marketing_leads SET affiliate_code = ?, affiliate_id = ? WHERE id = ?',
               (raw, aff['id'] if attributable(aff) else None, lead_id))
    return aff


def link_lead_to_client(db, lead_id, client_id):
    """Tie a CRM lead to the billing client it became, and snapshot who
    introduced it. Attribution is copied onto the client so that later edits to
    the lead cannot move a commission after the fact."""
    lead = db.execute('SELECT * FROM marketing_leads WHERE id = ?', (lead_id,)).fetchone()
    client = db.execute('SELECT * FROM hq_clients WHERE id = ?', (client_id,)).fetchone()
    if not lead or not client:
        return None
    db.execute('UPDATE marketing_leads SET client_id = ? WHERE id = ?', (client_id, lead_id))
    # First introduction wins: never overwrite an attribution already on a client.
    if not client['affiliate_id']:
        db.execute('UPDATE hq_clients SET lead_id = ?, affiliate_id = ?, attributed_at = ? '
                   'WHERE id = ?',
                   (lead_id, lead['affiliate_id'], datetime.now(), client_id))
    else:
        db.execute('UPDATE hq_clients SET lead_id = COALESCE(lead_id, ?) WHERE id = ?',
                   (lead_id, client_id))
    return lead['affiliate_id']


def commission_locked(db, client_id):
    """True once live commission (earned or held) exists on this cooperative.

    From then on the introducer must not change: moving the credit mid-deal would
    send later instalments to someone else. Refunding the payment reverses the
    commission, which unlocks it again.
    """
    return bool(db.execute(
        "SELECT 1 FROM affiliate_commissions WHERE client_id = ? AND status IN ('earned', 'held') LIMIT 1",
        (client_id,)).fetchone())


def _phone_tail(value):
    digits = re.sub(r'\D', '', value or '')
    return digits[-10:] if len(digits) >= 7 else ''


def self_referral_signals(affiliate, lead=None, client=None):
    """Reasons to suspect an affiliate is crediting themselves, as plain sentences.

    A signal is a prompt to look, not a verdict: the operator decides.
    """
    signals = []
    a_email = (affiliate['email'] or '').strip().lower()
    a_phone = _phone_tail(affiliate['phone'])
    if lead is not None:
        if a_email and a_email == (lead['email'] or '').strip().lower():
            signals.append('the enquiry used the affiliate\'s own email address')
        if a_phone and a_phone == _phone_tail(lead['phone']):
            signals.append('the enquiry used the affiliate\'s own phone number')
    if client is not None:
        if a_email and a_email == (client['billing_email'] or '').strip().lower():
            signals.append('the cooperative\'s billing email is the affiliate\'s own')
        if a_phone and a_phone == _phone_tail(client['phone']):
            signals.append('the cooperative\'s phone is the affiliate\'s own')
    return signals


def attribution_flags(db, affiliate):
    """Self-referral signals across everything credited to one affiliate."""
    flags = []
    for lead in db.execute('SELECT * FROM marketing_leads WHERE affiliate_id = ?',
                           (affiliate['id'],)).fetchall():
        client = (db.execute('SELECT * FROM hq_clients WHERE id = ?', (lead['client_id'],)).fetchone()
                  if lead['client_id'] else None)
        for signal in self_referral_signals(affiliate, lead, client):
            flags.append((lead['society_name'], signal))
    return flags


def attribution_rows(db):
    """Per-affiliate introductions and what they turned into.

    Money comes from the ledger side (hq_billing.setup_paid) rather than from
    anything stored here, so this report cannot drift from what was invoiced.
    """
    rows = []
    for aff in db.execute(
            "SELECT a.*, p.full_name AS lead_name FROM affiliates a "
            'LEFT JOIN affiliates p ON p.id = a.parent_id '
            "WHERE a.status IN ('active','suspended') ORDER BY a.tier DESC, a.full_name"
    ).fetchall():
        leads = db.execute('SELECT COUNT(*) FROM marketing_leads WHERE affiliate_id = ?',
                           (aff['id'],)).fetchone()[0]
        clients = db.execute('SELECT * FROM hq_clients WHERE affiliate_id = ?',
                             (aff['id'],)).fetchall()
        charged = sum(setup_charged(db, c['id']) for c in clients)
        paid = sum(setup_paid(db, c['id']) for c in clients)
        rows.append({
            'affiliate': aff,
            'leads': leads,
            'clients': clients,
            'client_count': len(clients),
            'setup_charged': round(charged, 2),
            'setup_paid': round(paid, 2),
            'outstanding': round(charged - paid, 2),
            'flags': attribution_flags(db, aff),
        })
    return rows


@affiliates_bp.route('/hq/affiliates/attribution')
@hq_admin_required
def attribution():
    """Who introduced what, and how much of it has actually been collected.
    No commission is accrued or owed from this screen — it reports only."""
    db = get_db()
    rows = attribution_rows(db)
    unresolved = db.execute(
        "SELECT id, society_name, full_name, affiliate_code, created_at FROM marketing_leads "
        "WHERE affiliate_code IS NOT NULL AND affiliate_code != '' AND affiliate_id IS NULL "
        'ORDER BY created_at DESC').fetchall()
    unlinked = db.execute(
        'SELECT * FROM hq_clients WHERE lead_id IS NULL ORDER BY name').fetchall()
    return render_template('affiliates/attribution.html', rows=rows, unresolved=unresolved,
                           unlinked=unlinked,
                           totals={
                               'leads': sum(r['leads'] for r in rows),
                               'clients': sum(r['client_count'] for r in rows),
                               'paid': round(sum(r['setup_paid'] for r in rows), 2),
                               'outstanding': round(sum(r['outstanding'] for r in rows), 2),
                           })


@affiliates_bp.route('/hq/affiliates/leads/<int:lead_id>/code', methods=['POST'])
@hq_admin_required
def fix_lead_code(lead_id):
    """Correct or add the referral code on a lead — for codes given verbally,
    mistyped by the cooperative, or added after the enquiry arrived."""
    db = get_db()
    if not db.execute('SELECT 1 FROM marketing_leads WHERE id = ?', (lead_id,)).fetchone():
        abort(404)
    code = (request.form.get('affiliate_code') or '').strip()
    if not code:
        db.execute('UPDATE marketing_leads SET affiliate_code = NULL, affiliate_id = NULL '
                   'WHERE id = ?', (lead_id,))
        audit(db, 'LEAD_ATTRIBUTION_CLEARED', 'affiliates', f'Lead #{lead_id}')
        db.commit()
        flash('Attribution cleared for that lead.', 'info')
        return redirect(url_for('affiliates.attribution'))
    aff = attach_code_to_lead(db, lead_id, code)
    audit(db, 'LEAD_ATTRIBUTION_SET', 'affiliates',
          f"Lead #{lead_id} -> {code} ({'resolved' if attributable(aff) else 'unresolved'})")
    db.commit()
    if attributable(aff):
        flash(f"Lead credited to {aff['full_name']} ({aff['code']}).", 'success')
    elif aff:
        flash(f"{aff['code']} belongs to {aff['full_name']}, who is {aff['status']} — "
              f'the lead is recorded but not credited.', 'warning')
    else:
        flash(f'No active affiliate has the code {code}. It is recorded so you can correct it.',
              'warning')
    return redirect(url_for('affiliates.attribution'))


@affiliates_bp.route('/hq/affiliates/clients/<int:client_id>/link', methods=['POST'])
@hq_admin_required
def link_client(client_id):
    """Say which enquiry a billing client came from. This is what joins the CRM
    to billing, and therefore what makes an introduction payable."""
    db = get_db()
    client = db.execute('SELECT * FROM hq_clients WHERE id = ?', (client_id,)).fetchone()
    if not client:
        abort(404)
    if commission_locked(db, client_id):
        flash(f"Commission has already been earned on {client['name']}, so who introduced it "
              'cannot be changed. If the payment was refunded, record the refund first; that '
              'reverses the commission and unlocks this.', 'warning')
        return redirect(url_for('affiliates.attribution'))
    lead_id = request.form.get('lead_id')
    if not lead_id:
        db.execute('UPDATE hq_clients SET lead_id = NULL, affiliate_id = NULL, '
                   'attributed_at = NULL WHERE id = ?', (client_id,))
        audit(db, 'CLIENT_ATTRIBUTION_CLEARED', 'affiliates', client['name'])
        db.commit()
        flash(f"Attribution cleared for {client['name']}.", 'info')
        return redirect(url_for('affiliates.attribution'))
    try:
        lead_number = int(lead_id)
    except (TypeError, ValueError):
        flash('Choose an enquiry from the list.', 'danger')
        return redirect(url_for('affiliates.attribution'))
    aff_id = link_lead_to_client(db, lead_number, client_id)
    audit(db, 'CLIENT_LINKED_TO_LEAD', 'affiliates',
          f"{client['name']} linked to lead #{lead_id}")
    db.commit()
    flash(f"{client['name']} linked." + ('' if aff_id else
          ' That enquiry has no affiliate code, so nothing is credited.'),
          'success' if aff_id else 'warning')
    if aff_id:
        credited = db.execute('SELECT * FROM affiliates WHERE id = ?', (aff_id,)).fetchone()
        lead = db.execute('SELECT * FROM marketing_leads WHERE id = ?', (lead_number,)).fetchone()
        fresh = db.execute('SELECT * FROM hq_clients WHERE id = ?', (client_id,)).fetchone()
        signals = self_referral_signals(credited, lead, fresh) if credited and lead else []
        if signals:
            flash(f"Check this one before any commission is paid: {'; '.join(signals)}.", 'warning')
    return redirect(url_for('affiliates.attribution'))


# ── Commission ───────────────────────────────────────────────────────────────
# The pool is a fixed share of the setup fee and is split between at most two
# people, so the cost of the channel is capped at the pool rate however the tree
# is shaped. A member with no team lead still earns only their own rate — the
# lead's share is simply not paid — because paying an unattached member the
# whole pool would make leaving a team the profitable move.

DEFAULT_POOL_RATE = 20.0
DEFAULT_MEMBER_RATE = 15.0
DEFAULT_LEAD_RATE = 5.0

ROLE_DIRECT = 'direct'
ROLE_OVERRIDE = 'override'
STATUS_EARNED = 'earned'
# The original earning, once cancelled.
STATUS_REVERSED = 'reversed'
# The compensating negative row that cancelled it. A distinct status because it
# is not itself a reversed earning, and because the uniqueness guard on earned
# rows must not see it.
STATUS_CLAWBACK = 'clawback'
# Earned while the affiliate is suspended. Not owed: it is released if they are
# restored, or forfeited if the appointment ends for misconduct (see the terms).
STATUS_HELD = 'held'
STATUS_FORFEITED = 'forfeited'
# Rows that make up what an affiliate is owed. A reversed earning and its
# clawback cancel out; held and forfeited rows are never part of the balance.
COUNTED_STATUSES = (STATUS_EARNED, STATUS_REVERSED, STATUS_CLAWBACK)
_COUNTED_SQL = "('earned', 'reversed', 'clawback')"


def commission_rates(db):
    """Configured rates as percentages of the setup fee.

    member + lead should equal the pool; if a setting has been edited to break
    that, the pool is treated as the sum so the split can never quietly cost
    more than it claims to.
    """
    def _get(key, default):
        row = db.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
        try:
            return max(0.0, float(row['value'])) if row and row['value'] not in (None, '') else default
        except (TypeError, ValueError):
            return default

    member = _get('affiliate_member_rate', DEFAULT_MEMBER_RATE)
    lead = _get('affiliate_lead_rate', DEFAULT_LEAD_RATE)
    pool = _get('affiliate_pool_rate', DEFAULT_POOL_RATE)
    if round(member + lead, 6) != round(pool, 6):
        pool = round(member + lead, 2)
    return {'pool': pool, 'member': member, 'lead': lead}


def _earner_split(db, affiliate):
    """Who earns what on one introduction, as (affiliate_id, role, rate) rows.

    A team lead who closed the deal himself takes the whole pool with no
    override, since there is nobody above him to share with.
    """
    rates = commission_rates(db)
    if affiliate['tier'] == TIER_LEAD:
        return [(affiliate['id'], ROLE_DIRECT, rates['pool'], None)]

    rows = [(affiliate['id'], ROLE_DIRECT, rates['member'], None)]
    parent_id = affiliate['parent_id']
    if parent_id:
        parent = db.execute("SELECT * FROM affiliates WHERE id = ? AND status = 'active'",
                            (parent_id,)).fetchone()
        if parent:
            rows.append((parent['id'], ROLE_OVERRIDE, rates['lead'], affiliate['id']))
    # No lead, or a lead who is no longer active: their share is simply not paid.
    return rows


def setup_paid_on_invoice(db, invoice_id):
    """Setup-fee money on one paid invoice. Commission follows cash, so this is
    what an earning event is measured on."""
    row = db.execute(
        "SELECT COALESCE(SUM(it.amount), 0) FROM hq_invoice_items it "
        "JOIN hq_invoices i ON i.id = it.invoice_id "
        "WHERE it.invoice_id = ? AND it.item_type = ? AND i.status = 'paid'",
        (invoice_id, SETUP_ITEM_TYPE)).fetchone()
    return round(float(row[0] or 0), 2)


def commission_plan(db, invoice_id):
    """Earn commission on the setup-fee cash of a newly paid invoice.

    Idempotent: a repeated mark-paid, or a gateway callback replayed by the
    provider, must not pay twice. Returns the rows written.
    """
    basis = setup_paid_on_invoice(db, invoice_id)
    if basis <= 0:
        return []
    inv = db.execute('SELECT * FROM hq_invoices WHERE id = ?', (invoice_id,)).fetchone()
    if not inv:
        return []
    client = db.execute('SELECT * FROM hq_clients WHERE id = ?', (inv['client_id'],)).fetchone()
    if not client or not client['affiliate_id']:
        return []                      # nobody introduced this cooperative
    affiliate = db.execute('SELECT * FROM affiliates WHERE id = ?',
                           (client['affiliate_id'],)).fetchone()
    if not affiliate or affiliate['status'] not in (STATUS_ACTIVE, STATUS_SUSPENDED):
        return []

    return [dict(affiliate_id=aff_id, role=role, rate=rate, source_id=source_id,
                 basis=basis, client_id=client['id'], invoice_number=inv['invoice_number'])
            for aff_id, role, rate, source_id in _earner_split(db, affiliate)]


def accrue_for_invoice(db, invoice_id, created_by=None, plan=None):
    # A retry uses the original payment-time rates and attribution, not today's.
    plan = commission_plan(db, invoice_id) if plan is None else plan
    if setup_paid_on_invoice(db, invoice_id) <= 0:
        return []
    written = []
    for item in plan:
        aff_id, role, rate, source_id = (item[k] for k in ('affiliate_id', 'role', 'rate', 'source_id'))
        basis = item['basis']
        existing = db.execute(
            'SELECT 1 FROM affiliate_commissions WHERE invoice_id = ? AND affiliate_id = ? '
            "AND role = ? AND status IN ('earned', 'held')", (invoice_id, aff_id, role)).fetchone()
        if existing:
            continue
        amount = round(basis * rate / 100.0, 2)
        if amount <= 0:
            continue
        # A suspended affiliate's commission is held until their standing is settled.
        standing = db.execute('SELECT status FROM affiliates WHERE id = ?', (aff_id,)).fetchone()
        held = bool(standing) and standing['status'] == STATUS_SUSPENDED
        note = f"{rate:g}% of setup fee collected on {item['invoice_number']}"
        if held:
            note += ' (held while suspended)'
        db.execute(
            'INSERT INTO affiliate_commissions (affiliate_id, client_id, invoice_id, '
            ' source_affiliate_id, role, basis_amount, rate, amount, status, note, created_by) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (aff_id, item['client_id'], invoice_id, source_id, role, basis, rate, amount,
             STATUS_HELD if held else STATUS_EARNED, note, created_by))
        written.append({'affiliate_id': aff_id, 'role': role, 'rate': rate, 'amount': amount,
                        'status': STATUS_HELD if held else STATUS_EARNED})
    return written


def release_held(db, affiliate_id):
    """Turn a restored affiliate's held commission into earned commission."""
    return db.execute(
        "UPDATE affiliate_commissions SET status = 'earned', "
        "note = COALESCE(note, '') || ' (released when restored)' "
        "WHERE affiliate_id = ? AND status = 'held'", (affiliate_id,)).rowcount


def forfeit_held(db, affiliate_id, reason):
    """Give up a suspended affiliate's held commission, as the terms provide for misconduct."""
    return db.execute(
        "UPDATE affiliate_commissions SET status = 'forfeited', reversed_at = ?, "
        "note = COALESCE(note, '') || ' (forfeited: ' || ? || ')' "
        "WHERE affiliate_id = ? AND status = 'held'", (datetime.now(), reason, affiliate_id)).rowcount


def reverse_for_invoice(db, invoice_id, reason='', created_by=None):
    """Claw back commission when the money behind it goes away.

    Follows the ledger's reversal convention: a compensating negative row
    pointing at the original, so an affiliate's statement shows what was earned,
    what was taken back and why, instead of the earning silently vanishing.
    """
    rows = db.execute(
        "SELECT * FROM affiliate_commissions WHERE invoice_id = ? AND status IN ('earned', 'held')",
        (invoice_id,)).fetchall()
    reversed_rows = []
    for r in rows:
        if r['status'] == STATUS_HELD:
            # Never counted as owed, so there is nothing to claw back: just close it.
            # 'cancelled', not 'reversed': a reversed row only nets to zero against its clawback.
            db.execute("UPDATE affiliate_commissions SET status = 'cancelled', reversed_at = ?, "
                       "note = COALESCE(note, '') || ' (cancelled while held: ' || ? || ')' WHERE id = ?",
                       (datetime.now(), reason or 'reversed', r['id']))
            reversed_rows.append(r)
            continue
        db.execute(
            'INSERT INTO affiliate_commissions (affiliate_id, client_id, invoice_id, '
            ' source_affiliate_id, role, basis_amount, rate, amount, status, note, '
            ' reversal_of, created_by) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (r['affiliate_id'], r['client_id'], invoice_id, r['source_affiliate_id'],
             r['role'], -float(r['basis_amount'] or 0), r['rate'], -float(r['amount'] or 0),
             STATUS_CLAWBACK, f"Reversal: {reason}" if reason else 'Reversal', r['id'],
             created_by))
        db.execute("UPDATE affiliate_commissions SET status = 'reversed', reversed_at = ? "
                   'WHERE id = ?', (datetime.now(), r['id']))
        reversed_rows.append(r)
    return reversed_rows


def affiliate_balance(db, affiliate_id):
    """What this affiliate has earned net of reversals. Nothing here is paid —
    payout batches are a later slice."""
    row = db.execute(
        'SELECT COALESCE(SUM(amount), 0) FROM affiliate_commissions WHERE affiliate_id = ? '
        f'AND status IN {_COUNTED_SQL}', (affiliate_id,)).fetchone()
    return round(float(row[0] or 0), 2)


def held_balance(db, affiliate_id):
    """Commission being held while the affiliate is suspended."""
    row = db.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM affiliate_commissions "
        "WHERE affiliate_id = ? AND status = 'held'", (affiliate_id,)).fetchone()
    return round(float(row[0] or 0), 2)


# ── Statements ───────────────────────────────────────────────────────────────

@affiliates_bp.route('/hq/affiliates/commissions')
@hq_admin_required
def commissions():
    """What every affiliate has earned, and on what."""
    db = get_db()
    rates = commission_rates(db)
    rows = db.execute('''
        SELECT c.*, a.full_name, a.code, a.tier, cl.name AS client_name,
               i.invoice_number, s.full_name AS source_name
        FROM affiliate_commissions c
        JOIN affiliates a ON a.id = c.affiliate_id
        LEFT JOIN hq_clients cl ON cl.id = c.client_id
        LEFT JOIN hq_invoices i ON i.id = c.invoice_id
        LEFT JOIN affiliates s ON s.id = c.source_affiliate_id
        ORDER BY c.created_at DESC, c.id DESC
    ''').fetchall()
    totals = db.execute('''
        SELECT a.id, a.full_name, a.code, a.tier,
               COALESCE(SUM(CASE WHEN c.status IN ('earned', 'reversed', 'clawback') THEN c.amount END), 0) AS balance,
               COALESCE(SUM(CASE WHEN c.role = 'direct' AND c.amount > 0 AND c.status IN ('earned', 'reversed', 'clawback') THEN c.amount END), 0) AS direct,
               COALESCE(SUM(CASE WHEN c.role = 'override' AND c.amount > 0 AND c.status IN ('earned', 'reversed', 'clawback') THEN c.amount END), 0) AS override_earned,
               COALESCE(SUM(CASE WHEN c.status = 'held' THEN c.amount END), 0) AS held
        FROM affiliates a JOIN affiliate_commissions c ON c.affiliate_id = a.id
        GROUP BY a.id, a.full_name, a.code, a.tier
        HAVING COALESCE(SUM(c.amount), 0) <> 0 OR COUNT(c.id) > 0
        ORDER BY balance DESC
    ''').fetchall()
    return render_template('affiliates/commissions.html', rows=rows, totals=totals,
                           failures=db.execute("SELECT * FROM affiliate_commission_jobs WHERE status = 'pending' ORDER BY id").fetchall(),
                           rates=rates,
                           grand=round(sum(float(t['balance'] or 0) for t in totals), 2))


@affiliates_bp.route('/hq/affiliates/commission-jobs/<int:job_id>/retry', methods=['POST'])
@hq_admin_required
def retry_commission(job_id):
    from blueprints.hq_billing import _run_commission_job
    db = get_db()
    if not db.execute('SELECT id FROM affiliate_commission_jobs WHERE id = ?', (job_id,)).fetchone():
        abort(404)
    _run_commission_job(db, job_id)
    status = db.execute('SELECT status FROM affiliate_commission_jobs WHERE id = ?', (job_id,)).fetchone()['status']
    db.commit()
    flash('Commission processing completed.' if status == 'complete' else 'Processing still failed; the job remains pending.',
          'success' if status == 'complete' else 'warning')
    return redirect(url_for('affiliates.commissions'))


@affiliates_bp.route('/hq/affiliates/rates', methods=['POST'])
@hq_admin_required
def save_rates():
    """Back-office commission rates, as percentages of the setup fee."""
    db = get_db()

    def _num(key, default):
        try:
            return max(0.0, min(100.0, float(request.form.get(key) or default)))
        except (TypeError, ValueError):
            return default

    member = _num('affiliate_member_rate', DEFAULT_MEMBER_RATE)
    lead = _num('affiliate_lead_rate', DEFAULT_LEAD_RATE)
    pool = round(member + lead, 2)
    if pool > 100:
        flash('The member and lead shares cannot exceed 100% of the setup fee.', 'danger')
        return redirect(url_for('affiliates.commissions'))
    for key, val in (('affiliate_member_rate', member), ('affiliate_lead_rate', lead),
                     ('affiliate_pool_rate', pool)):
        db.execute('DELETE FROM settings WHERE key = ?', (key,))
        db.execute('INSERT INTO settings (key, value) VALUES (?, ?)', (key, str(val)))
    audit(db, 'AFFILIATE_RATES', 'affiliates',
          f'Member {member:g}%, lead {lead:g}%, pool {pool:g}% of setup fee')
    db.commit()
    flash(f'Rates saved — member {member:g}%, team lead {lead:g}%, '
          f'{pool:g}% of each setup fee in total. Existing commission is unchanged.', 'success')
    return redirect(url_for('affiliates.commissions'))


# ── Affiliate statement ──────────────────────────────────────────────────────
# Read-only, and reached by a short-lived emailed link rather than an account,
# because affiliates are external contractors and this instance also runs
# billing and tenant suspension.

PORTAL_TOKEN_MINUTES = 45
def _statement_rate_limited(ip):
    """Six statement-link requests per connection per 15 minutes, counted in the database
    so every worker shares the tally and a restart does not reset it."""
    return throttle(f'affiliate_statement:{ip}', 6, 15 * 60)


def issue_portal_token(db, affiliate_id, ip=''):
    from datetime import timedelta
    token = secrets.token_urlsafe(32)
    db.execute('INSERT INTO affiliate_portal_tokens (affiliate_id, token, expires_at, created_ip) '
               'VALUES (?, ?, ?, ?)',
               (affiliate_id, token,
                datetime.now() + timedelta(minutes=PORTAL_TOKEN_MINUTES), (ip or '')[:60]))
    return token


def _affiliate_for_token(db, token):
    row = db.execute('SELECT * FROM affiliate_portal_tokens WHERE token = ?', (token,)).fetchone()
    if not row:
        return None, 'unknown'
    expires = row['expires_at']
    if not hasattr(expires, 'year'):
        try:
            expires = datetime.fromisoformat(str(expires).replace('T', ' ').split('.')[0])
        except ValueError:
            return None, 'unknown'
    if expires < datetime.now():
        return None, 'expired'
    aff = db.execute('SELECT * FROM affiliates WHERE id = ?', (row['affiliate_id'],)).fetchone()
    if not aff or aff['status'] not in (STATUS_ACTIVE, STATUS_SUSPENDED):
        return None, 'closed'
    db.execute('UPDATE affiliate_portal_tokens SET last_used_at = ? WHERE id = ?',
               (datetime.now(), row['id']))
    return aff, 'ok'


def _direct_rate_for(db, affiliate):
    """What this affiliate earns on a cooperative they introduced themselves."""
    rates = commission_rates(db)
    return rates['pool'] if affiliate['tier'] == TIER_LEAD else rates['member']


def statement_context(db, affiliate):
    """Everything an affiliate should see about their own introductions.

    Earned and pipeline are kept strictly apart: earned is money the cooperative
    has paid, pipeline is what a still-unpaid setup fee would produce. Showing
    them as one number is how commission disputes start.
    """
    rates = commission_rates(db)
    my_rate = _direct_rate_for(db, affiliate)

    # Cooperatives this affiliate introduced.
    own = []
    pipeline_total = earned_total = 0.0
    for client in db.execute('SELECT * FROM hq_clients WHERE affiliate_id = ? ORDER BY name',
                             (affiliate['id'],)).fetchall():
        billed = setup_charged(db, client['id'])
        paid = setup_paid(db, client['id'])
        outstanding = round(billed - paid, 2)
        earned = round(float(db.execute(
            'SELECT COALESCE(SUM(amount), 0) FROM affiliate_commissions '
            f"WHERE affiliate_id = ? AND client_id = ? AND role = 'direct' AND status IN {_COUNTED_SQL}",
            (affiliate['id'], client['id'])).fetchone()[0] or 0), 2)
        potential = round(max(0.0, outstanding) * my_rate / 100.0, 2)
        earned_total += earned
        pipeline_total += potential
        own.append({'client': client, 'billed': billed, 'paid': paid,
                    'outstanding': outstanding, 'earned': earned, 'potential': potential})

    # For a team lead: the same again across their team, at the override rate.
    team = []
    team_earned = team_pipeline = 0.0
    if affiliate['tier'] == TIER_LEAD:
        for member in team_of(db, affiliate['id']):
            m_billed = m_paid = 0.0
            for client in db.execute('SELECT * FROM hq_clients WHERE affiliate_id = ?',
                                     (member['id'],)).fetchall():
                m_billed += setup_charged(db, client['id'])
                m_paid += setup_paid(db, client['id'])
            m_earned = round(float(db.execute(
                'SELECT COALESCE(SUM(amount), 0) FROM affiliate_commissions '
                f"WHERE affiliate_id = ? AND source_affiliate_id = ? AND role = 'override' AND status IN {_COUNTED_SQL}",
                (affiliate['id'], member['id'])).fetchone()[0] or 0), 2)
            m_potential = round(max(0.0, m_billed - m_paid) * rates['lead'] / 100.0, 2)
            team_earned += m_earned
            team_pipeline += m_potential
            team.append({'member': member, 'billed': round(m_billed, 2),
                         'paid': round(m_paid, 2), 'earned': m_earned,
                         'potential': m_potential})

    entries = db.execute('''
        SELECT c.*, cl.name AS client_name, i.invoice_number, s.full_name AS source_name
        FROM affiliate_commissions c
        LEFT JOIN hq_clients cl ON cl.id = c.client_id
        LEFT JOIN hq_invoices i ON i.id = c.invoice_id
        LEFT JOIN affiliates s ON s.id = c.source_affiliate_id
        WHERE c.affiliate_id = ? ORDER BY c.created_at DESC, c.id DESC''',
        (affiliate['id'],)).fetchall()

    return {
        'affiliate': affiliate,
        'rates': rates,
        'my_rate': my_rate,
        'own': own,
        'team': team,
        'entries': entries,
        'balance': affiliate_balance(db, affiliate['id']),
        'held': held_balance(db, affiliate['id']),
        # A ready-made link to share: the landing site records the code on any enquiry.
        'referral_link': (f"{_public_site()}/?ref={affiliate['code']}" if affiliate['code'] else ''),
        'earned_own': round(earned_total, 2),
        'earned_team': round(team_earned, 2),
        'pipeline': round(pipeline_total + team_pipeline, 2),
        'clawed_back': round(abs(float(db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM affiliate_commissions "
            "WHERE affiliate_id = ? AND status = 'clawback'",
            (affiliate['id'],)).fetchone()[0] or 0)), 2),
    }


def _send_statement_link(db, aff, token):
    link = f"{_base_url()}{url_for('affiliates.statement', token=token)}"
    html = f"""
      <p>Hello {escape(aff['full_name'])},</p>
      <p>Here is the link to your CoopMS affiliate statement. It works for the next
         {PORTAL_TOKEN_MINUTES} minutes; request another whenever you need one.</p>
      <p style="margin:22px 0">
        <a href="{link}" style="background:#082b66;color:#fff;padding:12px 20px;
           border-radius:6px;text-decoration:none;display:inline-block">View my statement</a></p>
      <p style="color:#475569;font-size:13px">If the button does not work, open this link:<br>{link}</p>
      <p style="color:#475569;font-size:13px">If you did not ask for this, you can ignore it —
         the link only shows your own introductions and earnings.</p>
    """
    try:
        return bool(send_email(aff['email'], 'Your CoopMS affiliate statement', html))
    except Exception as exc:                      # pragma: no cover - network
        current_app.logger.warning('Statement link email failed for %s: %s', aff['email'], exc)
        return False


@affiliates_bp.route('/affiliates/statement', methods=['GET', 'POST'])
@public_route
@csrf.exempt
def request_statement():
    """Ask for a link to your own statement."""
    if request.method == 'GET':
        return render_template('affiliates/statement-request.html',
                               minutes=PORTAL_TOKEN_MINUTES)

    db = get_db()
    ip = client_ip()
    # The same reply either way, so this page cannot be used to find out who is
    # an affiliate.
    done = render_template('affiliates/statement-request.html',
                           minutes=PORTAL_TOKEN_MINUTES, sent=True)
    if _statement_rate_limited(ip):
        flash('Too many requests from this connection. Please try again shortly.', 'warning')
        return render_template('affiliates/statement-request.html',
                               minutes=PORTAL_TOKEN_MINUTES), 429

    email = (request.form.get('email') or '').strip().lower()
    if not email or '@' not in email:
        flash('Enter the email address on your affiliate appointment.', 'danger')
        return render_template('affiliates/statement-request.html',
                               minutes=PORTAL_TOKEN_MINUTES), 400
    aff = db.execute("SELECT * FROM affiliates WHERE LOWER(email) = ? AND status IN "
                     "('active', 'suspended')", (email,)).fetchone()
    if aff:
        token = issue_portal_token(db, aff['id'], ip)
        db.commit()
        _send_statement_link(db, aff, token)
    return done


@affiliates_bp.route('/affiliates/statement/<token>')
@public_route
def statement(token):
    db = get_db()
    aff, why = _affiliate_for_token(db, token)
    if not aff:
        db.commit()
        return render_template('affiliates/statement-expired.html', why=why), 410 if why == 'expired' else 404
    ctx = statement_context(db, aff)
    db.commit()
    return render_template('affiliates/statement.html', token=token, **ctx)


@affiliates_bp.route('/affiliates/statement/<token>/onboard', methods=['GET', 'POST'])
@public_route
@csrf.exempt
def onboard(token):
    """An active affiliate fills the application in for someone who cannot do it themselves.

    The affiliate's private statement link is what proves who they are. The same questions, the same
    consent (given on the applicant's behalf, and confirmed to the applicant by email) and the same
    HQ review apply as on every other route; the application is credited to this affiliate's team.
    """
    from werkzeug.datastructures import MultiDict
    db = get_db()
    aff, why = _affiliate_for_token(db, token)
    if not aff or aff['status'] != STATUS_ACTIVE:
        db.commit()
        reason = why if not aff else 'closed'
        return render_template('affiliates/statement-expired.html', why=reason), 410 if reason == 'expired' else 404
    if request.method == 'POST':
        if throttle(f"affiliate_onboard:{aff['id']}", ONBOARD_LIMIT, ONBOARD_WINDOW):
            flash('You have entered a lot of applications in the last hour. Please try again later.', 'warning')
            return render_template('affiliates/onboard.html', affiliate=aff, token=token,
                                   **_form_context('team', request.form)), 429
        result, problem = submit_application(db, request.form, via='team', helper=aff)
        if problem:
            flash(problem, 'danger')
            return render_template('affiliates/onboard.html', affiliate=aff, token=token,
                                   **_form_context('team', request.form)), 400
        flash('Application sent. The applicant has been emailed a confirmation, and our team will review it '
              'and arrange an interview.', 'success')
        return redirect(url_for('affiliates.statement', token=token))
    db.commit()
    return render_template('affiliates/onboard.html', affiliate=aff, token=token,
                           **_form_context('team', MultiDict()))


@affiliates_bp.route('/hq/affiliates/<int:aff_id>/statement')
@hq_admin_required
def statement_as_admin(aff_id):
    """The same statement an affiliate sees — for answering their questions
    without asking them to forward their link."""
    db = get_db()
    aff = db.execute('SELECT * FROM affiliates WHERE id = ?', (aff_id,)).fetchone()
    if not aff:
        abort(404)
    return render_template('affiliates/statement.html', admin_view=True,
                           **statement_context(db, aff))
