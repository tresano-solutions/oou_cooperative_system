"""Which members can actually sign in to the portal, and how to fix those who cannot.

A member and a login are separate records. They are joined only by email
(see utils.member_for_user), so a member has portal access only when an active
login carries the same email address.
"""
import secrets
from datetime import datetime, timedelta

from werkzeug.security import generate_password_hash

from security import generate_account_setup_token

# Older members are slow to act on an email; a day was too short.
MEMBER_INVITE_HOURS = 24 * 7

STATUS_ACTIVE = 'active'
STATUS_INVITED = 'invited'
STATUS_EXPIRED = 'expired'
STATUS_NO_LOGIN = 'no_login'
STATUS_NO_EMAIL = 'no_email'
STATUS_INACTIVE = 'inactive'
STATUS_CONFLICT = 'conflict'

# status -> (label, what to do about it)
STATUSES = {
    STATUS_ACTIVE: ('Has access', 'Nothing to do.'),
    STATUS_INVITED: ('Invited', 'Invite sent and still valid; waiting for the member to set a password.'),
    STATUS_EXPIRED: ('Invite expired', 'The setup link ran out. Send a new invite.'),
    STATUS_NO_LOGIN: ('No login', 'Has an email but no login. Create the login and send an invite.'),
    STATUS_NO_EMAIL: ('No email', 'Add an email address on the member record first.'),
    STATUS_INACTIVE: ('Login switched off', 'The login is inactive. Reactivate it in Settings, Users.'),
    STATUS_CONFLICT: ('Username taken', 'Another login already uses this email as its username. Fix it in Settings, Users.'),
}
# Statuses where one click can send a fresh invite.
INVITABLE = (STATUS_NO_LOGIN, STATUS_EXPIRED, STATUS_INVITED)
BULK_STATUSES = (STATUS_NO_LOGIN, STATUS_EXPIRED)


def _key(email):
    return (email or '').strip().lower()


def _as_datetime(value):
    if isinstance(value, datetime):
        return value
    text = str(value or '').strip().replace('T', ' ')[:26]
    for fmt in ('%Y-%m-%d %H:%M:%S.%f', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def access_report(db, include_former=False):
    """One row per member with a portal-access status, plus orphan logins.

    Returns (rows, orphans). Each row is a dict with the member's columns and
    ``access`` (status code), ``label``, ``hint`` and ``user_id``.
    """
    where = '' if include_former else "WHERE COALESCE(status, 'active') <> 'former'"
    members = db.execute(
        f'SELECT id, member_number, first_name, last_name, email, phone, status FROM members {where} '
        'ORDER BY last_name, first_name').fetchall()

    users = db.execute(
        'SELECT id, username, role, full_name, email, is_active, must_change_password, last_login '
        'FROM users').fetchall()
    by_email = {}
    by_username = {}
    for u in users:
        by_username[_key(u['username'])] = u
        k = _key(u['email'])
        if not k:
            continue
        prior = by_email.get(k)
        # Prefer an active login if the same address is on several.
        if prior is None or (not prior['is_active'] and u['is_active']):
            by_email[k] = u

    now = datetime.now()
    open_tokens = {}
    for t in db.execute(
            'SELECT user_id, expires_at FROM account_setup_tokens WHERE used_at IS NULL').fetchall():
        exp = _as_datetime(t['expires_at'])
        if exp and exp > now:
            open_tokens[t['user_id']] = exp

    rows = []
    matched_user_ids = set()
    for m in members:
        row = dict(m)
        row['full_name'] = f"{m['first_name']} {m['last_name']}".strip()
        row['user_id'] = None
        key = _key(m['email'])
        if not key:
            status = STATUS_NO_EMAIL
        elif key in by_email:
            u = by_email[key]
            row['user_id'] = u['id']
            matched_user_ids.add(u['id'])
            if not u['is_active']:
                status = STATUS_INACTIVE
            elif u['must_change_password'] and not u['last_login']:
                status = STATUS_INVITED if u['id'] in open_tokens else STATUS_EXPIRED
            else:
                status = STATUS_ACTIVE
        elif key in by_username:
            status = STATUS_CONFLICT
        else:
            status = STATUS_NO_LOGIN
        row['access'] = status
        row['label'], row['hint'] = STATUSES[status]
        rows.append(row)

    # Member logins that match no member: usually a typo in one of the two emails.
    orphans = [dict(u) for u in users
               if u['role'] == 'member' and u['id'] not in matched_user_ids
               and not _member_exists(members, u)]
    return rows, orphans


def _member_exists(members, user):
    key = _key(user['email'])
    return bool(key) and any(_key(m['email']) == key for m in members)


def counts(rows):
    out = {code: 0 for code in STATUSES}
    for r in rows:
        out[r['access']] += 1
    return out


def issue_invite(db, user_id, hours=MEMBER_INVITE_HOURS, purpose='member_onboarding'):
    """Revoke older open links for this user and return a new raw token."""
    token, token_hash = generate_account_setup_token()
    db.execute('UPDATE account_setup_tokens SET used_at = ? WHERE user_id = ? AND used_at IS NULL',
               (datetime.now(), user_id))
    db.execute('''INSERT INTO account_setup_tokens (user_id, token_hash, purpose, expires_at)
                  VALUES (?, ?, ?, ?)''',
               (user_id, token_hash, purpose, datetime.now() + timedelta(hours=hours)))
    return token


def create_member_login(db, member):
    """Create the member's login (not yet usable until they set a password).

    ``member`` needs first_name, last_name and email. Returns the new user id, or
    None when there is no email or another login already uses that name. The
    password is random and thrown away: the member chooses theirs from the invite.
    """
    from database import last_insert_id
    email = (member['email'] or '').strip()
    if not email:
        return None
    username = email.lower()
    if db.execute('SELECT id FROM users WHERE lower(username) = ? OR lower(COALESCE(email, \'\')) = ?',
                  (username, username)).fetchone():
        return None
    full_name = f"{member['first_name']} {member['last_name']}".strip()
    db.execute('''
        INSERT INTO users (username, password_hash, role, full_name, email,
                           is_active, must_change_password, created_at)
        VALUES (?, ?, 'member', ?, ?, 1, 1, ?)
    ''', (username, generate_password_hash(secrets.token_urlsafe(32)),
          full_name, email, datetime.now()))
    return last_insert_id(db)
