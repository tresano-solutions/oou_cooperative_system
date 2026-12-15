"""
dividends.py — cooperative dividend & patronage engine.

At period end the net surplus (from the general ledger) is appropriated per
bye-law percentages, then the dividend pool is distributed to members:
  * a dividend-on-savings portion, proportional to each member's savings, and
  * an optional patronage rebate, proportional to the loan interest each member
    paid in the period (rewards members who used the co-op's credit).

Declaring a dividend credits each member's savings and posts one balanced
journal entry (Dr Accumulated Surplus / Cr Member Deposits + Cr Statutory
Reserve), so the books stay consistent.
"""

from datetime import datetime

from coop_rules import check_surplus_shares, surplus_shares
from ledger import (post_journal_required, ACCUM_SURPLUS, STATUTORY_RESERVE,
                    MEMBER_DEPOSITS)


def overlapping_declaration(db, from_date, to_date):
    """An earlier declaration whose period overlaps this one, or None.

    A declaration pays out of the period's surplus and does not reduce it, so
    declaring the same (or an overlapping) period again would pay members twice.
    """
    return db.execute(
        "SELECT id, period_from, period_to, declared_at FROM dividend_declarations "
        "WHERE COALESCE(status, 'declared') <> 'cancelled' "
        "AND period_from <= ? AND period_to >= ? ORDER BY id LIMIT 1",
        (str(to_date)[:10], str(from_date)[:10])).fetchone()


def reverse_declaration_records(db, decl_id, reason, cancelled_by=None):
    """Take back what a declaration did to the members: each dividend credit is
    reversed (a compensating row, nothing deleted) and the declaration is marked
    cancelled. The ledger entry is reversed by the caller (see cancel_declaration).

    Refuses rather than half-undo: if any credit cannot be found, or a member no
    longer holds enough savings to give the dividend back (they have since taken
    a payout), nothing is changed. Does NOT commit."""
    from ledger import _reverse_savings_deposit
    from utils import member_savings_balance
    decl = db.execute('SELECT * FROM dividend_declarations WHERE id = ?', (decl_id,)).fetchone()
    if not decl:
        raise ValueError('Dividend declaration not found.')
    if (decl['status'] or 'declared') == 'cancelled':
        raise ValueError('This declaration has already been cancelled.')

    notes = f"Dividend for {decl['period_from']} to {decl['period_to']}"
    credits, short = [], []
    for alloc in db.execute(
            'SELECT da.member_id, da.total, m.member_number FROM dividend_allocations da '
            'JOIN members m ON m.id = da.member_id WHERE da.declaration_id = ? AND da.total > 0',
            (decl_id,)).fetchall():
        row = db.execute(
            "SELECT id, amount FROM savings WHERE member_id = ? AND payment_type = 'dividend' "
            "AND reversed_at IS NULL AND notes = ? ORDER BY id DESC",
            (alloc['member_id'], notes)).fetchall()
        match = next((r for r in row if abs(float(r['amount']) - float(alloc['total'])) < 0.005), None)
        if not match:
            raise ValueError(
                f"The dividend credit for member {alloc['member_number']} cannot be found "
                f"(already reversed, or changed since it was declared), so nothing was cancelled.")
        credits.append((alloc, match))
        if member_savings_balance(db, alloc['member_id']) + 0.005 < float(alloc['total']):
            short.append(alloc['member_number'])
    if short:
        shown = ', '.join(short[:8]) + (f' and {len(short) - 8} more' if len(short) > 8 else '')
        raise ValueError(
            f"Cannot cancel: member(s) {shown} no longer hold enough savings to give the dividend "
            f"back (they have taken a payout since). Correct those accounts first. Nothing was changed.")

    for _alloc, match in credits:
        _reverse_savings_deposit(db, {}, match['id'])
    db.execute("UPDATE dividend_declarations SET status = 'cancelled', cancel_reason = ?, "
               "cancelled_at = ?, cancelled_by = ? WHERE id = ?",
               (reason, datetime.now(), cancelled_by, decl_id))
    total = sum(float(a['total']) for a, _ in credits)
    return f"Dividend credits taken back from {len(credits)} member(s), {total:,.2f} in all."


def cancel_declaration(db, decl_id, reason, cancelled_by=None):
    """Cancel a declared dividend: reverse the ledger entry and take the credits back
    from the members, in the caller's transaction. A reason is required and kept.
    Returns a short note. Does NOT commit."""
    from ledger import reverse_journal_entry
    reason = (reason or '').strip()
    if not reason:
        raise ValueError('Give a reason for cancelling this dividend — it is kept on the record.')
    decl = db.execute('SELECT * FROM dividend_declarations WHERE id = ?', (decl_id,)).fetchone()
    if not decl:
        raise ValueError('Dividend declaration not found.')
    if (decl['status'] or 'declared') == 'cancelled':
        raise ValueError('This declaration has already been cancelled.')
    if decl['journal_entry_id']:
        # Reversing the entry runs the 'dividend' undo handler, which calls
        # reverse_declaration_records, so the books and the members move together.
        _entry, note = reverse_journal_entry(db, decl['journal_entry_id'],
                                             created_by=cancelled_by, reason=reason)
        return note
    return reverse_declaration_records(db, decl_id, reason, cancelled_by)


def compute_dividend_schedule(db, from_date, to_date, dividend_pct=None,
                              reserve_pct=None, honorarium_pct=None, other_pct=None,
                              patronage_split=0):
    """Compute the surplus appropriation and the per-member dividend schedule.
    Read-only — nothing is written."""
    from reports_engine import income_statement
    agreed = surplus_shares(db)
    dividend_pct = agreed['dividend_pct'] if dividend_pct is None else dividend_pct
    reserve_pct = agreed['reserve_pct'] if reserve_pct is None else reserve_pct
    honorarium_pct = agreed['honorarium_pct'] if honorarium_pct is None else honorarium_pct
    other_pct = agreed['other_pct'] if other_pct is None else other_pct
    check_surplus_shares({'dividend_pct': dividend_pct, 'reserve_pct': reserve_pct,
                          'honorarium_pct': honorarium_pct, 'other_pct': other_pct})
    if str(from_date)[:10] > str(to_date)[:10]:
        raise ValueError('The period must start before it ends.')
    if not 0 <= patronage_split <= 100:
        raise ValueError('The patronage split must be between 0 and 100%.')
    inc = income_statement(db, from_date, to_date)
    surplus = inc['net_surplus']
    base = surplus if surplus > 0 else 0.0

    reserve       = round(base * reserve_pct / 100, 2)
    honorarium    = round(base * honorarium_pct / 100, 2)
    other         = round(base * other_pct / 100, 2)
    dividend_pool = round(base * dividend_pct / 100, 2)
    savings_pool  = round(dividend_pool * (100 - patronage_split) / 100, 2)
    patronage_pool = round(dividend_pool - savings_pool, 2)

    hi = f"{to_date} 23:59:59"
    # Each member's savings base (closing balance, excluding prior dividend credits)
    sav = {r['member_id']: float(r['bal'] or 0) for r in db.execute(
        "SELECT member_id, SUM(amount) AS bal FROM savings "
        "WHERE date <= ? AND COALESCE(payment_type, '') != 'dividend' "
        "GROUP BY member_id", (hi,)).fetchall()}
    # Each member's patronage base (loan interest paid in the period)
    pat = {r['member_id']: float(r['ip'] or 0) for r in db.execute(
        "SELECT l.member_id, SUM(r.interest_paid) AS ip FROM repayments r "
        "JOIN loans l ON l.id = r.loan_id WHERE r.date BETWEEN ? AND ? "
        "GROUP BY l.member_id", (from_date, hi)).fetchall()}

    members = db.execute(
        "SELECT id, member_number, first_name, last_name FROM members "
        "WHERE status = 'active' ORDER BY member_number"
    ).fetchall()
    total_savings   = sum(sav.get(m['id'], 0) for m in members)
    total_patronage = sum(pat.get(m['id'], 0) for m in members)

    allocations = []
    for m in members:
        sb = sav.get(m['id'], 0)
        pb = pat.get(m['id'], 0)
        ds = round(savings_pool * sb / total_savings, 2) if total_savings > 0 else 0.0
        dp = round(patronage_pool * pb / total_patronage, 2) if total_patronage > 0 else 0.0
        total = round(ds + dp, 2)
        if sb == 0 and pb == 0 and total == 0:
            continue
        allocations.append({
            'member_id': m['id'], 'member_number': m['member_number'],
            'name': f"{m['first_name']} {m['last_name']}",
            'savings_base': sb, 'patronage_base': pb,
            'dividend_savings': ds, 'dividend_patronage': dp, 'total': total,
        })

    return {
        'from_date': from_date, 'to_date': to_date,
        'net_surplus': surplus,
        'reserve': reserve, 'honorarium': honorarium, 'other': other,
        'dividend_pool': dividend_pool,
        'savings_pool': savings_pool, 'patronage_pool': patronage_pool,
        'patronage_split': patronage_split,
        'total_savings': total_savings, 'total_patronage': total_patronage,
        'allocations': allocations,
        'allocated': round(sum(a['total'] for a in allocations), 2),
        'distributable': surplus > 0,
        'already_declared': overlapping_declaration(db, from_date, to_date),
        'rates': {'dividend_pct': dividend_pct, 'reserve_pct': reserve_pct,
                  'honorarium_pct': honorarium_pct, 'other_pct': other_pct},
    }


def declare_dividends(db, from_date, to_date, dividend_pct=None, reserve_pct=None,
                      honorarium_pct=None, other_pct=None, patronage_split=0,
                      declared_by=None):
    """Record a dividend declaration: store it, credit each member's savings, and
    post the appropriation to the ledger. Does NOT commit. Returns declaration id.
    Raises ValueError if there is no surplus to distribute."""
    from database import last_insert_id
    sched = compute_dividend_schedule(db, from_date, to_date, dividend_pct,
                                      reserve_pct, honorarium_pct, other_pct,
                                      patronage_split)
    if not sched['distributable']:
        raise ValueError('There is no net surplus to distribute for this period.')
    earlier = sched['already_declared']
    if earlier:
        raise ValueError(
            f"A dividend was already declared for {earlier['period_from']} to {earlier['period_to']} "
            f"(declaration #{earlier['id']}), which overlaps this period. Declaring again would pay "
            f"members twice.")

    db.execute('''
        INSERT INTO dividend_declarations
            (period_from, period_to, net_surplus, reserve_amount, honorarium_amount,
             other_amount, dividend_pool, patronage_split, status, declared_by, declared_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'declared', ?, ?)
    ''', (from_date, to_date, sched['net_surplus'], sched['reserve'],
          sched['honorarium'], sched['other'], sched['dividend_pool'],
          patronage_split, declared_by, datetime.now()))
    decl_id = last_insert_id(db)

    year = str(to_date)[:4]
    allocated = sched['allocated']
    for a in sched['allocations']:
        db.execute('''
            INSERT INTO dividend_allocations
                (declaration_id, member_id, savings_base, patronage_base,
                 dividend_savings, dividend_patronage, total)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (decl_id, a['member_id'], a['savings_base'], a['patronage_base'],
              a['dividend_savings'], a['dividend_patronage'], a['total']))
        if a['total'] > 0:
            # Credit the dividend to the member's savings. payment_type='dividend'
            # so the ledger backfill skips it (the aggregate entry below covers it).
            db.execute('''
                INSERT INTO savings
                    (member_id, amount, month, payment_type, payment_method,
                     receipt_number, notes, date)
                VALUES (?, ?, ?, 'dividend', 'dividend', ?, ?, ?)
            ''', (a['member_id'], a['total'], f"DIV-{year}",
                  f"DIV/{year}/{decl_id}/{a['member_id']}",
                  f"Dividend for {from_date} to {to_date}", datetime.now()))
            db.execute('UPDATE members SET total_savings = total_savings + ? WHERE id = ?',
                       (a['total'], a['member_id']))

    lines = []
    if allocated > 0:
        lines.append({'account': ACCUM_SURPLUS, 'debit': allocated, 'memo': 'Dividend to members'})
        lines.append({'account': MEMBER_DEPOSITS, 'credit': allocated, 'memo': 'Dividend credited to savings'})
    if sched['reserve'] > 0:
        lines.append({'account': ACCUM_SURPLUS, 'debit': sched['reserve'], 'memo': 'Transfer to statutory reserve'})
        lines.append({'account': STATUTORY_RESERVE, 'credit': sched['reserve'], 'memo': 'Statutory reserve'})

    je_id = None
    if lines:
        je_id = post_journal_required(db, f"Dividend declaration {from_date} to {to_date}",
                                  lines, reference=f"DIV-{decl_id}",
                                  source_module='dividend', source_id=decl_id,
                                  created_by=declared_by)
    db.execute('UPDATE dividend_declarations SET journal_entry_id = ? WHERE id = ?',
               (je_id, decl_id))
    return decl_id
