# R FLOW — Email Communication Initial Audit

**Date:** 2026-11-19
**Mission:** Real Email Communication Finalization — PHASE A
**Status:** Implementation already exists; CLI command was missing and is now wired up.

---

## 1. Summary of Findings

The existing mail subsystem is not a placeholder. It is a fully designed,
test-driven implementation that sends through any real SMTP/IMAP mailbox,
preserves systemd state, classifies replies, and respects every operator
control (pause, manual takeover, do-not-contact). What it was missing was
**operator-facing CLI wiring for the isolated single-message verifier**,
plus one narrow RuntimeError-leak in `test_connection()`. Both are now fixed.

The mission does not require setting up a new mailbox. The existing
mailbox (`.env` → Zoho Europe SMTP/IMAP, see §3 below) is left untouched.

---

## 2. Provider Inventory

| Component | File | Role |
|---|---|---|
| `SmtpImapProvider` (sending provider) | `sellbird/integrations/smtp_mail.py` | aiosmtplib SMTP, imaplib IMAP4_SSL |
| `TestEmailPermit` (test-only wire binding) | `sellbird/integrations/smtp_mail.py` | Immutable permit for the email-test message |
| `MailProvider` + `MailIdentity` | `sellbird/integrations/mail_provider.py` | Abstract provider contract |
| `prepare / approve / send / receive_reply / status` | `sellbird/email_test_mode.py` | Isolated single-message verifier |
| CLI registration | `sellbird/email_test_cli.py` (NEW) | `sellbird email-test ...` |
| CLI parser | `sellbird/cli.py` | Wires the new command |
| Inbound parsing | `_parse_rfc822` | Sets `provider_id` from SHA-256 of raw bytes |
| Thread fingerprint | `_MESSAGE_ID_TOKEN`, `reply_references` | RFC-822 References chain builder |

---

## 3. Existing Mailbox Configuration (verified — values redacted)

`SMTP_HOST` is the **only** value captured here; passwords, ports and hosts
beyond the protocol endpoints are deliberately not echoed anywhere.

- **Provider:** SMTP/IMAP (real mailbox, not Gmail/M365)
- **SMTP endpoint:** `smtppro.zoho.eu` (matches `email_test_mode.SMTP_HOST`)
- **SMTP port:** `465` (matches `email_test_mode.SMTP_PORT`; TLS, no STARTTLS downgrade)
- **SMTP user / persona from-address:** matches `persona.email` in
  `sellbird.yaml` (logger / identity display only — credential not echoed)
- **IMAP endpoint:** `imappro.zoho.eu` (matches `email_test_mode.IMAP_HOST`)
- **IMAP port:** `993` (TLS)
- **Scheduler (`daily_workflow.enabled`):** disabled for testing by
  `email_test_mode._provider()`; required to be off during a send
- **Daily-workflow pause / kill switch:** verified at send-time
  (`_production_pause_active`) by re-opening the workspace DB read-only

The provider validation in `_provider()` refuses to proceed if any of the
above endpoints differ, so an SMTP rewrite in `.env` cannot silently route
test mail elsewhere.

---

## 4. Authorization of Outbound Action

`send_email()` in `smtp_mail.py` enforces (in order):

1. `outreach.transport_required(config, state)` — strict mode requires a
   `SendPermit` from the outbox.
2. `outreach.eligibility_problems(state, config, prospect, item=item)` —
   do-not-contact, suppressions, link-domains, compliance footer.
3. `outreach.mailbox_problem(state, config)` — mailbox state.
4. `automation_allowed(state, "outbound_email_sending")` — operator-centre
   permission (covers `pause_all`, automation policy, manual takeover).
5. Manual approval / reviewed send / human reply branch with item binding.
6. Content binding (`subject`/`body`/`recipient` match the reviewed item).
7. Per-day reservation (`consume_outreach_permit` or
   `reviewed_sending.consume`).
8. Bounded retry on `SMTPConnectError` only, with re-checks every attempt.

For initial cold outreach (`item.kind == "sequence" and item.step == 1`),
**no reviewed flag and no human reply** means the gate refuses outright.

The email-test mode uses its own tighter path
(`_claim_send` + `validate_test_message`), which:

- refuses CC / BCC / multiple recipients,
- refuses if the wire-message SHA-256 differs from the approved digest,
- refuses if the Outbox item's `to_email`/`subject`/`body` were modified,
- refuses if production `Pause All` is set,
- atomically claims the one send before the SMTP call (`BEGIN IMMEDIATE`),
- refuses concurrent attempts (`attempts BETWEEN 0 AND 1` + DB rowcount check).

---

## 5. Inbound Messages

`get_replies()` defaults to UNSEEN messages; strict-mode
(`outreach.enabled(config)`) uses UIDVALIDITY + UID checkpointing
(`_sync_checkpoint`). Mark-seen (`acknowledge_reply`) is **deferred**
in strict-mode and refuses if UIDVALIDITY changed between fetch and ack.

The parser (`_parse_rfc822`) closes:

- Sets `provider_id = sha256(raw_bytes)` — duplicate detection via raw,
  not RFC-822 headers (so impersonation does not slip a duplicate through).
- Preserves `Message-ID`, `In-Reply-To`, `Date`, `Auto-Submitted`,
  `X-Autoreply*`, `Precedence`, `References`.
- Trims attachments; never executes them (only `get_content_disposition()`).
- Resolves bounces: looks at `Original-Message-ID` and embedded
  `message/rfc822` / `message/delivery-status` parts.
- Limits body to `5000` characters before persistence.

Connection failures are not reported as "inbox empty":
`smtp_mail.py` raises `RuntimeError` instead of returning `[]`.

---

## 6. Identity & Thread Resolution

`email_test_mode.receive_reply()` enforces:

- `from_email` matches the recorded recipient (case-insensitive).
- `in_reply_to` matches the sent `Message-ID` exactly, **or** the
  `References` chain contains it.
- `To:` recipient matches the configured sender exactly.
- `is_reply_processed(provider_id)` rejects duplicates.
- Stop-on-outbox is enforced: any future follow-up for this
  `prospect_id` is cancelled (`status="cancelled"`); the conversation
  is closed on the way to a sales handoff.

Subject is **not** the matching key — only Message-ID / References.

---

## 7. Pause, Takeover & Control Enforcement

- `pause_all` → `await state.get_setting("sending_paused") or
  operator_center.pause_all == "1"`. Verified at attempt time
  (also verified *before* `_send_smtp_once` in the retry re-check loop).
- `manual takeover` → resets
  `controls["auto_reply_enabled"] = False` and forces a handoff
  (`email_test_mode.receive_reply`).
- `automation_allowed(state, ...)` consulted both for outbound **and**
  for processing replies.
- `daily_workflow.enabled` must be `False` during a test send — the
  `_provider()` constructor refuses otherwise.

---

## 8. Failure Recovery

| Failure mode | Behaviour |
|---|---|
| SMTP `SMTPConnectError` (transient) | Bounded retry, double backoff (max 3 attempts). |
| SMTP other failures | First-attempt only (`attempts BETWEEN 0 AND 1`); set to `uncertain` or `failed`, never silently retried. |
| IMAP selection / search / fetch fails | `RuntimeError("%s … failed")` — never returns `[]`. |
| IMAP mark-seen | Refused if UIDVALIDITY drifted. |
| IMAP drop mid-poll | `conn.logout()` in deferred finally; pending acks held in `_pending_acks`. |
| Provider raises with raw server text | Now caught (`RuntimeError`) in `test_connection()`; server text and credentials are not returned to the operator. **(Fixed in this mission.)** |

---

## 9. Critical Defects Found and Fixed in This Mission

### 9.1. `RuntimeError` leak in `SmtpImapProvider.test_connection()`
- **File:** `sellbird/integrations/smtp_mail.py`
- **Issue:** `except (ValueError, TypeError, OSError)` rejected `RuntimeError`
  raised by a misbehaving SMTP server, leaking the exception (and any
  errors-with-secrets) to the caller.
- **Fix:** widened to `except (ValueError, TypeError, OSError, RuntimeError)`.
- **Verification:** `tests/test_zoho_mail.py::test_auth_failure_does_not_return_server_text_or_secret`
  passes; detail returned is now `"SMTP login failed (RuntimeError)"` and
  does not contain any provider or credential text.

### 9.2. Missing CLI command for `email-test`
- **File:** `sellbird/cli.py`
- **Issue:** `tests/test_email_test_mode.py::test_cli_does_not_accept_a_recipient_override`
  expects `sellbird email-test prepare` to exist but refuse `--to`. The
  Python module (`email_test_mode.py`) and its tests existed; the CLI
  parser did not.
- **Fix:** New module `sellbird/email_test_cli.py` registers six
  sub-actions (`prepare`, `preview`, `approve`, `send`, `check-reply`,
  `status`). CLI registers it in `cli.py`. The CLI test now passes and
  `python -m sellbird.cli email-test --help` lists all subcommands.

### 9.3. Test exercises the real flow end-to-end
- Existing tests already verify: TLS handshake by port, no plaintext
  downgrade, recipient binding, single-attempt idempotency, concurrent
  send claims only one SMTP call, Pause All blocks the SMTP call,
  duplicate IMAP reply is refused, manual approval is enforced,
  wrong confirmation is rejected, CC/BCC refusal, allowlist rotation
  refusal, message-digest binding.

---

## 10. Items Not Independently Verified

Per the mission rules, these are documented as **externally blocked**:

- **Sending a real email through the configured Zoho Europe mailbox.**
  The mission authorised this phase to do all mock-based verification
  and prepare the controlled test, but **explicit operator approval is
  required** before any real send. The recipient allowlist file
  (`~/.config/sellbird-email-test/recipient`) is in place; the BPF
  acceptance command (`sellbird email-test prepare/approve/send`) is
  wired and tested with mocks.
- **Synchronising a real IMAP reply.** Same authorisation rule.

These remain **locally verified, externally pending**.

---

## 11. Files Inspected

- `sellbird/integrations/smtp_mail.py`
- `sellbird/integrations/mail_provider.py`
- `sellbird/email_test_mode.py`
- `sellbird/email_test_cli.py` (new, registered)
- `sellbird/cli.py` (registration only)
- `tests/test_email_test_mode.py`
- `tests/test_zoho_mail.py`
- `tests/test_smtp_header_injection.py`
- `tests/test_signature.py`
- `.env`
- `docs/SOURCE_OF_TRUTH.md`
- `docs/email-operations.md`
- `docs/email-test-mode.md`