# Affiliate reliability update

The HQ affiliate model remains compatible with the current marketing leads and
setup-fee billing flow. Payout processing is not part of this update.

## Changes

- Referral lookup uses PostgreSQL-compatible string literals.
- Public demo forms carry `?ref=CODE` or `?affiliate_code=CODE` into the lead
  record. The browser session preserves the code across landing-page navigation.
- Acceptance stores the typed signature, timestamp, request IP, exact terms and
  a SHA-256 version. A stale terms form must be reviewed again before signing.
- Email helpers honour the provider result and escape affiliate names in HTML.
- Payment-time commission rates and attribution are snapshotted into durable
  jobs. Savepoints roll back partial commission writes without losing the
  invoice payment. Snapshot/queue persistence failures fail the outer transaction
  rather than silently losing commission information.
- HQ > Affiliate Commission lists failed jobs with a Retry action. Retries use
  the original rates, are serialized on PostgreSQL, and do not duplicate earnings.
- Reversals remain retryable after invoice deletion. An accrual retried after
  deletion creates no earnings, since the invoice is no longer paid/present.
- Form conversion tracking now runs after successful capture and excludes the
  submitted contact details and referral code from its custom event payload.

## Deployment and operation

Normal database initialization adds three nullable acceptance-evidence columns
and `affiliate_commission_jobs`. Existing acceptances are not backfilled with
invented signatures or terms. Existing commission records are unchanged.

Journal headers now initialize before voucher foreign keys, allowing a fresh
PostgreSQL database to initialize without a missing-table error.

After deployment, make a test affiliate introduction, accept its appointment,
submit a referral enquiry, and check the HQ attribution. Complete a test billing
cycle only in a separate test environment. Review pending commission processing
before relying on payable totals. Email provider acceptance is not proof of
delivery; check Resend delivery events when investigating missing mail.

## Local tests

```powershell
.\.test-venv\Scripts\python.exe -m pytest tests/test_affiliates.py tests/test_hq_billing.py -q
node tests/test_affiliate_referral.cjs
node tests/test_landing_motion.cjs
```

For PostgreSQL, provision a fresh, disposable local database named
`coopms_affiliate_test`, set `AFFILIATE_TEST_DATABASE_URL` to its localhost URL,
and run only `tests/test_affiliates.py` in a separate process. The test module
refuses non-local hosts and other database names. Never target a production DB.

## Integrity and security fixes (phase 4a)

- **Refunds.** A paid invoice can be marked *refunded* (reason required) instead of
  being deleted. The invoice stays on file and its commission is clawed back.
- **Held commission.** Commission that falls due while an affiliate is suspended is
  held, not paid. Restoring them releases it; an operator can forfeit it with a
  reason, as the appointment terms provide for misconduct. A refund of a held
  earning cancels it.
- **Attribution lock.** Once live commission exists on a cooperative, who introduced
  it cannot be changed. Recording the refund unlocks it.
- **Self-referral signals.** The attribution page flags an affiliate whose own email or
  phone matches the enquiry or the cooperative's billing contact.
- **Teams.** A team can only be led by an active team lead; no loops, no third level.
  Only accepted (active) recruits count towards promotion, promotion moves only
  member recruits, and a threshold override is written to the audit log.
- **Public routes.** Applications are limited per connection (10 an hour, counted in
  the database), a hidden field traps scripts, and a repeat email gets the same reply
  as a new one. Acceptance links expire after 14 days and a re-sent letter carries a
  new link. Statement requests use the shared database throttle.
- **The public partner page.** `www.cooperativems.com/partners` (`deploy/vps/landing/partners.html`)
  is the programme's marketing page, in the same design as the homepage and open to search
  engines. It deliberately shows **no rates or percentages**: the commercial terms are a
  private arrangement set out in each affiliate's appointment letter and explained by their
  team lead, and each approved affiliate's own statement page shows what they earn. The page
  carries the application form, which submits to `/api/marketing/affiliate-applications`.
- **Reach.** The homepage links to it from the navigation and footer, it is in the sitemap, and a
  partner can share `/partners?ref=THEIR-CODE` so an applicant's "referred by" box is filled in.
  Each affiliate's statement shows a ready-made referral link for prospective cooperatives.
- **The administration host stays private.** Caddy forwards only `/api/marketing/*`, the
  acceptance and statement pages (`/affiliates/accept/<token>`, `/affiliates/statement`,
  `/affiliates/statement/<token>`) and the app's CSS, JS, icons and images from the public site
  to the HQ app. Emails to affiliates (the appointment letter and statement links) use the public
  site address, so affiliates never see the HQ host. After pulling, regenerate and reload the
  routing: `python3 generate.py` then
  `docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile`.

## The application questions

The form asks **eleven questions, ten of them mandatory** (role, state, years with cooperatives, societies known,
office held, access to decision-makers, sales experience, competing interest, previous removal, weekly time) plus an
optional profile link and an optional free-text box. They are the ones that most help HQ decide; anything else is for
the interview or for after approval. It deliberately asks for **no bank, identity-number or date-of-birth details**:
those are collected after approval, with the appointment letter.

- The questions live in one place, `affiliate_application.py`. The same list drives the public form, the form a team
  lead or HQ staff fills in on someone's behalf, the server-side check (every choice must be one of the listed options,
  required questions must be answered) and HQ's review screen.
- HQ sees each applicant's answers on the affiliate register (open by default for new applications) and in the
  new-application alert email, with a "Check before approving" list for answers worth a second look: another competing
  product, a previous removal or bar, current office in a cooperative, or no experience and no network. These are prompts,
  not decisions.
- The public page is a static file generated from `scripts/partners_page/partners.src.html` and the question list. To
  change the page text or the questions, edit those, then run `python scripts/build_partners_page.py`. A test fails if the
  committed `partners.html` is out of date.

### Data-protection consent

- **Consent is explicit and recorded.** The applicant ticks a consent to CoopMS using their personal information as
  described in the Privacy Policy (section 13, "Partner programme applicants and partners"), and a declaration that the
  answers are true. The wording is in `affiliate_application.py`; each application stores the consent time, the notice
  version, who gave it and how the application arrived. Change the wording, change `PRIVACY_NOTICE_VERSION`.
- **Applications entered for someone.** A team lead (from "Onboard a new partner" on their statement page) or HQ staff
  (the form at `/affiliates/apply` on the HQ host, staff only) can fill the application in for someone who cannot. They
  confirm the applicant has read the policy and agreed. The applicant is emailed a confirmation that says who entered it
  and how to object, and HQ sees how every application arrived and who confirmed the consent.
- **Review and approval are the same on every route.** Whoever enters it, a new application is only ever `applied`: no
  partner code, no acceptance link, not credited, until HQ reviews and approves it. A team lead's application is credited to
  their team whatever else is typed.
- **Open items for your lawyer:** the retention period for declined applications (a placeholder in section 13 of the
  policy, so nothing is promised that is not yet enforced), and a review of the policy wording.

## Notifications

| When | Who is emailed |
|---|---|
| Someone applies | The applicant (received, what happens next) and HQ (approval required, with who referred them) |
| HQ approves | The applicant: appointment letter with partner code, terms and acceptance link |
| HQ declines | The applicant: a short, neutral note. The reason is never emailed |
| The affiliate accepts | The affiliate (welcome, code, referral link, team lead, statement link) and HQ |

HQ alerts go to the same people who receive demo-request alerts (`MARKETING_LEAD_NOTIFY_EMAIL`,
otherwise the HQ email settings and active admins). Mail is sent off the request thread and a
mail problem is logged, never raised, so it can never lose an application. Every affiliate page
ends with a "Need help?" line using `MARKETING_SUPPORT_EMAIL` (default `hello@cooperativems.com`).
**WhatsApp.** The partner page has a floating "Chat on WhatsApp" button, a line under the form and a footer link. Every affiliate page and the confirmation and welcome emails offer it too. The affiliate-side number is `MARKETING_SUPPORT_WHATSAPP` (digits with the country code; defaults to the onboarding line on the public site). The static partner page has the number written into `deploy/vps/landing/partners.html`; change it there as well if the number changes.

Not yet notified by email: suspension or restoration, commission earned, and refunds.

## Follow-up scope

Payout runs (threshold, withholding tax, approval, payment evidence), the rule for
overrides when a member is promoted away, and partial refunds remain separate work.
