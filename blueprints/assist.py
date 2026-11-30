"""Help desk: an officer makes a request for a member who cannot do it themselves."""
from flask import Blueprint, render_template, redirect, url_for, request, flash
from flask_login import login_required

import assisted
from database import get_db
from utils import role_required, audit, member_savings_balance

assist = Blueprint('assist', __name__)

RESULT_LIMIT = 20


def _mask_email(email):
    email = (email or '').strip()
    if '@' not in email:
        return ''
    name, domain = email.split('@', 1)
    return f'{name[:2]}***@{domain}'


@assist.route('/help-desk')
@login_required
@role_required('admin', 'secretary', 'member_services')
def desk():
    db = get_db()
    q = (request.args.get('q', '') or '').strip()
    results = []
    if len(q) >= 2:
        like = f'%{q.lower()}%'
        results = db.execute(
            """SELECT id, member_number, first_name, last_name, phone, email FROM members
               WHERE COALESCE(status, 'active') = 'active'
                 AND (lower(first_name || ' ' || last_name) LIKE ? OR lower(COALESCE(member_number, '')) LIKE ?
                      OR lower(COALESCE(phone, '')) LIKE ? OR lower(COALESCE(email, '')) LIKE ?)
               ORDER BY last_name, first_name LIMIT ?""",
            (like, like, like, like, RESULT_LIMIT)).fetchall()
        results = [dict(r, masked_email=_mask_email(r['email'])) for r in results]
    return render_template('assist/desk.html', q=q, results=results, limit=RESULT_LIMIT,
                           methods=assisted.METHODS, minutes=assisted.SESSION_MINUTES,
                           helping=assisted.active_member_id())


@assist.route('/help-desk/start/<int:member_id>', methods=['POST'])
@login_required
@role_required('admin', 'secretary', 'member_services')
def start(member_id):
    db = get_db()
    member = db.execute("SELECT * FROM members WHERE id = ? AND COALESCE(status, 'active') = 'active'",
                        (member_id,)).fetchone()
    if not member:
        flash('That member was not found, or is no longer active.', 'danger')
        return redirect(url_for('assist.desk'))
    if request.form.get('member_agrees') != '1':
        flash('Tick the box to confirm the member is with you and agrees to this request being made for them.',
              'danger')
        return redirect(url_for('assist.desk', q=request.form.get('q', '')))
    method = request.form.get('method', '')
    assisted.start(member_id, method)
    audit(db, 'ASSIST_START', 'members',
          f"Began helping member {member['member_number']} ({method or assisted.METHODS[0]}); "
          f"member present and agreed")
    db.commit()
    return redirect(url_for('assist.home'))


@assist.route('/help-desk/member')
@login_required
@role_required('admin', 'secretary', 'member_services')
def home():
    db = get_db()
    member_id = assisted.active_member_id()
    if not member_id:
        flash('Choose a member first.', 'info')
        return redirect(url_for('assist.desk'))
    member = db.execute('SELECT * FROM members WHERE id = ?', (member_id,)).fetchone()
    if not member:
        assisted.stop()
        return redirect(url_for('assist.desk'))
    open_campaigns = db.execute(
        "SELECT COUNT(*) FROM asset_campaigns WHERE status = 'open'").fetchone()[0]
    return render_template('assist/home.html', member=member,
                           savings=member_savings_balance(db, member_id),
                           open_campaigns=open_campaigns, minutes=assisted.SESSION_MINUTES)


@assist.route('/help-desk/finish', methods=['POST'])
@login_required
@role_required('admin', 'secretary', 'member_services')
def finish():
    db = get_db()
    member_id = assisted.active_member_id()
    if member_id:
        audit(db, 'ASSIST_END', 'members', f'Finished helping member id {member_id}')
        db.commit()
    assisted.stop()
    flash('Finished. You are no longer acting for the member.', 'success')
    return redirect(url_for('assist.desk'))
