# R FLOW — Email Pilot Runbook

**Date:** 2026-11-19
**Mission:** Real Email Communication Finalization — PHASE H
**Audience:** Operator running the first controlled real-mailbox test.

This runbook is gated on **explicit operator approval** at every step that
crosses the operator's mailbox. It assumes the existing `./venv` is
active and the workspace DB is intact.

It does **not** create, replace, or rotate any credentials.
It does **not** touch `.env`, `sellbird.yaml` or `sellbird.local.yaml`.
It does **not** issue any command against a production-grade secret store.

---

## 1. Prerequisites

Before running the test the operator must confirm:

1. `.env` already has `SMTP_HOST=smtppro.zoho.eu`,
   `SMTP_PORT=465`, `IMAP_HOST=imappro.zoho.eu`, `IMAP_PORT=993`, and
   paired credentials.
   *(Do not echo to stdout. Verified independently.)*
2. The recipient allowlist file exists at
   `~/.config/sellbird-email-test/recipient`,
   has `mode=0o600`, contains **exactly one** email address.
3. The workspace scheduler is **off**:
   ```
   jq '.daily_workflow.enabled' sellbird.yaml
   # ⇒ false
   ```
   If not, the test will refuse with `EmailTestError("Disable the scheduler before preparing the email test")`.
4. `channels.email.provider` is `smtp` and `channels.email.require_approval` is `true`.
5. **No real outreach or campaign is running.** `selling_paused` should
   be empty / unset. The verifier checks this at send time.
6. The receiving address (allowlisted) is **the operator's own
   secondary mailbox** — for example the operator's personal Gmail.
   **Do not** route this test to a prospect, customer, or shared mailbox.

Stop the runbook now and inspect if any of these are not true.

---

## 2. The fixed test message

The wire payload is **fixed** and cannot be modified through this command.
It is hard-coded in `sellbird/email_test_mode.py`:

```
Subject:  "TEST R FLOW – ověření e-mailového spojení"
To:       <allowlisted recipient>
From:     <persona.email from sellbird.yaml>
Body:
  Dobrý den,

  toto je jednorázový technický test R FLOW — nejde o obchodní nabídku
  ani oslovení.

  Pokud zpráva dorazila, odpovězte prosím „R FLOW odpověď“, abychom
  ověřili příjem odpovědi přes IMAP.

  Zpráva není součástí kampaně a neaktivuje automatické odesílání.
```

The recipient and sender are bound to the session at prepare time.
No CLI flag changes either value.

---

## 3. PHASE H — Step-by-step runbook

### Step 1 — Inspect the prepared message (no send)

```
cd /Users/matyasvojan/sellbird
source .venv/bin/activate
sellbird email-test prepare
```

Expected:

- A JSON record printed to stdout.
- Fields include `to`, `from`, `subject`, `body`, `message_id`,
  `message_sha256`, `outbox_id`, `database_isolated=true`, and
  `synthetic_contact_only=true`.
- A line suggesting the next command:
  `sellbird email-test approve <session_id>`
- **A real SMTP connection is NOT opened.**

Save the value of **`session_id`** (32 hex chars) and
**`message_id`** (`<sellbird.<64hex>@recepce.tech>`-style).

### Step 2 — Verify recipient binding (no send)

Re-run the same prepare? No — that creates a new session. Instead,
read back what was staged:

```
sellbird email-test preview <session_id>
```

Expected: identical JSON to Step 1. If the runtime reports a different
SHA-256 or recipient, STOP and report the discrepancy.

### Step 3 — Operator decision

**Read aloud (or paste into chat) the four fields:**

- **Recipient:** `<allowlisted address>`
- **Sender:** `<persona.email from sellbird.yaml>`
- **Subject:** `TEST R FLOW – ověření e-mailového spojení`
- **Body:** (the canonical Czech text in §2 above)

Confirm with the operator that all four are correct.

If anything else was promised in chat ("just a smoke test", "to the
test@example.com account", etc.) and the four fields above don't match,
**stop** — this runbook cannot proceed.

### Step 4 — Approve (no send, but commits the approval)

The operator must type back the EXACT confirmation string printed by
`prepare`. Copy-paste, do not retype.

```
sellbird email-test approve <session_id> \
    --confirm "APPROVE EMAIL TEST <session_id>"
```

Expected: JSON includes `{"status":"approved", "outbox_id":"<id>",
"fingerprint_sha256":"<64hex>"}`. The fingerprint is a SHA-256 over the
canonical wire payload (sender, recipient, cc/bcc, subject, body,
Message-ID, In-Reply-To, References, outbox_id, session_id). It is
locked in the same atomic transaction that flips the row from
`pending_review` to `approved`.

> **Approval integrity.** From this point on, the operator-approved
> content is bound to that fingerprint. Any edit to the Outbox row
> (body, subject, recipient, message_id, etc.) before send will fail
> the integrity check at send-time, refuse the SMTP DATA, and roll
> the row back to `pending_review` so the operator MUST re-preview and
> re-approve after reviewing the change. See
> `docs/EMAIL_APPROVAL_INTEGRITY_REPORT.md` for the full threat model
> and `docs/EMAIL_APPROVAL_INTEGRITY_REPORT.md` §6 for the audit trail.

### Step 4b — Optional fingerprint inspection

For full audit clarity, the operator (or an auditor reviewing the run)
can inspect the locked wire fingerprint explicitly:

```
sellbird email-test preview-outbound <session_id> first
```

Returns the canonical wire form fields and two SHAs:

- `wire_fingerprint_sha256` — the current canonical hash.
- `approved_fingerprint_sha256` — what was locked at approval.

If they differ, the row has been edited (and send will refuse). The
operator must re-preview the pending message and approve again.

### Step 5 — Pre-send safety verification

Before triggering the SMTP send, the operator should confirm:

- ✅ The workspace dashboard `Today` tab is in `pause_all` or alt-mode
  that won't auto-send any other message.
- ✅ `sellbird sending status` returns "active" or "paused" — both
  are safe. (The verifier will refuse if `pause_all` is `1`.)
- ✅ Out-of-band: in a SECOND terminal, you can `tails -f
  data/sellbird.log` and watch for the actual SMTP send.
- ✅ `sellbird email-test preview-outbound <session_id> first`
  returns `wire_fingerprint_sha256 == approved_fingerprint_sha256`.
  If it does not, **stop** and re-run Step 4 with a fresh preview.

### Step 6 — Send (one real outbound email)

The operator types back the EXACT confirmation:

```
sellbird email-test send <session_id> \
    --confirm "SEND EMAIL TEST ONCE <session_id>"
```

Just before the SMTP `DATA` payload is opened, the runtime re-reads
the Outbox row from the database (still inside the same atomic claim
that flipped the row from `approved` to `sending`), recomputes the
canonical fingerprint, and refuses the send if it does not match the
locked fingerprint from Step 4. The atomic claim guarantees no
concurrent writer can mutate the row between the re-read and the
`DATA` step.

Expected output (one of four, depending on provider response):

- `status="sent",     smtp_code=250, smtp_attempts=1`  — provider
  accepted `DATA` and the fingerprint matched.
- `status="failed",   smtp_code=4xx/5xx, smtp_attempts=1`  —
  wrong credentials / blocked.
- `status="uncertain"` — connection died after possibly being accepted.
  **Do not retry.** The session is now non-idempotent; a second run will
  report `EmailTestError("already been attempted")`.
- `EmailTestError("Approved fingerprint mismatch on send …")` — the
  Outbox row was edited between Step 4 and Step 6. The provider was
  NOT contacted. Re-run from Step 4b (preview-outbound) and re-approve
  before retrying.

The actual `Message-ID` returned by the provider is recorded. Until the
provider is hit, the test **cannot duplicate**.

### Step 7 — Wait for the message

In a real mailbox the round-trip is usually under 30 seconds. If your
allowlisted address is on a personal Gmail, the message should appear in
the inbox almost immediately; if it bounced, check the recipient's spam
folder and the SMTP response code in Step 6.

### Step 8 — Reply from the operator-controlled mailbox

From the allowlisted mailbox, send a reply:

- **To:** the `From:` address (the Zoho Europe sender).
- **Subject:** keep it as `Re: TEST R FLOW – ověření e-mailového
  spojení` — or start the Subject with the prefix before any dash.
- **Body:** `R FLOW odpověď` (this exact string) on its own, or in
  a quoted reply.

The reply's `In-Reply-To` header will be set automatically by a
compliant MUA. The verifier uses both `In-Reply-To` AND the
`References` chain — Outlook MUA sets only `References` on
auto-replies, which is supported.

### Step 9 — IMAP sync once (manual)

```
sellbird email-test check-reply <session_id>
```

Expected outcomes:

- `status="waiting_for_reply"` — IMAP did not see the reply yet.
  Try again in ~30 s. Maximum two re-attempts; the verifier does not
  re-claim pending replies automatically.
- `status="reply_processed", intent="unknown"|"positive"|"negative"|...`,
  `followups_stopped=true`, `ai_used=false`,
  `handoff_persisted=true`, `duplicate=false`
  — full success.

If `status="waiting_for_reply"` persists after two minutes:

1. Check the allowlisted mailbox spam folder.
2. Confirm the reply was actually sent with `In-Reply-To` set to the
   test message's `Message-ID`.
3. Re-run with a longer-aware MUA if needed.

### Step 10 — Confirm persisted state

```
sellbird email-test status <session_id>
```

Expected fields:

- `status="reply_processed"`
- `outbox_status="sent"`
- `attempts=1`
- `reply_processed=true`
- `intent=<one of the determinable intents>`
- `handoff_persisted=true`
- `database="<tempdir>/sellbird-email-test/<session_id>/state.sqlite3"`
- `database_isolated=true`

Nothing in the workspace DB has been modified. OK to remove the session
file (`rm -rf <tempdir>/sellbird-email-test/<session_id>`) afterwards.

---

## AI-Respond and Send-Response (PHASE H extension, 2026-11-19)

Two new sub-commands are available when the operator wants the *real*
configured AI model to classify the inbound reply and stage a
Czech-language reply in pending_review, then send it once approved.
These calls **do consume operator Claude/Codex quota**; they are gated
behind explicit confirmation strings the operator must paste back.

### Step 5 — Classify and generate a Czech reply (real AI call)

```
sellbird email-test ai-respond <session_id>
```

Expected stderr (the operator MUST read this before authorising):

```
  About to invoke the configured AI brain (claude/sonnet) on this reply.
  Estimated cost: $0.00xxx USD (estimate only; actual depends on prompt + output size).
  Provider=claude  Model=sonnet

  To authorize, type the EXACT one-shot confirmation string:
    sellbird email-test ai-respond <session_id> \
        --confirm "RUN REAL AI ON REPLY <session_id>"
```

Then type back the exact confirmation string:

```
sellbird email-test ai-respond <session_id> \
    --confirm "RUN REAL AI ON REPLY <session_id>"
```

The CLI loads the configured Brain (Claude if `brain.provider=claude`,
Codex if `brain.provider=codex`), classifies the inbound reply,
and (when the intent is eligible for an automated reply AND approved
knowledge matches) stages a `kind='reply'` Outbox item with
`status='pending_review'`. The reply does **not** auto-send.

The previous test invariants are honoured: the `auto_reply_enabled`
control remains `false` during the synthesize, so the AI does not bypass
the outbox ladder; the operator stays in the seat of approval.

At staging time the runtime also computes and locks a SHA-256
`ai_response_wire_sha256` over the canonical reply row (subject,
body, to_email, message_id, in_reply_to, references_header, plus
outbox_id and session_id). This fingerprint is independent of the
initial outbound fingerprint and is the only thing that authorises
the eventual `send-response`.

### Step 5b — Optional fingerprint inspection (reply side)

```
sellbird email-test preview-outbound <session_id> reply
```

Returns the canonical wire fields plus two SHAs:

- `wire_fingerprint_sha256` — the current canonical hash.
- `approved_fingerprint_sha256` — what was locked at AI staging.

If they differ, the Outbox row was edited after `ai-respond`. Re-run
`ai-respond` (which restages the row and re-locks the fingerprint)
before retrying.

### Step 6 — Send the staged AI reply (real SMTP call, **one-shot**)

```
sellbird email-test send-response <session_id> \
    --confirm "SEND AI RESPONSE ONCE <session_id>"
```

Before any SMTP `DATA` is opened, the runtime re-reads the Outbox
row from the database (inside the same `BEGIN IMMEDIATE` claim that
flips `ai_response_attempts` from 0 to 1), recomputes the canonical
reply fingerprint, and refuses to send if it does not match the
fingerprint locked at staging time. The original outbound
approval cannot authorise the reply — the reply side carries its own
independent fingerprint.

Returns a JSON record with `status`, `message_id`, `smtp_code`,
`smtp_attempts`, and `delivery_confirmed: false` (true delivery requires
an out-of-band IMAP check by the operator — the SMTP `250 OK` is the
best falsifiable signal we can record without that check).

A second call against the same session is refused as `already been attempted`,
because `ai_response_attempts` is incremented under `BEGIN IMMEDIATE`
(BEGIN; CHANGES; COMMIT) against the rowcount constraint.

### AI-extension safety

| Boundary | Verdict |
|---|---|
| Recipient override `--to` on `ai-respond` / `send-response` | refused (no such flag exists). |
| Pause All active during `ai-respond` or `send-response` | refused before any AI/SMTP call. |
| Workspace scheduler active during `send-response` | refused (same `daily_workflow.enabled=False` check as the outbound path). |
| Wrong confirmation string | refused with the exact required string printed. |
| Empty brain (mock / None) | refused with `Empty brain: …` — no AI call ever fires. |
| Already-attempted session | refused (DB constraint `CHECK (ai_response_attempts BETWEEN 0 AND 1)` + rowcount check). |
| Cost estimate when no budget is configured | shown as `$unknown USD` — never used to gate the call. |
| Outbox row edited between `ai-respond` and `send-response` | refused by the reply fingerprint check just before SMTP `DATA`. Rollback logic deletes the `email_test_attempts` row, clears the fingerprint, and resets `attempts=0` so a fresh `ai-respond` + `send-response` cycle works. |
| Same fingerprint used to authorise the initial outbound and the AI reply | refused — different SHA inputs (no In-Reply-To/References on outbound; reply has both), different schema columns, different row IDs. |

---

## 4. Rollback

If anything goes wrong, do **not** try to fix the test in flight.
The session is the safety boundary.

```
sellbird email-test status <session_id>        # capture what we have
```

If the message was sent and you must revoke it, **send a follow-up
mail from your Zoho mailbox manually** asking the recipient to ignore
the previous test message. Do not attempt to recall email; that is not
how SMTP works.

If the verifier reported `uncertain` or `failed`, do not attempt to
retry. The session is locked.

---

## 5. Recovery of running services

The `email-test` flow does **not** touch:

- the workspace SQLite DB,
- the daily scheduler,
- the dashboard process,
- the actual SMTP mailbox state beyond the messages it sent itself,
- the actual IMAP mailbox state beyond the messages it read itself.

No service restart is required afterwards.

---

## 6. Approvals checklist (record before sending)

Date / time of approval:

| Item | Confirmed by | Notes |
|---|---|---|
| Allowlisted recipient | operator | one secondary address |
| Scheduler is OFF | operator | `jq '.daily_workflow.enabled' sellbird.yaml` |
| Recipient allowlist file mode | operator | `stat -c %a` returns `600` |
| Subject line | operator | canonical Czech template |
| Body line | operator | canonical Czech template |
| Sending account | operator | the Zoho Europe mailbox in `.env` |

If any one of these is "no", STOP. The mission rules require explicit
operator approval for the real test send — this is the only step in the
mission that crosses the operator's mailbox.

---

## 7. Where the safety comes from

The flow will refuse (with `EmailTestError`) in any of these cases:

- Allowlist file is a symlink, missing, or > `0o600` permission.
- Allowlist contains 0 or >1 addresses.
- Allowlist address is not a valid email format.
- `channels.email.provider` is not `smtp`.
- `channels.email.require_approval` is `false`.
- `daily_workflow.enabled` is `true`.
- SMTP/IMAP host or port differs from the hard-coded `smtppro.zoho.eu`
  / `465` / `imappro.zoho.eu` / `993`.
- Sender (persona.email) does not equal SMTP user.
- Outbox `to_email` was modified after approve.
- Production PostgreSQL Pause All (`sending_paused` or
  `operator_center.pause_all="1"`) is set.
- The Outbox item is not `status='approved' AND approved_by='you'`.
- Wire-message SHA-256 differs from the approved digest.
- `--confirm` does not match the exact string `APPROVE EMAIL TEST <id>`
  (or `SEND EMAIL TEST ONCE <id>`).
- A send has already been attempted for this session.
- CC / BCC / `Resent-*` headers are present.
- The Outbox / session database is the workspace database.

Every one of these is unit-tested or covered by an integration test.
Refer to `docs/EMAIL_COMMUNICATION_VERIFICATION.md` for the index.