# Running R Flow with Docker (Linux)

Docker Compose runs the local R Flow dashboard only. It does not start a
Sellbird heartbeat, scheduled acquisition, analysis, follow-ups, or automatic
email sending. On macOS and Windows, use the local Python installation or the
[macOS desktop app](macos-app.md). On a remote Linux host, reach the dashboard
through an SSH tunnel instead of exposing it to the network.

```bash
git clone https://github.com/ethanplusai/sellbird.git
cd sellbird

# Create credentials only if you do not already have a file.
test -e .env || cp .env.example .env

export SELLBIRD_UID=$(id -u) SELLBIRD_GID=$(id -g)
# Sign in to Claude on the host first if you intend to use Claude features.
docker compose build
docker compose run --rm sellbird setup
docker compose up -d
docker compose logs sellbird
```

Open the private dashboard link printed in the logs. The dashboard binds to
loopback on port 5555. If you change the Compose command's port, update the
Dockerfile health-check port as well.

## Data and lifecycle

Compose mounts the checkout at `/app`. Configuration, `.env`, training
output, knowledge files, and `data/` stay in that checkout when containers are
recreated. The running code also comes from the checkout: restart after code
updates and rebuild after dependency or Dockerfile changes. The build context
excludes local data and credentials. Restarting the dashboard does not reset
operator permissions, Pause All, the sending kill switch, Inbox history, or
Outbox state.

Stop the dashboard with `docker compose down`; files remain in the checkout.
R Flow acquisition, Inbox synchronization, analysis, and reply preparation are
started explicitly from the dashboard or by individual CLI operations.
`sellbird run` is a retired no-op compatibility command and must not be used
as a service.

The old `sellbird-daily.service` heartbeat deployment is retired and is not a
supported R Flow process. Do not install or enable it. A dashboard service
should start only `sellbird dashboard`; do not add acquisition or sending to a
container entrypoint, health check, or restart hook.

## Backups

Use the SQLite online backup command while the dashboard is open. It preserves
the current database and refuses to overwrite an existing destination:

```bash
sellbird backup --to /path/to/backups/sellbird-YYYY-MM-DD.db
```

Use a new dated filename for every backup and keep an additional copy
off-host. Before restoring, stop the dashboard, preserve the current database,
restore a verified backup, and run `PRAGMA integrity_check`. Do not run two
installations against independent writable copies of the same workspace.

The local Compose setup above is not a production PostgreSQL deployment. See
the [PostgreSQL production preparation](postgres-production.md) for the
database boundary and current migration blockers. A separate Caddy/HTTPS
DigitalOcean deployment specification is in
[R FLOW dedicated-host deployment](rflow-droplet-deployment.md); the local
Compose commands above do not configure or start that deployment.
