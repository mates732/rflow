# R FLOW — Vercel Deployment Guide

**Status:** NOT READY for Vercel import (architecture mismatch)

---

## ARCHITECTURE REALITY CHECK

R FLOW is a **Python desktop CLI application**, not a Next.js web application. The mission's assumptions about Vercel/Next.js do not match the actual project.

| Assumption in Mission | Actual Project |
|----------------------|----------------|
| Next.js application | Python (FastAPI + uvicorn) CLI app |
| App Router / Pages Router | None — static HTML/CSS/JS dashboard |
| Server Components | None |
| Serverless functions | FastAPI routes running under uvicorn |
| `npm run build` | `python -m pip install -e ".[dev]"` |
| `next.config.js` | `pyproject.toml` |
| Vercel-native deployment | Docker container on Hetzner |

**Conclusion:** Vercel is NOT a suitable host for R FLOW's core application. The dashboard is a local FastAPI app that:
- Opens SQLite databases on the local filesystem
- Spawns Claude Code CLI subprocesses
- Sends SMTP email
- Polls IMAP mailboxes
- Runs on the operator's machine, not in the cloud

## WHAT VERCEL COULD HOST (THEORETICAL)

If the dashboard were to be extracted as a standalone web service, Vercel could host:
- Static HTML/CSS/JS files from `sellbird/web/`
- Serverless API routes (if rewritten as Vercel Functions)

**But this would require:**
1. Rewriting the FastAPI dashboard as Vercel serverless functions
2. Replacing SQLite with a hosted database (Vercel Postgres, Neon, etc.)
3. Replacing local Claude CLI calls with an API-based AI provider
4. Moving email sending to an API-based service (SendGrid, Resend, etc.)
5. Moving IMAP polling to a background worker (not possible on Vercel)

This is a significant rewrite and is NOT recommended for the first external customer.

## RECOMMENDED ARCHITECTURE

| Component | Host | Reason |
|-----------|------|--------|
| R FLOW core application | Hetzner (Docker) | Needs local filesystem, Claude CLI, SMTP, IMAP |
| Dashboard | Hetzner (Docker, port 5555) | Same container as core app |
| Database | Hetzner (PostgreSQL or SQLite) | Local persistence required |
| Background workers | Hetzner (Docker) | IMAP polling, email sending loops |
| Caddy reverse proxy | Hetzner (Docker) | TLS termination, routing to localhost:5555 |
| GitHub repository | GitHub (private) | Source control |
| CI/CD | GitHub Actions | Testing, linting, builds |

Vercel does not fit this architecture. The existing `docker-compose.production.yml` already defines a complete production deployment on Hetzner with Caddy.

## IF YOU STILL WANT VERCEL

If the decision is made to host a lightweight dashboard on Vercel regardless:

1. **Extract the dashboard** into a separate Next.js project
2. **Expose a REST API** from the Hetzner backend
3. **Use Vercel** only for the frontend UI
4. **Authenticate** via API tokens from the backend

This is a future consideration, not part of the first external customer pilot.

## ENVIRONMENT VARIABLES FOR VERCEL (THEORETICAL)

If a Vercel-hosted frontend were built, it would need:

| Variable | Purpose | Value Source |
|----------|---------|--------------|
| `NEXT_PUBLIC_API_URL` | Backend API endpoint | Hetzner backend URL (public) |
| `NEXT_PUBLIC_APP_NAME` | Display name | "R Flow" |

**No secrets** should ever be `NEXT_PUBLIC_` variables.

## BUILD COMMANDS (FOR REFERENCE)

These are the project's actual build commands:

```bash
# Install dependencies
python -m pip install -e ".[dev]"

# Run tests
python -m pytest -q

# Lint (if ruff is installed)
python -m ruff check sellbird/ tests/

# Build Docker image
docker build -t sellbird:rflow-production .

# Start dashboard locally
python -m sellbird.cli dashboard
```

None of these are Vercel-compatible commands (`next build`, `npm install`, etc.).

## VERCEL IMPORT READINESS

| Check | Status |
|-------|--------|
| `next.config.js` or `vercel.json` | NOT PRESENT (Python project) |
| `package.json` | NOT PRESENT |
| `npm install` command | NOT APPLICABLE |
| `next build` command | NOT APPLICABLE |
| Output directory configuration | NOT APPLICABLE |
| Node.js version | NOT APPLICABLE |
| TypeScript configuration | NOT APPLICABLE (Python project) |

**Verdict:** NOT READY for Vercel import. The project is a Python desktop application, not a Next.js web application.

## ALTERNATIVE: GITHUB PAGES

If a static dashboard preview is desired, the HTML/CSS/JS files in `sellbird/web/` could be hosted on GitHub Pages. However, they would be static only — no backend functionality, no email sending, no AI responses.

## RECOMMENDATION

Deploy R FLOW on Hetzner using the existing `docker-compose.production.yml`. Do not attempt to force a Python desktop CLI application into Vercel's serverless model. Vercel is the wrong platform for this application.
