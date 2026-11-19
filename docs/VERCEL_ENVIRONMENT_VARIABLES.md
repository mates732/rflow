# R FLOW — Vercel Environment Variables

**Status:** NOT APPLICABLE

R FLOW is a Python desktop CLI application, not a Next.js/web application. It does not use `NEXT_PUBLIC_` variables or any Vercel-specific environment configuration. The application reads configuration from:

1. `.env` (local, gitignored) — operator's secrets
2. `sellbird.yaml` / `sellbird.local.yaml` — product configuration
3. Environment variables — production overrides

If a future Vercel-hosted frontend were built, the following specification would apply:

---

## ENVIRONMENT VARIABLE CLASSIFICATION

### Public Frontend Variables (`NEXT_PUBLIC_*`)

**Never put secrets in these.** They are bundled into the frontend and visible to anyone.

| Variable | Purpose | Required | Environment |
|----------|---------|----------|-------------|
| `NEXT_PUBLIC_API_URL` | Backend API endpoint URL | Yes | Vercel frontend |
| `NEXT_PUBLIC_APP_NAME` | Application display name | No | Vercel frontend |

### Private Server-Only Variables

Used by the backend server. Never exposed to the browser.

| Variable | Purpose | Required | Environment |
|----------|---------|----------|-------------|
| `SELLBIRD_DATABASE_URL` | PostgreSQL connection string | Yes (production) | Hetzner backend |
| `SELLBIRD_ENV` | `production` or `development` | Yes | Hetzner backend |
| `SELLBIRD_AUTHORIZER_DATABASE_URL` | Authorizer DB URL | No | Hetzner backend |
| `TELEGRAM_BOT_TOKEN` | Telegram bot token | Yes | Hetzner backend |
| `TELEGRAM_CHAT_ID` | Operator chat ID | Yes | Hetzner backend |
| `TELEGRAM_ALLOWED_CHAT_IDS` | Authorized chat IDs | Yes | Hetzner backend |
| `SMTP_HOST` | SMTP server hostname | Yes | Hetzner backend |
| `SMTP_PORT` | SMTP server port | Yes | Hetzner backend |
| `SMTP_USERNAME` | SMTP username | Yes | Hetzner backend |
| `SMTP_PASSWORD` | SMTP password | Yes | Hetzner backend |
| `IMAP_HOST` | IMAP server hostname | Yes | Hetzner backend |
| `IMAP_PORT` | IMAP server port | Yes | Hetzner backend |
| `IMAP_USERNAME` | IMAP username | Yes | Hetzner backend |
| `IMAP_PASSWORD` | IMAP password | Yes | Hetzner backend |

### Backend-Only Variables

| Variable | Purpose | Required | Environment |
|----------|---------|----------|-------------|
| `SELLBIRD_HOME` | Application home directory | No | Hetzner backend |
| `RFLOW_CONFIG_FILE` | Path to config file | No | Hetzner backend |
| `RFLOW_SECRETS_DIR` | Path to Docker secrets directory | No | Hetzner backend |
| `RFLOW_DOMAIN` | Public domain for Caddy | Yes | Hetzner backend |

### AI Provider Variables

| Variable | Purpose | Required | Environment |
|----------|---------|----------|-------------|
| `GMAIL_CLIENT_ID` | Gmail OAuth client ID | No | Hetzner backend |
| `GMAIL_CLIENT_SECRET` | Gmail OAuth client secret | No | Hetzner backend |
| `M365_CLIENT_ID` | Microsoft 365 client ID | No | Hetzner backend |
| `M365_TENANT_ID` | Microsoft 365 tenant ID | No | Hetzner backend |
| `INSTANTLY_API_KEY` | Instantly API key | No | Hetzner backend |
| `CLAUDE_API_KEY` | Claude API key (if using API instead of CLI) | No | Hetzner backend |

### Email Variables

| Variable | Purpose | Required | Environment |
|----------|---------|----------|-------------|
| `SMTP_HOST` | SMTP server | Yes | Hetzner backend |
| `SMTP_PORT` | SMTP port | Yes | Hetzner backend |
| `SMTP_USERNAME` | SMTP username | Yes | Hetzner backend |
| `SMTP_PASSWORD` | SMTP password | Yes | Hetzner backend |
| `IMAP_HOST` | IMAP server | Yes | Hetzner backend |
| `IMAP_PORT` | IMAP port | Yes | Hetzner backend |
| `IMAP_USERNAME` | IMAP username | Yes | Hetzner backend |
| `IMAP_PASSWORD` | IMAP password | Yes | Hetzner backend |

### Telegram Variables

| Variable | Purpose | Required | Environment |
|----------|---------|----------|-------------|
| `TELEGRAM_BOT_TOKEN` | Bot token from @BotFather | Yes | Hetzner backend |
| `TELEGRAM_CHAT_ID` | Operator chat ID | Yes | Hetzner backend |
| `TELEGRAM_ALLOWED_CHAT_IDS` | Comma-separated authorized chat IDs | Yes | Hetzner backend |

### Discovery/Prospecting Variables (Optional)

| Variable | Purpose | Required | Environment |
|----------|---------|----------|-------------|
| `SERPER_API_KEY` | Serper.dev search API key | No | Hetzner backend |
| `DATAFORSEO_LOGIN` | DataForSEO login | No | Hetzner backend |
| `DATAFORSEO_PASSWORD` | DataForSEO password | No | Hetzner backend |
| `REOON_API_KEY` | Reoon email verification key | No | Hetzner backend |
| `ZEROBOUNCE_API_KEY` | ZeroBounce API key | No | Hetzner backend |
| `PRECLEARED_API_KEY` | Precleared compliance key | No | Hetzner backend |
| `TRULYINBOX_API_KEY` | TrulyInbox warmup key | No | Hetzner backend |
| `TRULYINBOX_WORKSPACE_ID` | TrulyInbox workspace ID | No | Hetzner backend |
| `CLOUDFLARE_ACCOUNT_ID` | Cloudflare account ID | No | Hetzner backend |
| `CLOUDFLARE_API_TOKEN` | Cloudflare API token | No | Hetzner backend |
| `TINYFISH_API_KEY` | TinyFish search API key | No | Hetzner backend |
| `SCAVIO_API_KEY` | Scavio API key | No | Hetzner backend |
| `HUNTER_API_KEY` | Hunter.io API key | No | Hetzner backend |

### LinkedIn Variables (Optional)

| Variable | Purpose | Required | Environment |
|----------|---------|----------|-------------|
| `LINKEDIN_EMAIL` | LinkedIn account email | No | Hetzner backend |
| `LINKEDIN_PASSWORD` | LinkedIn account password | No | Hetzner backend |

---

## WHERE VARIABLES ARE SET

| Environment | Method |
|-------------|--------|
| Local development | `.env` file (copied from `.env.example`) |
| Hetzner production | Docker secret (`/run/secrets/sellbird-env`) mounted by entrypoint |
| Vercel frontend | Vercel dashboard environment variables (if applicable) |

## SECRETS MANAGEMENT

- **Never** commit `.env` to version control (gitignored)
- **Never** put secrets in `NEXT_PUBLIC_*` variables
- **Never** transfer existing production secrets to Vercel automatically
- In production Docker, secrets are mounted via Docker secrets at `/run/secrets/sellbird-env`
- The entrypoint (`deploy/rflow/entrypoint.py`) validates all `PRODUCTION_KEYS` are present before starting

## PRODUCTION KEYS (validated by entrypoint)

The following must be present in production:

```
SELLBIRD_DATABASE_URL
SELLBIRD_AUTHORIZER_DATABASE_URL
TELEGRAM_BOT_TOKEN
TELEGRAM_CHAT_ID
TELEGRAM_ALLOWED_CHAT_IDS
```

Missing any of these causes the application to refuse to start (fail-closed).
