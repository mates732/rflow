# R FLOW — Hybrid Deployment Architecture

**Target:** Vercel (dashboard) + Hetzner (persistent backend)
**Current reality:** R FLOW is a Python desktop CLI app — Vercel is not a suitable host
**Recommended:** Single-container Docker deployment on Hetzner

---

## ARCHITECTURE OVERVIEW

```
┌─────────────────────────────────────────────────────────────┐
│                    OPERATOR (LOCAL MACHINE)                 │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────────────┐ │
│  │ sellbird CLI│  │   Browser   │  │   Claude Code CLI   │ │
│  │   (setup)   │  │  (dashboard)│  │   (signed in)       │ │
│  └──────┬──────┘  └──────┬──────┘  └──────────┬──────────┘ │
│         │                │                     │             │
└─────────┼────────────────┼─────────────────────┼─────────────┘
          │                │                     │
          ▼                ▼                     ▼
┌─────────────────────────────────────────────────────────────┐
│                    HETZNER SERVER (DOCKER)                  │
│  ┌─────────────────────────────────────────────────────────┐│
│  │  Caddy (port 443) ─────────► sellbird (port 5555)      ││
│  │  TLS termination              FastAPI dashboard        ││
│  │                                                    │    ││
│  │  ┌─────────────────┐  ┌─────────────────────┐  │    ││
│  │  │ Dashboard UI    │  │  Background Worker  │  │    ││
│  │  │ (static + API)  │  │  (IMAP polling,     │  │    ││
│  │  │  HTML/CSS/JS    │  │   email sending)    │  │    ││
│  │  └─────────────────┘  └─────────────────────┘  │    ││
│  │                                                    │    ││
│  │  ┌─────────────────────────────────────────────┐  │    ││
│  │  │ SQLite / PostgreSQL (data/sellbird.db)    │  │    ││
│  │  └─────────────────────────────────────────────┘  │    ││
│  └─────────────────────────────────────────────────────────┘│
│                         │                                     │
│                         ▼                                     │
│              ┌──────────────┐  ┌──────────────┐              │
│              │   Zoho SMTP  │  │  Zoho IMAP   │              │
│              │   (port 465) │  │   (port 993) │              │
│              └──────────────┘  └──────────────┘              │
│                         │                                     │
│                         ▼                                     │
│              ┌──────────────┐  ┌──────────────┐              │
│              │ Claude Code  │  │  Telegram    │              │
│              │   CLI        │  │   Bot API    │              │
│              └──────────────┘  └──────────────┘              │
└─────────────────────────────────────────────────────────────┘
```

---

## VERCEL COMPONENT CLASSIFICATION

### Vercel Compatible (if extracted as standalone frontend)

| Component | Classification | Notes |
|-----------|---------------|-------|
| Static HTML/CSS/JS | ✅ Compatible | Can be served as static assets |
| Dashboard UI (visual only) | ✅ Compatible | No backend logic |

### Requires External Backend (cannot run on Vercel)

| Component | Classification | Reason |
|-----------|---------------|--------|
| FastAPI dashboard | ❌ Incompatible | Python server, not serverless |
| SQLite database access | ❌ Incompatible | Local filesystem required |
| Claude Code CLI subprocess | ❌ Incompatible | Long-running process, local auth |
| SMTP email sending | ❌ Incompatible | Outbound SMTP from serverless blocked |
| IMAP polling | ❌ Incompatible | Long-running IMAP connection |
| Background workers | ❌ Incompatible | No cron/background on Vercel |
| File-system persistence | ❌ Incompatible | Ephemeral filesystem |

### Requires Modification

| Component | Classification | Required Change |
|-----------|---------------|-----------------|
| Dashboard → Next.js | Rewrite | Full frontend rewrite |
| API routes → Vercel Functions | Rewrite | Python → JavaScript/TypeScript |
| Auth → NextAuth | Rewrite | New auth system |
| Database → Vercel Postgres | Migration | SQLite → PostgreSQL |

---

## COMMUNICATION BOUNDARY (VERCEL ↔ HETZNER)

If a future architecture splits frontend and backend:

```
Vercel Frontend                    Hetzner Backend
─────────────────                  ─────────────────
Browser HTTPS ─────► API Gateway   HTTPS ─────► FastAPI
                    (Vercel Edge)      (port 5555)
                                         │
                              ┌──────────┴──────────┐
                              │                     │
                         SQLite/Postgres       Claude CLI
                              │                     │
                              ▼                     ▼
                         IMAP/SMTP             Telegram API
```

**API contract (not yet implemented):**
- `GET /api/conversations` — list conversations
- `GET /api/conversations/{id}` — get conversation
- `POST /api/conversations/{id}/reply` — send reply
- `GET /api/outbox` — list pending outbox items
- `POST /api/outbox/{id}/approve` — approve outbox item
- `GET /api/status` — system health

**Authentication:** API token passed in `Authorization: Bearer <token>` header

**CORS:** Configured to allow only the Vercel frontend domain

**Rate limiting:** Per-IP and per-token rate limits on all endpoints

---

## DATABASE ARCHITECTURE

### Current: SQLite (single file)

| Aspect | Detail |
|--------|--------|
| Location | `data/sellbird.db` |
| Access | `aiosqlite` (async) |
| Migrations | `sellbird/state.py` (v1–v33) |
| Backup | Volume snapshot or file copy |
| Isolation | Single-tenant (one DB per customer) |

### Production: PostgreSQL (optional)

The project includes `sellbird/postgres_backend.py` and `sellbird/postgres_schema.py` for PostgreSQL support. Production Docker Compose uses `SELLBIRD_DATABASE_URL` to connect to an external PostgreSQL instance.

**Migration path:** SQLite → PostgreSQL is supported via `postgres_backend.py` but requires explicit operator action.

**Do not migrate** without verified technical requirement and explicit approval.

---

## HETZNER SERVER SPECIFICATION

| Component | Specification |
|-----------|---------------|
| Server type | CX41 (4 vCPU, 8 GB RAM, 80 GB SSD) — unverified pricing |
| OS | Debian 12 or Ubuntu 22.04 LTS |
| Container runtime | Docker Engine + Docker Compose |
| Memory limit | 1 GB per container |
| Network | Outbound SMTP 465/587, IMAP 993, HTTPS 443 |
| Volumes | `dashboard-state`, `claude-auth`, `caddy-data`, `caddy-config` |
| Secrets | `/etc/rflow/secrets/sellbird.env` (Docker secret) |
| Config | `/etc/rflow/sellbird.yaml` (read-only bind mount) |
| Health checks | Dashboard `/healthz` + Caddy health endpoint |
| Restart policy | `unless-stopped` |
| Security | `read_only` rootfs, `cap_drop: ALL`, `no-new-privileges`, `pids_limit: 256` |

---

## DEPLOYMENT SEQUENCE

1. Provision Hetzner server (Debian/Ubuntu + Docker)
2. Build image: `docker build -t sellbird:rflow-production .`
3. Create `/etc/rflow/secrets/sellbird.env` with production keys
4. Create `/etc/rflow/sellbird.yaml` config
5. Set `SELLBIRD_ENV=production`, `RFLOW_DOMAIN`
6. Run `docker-compose -f docker-compose.production.yml up -d`
7. Verify dashboard health check (`/healthz`)
8. Configure AI budget via `CostControlManager.activate_budget()`
9. Set Pause All OFF when ready to send

## ROLLBACK PROCEDURE

1. `docker-compose -f docker-compose.production.yml stop`
2. Restore volume snapshots (if needed)
3. `docker-compose -f docker-compose.production.yml up -d`
4. Verify health check

## BACKUP PLAN

| What | How | Frequency |
|------|-----|-----------|
| Database | `docker cp` volume or `pg_dump` | Daily |
| Config | Copy `/etc/rflow/` | On change |
| Secrets | Copy `/etc/rflow/secrets/` | On change |
| Docker volumes | Volume snapshot | Weekly |

## RESTORE PROCEDURE

1. Provision new Hetzner server
2. Install Docker
3. Restore volumes from snapshots
4. Restore config and secrets
5. Run `docker-compose -f docker-compose.production.yml up -d`
6. Verify health check

---

## WHY VERCEL IS NOT RECOMMENDED

| Concern | Explanation |
|---------|-------------|
| Python desktop app | Not a web framework; no `next build` |
| Local filesystem | SQLite, Claude CLI auth, mailbox access |
| Long-running processes | IMAP polling, email sending loops |
| Outbound SMTP | Serverless environments typically block port 25/465/587 |
| No serverless model | The app is designed for explicit operator starts, not HTTP-triggered functions |
| Docker-first | Existing `docker-compose.production.yml` is the deployment path |

## RECOMMENDATION

Deploy R FLOW on Hetzner using the existing `docker-compose.production.yml`. Do not attempt to force a Python desktop CLI application into Vercel's serverless model. The dashboard can be accessed via the operator's browser through the Caddy reverse proxy on Hetzner.
