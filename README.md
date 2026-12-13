<p align="center">
  <a href="https://rflow.ai">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/brand/rflow-wordmark-white.svg">
      <img src="docs/brand/rflow-wordmark.svg" alt="rFlow" width="300">
    </picture>
  </a>
</p>

<p align="center"><strong>R Flow is an open-source, operator-controlled sales operations app.</strong></p>

<p align="center">
R Flow brings acquisition, company and contact research, Inbox, Claude-assisted
analysis, knowledge, and Outbox review into one local application. Operators
start each operation explicitly; there is no rFlow heartbeat or background
acquisition loop. Email sending remains behind the existing eligibility,
suppression, technical, and human-approval controls.
</p>

<p align="center">
  <a href="https://github.com/ethanplusai/rflow/stargazers"><img alt="GitHub stars" src="https://img.shields.io/github/stars/ethanplusai/rflow?style=flat&logo=github&label=stars&color=244b62&cacheSeconds=3600"></a>
  <a href="https://github.com/ethanplusai/rflow/actions/workflows/tests.yml"><img alt="Tests" src="https://github.com/ethanplusai/rflow/actions/workflows/tests.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-244b62"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-244b62?logo=python&logoColor=white">
  <a href="https://rflow.ai"><img alt="Hosted at rflow.ai" src="https://img.shields.io/badge/hosted-rflow.ai-244b62"></a>
  <a href="https://rflow.ai/harvey/"><img alt="Formerly Harvey" src="https://img.shields.io/badge/formerly-Harvey-8aa0ad"></a>
</p>

> **[Harvey is now rFlow.](https://rflow.ai/harvey/)** Same project, same history, new name. Already running Harvey? Your setup carries over: see [Upgrading from Harvey](#upgrading-from-harvey).

**Prefer not to run it yourself? [rflow.ai](https://rflow.ai) is the hosted version, with sending domains, inboxes and warmup set up for you. It's in early access.**

![rFlow's dashboard: the Today screen, a conversation that needs you, approving a drafted reply in the Outbox, the signals to confirm, searching contacts, then dark mode](docs/dashboard.gif)

<sub>The demo data is invented: "Bookwell" selling online booking to roofers, dental practices and HVAC shops, on `.test` domains.</sub>

> **Snapshot status.** This tree is a sanitized snapshot of an experimental
> deployment, prepared for open-source review. It contains no production
> database, credentials, or real contact records: configuration is provided
> as `rflow.example.yaml` / `.env.example` with placeholder values, and every
> name, domain and address in the code and tests is fictional. Sending is
> off until you configure your own mailbox and complete the approval setup
> described below — the test suite uses fake providers and never sends real
> email. Treat the project as experimental: SQLite is the best-tested
> storage path, while the PostgreSQL backend is less exercised.

## Project status and known limitations

rFlow is an **experimental open-source project**, published in the state
it was in when development stopped. The community is welcome to take it
further; nothing here is presented as finished or production-ready.

- It implements an automated **DISCOVER → PROFILE → OUTREACH** pipeline:
  company intelligence, contact verification, quality gates, suppression
  handling, first-touch protection and sending limit safeguards.
- Some parts still require further configuration or development before
  they can be used end-to-end.
- **PostgreSQL migrations have known limitations.** SQLite is the
  best-tested storage path, and some PostgreSQL migration tests fail.
- The production deployment this snapshot was taken from had email
  outreach **paused after exceeding its 5% bounce-rate safety limit**.
  That production system has been stopped and archived privately; the
  issue was not fixed or hidden, and this public copy contains none of
  its data.
- The test suite is included as-is. Most tests pass; a number of
  failures remain in the PostgreSQL migration area and a few outreach
  integration areas.

## What it does

R Flow preserves rFlow's existing prospecting and communication modules as
operator-started workflows. Use only the steps you need:

| | What happens | More |
|---|---|---|
| **Find companies** | Searches for businesses that match your customer: free on OpenStreetMap, or on a paid source you pick. Every paid search shows its cost before it runs. | [Discovery](docs/signals-and-pipeline.md#1-discover--who-exists) |
| **Learn why they'd buy** | Reads each company's own website for the buying signals you confirmed, like no online booking, ads running or a role they're hiring for. No model calls, no cost. | [Signals](docs/signals-and-pipeline.md) |
| **Find who decides** | Finds the owner or manager named on the company's own pages, two people per company at most. | [Enrich](docs/signals-and-pipeline.md#3-enrich--who-decides) |
| **Check the address** | Learns the company's email pattern and verifies one address. Every address is marked verified, risky, guess or invalid, and only deliverable ones are ever sent to. | [Verify](docs/signals-and-pipeline.md#4-verify--can-you-reach-them) |
| **Write and send** | Writes a short sequence for each person from what it found, then sends from your Gmail, Microsoft 365 or SMTP mailbox inside your daily limit and their office hours. | [Sending](docs/approval-and-sending.md) |
| **Handle replies** | Reads replies into the local Inbox, honours opt-outs at once, and keeps Claude analysis and automatic replies behind separate off-by-default controls. Drafts wait in the Outbox. | [Inbox and Claude email operations](docs/email-operations.md) |

Research, profile, and draft generation can be started from **Acquisition**;
they do not send email. Inbox synchronization, message analysis, reply
drafting, and sending are separate actions with separate operator controls.
Use `rflow export` if you only need a CSV of the existing prospect data.

## No model API bill

When an operator requests analysis or draft generation, R Flow can use the
Claude Code CLI or Codex CLI subscription. There is no background model loop.

| | |
|---|---|
| Claude Pro or Max, or a ChatGPT plan with Codex | the subscription you already have |
| Finding businesses | **$0** on the default source, or about $0.37 per 1,000 on the cheapest paid one |
| Reading their websites | **$0**: three HTTP requests each, no model call |
| Writing and sending | your subscription and a mailbox (about $7 a month for Google Workspace) |
| Prospecting tools | **None.** No Apollo, ZoomInfo, Clearbit or Clay. |

How on-demand operations, budgets, and model isolation work:
[How R Flow works](docs/how-it-works.md).

## Quick start

You need:

- **Python 3.11 or newer.** macOS ships 3.9, so run `brew install python@3.13` first if `python3 --version` says so.
- **Claude Pro or Max** with the CLI signed in (`claude login`), or a **ChatGPT plan with the Codex CLI** ([Codex setup](docs/codex.md)).
- **A mailbox to send from**, ideally Google Workspace on a separate sending domain. [Microsoft 365](docs/microsoft365.md) and SMTP work too.
- **Warmup on that mailbox.** We recommend [TrulyInbox](https://trulyinbox.com/?via=rflow): it warms a new mailbox before cold email and keeps it out of spam after, and rFlow reads its inbox rate to tell you when you're ready.

### Let Claude set it up

```bash
git clone https://github.com/ethanplusai/rflow.git
cd rflow
claude
```

Then say **"set up rFlow for me"**. The repo's `CLAUDE.md` turns Claude Code into the setup guide: it checks where you are, installs what's missing, asks what it needs and trains rFlow on your product.

### Or do it yourself

```bash
# 1. Install. Use python3.13, not python3: on macOS bare python3 is 3.9.
python3.13 -m venv .venv && source .venv/bin/activate && pip install -e .

# 2. Add credentials. Every variable is documented inline.
cp .env.example .env && $EDITOR .env

# 3. Learn your product from your website (writes rflow.local.yaml).
rflow train https://your-company.com

# 4. Confirm what makes a good prospect.
rflow signals --confirm free

# 5. Find businesses. The default source is free and needs no account.
rflow discover

# 6. Open the dashboard. Start individual work from its controls.
rflow dashboard          # prints a private link to http://127.0.0.1:5555
```

On Linux you can also [run it with Docker](docs/docker.md).

### R Flow macOS desktop app

R Flow is the standalone local operations app around the existing rFlow
Python package and database. It starts the dashboard process; the dashboard
lifespan also runs its follow-up scheduler and outreach sync task. The separate
`rflow run` command starts the legacy continuous heartbeat and is not part
of the default dashboard-only topology. Do not start both without choosing
which process owns each operation. Build the local Apple Silicon `.dmg` with
`bash desktop/macos/build-dmg.sh`; see [the macOS app guide](docs/macos-app.md)
for requirements, installation, signing limitations, and data behavior.

## Nothing sends without you

Every outgoing email waits in the Outbox for your approval until you turn on autopilot yourself. Before anything leaves, a pre-send check with no model involved rejects unfilled merge tags, banned phrases, overlong emails, extra links and undeliverable addresses. Autopilot still holds back any email that links to a domain that isn't yours or quotes rFlow's own instructions. `rflow sending pause` stops everything at once.

Details: [Approval and sending](docs/approval-and-sending.md) and [Legal and deliverability](docs/deliverability.md).

## Upgrading from Harvey

Harvey was renamed rFlow in 0.4.0. Your configuration, data and dashboard sign-in carry over:

```bash
git pull
pip install -e .        # once, to get the new `rflow` command
rflow dashboard
```

- On first run rFlow renames `harvey.local.yaml` to `rflow.local.yaml` and `data/harvey.db` (and its log) to `data/rflow.*`. It never overwrites a file that already exists under the new name, and waits if a Harvey process is still running from the folder. Stop that first.
- `HARVEY_*` environment variables still work when the `RFLOW_*` one isn't set; rename them when convenient.
- The `harvey` command and `python -m harvey` still work for now and say they moved. They will be removed in a later release.
- If you edited the tracked `harvey.yaml` directly, `git pull` stops with "your local changes would be overwritten". Run `git stash`, `git pull`, then `git stash pop`. Git carries your edits into `rflow.yaml`. If it reports a conflict there, keep your lines, delete the conflict markers, and run `git stash drop`. Better still, put your settings in `rflow.local.yaml`, which git never touches.
- Docker: the service is now `rflow`. Run `docker compose down`, `git pull`, `docker compose build`, then `docker compose up -d`. `HARVEY_UID`/`HARVEY_GID` are still read.

Links to `github.com/ethanplusai/harvey` keep working: GitHub redirects them here.

## Where your files live

Your config, knowledge and data live in one home folder. Which one, first match wins:

1. `RFLOW_HOME`, if you set it (the Docker image sets it to `/app`).
2. A checkout: the checkout folder itself, as before.
3. Otherwise, for an installed package (`pip` or `pipx`), your user data folder:

| | Home folder |
|---|---|
| macOS | `~/Library/Application Support/rflow` |
| Windows | `%APPDATA%\rflow` |
| Linux | `~/.local/share/rflow` (or `$XDG_DATA_HOME/rflow`) |

Inside it are `rflow.yaml` (and `rflow.local.yaml` once you train), `.env`,
`prompts/` and `skills/`, all yours to edit. An installed package copies the defaults in on
first run and never overwrites them, so your edits survive upgrades. `data/` holds the
database, the logs and the dashboard token.

For SQLite, `RFLOW_DB_PATH` overrides the main database location at runtime.
The outreach ledger normally shares it; `RFLOW_LEDGER_DB_PATH` selects a
separate SQLite ledger when needed. The legacy `RFLOW_DB` ledger override
still works unless `RFLOW_LEDGER_DB_PATH` is set. PostgreSQL configuration
continues to use `RFLOW_DATABASE_URL`. Test mode (`RFLOW_ENV=test`)
requires absolute database paths inside an absolute `RFLOW_TEST_ROOT`; resolved
paths and symlinks outside that directory are rejected.

## Documentation

| Guide | What's in it |
|---|---|
| [How R Flow works](docs/how-it-works.md) | On-demand workflows, permissions, project structure, and model isolation |
| [Signals and the prospecting pipeline](docs/signals-and-pipeline.md) | The 30 signals, cohorts, and the discover, profile, enrich and verify stages |
| [Skills and sub-agents](docs/skills-and-agents.md) | The editable sales playbooks and which agent uses which |
| [Approval and sending](docs/approval-and-sending.md) | The Outbox, autopilot, office hours and email signatures |
| [Inbox and Claude email operations](docs/email-operations.md) | Native mailbox sync, safety processing, Claude controls and approved knowledge |
| [Czech evidence-only outreach](docs/czech-outreach.md) | Opt-in Prague outreach with published-email evidence, legal authorization and fail-closed SMTP sending |
| [The dashboard and the data](docs/dashboard.md) | Every screen, how sign-in works, and how the data is stored |
| [Configuration and commands](docs/configuration.md) | `.env`, `rflow.yaml` and every command |
| [Extensions](docs/extensions.md) | Adding dashboard routes and explicit commands from a separate package |
| [Using a ChatGPT plan (Codex)](docs/codex.md) | Running on Codex instead of Claude |
| [Legal and deliverability](docs/deliverability.md) | The rules you're sending under, and warmup |
| [Microsoft 365](docs/microsoft365.md) · [Precleared](docs/precleared.md) | Provider setup guides |
| [Docker](docs/docker.md) · [Troubleshooting](docs/troubleshooting.md) · [Roadmap](docs/roadmap.md) | Running, fixing and what's next |

## Contributing

Pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) first: it covers keeping real contact data out of the repo, test email, and signing off your commits. Found a security problem? Follow [SECURITY.md](SECURITY.md) instead of opening an issue.

To run the test suite locally: `python -m pytest`. The tests use fake providers and never send real email.

See [CHANGELOG.md](CHANGELOG.md) for what changed in each release.

## License

rFlow is licensed under the [GNU Affero General Public License v3.0](LICENSE). Harvey releases up to 0.3.x were released under MIT, and that code keeps its MIT notice in [NOTICE](NOTICE).

TrulyInbox links in this project are affiliate links: the maintainer may earn a commission, at no extra cost to you.
