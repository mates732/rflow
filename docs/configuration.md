# Configuration and commands

## Configuration

Two files, both plain text.

**`.env`** — credentials. Every variable documented inline with where to get it. The only required one is a mail provider; everything else is optional.

**`rflow.yaml`** — who rFlow is and who it sells to:

```yaml
persona:      { name, company, role, email, tone }
product:      { name, description, pricing, key_benefits, objection_responses, offer, reviewed }
icp:          { industries, titles, company_size, geography, hiring_signals, geo_coordinates }
channels:
  email:      { provider: gmail | microsoft | smtp | instantly, sending_mode,
                max_daily_sends, max_hourly_sends, min_send_interval_minutes,
                per_inbox_daily_cap, require_approval, send_to_risky, min_write_score,
                max_bounce_rate, follow_ups, warmup, send_window, signature }
usage:        { max_daily_claude_percent, quiet_hours }
brain:        { provider: claude | codex, model, reasoning_effort }   # optional; claude by default
evidence:     { freshness_days }   # optional overrides for company research evidence
writer:       { humanizer, site_facts, require_tip }   # optional; humanizer true adds one editing pass per batch using ~/.claude/skills/humanizer/SKILL.md
              # site_facts (default true): the Writer sees what the free homepage signals found (no structured data,
              # a stale or very small site, AI crawlers blocked) so an email can name one concrete thing to change.
              # They come from an automated read of one page and can be wrong, so check a draft's claim
              # against the site before approving it. false keeps them away from the Writer.
              # require_tip (default false): true writes a first email only for a prospect with something concrete to
              # build its one tip on (a site finding, a startup fact, a signal or the Scout's notes). The others are
              # marked "no_tip" and skipped, instead of getting a draft that says it has no advice. The dashboard shows
              # them as "Nothing to write about yet"; `rflow retry-writes --no-tip` puts them back in line.
              # email_rules: your own markdown rules for the emails' shape (see The skills library)
```

`product.reviewed` defaults to `false`. After checking the product description,
pricing, benefits, offer and target profile, an operator can set it to `true`;
`rflow pilot preflight` requires this explicit confirmation and complete
sender/product/ICP fields. Training resets the marker to `false` because it
may change the learned product details. Training does not invent the sender's
name or email, pricing, or unobserved ICP details. A newly generated email
channel remains disabled until its provider is configured.

`min_write_score` (0-100, default 0) is the lowest Scout fit score the writer
drafts for: a prospect below it keeps its deliverable address but gets no
sequence, so Claude calls and sends go to the best matches first.

`follow_ups` (default true) set to `false` makes a campaign stage only its first email on Gmail, Microsoft and SMTP. Steps 2 and 3 are never prepared, so none can go out to someone who has not answered. A reply is still read, and the answer waits in the Outbox for you as usual. The Writer still drafts the whole sequence; the Sender just doesn't stage the later steps.

`sending_mode` can be `manual`, `approval_queue` or `automatic`. `manual`
turns off background draft generation (an operator can still request drafts);
`approval_queue` prepares drafts for review; `automatic` sends without per-email
approval where supported. The dashboard requires typing `automatic` before
switching modes. The dashboard will not enable Automatic for Instantly because
remote campaigns bypass the local per-message rate controls. Strict daily
outreach also refuses Instantly.

### One primary operator

For a single-operator installation, store the primary operator's display name
in the private, gitignored `data/operator.json` file:

```json
{"name": "Your Name"}
```

On macOS and Linux, restrict it to the current user with
`chmod 600 data/operator.json`. The file accepts only one name; it has no team, role, or
assignment fields. When configured, outbound drafts and replies always wait
for manual approval, automatic replies and follow-ups cannot be enabled, and
the dashboard records the operator's name on approval, rejection, and other
operator decisions. `needs_human` conversations remain visible in the
dashboard after restart. External alerts are optional and remain unconfigured
until a real channel and destination are supplied.

For native Gmail, Microsoft and SMTP sending, `max_hourly_sends` defaults to 5
(range 1–60) and `min_send_interval_minutes` defaults to 30 (range 0–1440).
These limits use persisted Outbox send history, so a process restart does not
reset them. The daily acquisition workflow additionally caps outreach at five
sends per day; that does not change `max_daily_sends` for regular campaigns.

`daily_workflow` is a legacy configuration section retained so existing
installations load without migration. R Flow does not execute its schedule or
start background acquisition. Use the dashboard's Acquisition actions or
individual CLI commands to run work explicitly. Creating drafts does not
authorize or send them. The legacy `usage.heartbeat_interval_minutes` setting
is also retained for configuration compatibility and has no runtime effect.

`max_daily_claude_percent` caps whichever subscription `brain.provider` uses (the name predates Codex support).

If `rflow.local.yaml` exists it wins. It's gitignored, so a fork can carry real product configuration while the tracked `rflow.yaml` stays a template — nobody publishes their positioning and pricing by accident.

### Evidence freshness

The Writer and final send gate use only explicit, supported company facts that
are within their freshness window. Defaults are 365 days for company name and
official domain, 180 for descriptions, 90 for services and locations, 30 for
prices and booking methods, and 14 for opening hours. Other fact types default
to 90 days. Override only the fact types that need a different review cadence:

```yaml
evidence:
  freshness_days:
    pricing: 14
    opening_hours: 7
```

Values must be positive whole days. Expired facts are preserved in research
history but cannot support a current email claim. Refreshing a company profile
retains prior versions and revalidates drafts that depend on the changed facts.
Claim reviews and final send outcomes are kept in the append-only audit log.
The managed PostgreSQL schema contract for these fields is v32; the local
rehearsal is not authorization to migrate a production database.

For Zoho Mail, use the existing `smtp` provider and the `SMTP_*`/`IMAP_*`
environment variables documented in [Inbox and Claude email operations](./email-operations.md#zoho-mail).
Zoho's account-specific Server Configuration Details page is authoritative for
EU hostnames, particularly for paid organization mailboxes.

`rflow pilot preflight` is read-only: it does not initialize or migrate a
database, and it requires the exact current schema version. Upgrade a local
database with the normal application command before rerunning preflight.

### Commands

```bash
rflow run                   # retired compatibility no-op; does not start work
rflow dashboard             # web UI at 127.0.0.1:5555 (--url: print the unlock link)
rflow signals               # review/confirm what to prospect against
rflow discover              # find businesses; --providers / --estimate
rflow profile               # read discovered companies' sites (free)
rflow train <url>           # learn a product from its website (--provider codex --model gpt-5.5)
rflow status                # pipeline summary
rflow usage                 # active provider's quota + per-agent tokens
rflow outbox                # review queued email
rflow export                # deliverable prospects → CSV
rflow precleared-key        # free key for the cold-email check, saved to .env
rflow companies             # company register → CSV: every company, fit, and why it wasn't contacted
rflow sending pause|resume  # kill switch
rflow suppressions [add|remove <value>]  # addresses and domains never emailed
rflow inboxes list|connect|test|pause|resume|cap|name|remove|use  # several sending inboxes
rflow tray                  # menu-bar (macOS) / tray (Windows) icon; --status prints the state
rflow autostart install|uninstall|status  # start the tray at login
rflow mcp install [claude|codex]  # let your coding agent read rFlow and pause sending
rflow warmup [domain]       # is the sending domain ready? (SPF/DKIM/DMARC, age, blocklists, warmup)
rflow trulyinbox connect    # connect TrulyInbox so rFlow reads the mailbox's warmup
rflow retry-writes          # retry prospects the Writer gave up on
rflow gmail auth            # one-time Gmail OAuth
rflow microsoft auth|test  # one-time Microsoft 365 sign-in (docs/microsoft365.md)
rflow smtp test             # SMTP + IMAP authentication only; sends no message
```

Prospect CSV exports exclude opted-out contacts, including when using
`--status` or `--email-status` filters. `rflow export --all` is an unfiltered
raw-data export for inspection: it includes opted-out and unverified contacts
and should not be imported as an outreach list. The dashboard's prospect CSV
download follows the same policy; `?all=true` selects its raw export.

## Several sending inboxes

The main mailbox is the one `channels.email.provider` sets up. You can send
from more inboxes you already own, besides it:

```bash
rflow inboxes connect gmail --address two@yourdomain.co      # browser sign-in
rflow inboxes connect microsoft --address three@yourdomain.co
rflow inboxes connect smtp --address four@yourdomain.co --smtp-host smtp.example.com
rflow inboxes list                                           # each inbox and today's cold sends
```

- **Where sign-ins live.** In your system keychain (service `rflow`), never
  in the database or a file. A Gmail or Microsoft inbox keeps only its refresh
  token; an SMTP inbox's password is asked for at the prompt, never on the
  command line. Signing in as a different account than `--address` connects
  nothing. Docker and other headless machines have no keychain, so extra
  inboxes can't be connected there yet.
- **Which inbox sends what.** A prospect's first email goes from the inbox
  with the most room left today. Once anything in a thread has gone out, its
  follow-ups and rFlow's replies leave from that same inbox. A reply is
  answered from the inbox it arrived in.
- **Caps.** Each inbox, the main one included, sends up to
  `per_inbox_daily_cap` cold emails a day (default 30), or the number you set
  with `rflow inboxes cap <address> <n>`. An inbox connected with
  `--warmup-started YYYY-MM-DD` ramps up from that day like
  `channels.email.warmup` describes; the main mailbox ramps from
  `warmup.start_date`. `max_daily_sends` stays the ceiling on everything sent
  in a day, so raise it when you add inboxes.
- **Pausing and removing.** `rflow inboxes pause <address>` stops one inbox.
  Its unsent first emails move to the others, and threads it started wait for
  it. `remove` stops using it for good: threads it started end. Its sign-in
  stays in your keychain until you delete it there.
- **Choosing inboxes per campaign.** `rflow inboxes use <campaign>
  <address>...` limits a campaign's new threads to those inboxes (`main` is
  the main mailbox); with no addresses it uses every inbox again.
- Replies are read from every inbox each cycle. If one can't be read,
  nothing is sent that cycle, as with one inbox, and the Today page says
  which inbox.
- The dashboard's **Inboxes** tab shows every inbox with today's cold sends
  against its cap. Click one to pause, resume, cap, rename, check or remove
  it. **Add inbox** connects one: Gmail and Microsoft 365 open their sign-in
  in the browser on the computer running rFlow (it needs the same
  `GMAIL_CLIENT_ID`/`M365_CLIENT_ID` setup as the main mailbox), and an SMTP
  password goes straight to your system keychain and is never shown again.
  On a server with no browser, use `rflow inboxes connect` instead.
- Your coding agent can list inboxes and pause one (`inboxes_list`,
  `inbox_pause`); only you resume one or change its cap.
- An extension can add another way to connect an inbox with
  `registry.add_mailbox_connection` ([docs/extensions.md](extensions.md)).

## The menu-bar app

`rflow tray` puts R Flow in the macOS menu bar (the Windows tray). It
starts the dashboard if it isn't running, then lets you inspect R Flow status,
pause and resume sending, and open the dashboard, already unlocked. It does not
start or stop an agent loop. Quitting the icon leaves the dashboard running.
`rflow autostart install` starts
the icon when you log in: a LaunchAgent on macOS, a Startup-folder shortcut on
Windows. It only ever touches its own entry, and refuses if something else is
at that path. Linux has no tray: run `rflow dashboard` as a service if
desired. R Flow does not support a background rFlow heartbeat service.

## Your coding agent (MCP)

`rflow mcp install` adds rFlow to Claude Code (`rflow mcp install codex`
for Codex). It shows the exact change to your agent's config first and applies it
only on a yes, touches only its own entry, and refuses if a rFlow entry it
didn't write is already there. `--print` shows the entry to add by hand to any
other MCP client; `rflow mcp uninstall` takes it out again.

Your agent then talks to the running dashboard (`rflow dashboard`) with its
own token, `data/agent-token`, never yours. With it the agent can read
everything rFlow knows (Today, campaigns, prospects, companies,
conversations, the Outbox, signals, usage, setup), estimate what a discovery
run would cost, and pause sending. It can't approve or send email, resume
sending, confirm signals, start discovery, change settings or keys, or delete
anything: the dashboard answers 403 to the agent's token for every route that
isn't on its short allowlist (`rflow/agent_policy.py`).
