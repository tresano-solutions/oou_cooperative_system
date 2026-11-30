"""The partner application: the questions, how answers are checked, and what HQ should look at.

One list of questions drives everything, so the pieces can never disagree:
  * the public form on /partners (built by scripts/build_partners_page.py),
  * the form a team lead or HQ staff member fills in on someone's behalf,
  * the server-side check of what arrives (validate), and
  * the screen and email HQ uses to decide (summary, flags).

The set is short on purpose: only the questions that most help HQ decide, all mandatory except one link.
Anything else is for the interview or for after approval. Nothing here asks for bank, identity-number or
date-of-birth details: those are collected after approval, with the appointment letter.
"""

NIGERIAN_STATES = (
    'Abia', 'Adamawa', 'Akwa Ibom', 'Anambra', 'Bauchi', 'Bayelsa', 'Benue', 'Borno', 'Cross River', 'Delta',
    'Ebonyi', 'Edo', 'Ekiti', 'Enugu', 'Federal Capital Territory', 'Gombe', 'Imo', 'Jigawa', 'Kaduna', 'Kano',
    'Katsina', 'Kebbi', 'Kogi', 'Kwara', 'Lagos', 'Nasarawa', 'Niger', 'Ogun', 'Ondo', 'Osun', 'Oyo', 'Plateau',
    'Rivers', 'Sokoto', 'Taraba', 'Yobe', 'Zamfara', 'Outside Nigeria',
)

APPLICANT_ROLES = (
    'Cooperative consultant or trainer',
    'Auditor or accountant',
    'Federation or union officer',
    'HR, payroll or finance professional',
    'Cooperative officer or member',
    'Other',
)

SECTIONS = (
    ('about', 'About you'),
    ('experience', 'Your experience with cooperatives'),
    ('fit', 'Fit and availability'),
)

# type: select | radio | checkbox | text.   required_if: (other key, value that makes this one required)
QUESTIONS = (
    {'key': 'role', 'section': 'about', 'type': 'select', 'label': 'Which describes you best?',
     'options': APPLICANT_ROLES, 'required': True},
    {'key': 'state', 'section': 'about', 'type': 'select', 'label': 'Which state are you based in?',
     'options': NIGERIAN_STATES, 'required': True},
    {'key': 'profile_link', 'section': 'about', 'type': 'text', 'label': 'LinkedIn or website',
     'help': 'Optional. Helps us get to know you.', 'max': 200, 'required': False},

    {'key': 'years_with_coops', 'section': 'experience', 'type': 'radio',
     'label': 'How long have you worked with cooperative societies?',
     'options': ('Not yet', 'Under 2 years', '2 to 5 years', '5 to 10 years', 'More than 10 years'), 'required': True},
    {'key': 'societies_known', 'section': 'experience', 'type': 'radio',
     'label': 'How many cooperative societies do you know personally?',
     'options': ('None yet', '1 to 5', '6 to 20', '21 to 50', 'More than 50'), 'required': True},
    {'key': 'coop_office', 'section': 'experience', 'type': 'radio',
     'label': 'Do you hold, or have you held, office in a cooperative society?',
     'options': ('Yes, I hold office now', 'Yes, in the past', 'No'), 'required': True},
    {'key': 'decision_access', 'section': 'experience', 'type': 'radio',
     'label': 'Can you reach the officers who decide on new systems?',
     'options': ('Yes, directly', 'Through people I know', 'Not yet'), 'required': True},
    {'key': 'sales_experience', 'section': 'experience', 'type': 'radio',
     'label': 'Have you introduced or sold services or software to organisations before?',
     'options': ('No', 'A little', 'Yes, regularly'), 'required': True},

    {'key': 'competing_interest', 'section': 'fit', 'type': 'radio',
     'label': 'Do you work for, advise or earn from another cooperative software or accounting product?',
     'options': ('No', 'Yes'), 'required': True},
    {'key': 'previous_removal', 'section': 'fit', 'type': 'radio',
     'label': 'Have you ever been removed or barred from a cooperative society, professional body or sales agency?',
     'help': 'If you answer yes, we will ask you about it at the interview.',
     'options': ('No', 'Yes'), 'required': True},
    {'key': 'hours_per_week', 'section': 'fit', 'type': 'radio',
     'label': 'How much time could you give each week?',
     'options': ('Under 5 hours', '5 to 10 hours', '10 to 20 hours', 'More than 20 hours'), 'required': True},
)

QUESTION_BY_KEY = {q['key']: q for q in QUESTIONS}

# ── Data protection ──────────────────────────────────────────────────────────
# The wording the applicant (or the person filling it in for them) agrees to. The version is stored with
# every application, so we can always show exactly what was agreed. Change the wording, change the version.
PRIVACY_NOTICE_VERSION = '2026-11-30'
CONSENT_APPLICANT = ('I consent to CoopMS collecting and using my personal information, as described in the Privacy '
                     'Policy, to assess my application, contact me about it and, if I am approved, to run the partner '
                     'programme. I understand I can withdraw this consent at any time.')
CONSENT_ON_BEHALF = ('The applicant has read the Privacy Policy and has agreed that I may give CoopMS their information '
                     'on their behalf, and that CoopMS may use it as described there.')
DECLARATION_APPLICANT = 'I confirm that the answers I have given are true to the best of my knowledge.'
DECLARATION_ON_BEHALF = 'I confirm that these are the answers the applicant gave me.'


def _as_list(raw):
    if raw is None or raw == '':
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [part.strip() for part in str(raw).split(',') if part.strip()]


def validate(data):
    """Check an application's answers. Returns (answers, None) or (None, a sentence for the applicant).

    Only known questions are kept, choices must be one of the listed options, and required
    questions must be answered. Anything else in `data` is ignored.
    """
    answers = {}
    for q in QUESTIONS:
        key, label = q['key'], q['label']
        raw = data.get(key)
        required = q['required']
        if q.get('required_if'):
            other, value = q['required_if']
            required = required or answers.get(other) == value
        if q['type'] == 'checkbox':
            chosen = _as_list(raw)
            if any(item not in q['options'] for item in chosen):
                return None, f'Please choose from the listed answers for: {label}'
            if required and not chosen:
                return None, f'Please answer: {label}'
            if chosen:
                answers[key] = [item for item in q['options'] if item in chosen]       # keep the form's order
            continue
        text = ('' if raw is None else str(raw)).strip()
        if not text:
            if required:
                return None, f'Please answer: {label}'
            continue
        if q['type'] == 'text':
            answers[key] = text[:q['max']]
        elif text not in q['options']:
            return None, f'Please choose from the listed answers for: {label}'
        else:
            answers[key] = text
    return answers, None


def summary(answers):
    """(question, answer) pairs in form order, for HQ to read."""
    rows = []
    for q in QUESTIONS:
        value = (answers or {}).get(q['key'])
        if value in (None, '', []):
            continue
        rows.append((q['label'], ', '.join(value) if isinstance(value, list) else str(value)))
    return rows


def flags(answers):
    """Plain sentences for answers HQ should look at before approving. Prompts, never verdicts."""
    a = answers or {}
    out = []
    if a.get('competing_interest') == 'Yes':
        out.append('Works for, advises or earns from another cooperative software or accounting product')
    if a.get('previous_removal') == 'Yes':
        out.append('Says they were previously removed or barred; ask about it at the interview')
    if a.get('coop_office') == 'Yes, I hold office now':
        out.append('Holds office in a cooperative society now; check there is no conflict of interest')
    if a.get('years_with_coops') == 'Not yet' and a.get('societies_known') == 'None yet':
        out.append('No experience with cooperatives and no societies in their network')
    return out
