# Isolated one-message email test

`sellbird email-test` prepares a single internal message in a private temporary
SQLite database. It does not run acquisition, use the workspace database,
enable the normal email channel, edit configuration, or start a scheduler.
The test contact and Outbox item exist only in that isolated database.

The sole recipient is read from the private file
`~/.config/sellbird-email-test/recipient`. It must contain exactly one address
and be accessible only to the current user. There is no recipient option in the
CLI or dashboard. The session binds the allowlisted address; later commands
refuse a changed allowlist or Outbox recipient. Do not use a prospect address.

Example using fictional test data:

```sh
mkdir -p -m 700 ~/.config/sellbird-email-test
printf '%s\n' 'operator@example.test' > ~/.config/sellbird-email-test/recipient
chmod 600 ~/.config/sellbird-email-test/recipient
sellbird email-test prepare
sellbird email-test preview --session-id SESSION_ID
sellbird email-test approve --session-id SESSION_ID \
  --confirm "APPROVE EMAIL TEST SESSION_ID"
sellbird email-test send --session-id SESSION_ID \
  --confirm "SEND EMAIL TEST ONCE SESSION_ID"
```

`prepare` and `preview` do not contact a mail server. `approve` is a separate
manual action. `send` requires the exact session-specific confirmation and an
approved Outbox item; it records an attempt before SMTP and never retries.
It uses the configured Zoho Europe SMTP transport and refuses any message that
does not match the reviewed sender, recipient, subject, body, and wire digest.
Pause All is checked read-only immediately before sending.

After a successful send, manually reply from the approved test mailbox. Then:

```sh
sellbird email-test reply --session-id SESSION_ID
sellbird email-test status --session-id SESSION_ID
```

Reply polling searches IMAP read-only for the exact sender and original
`Message-ID`; it does not mark other mail as read. Classification is
deterministic and automatic replies are disabled. Ambiguous replies are kept
for human review. The isolated session can be inspected after a process
restart with `status`; remove its single session directory from the system
temporary folder after the test is no longer needed.

AI classification is not invoked by this workflow. Any later AI operation
requires separate explicit authorization. The standard outreach legal and
send gates remain unchanged and continue to govern production campaigns.
