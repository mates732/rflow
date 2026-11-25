# R FLOW — GitHub Deployment Handoff

**Repository:** https://github.com/ethanplusai/sellbird  
**Phase:** 8.30 — Production Integration Readiness  
**Status:** Deployment Ready (NOT Deployed)

---

## 1. Repository Audit Results

### Repository Configuration

| Item | Value |
|---|---|
| Repository URL | https://github.com/ethanplusai/sellbird.git |
| Default branch | `main` |
| Secondary remote | `rflow` → https://github.com/mates732/rflow.git |
| License | AGPL-3.0-only |
| Python version | >=3.11 |

### Repository Contents (Tracked in Git)

| Category | Files | Count |
|---|---|---|
| Application source | `sellbird/` package | ~100 Python modules |
| Configuration | `sellbird.yaml`, `.env.example`, `pyproject.toml`, `requirements.txt` | Core config |
| Docker | `Dockerfile`, `docker-compose.production.yml` | Container deployment |
| Systemd units | `deploy/systemd/*.service`, `*.timer` | Service management |
| Reverse proxy | `deploy/rflow/Caddyfile`, `deploy/rflow/entrypoint.py` | HTTPS termination |
| Backup scripts | `scripts/backup-db.sh`, `scripts/restore-db.sh` | Data protection |
| Database migrations | Embedded in `sellbird/state.py` | Schema v1-v43 |
| Tests | `tests/` directory | 175+ test files |
| Documentation | `docs/` directory | 100+ documentation files |
| Skills | `skills/` directory | Knowledge base templates |
| Prompts | `prompts/` directory | AI prompt templates |
| Web assets | `sellbird/web/` | Dashboard frontend |

### Files NOT Tracked in Git (Correctly)

| File/Directory | Reason |
|---|---|
| `.env` | Contains real credentials (SMTP, IMAP, API keys, database URL) |
| `data/sellbird.db` | Production database with customer data |
| `data/sellbird.log` | Application logs |
| `data/backups/` | Database backups |
| `build/` | macOS application builds |
| `dist/` | Built DMG installers |
| `.venv/` | Python virtual environment |
| `sellbird.egg-info/` | Build metadata |
| `__pycache__/` | Python bytecode |
| `.agents/` | Local agent sessions |

---

## 2. Security Audit Results

### .gitignore Coverage ✅

The `.gitignore` file correctly excludes:

| Category | Patterns |
|---|---|
| Environment secrets | `.env`, `*.env` |
| Data files | `data/`, `*.db` |
| Python artifacts | `__pycache__/`, `*.pyc`, `*.pyo`, `*.egg-info/`, `dist/`, `build/`, `.venv/` |
| Local agent tooling | `.agents/`, `AGENTS.md`, `.agents/sessions/` |
| IDE files | `.vscode/`, `.idea/`, `*.swp`, `*.swo` |
| OS files | `.DS_Store`, `Thumbs.db` |
| Claude | `.claude/` |
| Internal context | `.context.md` |
| Generated knowledge | `skills/product_knowledge.md`, `skills/email_rules.md`, `skills/communication_knowledge.local.md` |
| Local config | `sellbird.local.yaml`, `sellbird.yaml.*`, `harvey.local.yaml.*`, `harvey.yaml.*` |

### Secrets Audit ✅

| Check | Result |
|---|---|
| `.env` tracked in git | NO (correctly gitignored) |
| `.env.example` tracked | YES (placeholders only) |
| `sellbird/secrets.py` tracked | YES (no actual secrets, keyring abstraction only) |
| Private keys in tracked files | None found |
| Database files tracked | None found |
| Log files tracked | None found |
| Backup archives tracked | None found |

### `.env.example` Contents

Contains placeholder values for all required environment variables:

| Variable Group | Variables |
|---|---|
| Database | `SELLBIRD_DATABASE_URL` |
| Email (SMTP) | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD` |
| Email (IMAP) | `IMAP_HOST`, `IMAP_PORT`, `IMAP_USERNAME`, `IMAP_PASSWORD` |
| Email (Gmail OAuth) | `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET` |
| Email (Microsoft) | `M365_CLIENT_ID`, `M365_TENANT_ID` |
| Email (Instantly) | `INSTANTLY_API_KEY` |
| LinkedIn | `LINKEDIN_EMAIL`, `LINKEDIN_PASSWORD` |
| Cloudflare | `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN` |
| Email verification | `REOON_API_KEY`, `ZEROBOUNCE_API_KEY`, `HUNTER_API_KEY`, `PRECLEARED_API_KEY` |
| Email warmup | `TRULYINBOX_API_KEY`, `TRULYINBOX_WORKSPACE_ID` |
| DataForSEO | `DATAFORSEO_LOGIN`, `DATAFORSEO_PASSWORD`, `DATAFORSEO_SANDBOX` |
| Serper | `SERPER_API_KEY` |
| Scavio | `SCAVIO_API_KEY` |
| TinyFish | `TINYFISH_API_KEY` |
| Telegram | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_ALLOWED_CHAT_IDS` |

---

## 3. Deployment Branch

**Branch Name:** `release/production-ready`

**Branch Base:** `main` (current HEAD)

### Files to Include in Deployment Branch

| Category | Files/Directories |
|---|---|
| Application code | `sellbird/` (all Python modules except `__pycache__`) |
| Configuration templates | `sellbird.yaml`, `.env.example`, `pyproject.toml`, `requirements.txt` |
| Containerization | `Dockerfile`, `docker-compose.production.yml`, `docker-compose.yml` |
| Systemd services | `deploy/systemd/` (all 5 unit files) |
| Reverse proxy | `deploy/rflow/Caddyfile`, `deploy/rflow/entrypoint.py` |
| Backup/restore | `scripts/backup-db.sh`, `scripts/restore-db.sh`, `scripts/db_rehearsal.py` |
| Diagnostics | `scripts/server-diagnostics.sh` |
| Documentation | `docs/` (all documentation files) |
| Skills | `skills/` (all knowledge templates) |
| Prompts | `prompts/` (all AI prompt templates) |
| Web assets | `sellbird/web/` (dashboard frontend) |
| Tests | `tests/` (all test files) |
| License/docs | `LICENSE`, `NOTICE`, `README.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`, `SUPPORT.md` |

### Files EXCLUDED from Deployment Branch

| Category | Files/Directories | Reason |
|---|---|---|
| Secrets | `.env` | Contains real credentials |
| Database | `data/sellbird.db`, `data/sellbird.log` | Contains customer data |
| Backups | `data/backups/` | Contains customer data |
| Build artifacts | `build/`, `dist/`, `sellbird.egg-info/` | Platform-specific binaries |
| Virtual environment | `.venv/` | Platform-specific |
| Python cache | `__pycache__/`, `*.pyc` | Build artifacts |
| IDE files | `.vscode/`, `.idea/`, `*.swp` | Editor-specific |
| OS files | `.DS_Store`, `Thumbs.db` | OS-specific |
| Agent sessions | `.agents/`, `.agents/sessions/` | Local session data |
| Local config | `sellbird.local.yaml`, `harvey.local.yaml` | Local overrides |

---

## 4. Destination Computer Procedure

### Prerequisites

| Component | Minimum Version | Notes |
|---|---|---|
| Operating System | Ubuntu 22.04 LTS or later | Linux server |
| Python | 3.11 or later | Required by Sellbird |
| Git | 2.25 or later | For cloning repository |
| Docker | 24.0 or later | Optional (for containerized deployment) |
| Docker Compose | 2.20 or later | Optional (for containerized deployment) |
| OpenSSL | 3.0 or later | For certificate generation |

### Step 1: Clone the Repository

```bash
# Clone the private repository
git clone https://github.com/ethanplusai/sellbird.git
cd sellbird

# Checkout the deployment branch
git checkout release/production-ready
```

### Step 2: Create Python Virtual Environment

```bash
# Create virtual environment
python3.11 -m venv .venv

# Activate virtual environment
source .venv/bin/activate

# Install dependencies
pip install --upgrade pip
pip install -r requirements.txt
```

### Step 3: Configure Environment

```bash
# Copy environment template
cp .env.example .env

# Edit .env with your credentials
nano .env
```

**Required environment variables:**

| Variable | Description | Required |
|---|---|---|
| `SMTP_HOST` | Outgoing mail server host | Yes |
| `SMTP_PORT` | Outgoing mail server port | Yes (465/587) |
| `SMTP_USERNAME` | SMTP authentication username | Yes |
| `SMTP_PASSWORD` | SMTP authentication password | Yes |
| `IMAP_HOST` | Incoming mail server host | Yes |
| `IMAP_PORT` | Incoming mail server port | Yes (993) |
| `IMAP_USERNAME` | IMAP authentication username | Yes |
| `IMAP_PASSWORD` | IMAP authentication password | Yes |
| `SELLBIRD_DATABASE_URL` | Database connection string | Yes (for production PostgreSQL) |

**Optional environment variables:**

| Variable | Description |
|---|---|
| `ANTHROPIC_API_KEY` | Claude AI API key |
| `GMAIL_CLIENT_ID` / `GMAIL_CLIENT_SECRET` | Gmail OAuth credentials |
| `M365_CLIENT_ID` / `M365_TENANT_ID` | Microsoft 365 OAuth credentials |
| `INSTANTLY_API_KEY` | Instantly email platform API key |
| `CLAUDE_API_KEY` | Claude API key (alternative to ANTHROPIC_API_KEY) |
| `TELEGRAM_BOT_TOKEN` | Telegram bot token for notifications |
| `TELEGRAM_CHAT_ID` | Telegram chat ID for notifications |

### Step 5: Configure sellbird.yaml

Edit `sellbird.yaml` with your configuration:

```yaml
# Email channel configuration
channels:
  email:
    provider: smtp        # smtp, gmail, microsoft, or instantly
    enabled: false        # Set to true ONLY when ready for live sends
    require_approval: true

# Brain configuration
brain:
  provider: claude
  model_id: sonnet        # Your configured Claude model
  pricing_verified: true

# Daily AI budget (USD)
daily_budget_usd: 10.0
monthly_budget_usd: 100.0
max_cost_per_job_usd: 1.0
max_output_tokens: 4096
strict_cost_policy: true
```

---

## 5. SSH Key Setup

### Generate SSH Key (if needed)

**Linux/macOS:**

```bash
ssh-keygen -t ed25519 -C "rflow@<server-domain>"
# Save to: ~/.ssh/id_ed25519
# Enter passphrase (recommended)
```

**Windows PowerShell:**

```powershell
ssh-keygen -t ed25519 -C "rflow@<server-domain>"
# Save to: C:\Users\<username>\.ssh\id_ed25519
```

### Step 2: Copy Public Key to Server

```bash
# Copy public key to server
ssh-copy-id rflowadmin@<server-ip>

# Or manually:
cat ~/.ssh/id_ed25519.pub | ssh rflowadmin@<server-ip> "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"
```

### Step 3: Test SSH Connection

```bash
ssh rflowadmin@<server-ip>
```

---

## 6. Server Identity Verification

Before adding your SSH key to the server, verify the server's identity:

```bash
# Get the server's SSH host key fingerprint
ssh-keyscan -t ed25519 <server-ip>
# Or:
ssh-keyscan -t rsa <server-ip>
```

Compare the fingerprint with one provided by the server administrator through a trusted channel (phone, in-person, etc.). **Do not accept an unknown host key without verification.**

---

## 7. Deployment Commands

### Option A: Docker Compose (Recommended)

```bash
# Navigate to project directory
cd /opt/sellbird

# Copy environment file
cp .env.example .env
# Edit .env with your credentials
nano .env

# Build and start services
docker compose -f docker-compose.production.yml up -d

# Check status
docker compose -f docker-compose.production.yml ps

# View logs
docker compose -f docker-compose.production.yml logs -f
```

### Option B: Systemd Services (Native Install)

```bash
# Install systemd units
sudo cp deploy/systemd/*.service /etc/systemd/system/
sudo cp deploy/systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload

# Enable and start services
sudo systemctl enable sellbird-api
sudo systemctl enable sellbird-worker
sudo systemctl enable sellbird-backup.timer
sudo systemctl start sellbird-api
sudo systemctl start sellbird-worker

# Check status
systemctl status sellbird-api
systemctl status sellbird-worker
```

---

## 8. Health Check

```bash
# API health endpoint
curl -f https://<server-domain>/healthz

# Dashboard
curl -f https://<server-domain>/
```

Expected response: HTTP 200 OK with JSON status.

---

## 9. Backup Procedure

```bash
# Create backup
./scripts/backup-db.sh /var/lib/sellbird/sellbird.db /var/backups/sellbird/sellbird.backup.$(date +%Y%m%d%H%M%SZ).db

# Verify backup integrity
sqlite3 /var/backups/sellbird/sellbird.backup.*.db "PRAGMA integrity_check;"
# Expected: ok
```

---

## 10. Rollback Procedure

```bash
# Stop services
systemctl stop sellbird-worker sellbird-api

# Restore database from backup
./scripts/restore-db.sh /var/backups/sellbird/sellbird.backup.<timestamp>.db /var/lib/sellbird/sellbird.db

# Verify integrity
sqlite3 /var/lib/sellbird/sellbird.db "PRAGMA integrity_check;"

# Restart services
systemctl start sellbird-api sellbird-worker
```

---

## 11. Safety Requirements (Must Remain Enabled)

| Setting | Value | Location |
|---|---|---|
| Pause All | ON | `operator_center.pause_all = "1"` |
| Safety Lock | ON | `operator_center.safety_lock = "1"` |
| Auto-reply | OFF | `controls.auto_reply_enabled = false` |
| Cold Outreach | OFF | `initial_cold_outreach = ""` |
| Email Channel | disabled | `channels.email.enabled: false` |
| SMTP | Hard-blocked | Pause All blocks all sends |

**Do not change any of these settings without explicit operator authorization.**

---
