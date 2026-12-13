# Evidence-only Czech outreach (opt-in)

> **Legacy operations guide:** R Flow no longer runs a background heartbeat or
> scheduled daily workflow. The deployment and recurring-automation procedures
> in this document are not supported by the current runtime. Do not install or
> start the legacy `rflow-daily.service`; use the R Flow dashboard for
> operator-started work. The legal and evidence requirements below remain
> relevant to any independently approved sending workflow.

Sending in this mode is disabled until separately reviewed activation. Its
target industries, Czech locations and keyword variants come from the
operator-configured local-business ICP (`country_code: CZ`, `language_code: cs`).
The example below starts with dental practices and physiotherapy in Prague.
It uses the existing Scout, Writer,
Sender, SMTP/IMAP provider and outbox, not a second sending system.
The strict send path currently accepts SMTP/IMAP only because its single-use
permit is enforced at that transport boundary; Gmail and Microsoft 365 fail
closed in this mode.

## Legal prerequisites

As checked against the [ÚOOÚ FAQ](https://uoou.gov.cz/cinnost/obchodni-sdeleni/casto-kladene-otazky-k-zakonu-c-4802004-sb),
questions 8–15, publishing an address is **not consent**, including a business
mailbox. Even an unsolicited email requesting marketing consent can be a
commercial communication. The customer exception concerns actual customers,
the sender's own similar products/services, and an opt-out at collection and
in each message. Potential customers are not customers for this exception.

For personal data, the [GDPR](https://eur-lex.europa.eu/eli/reg/2016/679/oj/eng)
also requires a documented basis, transparency, minimization and respect for
objections (in particular Articles 5–7, 13–14 and 21). Generic business inboxes
do not create a blanket exemption from Czech commercial-message rules.

The operator must review the actual evidence and sender identification.
Software checks completeness, scope, revocation and expiry; it cannot establish
that a consent document is authentic or that two services are legally similar.
This is a conservative technical gate, not a legal opinion.

## Recording recipient authorization in the dashboard

Open the specific pending email in **Outbox** and review the company, recipient,
published contact source and conversation before entering anything. In
**Permission to contact**, use **Record recipient-specific evidence** only
after checking the underlying records yourself. The form is bound to the
company and email on that Outbox item; it does not accept a different
recipient.

Enter the actual contact source, configured sender legal name and configured
purpose. Choose only a basis supported by evidence:

- **Prior informed consent** requires a record of the recipient's informed
  consent to this purpose. Mark the consent checkbox only when the evidence
  shows it.
- **Existing customer exception** requires all three facts: the address was
  obtained during a sale, the message concerns the sender's own similar
  service, and an opt-out was offered when the address was collected. A
  prospect or a public address is not an existing customer.

For either basis, document the reason, business/personal contact type, GDPR
basis, transparency information, evidence reference, reviewer, grant time and
expiry. The verification timestamp is recorded by the server when the form is
submitted. Use a private reference to the retained evidence; do not put
document contents or credentials in the reference. If any fact, date,
identity or legal basis is unknown, do not submit the form.

Saving records an auditable evidence entry, but does not approve the email,
activate sending or clear Pause All. The dashboard shows an approval blocker
until the authorization matches the configured sender and purpose, remains
current, is not revoked/suppressed, and the recipient address has a current
successful deliverability check. Then inspect and approve the email
individually. Never use bulk approval for a pilot. If the recipient objects,
stop and record the objection through the suppression workflow; do not add a
new authorization.

This technical form does not decide whether a legal basis is valid. An
authorized reviewer must assess the actual evidence and applicable rules for
the sender, recipient, contact type, jurisdiction and purpose. No form entry
is permission to send if any other send gate is closed.

The postal-address requirement can be explicitly overridden only for this
strict mode using `allow_missing_postal_address: true`. It defaults to false;
changing it invalidates existing outreach activation. The operator must first
verify the applicable rules for each recipient and jurisdiction. An address
that is configured is still added and checked; the override does not remove
the opt-out, sender-identification, authorization or approval requirements.

## Configuration proposal, not activation

Merge these fields into the effective local config, preserving all other
mailbox and product settings. Do not paste credentials into this file.

```yaml
icp:
  industries: ["Fictional Company 151", "fyzioterapie"]
  geography: ["Praha, Czech Republic"]
  local_business: true
  country_code: CZ
  language_code: cs
  keyword_variants: {}
channels:
  email:
    enabled: false
    provider: smtp
    require_approval: true
    max_daily_sends: 5
    send_to_risky: false
    follow_ups: false
    link_domains: ["sender.example"]  # replace with your own notice domain
  linkedin:
    enabled: false
usage:
  quiet_hours:
    timezone: Europe/Prague
compliance:
  postal_address: ""                 # blank blocks unless explicitly overridden below
  opt_out_line: "Pro odhlášení odpovězte STOP."
  czech_outreach:
    enabled: true
    allow_missing_postal_address: false  # only after jurisdiction-specific legal review
    auto_discover: false             # separate paid-discovery approval
    legal_name: ""                   # real legal sender; blank blocks sending
    registration_id: ""              # actual registration identification
    privacy_url: ""                  # real privacy notice
    value_proposition: "Nabízíme virtuální telefonní recepci pro příchozí hovory."
    identification_reviewed: false   # set true only after genuine review
    verifier: ""                    # exactly one: reoon, zerobounce or hunter
    processor_reviewed: false        # reviewed processing, retention, transfers
    processor_evidence_ref: ""       # private pointer to that review
```

Autopilot is off in existing configurations until explicitly changed. Approve
sample drafts by hand before considering activation. `rflow sending pause`
stops outbound immediately; approval mode is not the global kill switch.

Keep email disabled, the kill switch set and activation evidence empty during
discovery and profiling. Enabling email and recording activation are separate
operator-approved operations, not part of applying this configuration example.
Industries, Czech locations (include `Czech Republic`, `Czechia`, `Česko` or
`CZ` in each geography entry) and keyword variants may be expanded in `icp`;
each target change changes the activation digest and requires fresh operator review.
Daily paid discovery stays within a configured total daily cap of at most
$0.10; when Serper is unavailable or the remaining cap is insufficient, it
falls back to free OpenStreetMap. The send path still requires
recipient-specific authorization.

For explicitly launched discovery, private research queues and non-sendable
model drafts while sending remains disabled, see
[pre-launch prospecting](prospecting-prelaunch.md).

## Daily workflow (disabled by default)

The daily workflow reuses the configured discovery source, scoped profiling,
technical qualification, the evidence-only Writer, Handler and Sender. It does not create a second
sending system or require a new database migration. Checkpoints and a
single-owner reservation live in the existing `settings` table.

Proposal only; do not apply or start it against production without separate
approval for recurring paid discovery and sending:

```yaml
daily_workflow:
  enabled: false
  mode: draft
  start_time: "09:00"
  timezone: Europe/Prague
  max_spend: 0.10
  profile_limit: 20
  draft_target: 10
  research_interval_minutes: 240
  weekdays: [0, 1, 2, 3, 4]  # Monday to Friday; public holidays are not inferred
compliance:
  czech_outreach:
    enabled: true
    auto_discover: false
channels:
  email:
    enabled: false
    require_approval: true
    max_daily_sends: 5
    follow_ups: false
    send_to_risky: false
```

The daily-workflow instructions below are historical and are not an activation
path for current R Flow. Do not enable `daily_workflow.enabled`, install the
legacy service, or run `rflow run`. Existing values remain stored but are
not scheduled. In current R Flow, run research or draft generation from
**Acquisition** when needed; sending and reply actions remain separate,
permissioned operations. `rflow daily status` can inspect legacy settings
but does not start work.

The daily workflow builds queries from every configured industry, keyword
variant and location, with at most ten results per query. It estimates paid
discovery against the remaining daily spend cap before using a paid provider;
when the provider is unavailable or over budget, it uses free OSM instead.
Research cycles are spaced by `research_interval_minutes`; a failed or
uncertain attempt is not retried until the next interval. Restart recovery
finds discovery by its daily key and profile by its discovery run. Interrupted
HTTP/verification phases are not automatically repeated; unknown outcomes
remain partial or failed. Requalification is read-only; first-email campaign
creation and the prospect queue transition are atomic and idempotent.
Older completed data is not rediscovered merely by enabling this feature.
Research and draft preparation do not require a customer relationship,
marketing authorization, or deliverability verification. A public address
does not grant permission to send. Verification is separate and requires
reviewed processor evidence; sending additionally requires current,
recipient-specific authorization, verified deliverability, human approval,
an enabled channel and all technical safeguards. Suppressed and opted-out
contacts are never sent to. In acquisition mode, daily sends are capped at
five and follow-ups remain disabled until separately approved. Only
category-one companies from the exact scoped qualification enter contact
creation. Fresh profiles skipped by the staleness filter are kept for review
rather than silently substituting an unrelated run's profile.

Two local processes cannot reserve the same acquisition day or concurrently
process the daily mailbox/send drain. A live owner's
lock is never stolen on timeout. A dead local process can be recovered; a
foreign-host owner requires operator investigation rather than guessing.
Acquisition and approved dispatch run only on the configured weekdays, even
for manual daily execution. The next-run display skips excluded days and
accounts for Prague DST. IMAP processing can still handle replies on weekends.
The host must remain awake with the heartbeat running. On restart after the
scheduled time, one current-day acquisition runs; missed days are not bulk
replayed. Operator quiet hours still block the send drain.

Approved due messages drain on subsequent heartbeats too, after successful
IMAP handling, so approving an email after the daily acquisition does not
wait until tomorrow. Daily limits remain the existing email setting, capped
at five by the Czech safety gate. No-contact permission means fewer than
five or zero messages, never permission invented to fill a quota.

SMTP sets Reply-To to the reviewed From identity. Strict mode also requires
that identity to match the authenticated SMTP mailbox and SSL IMAP. Only
connection-establishment failures are retried, at most three connection
attempts with 1/2-second exponential waits. Every retry rechecks legal and
mailbox evidence and the kill switch. These are pre-submission connection
attempts within one reserved message attempt, not new marketing messages.
Recipient/DATA rejections and ambiguous timeouts are never replayed.
An interrupted or uncertain message remains blocked, including after restart.
SMTP attempt actions and structured result codes contain no credentials;
uncertain outcomes are preserved in the ledger. A stale preclaim worker
cannot overwrite an already-sent outbox row with a failure.

The outbox's existing states remain: `pending_review`, `approved` with
`send_at` (scheduled), `sending`, `sent`, `failed`, `rejected`, `cancelled`
(including suppression). Qualification includes a technical relevance score
and whether authorization evidence is absent or requires the pre-send gate;
neither is a send permit. Outcome counters are day-window snapshots: failed
outbox items are not automatically SMTP bounces; cancelled includes other
cancellations, suppressed counts specifically suppression cancellations,
and replies are handler actions rather than raw IMAP traffic.

## Single-message pilot

### Private reply knowledge and one follow-up

`rflow outreach-ramp-plan` prints a private, disabled volume plan without
changing configuration, database limits or activation. Rules frontmatter may
contain `outreach_ramp_plan` with `initial_daily_limits: [5, 10, 15, 20, 25, 30]`,
`followup_daily_limit: 30`, `reply_daily_limit: null`, and `enabled: false`.
The intended ramp advances only after a successful working day that reached
the current first-outreach target without recorded errors or bounces, not by
calendar age or restart. Follow-ups have a separate cap; replies have no
business-volume cap, but still require all compliance and provider safeguards.

The private plan alone remains unenforced. The implemented production policy
is a separate opt-in setting, covered by the reviewed activation digest:

```yaml
compliance:
  czech_outreach:
    reviewed_sending:
      enabled: false
      initial_daily_limits: [5, 10, 15, 20, 25, 30]
      followup_daily_limit: 30
      reply_daily_limit: null
```

Keep this disabled until the operator approves a production configuration
change and renewed Czech activation. No live configuration is changed by
installing the code. In enabled mode the shared business-volume cap is replaced
by independent atomic per-kind reservations, in Prague local working days.
Replies have no business-volume cap but retain bounded per-cycle pacing,
authorization, suppression, recent IMAP processing and single-use SMTP permits.
An existing configured warmup can further reduce the combined cold-email
budget (initials plus follow-ups); it is never bypassed by the new ramp.
The old shared cap and template-only behavior remain when this option is off.
Keep `channels.email.follow_ups: false`: this option permits only the separately
reviewed single follow-up, not the legacy automatic multi-step sequence.

Attempts, including failed/uncertain ones, consume their category's day budget.
Initial sends retain v18's company-unique attempt ledger. Follow-ups are
company-unique; replies are unique to the reviewed inbound conversation
snapshot. Existing `settings` stores the additional ledger and content
approvals; no database migration is needed. Unknown historic sends count
conservatively against initial capacity. Interrupted reservations are never
automatically retried.

Ramp progression is reconstructed from persisted prior working days for the
current configuration digest. A day must reach its initial target, all its
reserved sends must be recorded as sent, and no recorded failure or bounce may
invalidate it. Merely starting discovery, waiting a day or restarting does not
advance it. Late bounces can reduce eligibility for advancement. SMTP acceptance
is not proof of inbox delivery. Changed configuration requires a new activation
and restarts ramp attribution conservatively.

Use `rflow reviewed-sending status` for current per-kind limits, attempt
counts and successful-day count. In the retired rFlow runtime, the daily
heartbeat drained approved
items through these same limits; there is no second scheduler.

### Staging and reviewing generated messages

In opted-in mode the operator may explicitly stage one private preview:

```bash
rflow reviewed-sending stage --preview-file /private/drafts.json --prospect-id LEAD_ID
rflow reviewed-sending review --outbox-id ITEM_ID --content-digest DIGEST \
  --reviewed-by operator --evidence-ref private://reviewed-facts-and-authorization
rflow outbox --approve ITEM_ID
rflow outreach-pilot preview --outbox-id ITEM_ID
```

`stage` requires current recipient-specific authorization, verification and
activation and creates only a pending-review item. It cannot stage a handoff
as a customer reply. It rejects another initial item for the same company or
another queued reply for the conversation. Generated previews must include
matching company and prospect IDs; old previews without company IDs must be
regenerated or explicitly reviewed and updated, never silently relabeled.

For follow-ups add `--parent-id FIRST_SENT_ITEM_ID` to `review`; the four-working-
day delay is derived from actual `sent_at`, not the scheduled time. For reply
staging add `--in-reply-to '<exact-inbound-id@example.com>'` using the actual
received Message-ID. Human review must verify this header; conversation models
do not retain an inbound Message-ID automatically. The recipient is derived
from the stored prospect, never selected by the model.

The review digest binds recipient, body, subject, kind, step, campaign and
thread headers to the current configuration and company. Continuations also
bind the exact original send or inbound conversation snapshot. Editing a
message or receiving a new reply invalidates that review. Content review is
separate from outbox approval, and both are necessary. The selected-item pilot
can preview/send reviewed replies and follow-ups in this mode, still requiring
explicit selected-ID confirmation, wire digest and complete IMAP processing.
No staging/review/status command sends email.

Preview calls keep client context separate: initial drafts do not pass other
clients' draft bodies into the next model call. Selected leads must match the
stored company and recipient; recorded company outreach history blocks another
initial draft. Reply previews reject inconsistent outbox-to-conversation links,
and follow-up previews verify the original recipient. Output includes company,
prospect and conversation/original-message IDs for review. These are checks on
stored associations, not proof that imported message text belongs to a client.
The existing atomic company send-attempt uniqueness and transport permits remain
the final duplicate-send barriers; a preview is never a send authorization.

The private rules frontmatter can include
`communication_knowledge: skills/communication_knowledge.local.md`.
Keep operator-provided product facts, demo details and pricing conditions in
that gitignored file, never in public fixtures or documentation. Reply and
follow-up previews load this knowledge explicitly:

```bash
rflow communication-previews --conversation-id CONVERSATION_ID
rflow communication-previews --outbox-id FIRST_SENT_OUTBOX_ID
```

These commands draft only. They neither poll IMAP nor create an outbox item,
schedule a job, grant authorization or send a message. The default strict Czech Handler/Sender restrictions remain unchanged; the
reviewed-sending opt-in above provides a manually staged continuation path.
There is no automatic follow-up scheduler enabled by this feature.
In daily acquisition mode, staging also requires the separately enabled
`follow_up_automation` control and reviewed sending. The result remains
pending human review; enabling the control does not generate or send it.

Relevant excerpts from `docs/SOURCE_OF_TRUTH.md` may also be staged through the
knowledge importer. They always enter as pending and unverified; the runtime
does not load the document directly, and each excerpt needs its own human
verification and approval before it can support a customer reply.

Replies must be warm, informative and tailored to the thread, answering the
actual question before proposing one relevant next step. Missing prices,
integrations and implementation dates must not be invented. Demo details
supplied by an operator still require human verification before sharing.

For pricing, the reply asks for requested assistant services/tasks, approximate
monthly call minutes and whether SMS is wanted, reusing information already in
the thread. Unknowns remain unknown. Pricing after requirements collection,
repeated requests for a concrete price, complaints and uncertain or complex
technical requests are marked for human takeover.

Set a private frontmatter `handoff_email: operator@example.com` in the rules.
The operator recipient is never supplied by the customer's message. A preview
may return a `handoff` object with this recipient, a summary, known requirements
and missing information. Its status is `pending_manual_dispatch`, not sent.
The customer reply must not claim that forwarding already happened. This
preview handoff does not invoke the accepted-offer MCP integration, dispatch
email, pause a live workflow or persist a handoff ledger. Human takeover and
actual internal email notification still need guarded production integration
and separate activation.

A follow-up preview requires a successfully sent first sequence message.
Its due time is the same Prague local time four working days after actual
`sent_at`, excluding weekends and Czech public holidays (including Good Friday
and Easter Monday). The sending day does not count. Late previews are allowed
on subsequent working days. Any recorded company reply, including automatic
replies, refusal, bounce, suppression, or another queued, sent or uncertain
message blocks it. An inbox message from the original address after the send
also blocks it even if it is unlinked or automated; an undated message blocks
it conservatively. Sending still requires a complete mailbox read. At most one
reminder is intended. The stable preview ID is
not a send idempotency key: repeated read-only requests can regenerate a draft,
not dispatch it. Approval and guarded production integration are still needed.

### Original model-written review previews

`rflow draft-previews --prospect-id LEAD_ID` calls the configured brain once
per selected lead to compose original Czech wording, not the fixed Czech
send template. Repeat `--prospect-id` for up to five different businesses.
The private, gitignored `skills/email_rules.md` contains operator instructions
and YAML frontmatter:

```yaml
---
signature: |
  Example
  sender.example
---
Write an original email for each business, using only supplied evidence.
Do not reuse a shared sentence skeleton or invent operational problems.
```

The application appends that signature exactly; the model does not invent it.
Every proposed business claim needs a supplied evidence ID. Only scoped,
validated business metadata is supplied, not recipient email, phone numbers,
names of people or private authorization evidence. The app refuses malformed
output, nonexistent citations and near-identical wording within a batch
(similarity >= 0.80 after business names are removed).

This similarity check is not proof of originality or factual accuracy.
An operator must review each claim and its evidence. Sparse facts do not
authorize inventing missed calls, lost revenue or missing website features.
Drafts are printed as private JSON; no campaign, outbox, prospect update or
send permit is created. Model usage accounting uses a temporary scratch DB.
No discovery, profiling, verifier or mail transport is called.

For deeper review, pass `--research /private/research.json`. This reads local
facts only; it does not authorize or perform web fetching. Obtain separate
approval before collecting new website evidence. The JSON object maps the
exact selected company IDs to two to ten facts each:

```json
{
  "COMPANY_ID": [
    {"id": "research_booking", "value": "Online booking is advertised.",
     "source_url": "https://clinic.example/booking", "fetched_at": "2026-01-01T10:00:00Z"},
    {"id": "research_reception", "value": "The clinic lists reception hours.",
     "source_url": "https://clinic.example/contact", "fetched_at": "2026-01-01T10:00:00Z"}
  ]
}
```

Sources must be HTTPS pages on that company's official domain (with or
without `www`), with timezone-aware acquisition times. Supply business facts,
not personal names, patient information or contact addresses. Keep this file
private and outside version control. The model returns a separate analysis of
supported details, a proposed use case and uncertainties; the email must cite
at least one research fact. These checks establish provenance, not semantic
truth. Human factual review remains required.

Instructions favor natural Czech, no subject colons and at most one body
colon, and a demo offer without invented pricing, trial duration or integration
promises. Existing booking tools and reception must be respected. Clinical
advice and triage must not be presented as receptionist capabilities.

Previews alone do not change the strict send gate: generated free-form wording
is **not automatically sendable**, even after copying it into the outbox.
The default evidence-only Czech Sender rejects a changed subject/body.
The explicit reviewed-sending opt-in described above adds content-integrity
review plus outbox approval, with all existing legal and transport checks.
A personal signature does not replace the legal identification,
postal address, privacy notice or opt-out footer required for actual sending.

The operator selects a recipient; rFlow never picks one for this test.
Use a mailbox **you own** for transport verification, never a randomly selected
discovered address. Marketing to a prospect additionally needs reviewed,
recipient-specific authorization. Do not manufacture consent, business
identification or public evidence to make the pilot run. If the owned mailbox
does not meet the production evidence gate, this guarded pilot stays blocked.

Keep the daily scheduler disabled. Use the currently authenticated SMTP
mailbox for `persona.email`: From, Reply-To and SMTP identity must match.
An alias is not assumed merely because a website or configuration names it;
the current strict mode deliberately refuses unreviewed aliases. Matching
identity still does not establish SPF/DKIM/DMARC alignment or inbox delivery.
Preserve all existing passwords and server settings.

Before preparation, provide the actual legal name, registration identifier,
postal address (unless explicitly overridden), privacy URL, reviewed proposition, one explicit verifier and
its processor/transfer review reference. Set review flags only after genuine
review. Record recipient-specific evidence with `outreach-authorize`.
No public-email observation by itself is authorization. The private pilot
preparation can verify and stage one draft without activation or enabled email;
it never approves or sends. The existing evidence-only Writer still requires
separately reviewed activation.

Commands below are a sequence of **separately approved production operations**,
not instructions for the agent to execute automatically:

```bash
# Private evidence file: records permission only, not verification or sending.
rflow outreach-authorize --evidence-file /private/recipient-evidence.json

# Exact company, published address and existing discovery run.
# Discloses ONLY that eligible address to the reviewed verifier, creates the
# prospect, drafts and stages ONE pending-review message. Never sends.
rflow outreach-pilot prepare --company-id COMPANY_ID \
  --email RECIPIENT_ADDRESS --run-id DISCOVERY_RUN_ID

# Review complete RFC message, From, Reply-To, footer, signature and blockers.
# Private output includes contact data; never commit or publish it.
rflow outreach-pilot preview --outbox-id OUTBOX_ID
```

Preparation can retain email disabled and the sending kill switch. The preview
will show these as blockers. If sending is later approved, first review the
final configuration, enable email while keeping the kill switch set, and record
separately reviewed `outreach-activate` evidence for that exact configuration.
Then re-preview and approve that exact item, never `--approve-all`. The
authorization, verifier and activation are separate records. Re-preview after
configuration changes because the digest includes configuration and exact MIME
content.

```bash
# Separate send approval, bound to the final enabled-email configuration.
rflow outreach-activate --evidence-file /private/activation.json

# Approve only the exact, freshly previewed item.
rflow outbox --approve OUTBOX_ID

# ONE selected message; no discovery, profiling or global outbox drain.
rflow outreach-pilot send --outbox-id OUTBOX_ID \
  --review-sha256 REVIEW_DIGEST --confirm-outbox-id OUTBOX_ID

# Can restore the global kill switch immediately after this one send.
rflow sending pause

# IMAP-only processing; never invokes Sender or resumes outbound sending.
rflow outreach-pilot check --outbox-id OUTBOX_ID
```

Send requires `approved_by=you`, an unchanged preview digest, fresh legal/email
evidence and successful IMAP processing immediately beforehand. A live worker
blocks the pilot. Rejections, rescheduling, opt-outs and the kill switch are
rechecked by the existing Sender and SMTP permit boundary. Uncertain SMTP
results cannot be retried by repeating the pilot command.

The send result includes the Message-ID, SMTP status code and connection
attempt count. SMTP acceptance is **not delivery confirmation**. The receiver
must inspect its Inbox/Spam, Received headers, SPF/DKIM/DMARC results and reply
to the message. `check` reports recorded conversation/contact changes; it
does not claim inbox placement from the absence of a bounce. Replies reference
the original message's campaign only when the sender matches its recipient.
DSNs can match an attached original Message-ID even without In-Reply-To;
unmatched bounces remain explicitly unmatched.

## Historical reference only: retired daily heartbeat (do not run)

The commands in this archived section target the removed agent runtime and are
not applicable to R Flow. Do not execute them or install the corresponding
LaunchAgent.

`rflow daily launch-plan` renders a native LaunchAgent proposal using the
existing login-item renderer. It installs nothing, calls no service and changes
no configuration. This launches the **same heartbeat**, not another scheduler.
The command uses `run --daily-only`, which cannot fall back to legacy
acquisition even if the daily workflow is initially disabled.

After separate operating approval, review the rendered plist and install it
under the current user's LaunchAgents folder as `com.rflow.daily.plist`.
Do not overwrite a foreign file. Use owner-only permissions for the plist
and `data/daily-heartbeat.log` before bootstrapping it with launchctl.
It runs after login and restarts after a crash, not after a clean operator exit.
No login item was installed as part of this implementation. The Mac must be
awake and logged in; this is not an always-on remote service.

### Migration and evidence

Migration **v18** adds append-only authorization history, current email checks
and conservative send-attempt reservations. No old rows are deleted. Normal
initialization applies it automatically, so back up and obtain migration
approval before running any command on a v17 installation.
SQLite initialization now serializes migration writers and commits pending
DDL and schema versions in one transaction. A failed statement rolls everything
back; repeated initialization does not repeat an applied migration. The v18
tables default to no authorization, no verified check and no send permission.
The new singleton `outreach_policy` starts with empty activation evidence.
When configured targeting is Czech (CZ, cs, or Czech/Prague geography), the
policy is mandatory even if `czech_outreach.enabled` is false or missing.
Initialization and sending bind a durable `czech_required` latch; SQL triggers
prevent downgrading or deleting it. Disabling the flag or changing geography
afterwards cannot restore legacy sending. Non-Czech installations without that
latch retain their existing workflow.

For a controlled SQL-only migration of a known Czech deployment, include
`UPDATE outreach_policy SET czech_required=1 WHERE id=1;` in the same reviewed
transaction as v18 DDL and the version stamp. This locks the policy before the
first application startup, without enabling sending. Do not reuse the earlier
v18 migration procedure/checksum: its definition now includes this policy table
and protective triggers. Back up and approve the exact revised SQL separately.
Historical sent, uncertain or manually sent mail and contacted/stopped prospects
block that company's first strict send even when the new attempt table is empty.

Record operator-reviewed evidence using:

```bash
rflow outreach-authorize --evidence-file /private/path/authorization.json
```

This writes evidence only, not prospects, campaigns or mail. The private JSON
must name the exact `email`, `company_id`, `contact_source`, `sender_legal_name`
and `purpose` (matching `value_proposition`), `basis_reason`,
`contact_type` (`business` or `personal`), `basis` (`prior_consent` or
`existing_customer`), `evidence_ref`, `reviewed_by`, timezone-aware
`verified_at`, `granted_at` and `expires_at`, and the boolean flags:

- `gdpr_basis_documented` and `transparency_documented`: both true.
- Consent: `prior_informed_consent: true`.
- Customer exception: `obtained_during_sale`, `own_similar_service` and
  `opt_out_at_collection`: all true.
- `revoked: true` records withdrawal without deleting history.

The Outbox shows contact source, legal basis and reason, evidence reference,
reviewer, verification date, and any suppression or do-not-contact match.
Approving the draft is only a content decision; it does not grant permission.
Records missing the required evidence fields are invalid and continue to block
sending until a human records complete evidence.

No authorization is inferred from an email reply, a website, a domain name or
a model decision. Renewals do not remove suppressions. Keep evidence files
private; do not commit personal contact data.

## Separate activation (not migration)

Neither outbox approval, `require_approval: false`, nor `sending resume`
is activation. The operator must separately review a private activation JSON
and, only after approval, run:

```bash
rflow outreach-activate --evidence-file /private/path/activation.json
```

It records an `outreach.Activation` with `config_digest` (SHA256 from
`outreach.config_digest(config)`), `evidence_ref`, `reviewed_by`,
`remote_campaigns_stopped: true`, and timezone-aware `granted_at`/`expires_at`
(at most thirty days apart). It does not clear the kill switch, create contact
consent, call a provider or send mail. Configuration changes or expiry block
sending until another genuine review. The kill switch remains independent and
takes precedence.

Already running remote campaigns are outside rFlow's local gate. Stop all
of them at the provider and review evidence of their stopped state first.
Activation rejects locally tracked remote campaigns that remain active or
ambiguous. Untracked remote activity cannot be established offline; the
operator's reviewed evidence is indispensable. This implementation never
claims that changing a local setting stopped remote sending. Instantly's
activation and reply methods, Gmail, and Microsoft transports reject Czech
policy mail before network I/O.

Scout's strict path only considers the latest completed, identity-validated
profile with discovery provenance matching the configured ICP scope. It reads exact published
addresses from `BUSINESS_CONTACT`, requires a matching HTTP(S) source on the
business's own domain, checks suppressions and authorization, then uses DNS MX
and configured verification APIs. It never generates an address, probes SMTP
or invents a catch-all test recipient. Verification may consume provider credits;
no verifier configured means the address stays unverified and no prospect is
created.
Only the explicitly selected verifier receives an address, after authorization
and source checks. API keys alone are not permission to disclose it. The
operator must review the provider's processing agreement, retention, recipients,
and any non-EEA transfer basis and reference that review in
`processor_evidence_ref`. There is no fallback to another keyed provider.
Additional Precleared disclosure is blocked in this strict rule set.
For the current Reoon fact-finding and the remaining UNVERIFIED contractual
items, see the Reoon processor review. Operator
placeholders, proposition and privacy drafts, and activation requirements are
in the Czech outreach readiness drafts.

`outreach.email_check_status` distinguishes `public_email_found`,
`email_syntax_valid`, `email_domain_valid`, `email_deliverability_verified` and
`email_unverified`. Verification, the latest successful profile and the matching
publication observation must each be no older than seven days; future dates or
missing evidence block eligibility. The pipeline refreshes profiles after seven
days, not the general thirty-day interval. Unsent
prospects held by the Writer are marked `outreach_hold`, so they cannot starve
Scout; it can recheck them after evidence is corrected, without duplicating
contacts or restarting contacted/stopped prospects. Catch-all,
unknown and invalid addresses never qualify. Only one mailbox per company is
created by this path. Firms without usable addresses remain companies.

Existing manual collectors may still create unverified prospects. They cannot
bypass strict Writer/Sender gates. All blocking reasons are logged as
`outreach_blocked`; they are not silently treated as successful qualification.

## Automation and safety

If `auto_discover` is separately enabled, Scout reserves at most one Serper run
per UTC day, before calling the API; a failed run is not retried that day. The
two ten-result queries have a $0.10 estimated-spend ceiling. This is a guard
on submitted-query estimates, not a billing receipt. Profiling reads up to
20 pending companies scoped to that discovery (or the latest configured-scope discovery
when no new run is made), rather than sweeping the old generic backlog.

Writer creates one deterministic Czech first email per eligible company,
using its validated business category/name and the fact that it publishes a
contact. The operator-reviewed value proposition supplies the product benefit.
There are no generated references, results, absence-of-booking claims or model
calls in this mode. An edited or different body is blocked until the rule is
deliberately changed in code and reviewed.

Sender rechecks authorization, source evidence, verification freshness,
suppression, recipient status and sender configuration at send time, even for
manually approved messages. A successful mailbox read/processing receipt for
the same sender must be no older than five minutes. Standard content, link,
signature, quiet-hour, daily-cap and kill-switch checks still apply.
Only the reviewed main SMTP identity, with encrypted SMTP and complete IMAP
settings, can send. Alternative sending identities are blocked. Direct SMTP
calls require a single-use checked outbox permit; the transport rechecks
recipient, authorization, publication, freshness, suppression, mailbox receipt,
content and daily reservation before network I/O. Custom transport headers and
reply threads are not authorized by this initial deterministic rule.
The MIME `From`, `Reply-To`, and SMTP envelope sender use the reviewed mailbox.
The receiving mail server—not rFlow—writes the `Return-Path` header from
that envelope sender; bounces are matched by the stable outbound `Message-ID`.

An atomic reservation limits attempts (including failed/uncertain attempts)
to at most five per day in the operator's timezone and at most one attempt per
company. Reservations survive crashes; they are never automatically released
for retries. Outbox outcomes and reservation statuses retain send history.
Uncertain SMTP delivery is never automatically retried.
Untracked historical sends also count against the daily cap, conservatively
including adjacent UTC dates at timezone boundaries. They are not backfilled
or rewritten.

IMAP uses bounded requests, UID-based non-marking reads and acknowledgement
only after handling/persisting the message. Fetch/parse failures block sending.
Czech refusals and unsubscribe requests are handled deterministically,
suppressed and never acknowledged with a marketing reply. Other replies stop
outreach and are handed to a human. Automatic follow-ups, handoff calls and
automated replies are disabled in this first rule set.
Unread batches exceeding fifty messages are processed and acknowledged in
bounded batches but cannot produce a sending receipt until the backlog is
exhausted. Unknown senders' explicit opt-outs are also durably suppressed
before acknowledgement; database errors leave the message unread and pause
sending. A suppression is not removed by later authorization.

## Limits before production

This mode is intentionally narrower than the general rFlow workflow.
Website identity remains a conservative text heuristic, not registry proof.
JavaScript-only addresses may be missed; old or unverifiable addresses remain
blocked. Legal authenticity and sender correctness need human review.
Refreshes, retries, follow-ups and richer personalization need separately
reviewed rules; there is no silent fallback to general Scout or LLM generation.
The attempt ledger retains minimal identifiers for audit/suppression; establish
an appropriate retention/access policy and privacy notice before activation.
