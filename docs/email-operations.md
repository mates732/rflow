# Inbox and Claude email operations

The Inbox is a local view over messages read from connected native mailboxes.
It uses the existing Gmail, Microsoft 365, or SMTP/IMAP provider and the
existing SQLite database. Provider message IDs are unique per mailbox, and a
message is persisted before the provider is acknowledged.

## What happens when mail arrives

Inbox synchronization is independent of Claude. The Handler stores each
incoming message and applies deterministic protections first:

- A bounce is recorded for attention and passed to the existing bounce handler.
- An opt-out is added to the suppression list, the contact's queued messages
  are cancelled, and the company sequence is stopped.
- Other replies stop the contact's pending sequence and create or update a
  conversation. A normal inbound message is not itself an escalation: it can
  receive a guarded automatic reply only when the operator explicitly enables
  the category and every policy check passes.
- Synchronization and processing failures are recorded; a failed safety
  processing attempt is retried up to three times, then stays in Needs
  Attention and holds outbound until resolved.

These protections stay active when Claude processing is off. Do not remove a
suppression or treat a stored reply as permission for unrelated marketing.

## Claude controls

In the dashboard, open **Operator Control Center → Reply autonomy**. The
durable default is **MANUAL REVIEW**. Claude analysis and automatic-reply
permissions are separate and default off. Manual analysis is available from a
selected Inbox message.

Every generated reply uses two separate calls to the configured model provider:
one generates and classifies; the other independently checks the original
message, history, candidate, and approved knowledge. Each call uses a unique
session. The reviewer must return a schema-valid `PASS`, all required checks
must pass, and its approved response must exactly match the candidate. A
timeout, provider failure, invalid JSON/schema, unsupported source, or any
non-PASS result fails closed. Simple review feedback can trigger up to two
new generation-and-review attempts; sensitive, policy, or security findings
go directly to a human. The reviewer cannot change operator settings.

Reply autonomy has three modes:

- **MANUAL REVIEW**: generated drafts wait in the existing Outbox for a person.
- **FIRST FIVE**: replies still need human approval. Only replies that passed
  independent review and exactly match that reviewed draft are eligible for
  the pilot count. The counter increments only after an Outbox reply reaches
  `sent`; failures, drafts, approvals, and duplicates do not count. After five,
  the mode stays FIRST FIVE and displays `Five-message pilot completed –
  explicit operator approval required.` Resetting requires the operator to
  type `RESET PILOT` and is audit-logged.
- **GUARDED AUTOMATION**: enabling requires the operator to type
  `GUARDED AUTOMATION`, an enabled native provider, Automatic sending mode,
  separate analysis/reply/send permissions, no Pause All, and at least one
  allowed category. The mode alone does not grant these separate permissions.
  At queue time and again immediately before dispatch, Sellbird checks mode,
  permissions, category, independent `PASS`, and the existing Outbox and send
  gates. Disabling a permission or the mode returns queued automatic replies
  to human review. A global daily limit and per-conversation interaction limit
  apply. Initial cold outreach and follow-ups are separate permissions; both
  default off, so enabling routine replies does not enable prospecting.

The fixed guarded category allowlist is `general_information`,
`service_question`, `availability`, `organization`, `acknowledgement`, and
`pricing`; operators must still explicitly allow each category. A receipt
acknowledgement uses the exact operator-configured language template. A
scheduling reply can only give the configured booking URL, and that URL is
checked again before sending. Standard pricing is eligible only when the
current approved knowledge contains a pricing entry used by both generation
and review. Individual offers, discounts, negotiation, custom estimates,
contracts and legal questions, existing-customer requests, billing, complaints,
technical incidents, sensitive information, ambiguity, and anything outside
approved knowledge always require a person. Instantly does not support local
guarded replies.

Claude receives only source-backed, human-approved, verified knowledge entries
selected as relevant to the unquoted message body. The Operator Center can
preview excerpts from the local communication knowledge file and stage selected
items individually. Staging never approves a claim. Approval records an
operator decision; if an imported file changes or disappears, its entries are
excluded until reviewed against the current source. Manually entered facts also
need a source reference and remain unavailable until reviewed. The operator
panel shows the source, verification and review state, AI budget/model
authorization, Inbox sync, Outbox counts, and sending kill switch; status
inspection never starts a model call.

The stored conversation history and source-reference text are separately fenced
as untrusted text. The response prompt includes the available company
conversation history across its contacts, including persisted inbound and
sent messages; long threads retain recent exchanges and report omissions.
Missing or unsupported sources, low generation confidence, or sensitive issues
are escalated. Standard listed prices may be answered only from a current,
approved pricing entry; non-standard commercial requests always go to a
person. Pricing requests for an individual quote, demos, SIM setup or supply,
custom features, special terms, human requests, and unverified technical
questions are routed to a person before any model call. Ordinary objections
can receive a calm, concise answer based only on approved facts; repeated
refusals or complex/repeated objections stop persuasion and go to a person.

Each conversation has a durable automation state. An operator takeover pauses
automation until the operator explicitly resumes it or closes the conversation;
a new message does not undo a takeover. An atomic conversation claim prevents
parallel automatic replies. Duplicate inbound messages do not create a second
reply, and an uncertain provider result is recorded as `unknown_delivery`,
not retried, and surfaced for operator reconciliation.

Each sales handoff stores an idempotent brief in the existing SQLite actions
log. The brief records known customer/company/contact details, the current
request, detected service interests (including separate SIM connection and
supply flags), objections, prior sent explanations, the reason, urgency, and
the human's next step. The Conversations and Inbox views show the brief beside
the preserved full message history. A suggested acknowledgement is only a
draft; native replies remain in the existing Outbox for approval, and no
message claims a colleague has contacted the customer.

Saving or editing a knowledge entry makes it unapproved; a human must review
and approve it before Claude can use it.
The language setting can match the incoming Czech, English, or French message
automatically, or pin replies to one of those languages. Unsupported or unclear
languages are escalated. Czech replies use formal *vykání* by default.

Drafts and manual replies enter the existing Outbox. Staging a reply does not
send it. A new sender is added to the local contact register only when an
operator stages a reply; this does not create a contact authorization, verify
the address, remove suppression, or bypass the delivery gates.
Review audit records retain message/conversation IDs, configured model labels,
prompt versions, decisions and issues, and a digest linked to the Outbox item;
the outgoing body remains in the existing Outbox rather than being duplicated
in the review log.

## Operator controls

The Operator Control Center exposes Pause All and independent permissions for
lead discovery, website profiling, email draft generation, outbound sending,
inbox synchronization, Claude analysis, Claude automatic replies, initial cold
outreach, follow-up automation, and Claude project-file access. Initial cold
outreach, follow-ups and Claude project-file access default off. Pause All is stored in the
existing SQLite `settings` table, is checked by operator-started workflows,
Writer, Handler, and Sender, and remains active after restart. Resume does not
change the separate sending kill switch or re-enable individual permissions.

While paused, inbound synchronization still persists messages and processes
bounces and deterministic unsubscribe/suppression rules; it does not run
automatic Claude analysis or replies. Existing drafts and history remain
available for manual review. Pause All requests a pause for currently active
Instantly campaigns, but a failed or uncertain remote result must be checked
in Instantly. Sellbird never resumes remote campaigns automatically.

## Project files

Project File Access is read-only and uses a fixed allowlist rooted at the
installed project: `desktop/`, `docs/`, `sellbird/`, `tests/`, and selected
root documentation/build metadata files. Hidden files, `.env` variants,
credentials-like names or contents, databases, dependency/build/cache
directories, binary files, symlinks, and files over 512 KiB are excluded.
Index records contain only path, timestamp, size, SHA-256, status, and a
sanitized error; file contents are read on demand and are not stored in the
database. Refresh the index after project changes. Search and summaries cite
relative paths and line numbers. No write operation is exposed.

## Provider scope and limitations

The current Inbox synchronization route supports native Gmail, Microsoft 365,
and SMTP/IMAP providers. Instantly remains on its existing campaign/reply
workflow and is not supported by the unified Inbox synchronization route.
The existing Instantly reply polling path is not a supported unified Inbox
integration; do not treat an active remote campaign as stopped based only on
the local dashboard. Project file access is read-only and currently indexes
the fixed allowlist; operators cannot broaden it from the dashboard.

## Zoho Mail

Zoho uses the existing SMTP/IMAP provider; no Zoho-specific adapter or mailbox
migration is required. Set `channels.email.provider: smtp`, then configure the
main mailbox with `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`,
`IMAP_HOST`, `IMAP_PORT`, `IMAP_USERNAME`, and `IMAP_PASSWORD` in the existing
environment-secret mechanism. IMAP username/password default to the SMTP values
when omitted. Use port 465 for implicit SMTP SSL/TLS or 587 for SMTP STARTTLS;
IMAP uses SSL/TLS on port 993. `sellbird smtp test` checks both authentications
without sending a message.

Zoho's official [IMAP setup guide](https://www.zoho.com/mail/help/imap-access.html)
requires IMAP to be enabled and says the account's **Server Configuration
Details** is authoritative for its account type and data center. Paid
organization mailboxes on a custom domain can use `imappro.zoho.eu` and
`smtppro.zoho.eu`, rather than the generic `imap.zoho.eu` and `smtp.zoho.eu`.
Use the exact EU hosts displayed inside the Zoho mailbox settings; do not infer
them only from the account's domain. When two-factor authentication is enabled,
the account owner must create an app-specific password in Zoho and enter it
through the existing secret mechanism. R Flow never creates or logs that
password.

Inbound messages are stored in the existing SQLite Inbox before IMAP
acknowledgment, deduplicated per mailbox, and linked to an existing prospect
conversation when one is known. The message's sender, recipients, subject,
date, and text body are retained for operator review. Plain-text MIME parts are
preferred; HTML-only bodies are converted to visible text with script/style
content excluded. Attachments are not downloaded or opened.
