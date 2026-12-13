# Isolated one-message email test

The basic `rflow email-test prepare` command stages a single internal message
in a private temporary SQLite database without running acquisition, enabling
the normal email channel, editing configuration, or starting a scheduler.
The test contact and Outbox item exist only in that isolated database.

The sole recipient is read from the private file
`~/.config/rflow-email-test/recipient`. It must contain exactly one address
and be accessible only to the current user. There is no recipient option in the
CLI or dashboard. The session binds the allowlisted address; later commands
refuse a changed allowlist or Outbox recipient. Do not use a prospect address.

Example using fictional test data:

```sh
mkdir -p -m 700 ~/.config/rflow-email-test
printf '%s\n' 'operator@example.test' > ~/.config/rflow-email-test/recipient
chmod 600 ~/.config/rflow-email-test/recipient
rflow email-test prepare
rflow email-test preview --session-id SESSION_ID
rflow email-test approve --session-id SESSION_ID \
  --confirm "APPROVE EMAIL TEST SESSION_ID"
rflow email-test send --session-id SESSION_ID \
  --confirm "SEND EMAIL TEST ONCE SESSION_ID"
```

`prepare` and `preview` do not contact a mail server. `approve` is a separate
manual action. `send` requires the exact session-specific confirmation and an
approved Outbox item; it records an attempt before SMTP and never retries.
It uses the configured Zoho Europe SMTP transport and refuses any message that
does not match the reviewed sender, recipient, subject, body, and wire digest.
Pause All is checked against the configured workspace database, including
PostgreSQL, before sending or running AI. If the pause state cannot be read,
the operation is refused; a stale local SQLite file is never used as a fallback.
The isolated SQLite session is currently blocked when `RFLOW_ENV=production`;
PostgreSQL pause support does not enable email-test sessions in that mode.

After a successful send, manually reply from the approved test mailbox. Then:

```sh
rflow email-test reply --session-id SESSION_ID
rflow email-test status --session-id SESSION_ID
```

For a first-touch draft already generated in an isolated email-test session,
`rflow email-test prepare-workflow-draft SOURCE_SESSION OUTBOX_ID` creates a
separate test session addressed to the private allowlist. It requires a
pending first-touch draft whose stored recipient matches its prospect, and the
test address must differ from that recipient. The original draft remains
unchanged. Preview, approve and send the new session as above.

This command does not discover companies or run the workflow; it only copies
an existing isolated draft. It supports the plain-text SMTP configuration;
it refuses a configured logo. The normal footer and List-Unsubscribe header
are included. Unlike the fixed technical test, an isolated workflow draft can
be prepared with daily workflow configured, but neither operation starts the
scheduler or sends other Outbox items.

`rflow email-test run-workflow` instead runs discovery, profiling, qualification,
contact collection and drafting for at most one business in an isolated
session. It copies confirmed signals, current approved product knowledge and
automation settings, and holds when no eligible draft is produced. It does not
send by default. To authorize one send to the private test mailbox, use
`rflow email-test run-workflow --send-once`; no production prospect or Outbox
item is sent or changed. The real configured discovery and verification
providers and AI are used, so external requests and charges may occur. AI
budget reservations are recorded in the configured workspace database.
Pause All and the sending pause are checked against that database.

Reply polling searches IMAP read-only for the exact sender and original
`Message-ID`; it does not mark other mail as read. Classification is
deterministic and automatic replies are disabled. Ambiguous replies are kept
for human review. The isolated session can be inspected after a process
restart with `status`; remove its single session directory from the system
temporary folder after the test is no longer needed.

AI reply classification is not invoked by this workflow. Any later AI operation
requires separate explicit authorization. The standard outreach legal and
send gates remain unchanged and continue to govern production campaigns.
