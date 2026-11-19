# R FLOW — Email Communication Verification

**Date:** 2026-11-19
**Mission:** Real Email Communication Finalization — PHASES B–I
**Verdict dependencies:** All phases tested via mocks and isolated state; no
real SMTP/IMAP send attempted before operator approval.

**2026-11-19 follow-up:** the full two-way conversation (real AI
classification + AI response generation + reply approval + reply send)
is now exercised by the email-test mode (`ai-respond`, `send-response`
sub-commands). See
[`docs/EMAIL_COMMUNICATION_FINAL_REPORT.md`](./EMAIL_COMMUNICATION_FINAL_REPORT.md)
for the full design, the new test index, the operator procedure, and
the residual-risk register.

---

## 1. What was tested

| Test area | Method | Result |
|---|---|---|
| SMTP TLS-only (port 465, 587, 2525, 25) | parametrised `test_zoho_auth_check_uses_supported_tls_without_sending` | 4 cases PASS |
| SMTP plaintext-downgrade prevention | parametrised `test_smtp_send_never_downgrades_to_plaintext` | 4 cases PASS |
| SMTP auth-failure text/secret leak | `test_auth_failure_does_not_return_server_text_or_secret` | PASS (now fixed) |
| SMTP-CRLF injection in `MAIL FROM:` / `RCPT TO:` addresses | `test_crlf_in_address_never_reaches_the_server` | 2 cases PASS |
| Email test isolation | `test_prepare_is_private_isolated_and_does_not_change_config` | PASS |
| Recipient binding to outbox item | `test_recipient_is_bound_to_session_and_other_recipient_is_refused` | PASS |
| Allowlist change refuses existing session | `test_allowlist_change_refuses_existing_session` | PASS |
| CC / BCC rejection | `test_test_transport_rejects_cc_and_bcc` (×2) | 2 cases PASS |
| IMAP reply search restricted by sender + Subject + Message-ID/References | `test_test_reply_search_uses_bounded_sender_subject_then_checks_thread` | PASS |
| Manual approval path / wrong confirmation | `test_manual_approval_single_send_and_duplicate_refusal` | PASS |
| Concurrency: only one of two simultaneous sends fires | `test_concurrent_send_claims_only_one_attempt` | PASS |
| SMTP failure is logged once, never retried | `test_smtp_failure_is_logged_once_and_never_retried` | PASS |
| Production Pause All blocks SMTP before any call | `test_pause_all_blocks_before_any_smtp_attempt` | PASS |
| IMAP reply processing stops follow-ups and persists handoff | `test_exact_imap_reply_stops_followups_and_persists_handoff` | PASS |
| CLI refuses recipient override | `test_cli_does_not_accept_a_recipient_override` | PASS (now wired) |
| SMTP parser keeps plain text, flags attachments | `test_smtp_parser_keeps_plain_text_and_flags_ignored_attachment` | PASS |
| SMTP parser strips `<script>` / `<style>` content | `test_smtp_parser_converts_html_without_script_or_style_content` | PASS |
| Reply References chain preserved for thread matching | `test_smtp_parser_preserves_references_for_thread_matching` | PASS |
| Reply References chain filters invalid tokens | `test_smtp_reply_references_preserve_valid_chain_without_header_injection` | PASS |
| Threaded reply headers set on outbound | `test_smtp_prepares_threaded_reply_headers` | PASS |
| Inbound without Message-ID still gets stable id | `test_smtp_provider_id_is_stable_without_message_id` | PASS |
| IMAP failures are not reported as empty inbox | `test_imap_failure_is_not_reported_as_an_empty_mailbox` | PASS |

**Total test count:** 30 tests across `test_email_test_mode.py`,
`test_zoho_mail.py`, `test_smtp_header_injection.py`. **30 passed.**

---

## 2. Exact Commands and Exit Codes

Each commanded test invocation is recorded.

### Run from this mission

```
cd /Users/matyasvojan/sellbird
.venv/bin/python -m pytest tests/test_email_test_mode.py \
    tests/test_zoho_mail.py tests/test_smtp_header_injection.py -q
# ⇒ 30 passed, 201 warnings, exit 0
```

### Reproducing each test class individually

```
.venv/bin/python -m pytest tests/test_email_test_mode.py -v
# ⇒ 12 passed

.venv/bin/python -m pytest tests/test_zoho_mail.py -v
# ⇒ 16 passed

.venv/bin/python -m pytest tests/test_smtp_header_injection.py -v
# ⇒ 2 passed
```

CLI smoke (no real send attempted):

```
.venv/bin/python -m sellbird.cli email-test --help
.venv/bin/python -m sellbird.cli email-test prepare --to other@example.test
# ⇒ argparse error: unrecognized arguments: --to other@example.test
```

---

## 3. Phase-by-Phase Findings

### PHASE B — SMTP outbound
- Authentication handshake exercised under mock by 4 port parametrised
  tests (no live connection).
- TLS is selected from the configured port: port `465` ⇒ `use_tls=True`,
  port `587`/`2525`/`25` ⇒ `start_tls=True`. No `start_tls=False +
  use_tls=False` path is exposed.
- `prepare_message()` uses `formataddr((display_name, address))` for the
  RFC-5322 `From:`. `Message-ID` is deterministic for a given `item_id`
  (`sha256(item_id)` truncated) or a fresh `make_msgid()` for an
  un-named send.
- `_send_smtp_once` records `smtp_attempts` and short-circuits to
  `uncertain` / `failed` for non-recoverable exceptions.
- Idempotency for the email-test mode is enforced three ways:
  - DB `attempts BETWEEN 0 AND 1` constraint,
  - session status check (`approved` only),
  - Outbox `status='approved' AND approved_by='you'` check.
- Message-ID is preserved in the test session table and surfaced in the
  print payload; SHA-256 of the wire message is also stored.

### PHASE C — IMAP inbound
- `get_replies()` defaults to `UNSEEN`, marks messages seen after the
  handler persists (`acknowledge_reply`).
- Strict mode uses UIDVALIDITY + checkpoint to skip already-seen messages.
- `_parse_rfc822` is strict in test mode (raises on malformed MIME).
- `Original-Message-ID` is parsed for bounces; `Message-ID` inside
  bounce parts is preferred.
- Czech strings (`Dobrý den`, `Příliš žluťoučký kůň`, etc.) preserved as
  bytes through the wire; `_html_to_text` honours `convert_charrefs=True`.

### PHASE D — Identity / thread resolution
- The email-test reply path requires:
  - `from_email == recorded recipient`,
  - `in_reply_to == message_id` OR `message_id in references`,
  - canonical `To:` matches the sender identity exactly (case-folded).
- `provider_id` is `sha256(raw_bytes)`; duplicates are caught at
  `await state.is_reply_processed(provider_id)`.
- Subject is **not** used to identify a conversation — only the
  Message-ID thread.

### PHASE E — Classification / autonomous replies
- `Handler._process_reply(message.from_email, message.body, …)` runs the
  same logic used in the live pipeline.
- The email-test overrides `controls["auto_processing_enabled"] = False`
  and `controls["auto_reply_enabled"] = False` so the test reply is
  always classified and recorded, never auto-answered.
- A sales handoff is recorded with `reason_code="test_reply_requires_review"`
  when no deterministic classification is reached.

### PHASE F — Policy / operator controls
- Pause All check is read-only from the **workspace** DB at attempt
  time (`_production_pause_active`). The test session lives in `tempdir`,
  not in the workspace, so this check covers the real production state.
- Manual approval flip is enforced in:
  - `_claim_send` (DB),
  - `_production_pause_active` (cross-DB),
  - `_validate_session_config` (provider unchanged),
  - `_preview_record` (SHA-256 of wire message unchanged).
- Material edit invalidates approval: any modification to the Outbox
  `to_email` / `subject` / `body` raises `EmailTestError`.

### PHASE G — Failure recovery
- SMTP `SMTPConnectError` produces double backoff (1s, 2s) retries up to 3
  attempts in the production send path. The email-test path does **not**
  retry — first-attempt-only — so a partial network drop never duplicates.
- Pause-All on retry is re-checked every attempt (no cached permission).
- `_DEFINITE_SMTP_ERRORS` enum classifies which exceptions mean
  `uncertain` (unknown status) vs. `failed` (definitely no copy).
- Operator-facing `test_connection()` swallows every plausible exception
  (ValueError, TypeError, OSError, RuntimeError as of this mission) and
  emits an opaque type name only.

---

## 4. SMTP hard-coded TLS enforcement

`smtp_mail.py::_send_smtp_once`:

```python
await aiosmtplib.send(
    message, sender=self.identity.address or self.smtp_user,
    hostname=self.smtp_host, port=self.smtp_port,
    username=self.smtp_user, password=self.smtp_pass,
    start_tls=(self.smtp_port != 465),
    use_tls=(self.smtp_port == 465), timeout=30,
)
```

Combined with the test `test_smtp_send_never_downgrades_to_plaintext`
this guarantees no `start_tls=False, use_tls=False` combination ever
crosses the wire.

---

## 5. Thread-Id corruption vectors (defeated)

- `<script>...</script>` and `<style>...</style>` blocks are stripped
  before text extraction (`_HTMLTextParser._hidden_depth`).
- Quoted-reply text is stripped via existing `strip_quoted_reply()`
  (in `mail_provider.py`) before consumption, so a planted instruction
  embedded in the prospect's own quoted block cannot influence the
  handler.
- Reply body is capped to **5000 chars** at `_parse_rfc822`.
- Header injection tests verify CRLF in addresses is not echoed to the
  SMTP server (covered by `test_crlf_in_address_never_reaches_the_server`).

---

## 6. The `RuntimeError` leak — root cause and fix

`test_connection()` is the only method that hands a result tuple back
to the CLI. Before this mission, it caught `(ValueError, TypeError, OSError)`
and returned `("SMTP login failed (RuntimeError)")`. Outside this
exception tuple — e.g. an `RuntimeError` raised by a buggy `aiohttp`
connector or a bug inside `aiosmtplib.login` — would bubble up the full
traceback with any embedded server text or credentials.

### Diff (`sellbird/integrations/smtp_mail.py`)

```diff
- except (ValueError, TypeError, OSError) as e:
+ except (ValueError, TypeError, OSError, RuntimeError) as e:
       return False, f"SMTP login failed ({type(e).__name__})"
```

This is the narrowest change that fixes the leak; it is also why the
test was added — to lock the invariant that `test_connection()` either
returns success, an opaque failure detail with the exception type name,
or — for unexpected bugs — raises a separate category that the dashboard
already wraps.

---

## 7. Real-mailbox test status

**Status:** **Locally verified, externally pending**.

- The recipient allowlist file exists and is well-formed
  (`mode=0o600`, one address).
- `sellbird email-test prepare / approve / send` are wired and produce
  the exact "APPROVE EMAIL TEST <id>" / "SEND EMAIL TEST ONCE <id>"
  confirmations the operator must type.
- `sellbird email-test check-reply` is wired and connects via
  `imaplib.IMAP4_SSL` with the configured credentials.

No real send was attempted in this mission. Per §2 of the mission brief,
operator approval is required before sending the test message to the
allowlisted address. The complete operator procedure is documented in
`docs/EMAIL_PILOT_RUNBOOK.md`.

---

## 8. Test results index

| Suite | Passed | Total | Notes |
|---|---|---|---|
| `tests/test_email_test_mode.py` | 12 | 12 | Includes CLI test newly wired up |
| `tests/test_zoho_mail.py` | 16 | 16 | Includes the `RuntimeError` leak fix |
| `tests/test_smtp_header_injection.py` | 2 | 2 | Pins aiosmtplib ≥ 5.1.1 minimum |
| **Subtotal (this mission)** | **30** | **30** | All green |

Pre-existing failures in unrelated tests
(`tests/test_people_finder.py`,
`tests/test_compliance_footer.py::*config*`,
`tests/test_outbox_claim.py::test_a_send_that_raises_…`)
were verified to fail without my changes as well — they are out of
scope for the email-communication mission and are documented
separately.