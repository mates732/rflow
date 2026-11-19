# R FLOW — production pilot checklist

## Current decision

**Do not deploy or activate the pilot yet.** The local image and health path
have been exercised with fictional configuration and disposable SQLite. This
does not validate a live database, mailbox, Telegram bot, DNS, backup target, or
host. No production data was read or changed, and no message was sent.

## Approval gates

- [ ] Approve the exact DigitalOcean region, instance size, backup/monitoring
  options, and current total price before creating any paid resource.
- [ ] Confirm the host is new and dedicated to R FLOW. Do not attach it to or
  modify GSM2SIP infrastructure.
- [ ] Separately authorize read-only Supabase schema/history inspection.
- [ ] Review the production schema mapping, preservation counts, import plan,
  backup, restore rehearsal, and rollback plan.
- [ ] Give separate, explicit approval before any production Supabase write or
  migration.
- [ ] Confirm the single operator, handoff process, and response channel.
- [ ] Approve any live mailbox or Telegram verification before connecting it.
- [ ] Ruff static analysis findings: 110 remaining (down from 1 887); all
  BLE001 blind-except fixes across 9 files have been implemented; release
  requires either zero critical Ruff findings or documented exception justifications.

## Host and network

- [ ] Provision the approved dedicated Linux host only after the price gate.
- [ ] Restrict SSH to the operator's verified source address. Keep the existing
  SSH session open while applying firewall rules and verify a second session.
- [ ] Permit inbound TCP 80/443 for ACME and HTTPS; deny other inbound traffic.
  Keep 5555, 5432, and Caddy's admin port 2019 private.
- [ ] Apply equivalent DigitalOcean cloud-firewall rules.
- [ ] Point the approved DNS records to the new host and verify resolution
  before starting Caddy.
- [ ] Install Docker Engine/Compose, PostgreSQL client tools, Restic, and
  systemd on the target host; validate the systemd units there.
- [ ] Install the checkout, units, and private configuration following
  [the dedicated-host runbook](./rflow-droplet-deployment.md).

## Data, backup, and recovery

- [ ] Complete the read-only Supabase inventory in
  [external integration verification](./EXTERNAL_INTEGRATION_VERIFICATION.md).
- [ ] Reconcile exact counts and identifiers for companies, contacts, prior
  outreach, messages, suppressions, and their relationships.
- [ ] Verify runtime and authorization roles are least-privilege and use
  verified TLS. Do not use owner or `postgres` credentials at runtime.
- [ ] Prepare an additive, production-specific migration/import. The local v30
  through v32 compiler is a rehearsal tool, not a Supabase migration.
- [ ] Make and verify a backup using the approved provider/database mechanism.
- [ ] Restore that backup into a separate empty database and verify counts,
  constraints, suppression, grants, and read-only startup.
- [ ] Initialize encrypted off-host Restic storage, run `restic check`, and
  restore into a separate database before relying on scheduled backups.
- [ ] Keep the original data untouched until the operator explicitly approves
  a production migration and its rollback window.

## Application and communication controls

- [ ] Review the effective configuration on the target host; the shipped
  dashboard config must remain private and the database URL must use
  `sslmode=verify-full`.
- [ ] Keep global sending paused and email disabled during deployment.
- [ ] Require individual human approval for each outgoing email. Do not enable
  autonomous replies, campaigns, or follow-ups as part of this pilot.
- [ ] Verify Pause All, the Outbox send pause, suppression, stop-on-reply,
  operator takeover, and ambiguous-send reconciliation against a fake
  provider before any live mailbox is connected.
- [ ] Connect one approved mailbox only after authorization. Use a mailbox
  owned for verification; do not test against a prospect.
- [ ] Verify IMAP sync, thread identity, and one operator-reviewed Outbox
  message only after separately approving the exact test and recipient.
- [ ] Configure the one-operator Telegram bot through the host's secret
  mechanism. Send one content-free test alert only after approval.
- [ ] Confirm the dashboard health endpoint and HTTPS from an authorized
  client. Never publish its token-bearing unlock link.

## Go/no-go

Do not begin outreach until every applicable box above is complete, the
operator has reviewed the live pause and approval controls, and the final
acceptance report has been updated with evidence. Stop immediately for any
history mismatch, failed restore, unexpected permission, unverified recipient,
lost handoff, or uncertain send outcome.
