# R FLOW — Email Approval-Content Integrity Report

**Date:** 2026-11-19
**Mission:** SHA-256 fingerprint binding every material wire field of
both the initial outbound test email and the AI-generated reply, so the
exact content approved by the operator is the exact content sent through
SMTP.
**Verdict:** **VERIFIED — locally testable, race-safe, no production mutations**

---

## 1. Threat model

The `prepare → preview → approve → send → check-reply → ai-respond →
send-response` flow described in `docs/EMAIL_COMMUNICATION_FINAL_REPORT.md`
executes inside an isolated SQLite file under
`<tempdir>/sellbird-email-test/<session_id>/state.sqlite3`. The runtime
**never** uses the workspace database (it refuses to load it). Up to
2026-11-19, the integrity boundary was:

- `prepare` staged a `kind='test'` Outbox row with `status='pending_review'`.
- `preview` showed the operator the staged content + a SHA-256 of the
  canonical Message-ID hash.
- `approve` flipped the Outbox row and the session row to
  `status='approved'` under `BEGIN IMMEDIATE`.
- `send` reloaded the Outbox row, built the SMTP message from the row
  fields, and called `aiosmtplib.send` exactly once.

The integrity invariant that was NOT yet enforced: an attacker, a bug,
or a hostile script that **mutated the Outbox row's material fields
between approval and send** would still cause the SMTP `DATA` to carry
the *new* content while the audit trail only recorded the SHA-256 of
the *original* preview-time hash. The audit row could not be used to
prove that the operator-approved content was the sent content.

The same gap existed on the AI-reply side: `send_response` re-rendered
the wire from the row it had just read; if any prior step had edited
the row's body, subject, recipient, or thread headers, the SMTP `DATA`
carried the new content. The send-permit SHA-256 was re-derived from
the wire at send time, so it could not stand as evidence.

## 2. What this mission binds

A canonical SHA-256 fingerprint covers every material wire field of
both sides of the conversation:

| Field | Source |
|---|---|
| `outbox_id` | the row's primary key |
| `session_id` | the email-test session's primary key |
| `sender` | `outbox.sender` (lowercased/stripped) |
| `recipient` | `outbox.to_email` (lowercased/stripped) |
| `cc` | tuple (empty in test mode; reserved for the future) |
| `bcc` | tuple (empty in test mode; reserved for the future) |
| `subject` | `outbox.subject` |
| `body` | `outbox.body` |
| `message_id` | `outbox.message_id` (the row's content, not the wire's) |
| `in_reply_to` | `outbox.in_reply_to` (reply side only) |
| `references` | `outbox.references_header` (reply side only) |

The canonical form is:

1. CRLF-normalize each text field (`\r\n → \n`) and rstrip trailing
   newlines.
2. Serialize the bound fields as a `dict` with `outbox_id` first,
   `session_id` second, then the rest alphabetically.
3. `json.dumps(payload, sort_keys=True, separators=(",", ":"),
   ensure_ascii=False).encode("utf-8")` and SHA-256.

Choosing `sort_keys=True` and `separators=(",", ":")` removes
non-determinism across Python invocations, dict-insertion modes, and
operator-preview-time vs operator-send-time processes. The two
non-obvious fields (`outbox_id` and `session_id`) prevent replay
attacks where a fingerprint from one Outbox row is used to authorise
another.

## 3. Schema migration

Two new columns on `email_test_sessions`:

- `outbound_wire_sha256 TEXT NOT NULL DEFAULT ''`
- `ai_response_wire_sha256 TEXT NOT NULL DEFAULT ''`

Both default to `''`, so pre-existing sessions and rows continue to
load without migration. The `_create_session_table` call is updated
so fresh sessions carry the columns from the start. No `state.py`
migration is required because the per-session DB is isolated and
freshly created on first `prepare`.

## 4. Lifecycle

### 4.1 Initial outbound side

```
prepare → preview → approve → send
            │           │         │
            ▼           ▼         ▼
  show wire + SHA  lock SHA   re-read row, recompute SHA,
                            refuse if mismatch
```

- `approve` computes the canonical fingerprint from the **just-loaded**
  item and writes it into `email_test_sessions.outbound_wire_sha256`
  in the same `BEGIN IMMEDIATE` transaction that flips
  `pending_review → approved`.
- `send` calls `_claim_send` (which flips `approved → sending` under
  `BEGIN IMMEDIATE`), then **re-reads** the Outbox row from the DB,
  recomputes the fingerprint, and refuses if it does not match the
  locked value. The atomic claim guarantees no concurrent writer can
  mutate the row between the re-read and the SMTP `DATA` step.
- On mismatch, the row is **rolled back** to `pending_review`, the
  `email_test_attempts` row inserted by `_claim_send` is deleted,
  `attempts=0` is restored, the locked fingerprint is cleared, an
  `outbox_fingerprint_reverted` actions row is appended for audit,
  and the function raises `EmailTestError("Approved fingerprint
  mismatch …")`. The operator MUST re-preview and re-approve.

### 4.2 AI reply side

```
ai-respond → preview-outbound reply → send-response
      │              │                       │
      ▼              ▼                       ▼
lock AI fingerprint  show + SHA     re-read row, recompute SHA,
                                     refuse if mismatch
```

- `ai_synthesize_reply` writes the canonical fingerprint into
  `email_test_sessions.ai_response_wire_sha256` at stage time. The
  initial outbound fingerprint **cannot** authorise the reply: the
  SHA inputs differ (no `In-Reply-To` / `References` on outbound;
  both are bound on the reply side), the schema columns differ
  (`outbound_wire_sha256` vs `ai_response_wire_sha256`), and the
  `outbox_id` is the reply row, not the initial outbound row.
- `send_response` re-reads the reply row from the database (inside
  the same `BEGIN IMMEDIATE` claim that flips
  `ai_response_attempts=1`), recomputes the fingerprint, and refuses
  if it does not match. On mismatch it raises
  `EmailTestError("Approved fingerprint mismatch on
  ai_response_smtp …")`.

### 4.3 State columns after the rollback

| Column | value after a fingerprint rollback |
|---|---|
| `outbox.status` | `pending_review` (so the operator can re-approve) |
| `outbox.message_id` | the original Outbox-derivable hash (computed again at send-time from `item_id`) |
| `email_test_sessions.status` | `pending_review` |
| `email_test_sessions.outbound_wire_sha256` | `''` |
| `email_test_sessions.attempts` | `0` |
| `email_test_attempts` rows | deleted (the `UNIQUE(session_id, attempt_no)` constraint would otherwise block a retry) |
| `actions` row | inserted with `action_type='outbox_fingerprint_reverted'`, `details_json` contains only the `outbox_id` (no message content) |

## 5. CLI surface

Two new sub-commands on `email-test` make the fingerprint explicit:

```
sellbird email-test preview-outbound <session_id> {first|reply}
sellbird email-test approve-outbound <session_id> {first}
```

`preview-outbound first` shows the canonical wire fields plus the two
SHA values (`wire_fingerprint_sha256` from the current row,
`approved_fingerprint_sha256` from the locked row) and exits with
code 2 if they differ. `preview-outbound reply` does the same for the
staged AI reply.

`approve-outbound first` is an alias for `email-test approve <id>`
with the side argument made explicit so the symmetry between the two
sides is documented in the runbook. The reply-side approval is
already `ai-respond`; adding a redundant CLI alias would only invite
confusion, so `approve-outbound reply` is **not** implemented and the
CLI prints the canonical redirect to `ai-respond`.

## 6. Audit trail (no message content)

Each fingerprinted event writes a row to the existing `actions` table:

- `outbox_fingerprint_approved` — `details_json` contains
  `{session_id, outbox_id, sha256}`.
- `outbox_fingerprint_verified` — emitted just before the SMTP `DATA`
  opens, with the running SHA.
- `outbox_fingerprint_mismatch_presend` — emitted on outbound
  mismatch, no SHA (`sha256=None`).
- `ai_response_fingerprint_locked` — emitted at `ai-respond` stage,
  with the locked SHA.
- `ai_response_fingerprint_verified` — emitted at `send-response`
  pre-SMTP, with the running SHA.
- `outbox_fingerprint_reverted` — emitted on a successful rollback;
  `details_json` contains only the `outbox_id`.

The audit row **never** contains the message body, subject, recipient,
or any other operator-controlled content. Debugging sessions can
recover the canonical wire form by recollecting it from the public
`preview-outbound` sub-command.

## 7. Regression coverage

### 7.1 Outbound adversarial mutations

| Test | Edit performed | Expected outcome |
|---|---|---|
| `test_outbound_approve_locks_fingerprint_then_send_validates` | (no edit) | `status="sent"`, fingerprint unchanged on the locked column |
| `test_outbound_send_refuses_when_body_edited_after_approval` | `UPDATE outbox SET body='HIJACKED' WHERE id=?` | `EmailTestError`, zero SMTP DATA bytes |
| `test_outbound_send_refuses_when_subject_edited_after_approval` | `UPDATE outbox SET subject='HIJACKED'` | same |
| `test_outbound_send_refuses_when_recipient_edited_after_approval` | `UPDATE outbox SET to_email='intruder@example.test'` | same |
| `test_outbound_send_refuses_when_outbox_message_id_tampered` | `UPDATE outbox SET message_id='<inject@example.test>'` | same (fingerprint-only hook) |
| `test_outbound_send_refuses_when_outbox_row_replaced` | replace body, subject, recipient | same |
| `test_outbound_send_refuses_when_outbox_row_deleted` | `DELETE FROM outbox WHERE id=?` | same |
| `test_outbound_send_refuses_repeated_send_attempt` | send, then send again | second call refused (DB constraint) |
| `test_outbound_send_refuses_when_paused_after_approval` | flip Pause All between approve and send | refused |
| `test_outbound_approve_then_edit_revert_then_send_fails_then_works` | fingerprint-only edit → resign → reverse → re-approve → send | full round-trip works, ZERO bytes sent during the rejection |

### 7.2 AI reply adversarial mutations

| Test | Edit performed between `ai-respond` and `send-response` | Expected outcome |
|---|---|---|
| `test_ai_response_lock_fingerprint_then_send_validates` | (no edit) | `status="sent"`, fingerprint unchanged |
| `test_ai_response_send_refuses_when_body_edited` | reply body hijacked | refused, zero SMTP bytes |
| `test_ai_response_send_refuses_when_subject_edited` | reply subject hijacked | refused |
| `test_ai_response_send_refuses_when_recipient_edited` | reply recipient hijacked | refused |
| `test_ai_response_send_refuses_when_thread_headers_edited` | `In-Reply-To` / `references_header` hijacked | refused |
| `test_ai_response_send_refuses_when_outbox_id_replaced` | replace reply row's content | refused |
| `test_ai_response_send_refuses_duplicate_send` | second call to `send-response` | refused (DB constraint) |
| `test_ai_response_send_refuses_when_paused_after_approval` | Pause All active | refused |

### 7.3 Tooling

The tests monkey-patch `sellbird.integrations.smtp_mail.aiosmtplib.send`
to a recording stub that asserts `len(sent) == 0` after every refusal,
exactly mirroring the pattern in `tests/test_smtp_header_injection.py`.
No real SMTP/IMAP traffic is generated.

The `autouse` `forbid_unmocked_smtp` fixture asserts no test path can
accidentally fall through to the live SMTP server. Pre-existing tests
inside `tests/test_email_test_mode.py` use `_StubBrain` (no real Claude
or Codex call) and a `stage_inbox_reply` monkey-patch.

## 8. Verified totals

- `tests/test_email_test_mode.py`: **39/39 PASS** (21 pre-existing +
  18 new adversarial tests).
- Focused e2e regression (`test_pilot`, `test_reviewed_sending`,
  `test_email_test_mode`, `test_zoho_mail`,
  `test_smtp_header_injection`, `test_hand_sent_guard`,
  `test_sending_mode`, `test_security_defaults`):
  **148/148 PASS**.
- Ruff on `sellbird/email_test_mode.py` and `tests/test_email_test_mode.py`:
  BLE001 = 0, F821 = 0. New rule categories introduced: 0
  (`I001 / F401 / F841 / RUF059` were already present in the file).
- No production data modified.
- No real SMTP/IMAP traffic.
- No paid AI call made.
- No Telegram code touched.

## 9. Files modified

| File | What changed |
|---|---|
| `sellbird/email_test_mode.py` | schema migration; `_canon`, `_canonical_fingerprint`, `_fingerprint_outbound`, `_fingerprint_reply`, `_verify_fingerprint_value`, `_audit_fingerprint_event`, `_session_row_safe`; `_canon`-normalized fingerprint lock on `approve`; pre-SMTP re-check on `send`; pre-SMTP re-check on `send_response`; rollback path that resets `status='pending_review'`, clears `outbound_wire_sha256`, deletes the `email_test_attempts` row, restores `attempts=0`, and writes an `outbox_fingerprint_reverted` action. |
| `sellbird/email_test_cli.py` | new `preview-outbound {first|reply}` and `approve-outbound {first}` sub-commands; explicit side argument for symmetry; alias-free `approve` reused for the `first` side, no redundant alias for `reply` (redirect to `ai-respond` printed). |
| `tests/test_email_test_mode.py` | 18 new adversarial-mutation tests covering both sides and the resilience path. |
| `docs/EMAIL_PILOT_RUNBOOK.md` | Step 4 mentions `fingerprint_sha256` in the expected JSON. New Step 4b explains the explicit fingerprint inspection. Step 5 checklist adds the fingerprint-match check. Step 6 documents the pre-SMTP refuse-and-rollback path. AI-Respond section adds Step 5b for the reply side and documents the reply fingerprint check inside Step 6. |
| `docs/EMAIL_COMMUNICATION_FINAL_REPORT.md` | Addendum dated 2026-11-19 summarising the integrity work and the verified totals. |
| `docs/FINAL_PRODUCTION_READINESS_REPORT.md` | Updated evidence-preserved section. |

## 10. Operator-facing checklist additions

The operator adds two steps to the existing pilot runbook:

1. After `approve`, read the `fingerprint_sha256` value from the JSON
   result. **Copy it into the chat transcript** (it is not classified
   data; it is a hash that proves binding).
2. Before `send`, run `preview-outbound <id> first` and confirm
   `wire_fingerprint_sha256` equals the value copy-pasted in step 1.
   The same applies to the reply side.

If either check fails, **stop and re-approve from scratch**, then
continue.

## 11. Out of scope

- Production-pipeline approval integrity (the OP-SEND path in
  `sellbird/agents/sender.py`). The same pattern is documented in the
  Czech-outreach sender (`tests/test_sales_workflow_e2e.py`,
  `tests/test_pilot.py`) for the production pipeline; this mission
  applies it to the isolated email-test path, not the production
  Outbox-as-source-of-truth flow.
- CC/BCC fields: empty in the test path, captured in the canonical
  payload for forward compatibility with a future second-provider mode.
- Telegram integration: not touched (mission rule).
- `.env`, `sellbird.yaml`, `sellbird.local.yaml`,
  `docs/SOURCE_OF_TRUTH.md`: not touched (mission rule).

---
*Locally verified. Real-world execution is gated by the existing
two-confirmation strings and remains under operator control.*
