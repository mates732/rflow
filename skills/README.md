# Skills

Skills are editable Markdown files that give Sellbird foundational sales knowledge. Each agent loads the skills it needs before making decisions.

## How Skills Work

When an agent runs, `brain.load_skills_for_agent("agent_name")` injects its configured skills. Unreviewed factual skills are fail-closed and are not injected; customer-facing reply generators use only relevant, current, approved knowledge entries.

## Skill → Agent Mapping

| Skill | Scout | Writer | Handler | Sender | LinkedIn |
|-------|-------|--------|---------|--------|----------|
| `prospecting_tactics.md` | x | | | | x |
| `lead_qualification.md` | x | | | | |
| `account_navigation.md` | x | | | | |
| `signal_playbook.md` | x | x | | | |
| `email_frameworks.md` | | | | x | |
| `sales_methodology.md` | | | | | |
| `offer_strategy.md` | | | | | |
| `objection_handling.md` | | | | | |
| `linkedin_outreach.md` | | | | | x |
| `product_knowledge.md` | blocked | blocked | blocked | blocked | blocked |
| `competitive_intel.md` | blocked | blocked | blocked | blocked | blocked |
| `selling_to_startups.md` | | x* | | | |

\* Only for prospects whose company is a startup by its own site's account (the `YC_BACKED` or `ACCELERATOR` signal, or a `FUNDING_ROUND` from the last 18 months), not loaded for everyone.

## Built-in Skills

- **`prospecting_tactics.md`** — Google dorking queries, company website scraping, trigger events, referral mining
- **`lead_qualification.md`** — BANT screening, ICP scoring, MEDDIC framework, disqualification criteria
- **`account_navigation.md`** — Multi-contact handling, entry point strategy, multi-threading rules
- **`selling_to_startups.md`** — Writing to early-stage founders: who reads, timing around a YC or accelerator batch and Demo Day, writing to companies that just raised (and when a raise is too old to mention), what not to do, handling their replies. Used automatically for YC-backed, accelerator-backed and recently funded prospects.
- **`signal_playbook.md`** — Turning buying signals (hiring, tech stack, funding) into the email's first line; which signal wins when there are several; using a job posting as the hook without guessing or implying inside knowledge
- **`email_frameworks.md`** — Cold email copywriting rules, banned AI patterns, 2026 reply-rate data (length, offer CTAs, cadence, no tracking), the 3-email sequence (Observation, Angle, Breakup), subject lines, personalization
- **`sales_methodology.md`** — ABC Loop, conversation flow, tone calibration, ethical guidelines
- **`offer_strategy.md`** — Offer ladder by engagement level, closing mechanics, timing rules
- **`objection_handling.md`** — LAARC framework, 4 objection categories with responses
- **`linkedin_outreach.md`** — Connection sequences, messaging templates, rate limits

## Reviewable Business Knowledge

`communication_knowledge.local.md` is the only file that can be imported as
reviewable knowledge. The dashboard previews its excerpts; staging creates
unverified, pending entries, and a human must verify and approve each entry
before it can be used in customer-facing responses. Editing the source after
staging invalidates its imported entries until they are reviewed again.

The removed `docs/knowledge_candidates/` documents are not runtime sources and
cannot be imported. `product_knowledge.md` and `competitive_intel.md` remain
on disk but are explicitly withheld by `Brain.load_skill()`; creating or
editing them does not make their claims approved.

## Auto-Generated Skills

These can be created by `sellbird train <url>` and are specific to your
product, but generation does not approve their claims and they are not loaded
into agent prompts:

- **`product_knowledge.md`** — Features, benefits, pricing, use cases, pain points, buying triggers
- **`competitive_intel.md`** — Battle cards for each competitor, differentiation angles, migration paths

## Adding or Editing Skills

1. Edit an applicable `.md` file in this directory
2. Changes take effect on the next requested task (no restart needed); this
   does not bypass the approval gate for factual product skills
3. To add a new skill, create the file and add it to the `skill_map` in `sellbird/brain.py`
