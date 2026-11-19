# R FLOW on a dedicated DigitalOcean host

This is a deployment procedure, not authorization to create a paid resource,
connect to production Supabase, migrate data, or send email. No droplet,
database migration, or external provider connection has been created or tested
by this change. R FLOW remains **NOT READY FOR PRODUCTION DEPLOYMENT** until the
gates below are completed and independently approved.

## What the deployment files do

- `docker-compose.production.yml` runs only the dashboard and Caddy with Linux
  host networking. The dashboard keeps its enforced `127.0.0.1:5555` bind;
  Caddy proxies to that loopback listener and is the only service listening
  publicly, on ports 80/443.
- Caddy obtains and renews HTTPS certificates after the domain points to the
  host. Do not publish dashboard port 5555 or Caddy's admin port 2019.
- After matching the configured public TLS site, Caddy rewrites only the
  upstream `Host` and `Origin` to the loopback origin required by the
  dashboard's host/provenance checks. It must preserve `Sec-Fetch-Site`;
  cross-site browser requests remain refused by the application.
- The app runs as UID/GID 1000, with a read-only root filesystem, dropped
  Linux capabilities, bounded memory/PIDs, and Docker log rotation.
  Host networking is required to preserve the app's loopback-only bind while
  allowing Caddy to reach it; do not change the app bind to `0.0.0.0`.
  Persistent volumes hold SQLite dashboard-token state and the
  Claude CLI login; PostgreSQL holds application data.
- The app reads credentials from the Docker secret
  `/run/secrets/sellbird-env`; it does not load the checkout's `.env`.
- `deploy/systemd/rflow-compose.service` starts the Compose project after
  Docker/network startup. Containers use `unless-stopped`.
- `deploy/systemd/sellbird-daily.service` is a legacy scheduler unit and is
  not part of this deployment. Do not install or enable it; the supported
  runtime is the operator-started dashboard with on-demand work.
- `deploy/systemd/rflow-backup.timer` schedules an encrypted Restic upload of
  a custom-format `pg_dump`; `ops/postgres/backup-offsite.sh` removes its local
  staging dump only after the upload and retention step succeed.

The Postgres database is external; Compose intentionally does not create one.
The deployment must use a reviewed R FLOW database and its separate
`sellbird_app` and `rflow_authorizer` credentials. The current v31 rehearsal
compiler is not a production Supabase migration. See
[PostgreSQL production preparation](./postgres-production.md).

## Required approvals and external gates

Before any purchase, get explicit approval for the selected DigitalOcean
region, droplet size, backups/monitoring, and their current price. Before
production DB access, separately approve read-only schema/data validation and
then any migration. No production migration is included here.

Do not proceed until all of these are true:

1. The target database schema has been mapped read-only and an additive
   production-specific migration/import has been reviewed and rehearsed on a
   separate database. Validate legacy counts, IDs, suppression data, and
   anti-repeat behavior.
2. The database owner has provisioned `sellbird_app` and
   `rflow_authorizer` with the reviewed grants. The authorizer URL must target
   the same database, use TLS `verify-full`, and not be exposed in logs.
3. R FLOW passes its isolated PostgreSQL, restore, RLS, and send-gate tests
   against the exact release image.
4. The operator has confirmed the official Claude CLI authentication flow
   works noninteractively after one interactive sign-in, and has approved the
   provider cost/usage policy. This deployment does not call the paid API.
5. A single-operator Telegram bot/chat has been created and verified by the
   operator. Notifications are content-free. There is no Telegram approval
   callback or email-send action.
6. Email sending remains paused, every outgoing message requires manual
   approval, and no campaign/follow-up automation is enabled. These flags
   must be verified in the database and application after startup.
7. An encrypted off-host Restic repository exists, a protected password file
   is installed, and a restore rehearsal to a separate empty database succeeds.

## Host and firewall preparation

Use a new, dedicated Ubuntu host; do not attach it to the GSM2SIP network or
reuse its host, data, firewall, or credentials. Install a supported Docker
Engine/Compose plugin, Git, `restic`, PostgreSQL client tools (`pg_dump`,
`pg_restore`), and systemd. The service assumes the checkout is installed at
`/opt/rflow/app` and units are installed under `/etc/systemd/system`.

Before enabling UFW on a remote machine, confirm the SSH source address and
keep the current SSH session open. On the new host, allow SSH only from the
operator's fixed IP, allow inbound TCP 80/443 for ACME and HTTPS, deny other
inbound traffic, and keep outbound DNS/HTTPS and database TLS connectivity
available. Do not open 5555, 5432, or 2019 publicly. Confirm the DNS A/AAAA
records resolve to this host before starting Caddy.

On the new host, after replacing `OPERATOR_IP` with the verified fixed source
address, the intended UFW policy is:

```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow from OPERATOR_IP to any port 22 proto tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw allow 443/udp
sudo ufw enable
sudo ufw status verbose
```

Keep the current SSH session open while applying the policy and verify a
second SSH connection before closing it. Apply equivalent inbound rules in
the DigitalOcean cloud firewall; do not rely on only one firewall layer.

## Private configuration and secrets

Create these files on the host using a trusted secret manager or an interactive
root-owned editor; do not put their contents in Git, chat, shell history,
Compose YAML, or logs:

- `/etc/rflow/deploy.env` — non-secret `RFLOW_DOMAIN`, plus
  `RFLOW_CONFIG_FILE=/etc/rflow/sellbird.yaml` and
  `RFLOW_SECRETS_DIR=/etc/rflow/secrets`.
- `/etc/rflow/sellbird.yaml` — operator-reviewed application configuration;
  preserve manual approval and sending-disabled defaults.
- `/etc/rflow/secrets/sellbird.env` — `SELLBIRD_DATABASE_URL`,
  `SELLBIRD_AUTHORIZER_DATABASE_URL`, `TELEGRAM_BOT_TOKEN`, and
  `TELEGRAM_CHAT_ID`. Add mail provider credentials only after their separate
  approval. Both database URLs must use TLS `verify-full`.

Make `/etc/rflow` root-owned and mode 0710 with group `rflowbackup`, so that
the backup service can traverse only its dedicated backup subdirectory.
Keep `/etc/rflow/secrets` root-owned mode 0700 and application
configuration/secrets root-owned mode 0600. The Docker secret is read-only
inside the container. `deploy.env` is used only for Compose interpolation and
must contain no credentials.

The named `claude-auth` volume contains an interactive Claude CLI credential
and is sensitive. Restrict host access to root, do not export it in diagnostic
bundles, and include its recovery/re-authentication procedure in the operator
runbook. Do not share that volume with another application.

## Install and start (only after approvals)

The commands below are for the approved new host; they have not been run here:

```bash
sudo install -d -o root -g root -m 0750 /opt/rflow
sudo useradd --system --home-dir /nonexistent --shell /usr/sbin/nologin rflowbackup
sudo install -d -o root -g rflowbackup -m 0710 /etc/rflow
sudo install -d -o root -g root -m 0700 /etc/rflow/secrets
sudo install -d -o root -g rflowbackup -m 0750 /etc/rflow/backup
sudo install -d -o rflowbackup -g rflowbackup -m 0700 /var/backups/rflow
sudo install -d -o rflowbackup -g rflowbackup -m 0700 /var/lib/rflow/restic-password
sudo install -d -o root -g root -m 0755 /usr/local/lib/rflow
sudo install -m 0644 ops/postgres/backup.sh /usr/local/lib/rflow/
sudo install -m 0644 ops/postgres/backup-offsite.sh /usr/local/lib/rflow/
sudo chown -R root:root /opt/rflow
sudo chmod 0600 /etc/rflow/deploy.env /etc/rflow/sellbird.yaml
sudo chmod 0600 /etc/rflow/secrets/sellbird.env
sudo install -m 0644 deploy/systemd/rflow-compose.service /etc/systemd/system/
sudo install -m 0644 deploy/systemd/rflow-backup.service /etc/systemd/system/
sudo install -m 0644 deploy/systemd/rflow-backup.timer /etc/systemd/system/
sudo install -m 0644 deploy/systemd/rflow-restic-init.service /etc/systemd/system/
sudo docker compose --env-file /etc/rflow/deploy.env \
  -f /opt/rflow/app/docker-compose.production.yml build
sudo systemctl daemon-reload
sudo systemctl enable --now rflow-compose.service
```

Set the systemd backup environment file at `/etc/rflow/backup.env` (mode
0600, root-owned) with `PGSERVICE`, `PGSERVICEFILE`, `PGPASSFILE`,
`BACKUP_DIR=/var/backups/rflow`, `RESTIC_REPOSITORY`, and
`RESTIC_PASSWORD_FILE`, plus the object-storage credentials required by the
chosen Restic backend. Keep the libpq service definition and the application
credentials separate. Make the password file and `.pgpass` readable only by
`rflowbackup` (mode 0400 and 0600 respectively); put the libpq service file at
`/etc/rflow/backup/pg_service.conf` with mode 0640 and group `rflowbackup`.
`backup.env` remains root owned and mode 0600. Initialize the repository once
with the dedicated one-shot systemd unit and verify its remote endpoint and
encryption before enabling the timer:

```bash
sudo systemctl start rflow-restic-init.service
sudo systemctl enable --now rflow-backup.timer
sudo systemctl status rflow-compose.service rflow-backup.timer
sudo docker compose --env-file /etc/rflow/deploy.env \
  -f /opt/rflow/app/docker-compose.production.yml ps
sudo journalctl -u rflow-compose.service --since today --no-pager
```

Use `sudo systemctl start rflow-backup.service` for an operator-supervised
first backup. Inspect only the exit status, backup timestamp, and checksum;
never print the environment file or database URL. `restic check` and a restore
to a separate empty database are mandatory before relying on the backup.

Complete Claude authentication in the named volume using the CLI's supported
interactive `claude login` flow; do not copy the host operator's `~/.claude`
directory into the server. Recreate/restart the dashboard and confirm the
health state and HTTPS access. Production startup suppresses the unlock link
from container output. In a private SSH terminal, retrieve it explicitly with:

```bash
sudo docker compose --env-file /etc/rflow/deploy.env \
  -f /opt/rflow/app/docker-compose.production.yml \
  exec sellbird python -m sellbird.cli dashboard --url
```

Use the token fragment from that private output with `https://RFLOW_DOMAIN/`.
Never put the link/token in service logs, tickets, or chat.

## Operations, pause, and recovery

- Caddy is the only public application ingress. Keep DNS, host firewall,
  certificate issuance, Compose health, database TLS, and the dashboard's
  token authentication under observation.
- Telegram sends only fixed event text plus an opaque internal reference.
  Delivery failures are logged without message content or the bot token.
  Alerts cover a pending review, a human handoff, and ambiguous SMTP delivery.
- Telegram cannot approve, edit, or send email. No automated replies,
  campaigns, or follow-ups are started by this deployment.
- To stop the service, use `sudo systemctl stop rflow-compose.service`; this
  does not remove named volumes. Preserve the PostgreSQL data and audit trail.
- For an incident, apply Pause All and the sending pause in the application,
  verify them, stop the service, and retain logs/DB state for diagnosis.
- Restore only into a new empty isolated database first. Check schema/version,
  row counts, foreign keys, suppression, roles/grants, and a read-only app
  login. Never use `pg_restore --clean` against the source database.

## Future Telegram approval architecture

Telegram approval is not implemented. A later approval flow must use a
one-time, short-lived, operator-bound signed action; display the exact
recipient, subject, and body; bind approval to their content hash; and rerun
Pause All, suppression, authorization, anti-repeat, identity, and duplicate
send checks atomically immediately before SMTP. Any edit or expired/ambiguous
delivery must invalidate/block the action and require dashboard reconciliation.
