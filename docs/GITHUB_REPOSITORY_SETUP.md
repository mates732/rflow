# R FLOW — GitHub Repository Setup

**Repository:** `rflow` (private)
**Visibility:** PRIVATE
**Initial branch:** `main`
**Origin:** `https://github.com/ethanplusai/sellbird.git` (existing remote)

---

## REPOSITORY STATUS

An existing GitHub remote already exists for this project:

| Setting | Value |
|---------|-------|
| Remote name | `origin` |
| Remote URL | `https://github.com/ethanplusai/sellbird.git` |
| Visibility | Public (existing) |
| Default branch | `main` |
| Local branch status | Behind `origin/main` by 6 commits |

## CREATING THE `rflow` REPOSITORY

The mission requests a new private repository named `rflow`. The `gh` CLI is not available in this environment, so the repository cannot be created or pushed to from here.

**Manual steps required:**

1. Create a new private repository on GitHub named `rflow`:
   - https://github.com/new
   - Repository name: `rflow`
   - Visibility: **Private**
   - Description: "R Flow — open-source, operator-controlled sales operations app"
   - Do NOT initialize with README, .gitignore, or license (the local repo already has these)

2. Add the new remote and push:
   ```bash
   git remote add rflow https://github.com/<your-org>/rflow.git
   git push -u rflow main
   ```

3. Verify the push succeeded and the repository is private.

## SECRET SCANNING BEFORE PUSH

Before pushing any code, verify no secrets are present:

```bash
# Check for tracked secrets
git ls-files | xargs grep -l -i "sk_live\|sk_test\|ghp_\|glpat\|AKIA\|1//[0-9]*" 2>/dev/null

# Verify .env is NOT tracked
git ls-files .env

# Verify sellbird.local.yaml is NOT tracked
git ls-files sellbird.local.yaml

# Verify no database files are tracked
git ls-files '*.db' 'data/*'
```

All of the above should return no results. If any secret is found in Git history, stop and report — do not simply remove it from the latest commit.

## FILES INCLUDED IN VERSION CONTROL

The following are tracked and safe to upload:

| Category | Files |
|----------|-------|
| Source code | `sellbird/`, `harvey/` |
| Configuration templates | `sellbird.yaml`, `.env.example`, `pyproject.toml`, `requirements.txt` |
| Documentation | `README.md`, `docs/`, `CLAUDE.md`, `CONTRIBUTING.md`, `SECURITY.md`, `SUPPORT.md`, `CODE_OF_CONDUCT.md`, `LICENSE`, `NOTICE` |
| CI/CD | `.github/workflows/tests.yml`, `.github/ISSUE_TEMPLATE/`, `.github/pull_request_template.md` |
| Docker | `Dockerfile`, `docker-compose.yml`, `docker-compose.production.yml`, `.dockerignore` |
| Deployment | `deploy/` |
| Web dashboard (static) | `sellbird/web/` |
| Prompts/skills | `prompts/`, `skills/` (product-specific files are gitignored) |
| Scripts | `scripts/` |
| Tests | `tests/` |
| Build assets | `build/`, `dist/` (gitignored via `.gitignore`) |

## FILES EXCLUDED FROM VERSION CONTROL

The following are gitignored and must NOT be uploaded:

| File/Pattern | Reason |
|--------------|--------|
| `.env` | Contains actual secrets (SMTP/IMAP passwords, API keys, Telegram token) |
| `.env.local`, `.env.production` | Environment-specific secrets |
| `sellbird.local.yaml` | Contains trained product details |
| `sellbird.yaml.*` | Backup copies of config |
| `data/` | Local SQLite database with customer data |
| `*.db`, `*.sqlite` | Database files |
| `.venv/`, `venv/` | Python virtual environment |
| `.claude/` | Claude CLI authentication |
| `*.egg-info/`, `dist/`, `build/` | Build artifacts |
| `*.pyc`, `__pycache__/` | Python cache |
| `.DS_Store`, `Thumbs.db` | OS files |
| `.agents/`, `AGENTS.md` | Agent session notes |
| `.context.md` | Internal context |
| `linkedin_cookies.json` | LinkedIn session cookies |
| `prod-ca-2021.crt` | Private certificate |

## .ENV.EXAMPLE

`.env.example` already exists in the repository with placeholder values for all environment variables. It is tracked and safe to upload. Operators copy it to `.env` and fill in their own values.

## INITIAL PUSH STATUS

**Not completed.** The `gh` CLI is not available in this environment, and no authentication token exists for creating or pushing to GitHub repositories. The operator must complete the manual steps above.

## NEXT STEPS

1. Create the `rflow` private repository on GitHub
2. Add it as a remote: `git remote add rflow <url>`
3. Run secret scanning (above)
4. Push: `git push -u rflow main`
5. Configure GitHub Actions secret scanning (see `.github/workflows/`)
