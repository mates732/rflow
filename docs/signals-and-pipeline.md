# Signals and the prospecting pipeline

## You confirm what it looks for

This is the part that makes rFlow different from a black box, and it is deliberately not skippable.

rFlow knows how to collect **30 signals** about a business. It does not collect any of them until you say so. On first run it *proposes* the catalog; you confirm, skip, or reject each one in the dashboard or from the terminal:

```bash
rflow signals                       # review the catalog
rflow signals --confirm free        # everything that costs nothing (27 of them)
rflow signals --confirm SERP_RANK   # a paid one, opted into explicitly
```

Every signal shows what it is in plain language, **what it costs**, and how many companies already carry it.

| | Signal | What it tells you |
|---|---|---|
| **Discovery** | `SERP_RANK` | Where they rank for their own core search, stored with the search phrase. Positions 11–30 are the sweet spot: visible enough to be trying, and losing. |
| | `IN_LOCAL_PACK` / `MAPS_RANK` | Whether they hold one of the three map slots above the results, and where they sit in Google Maps. |
| | `NO_WEBSITE` | They have a listing and a phone and no site. If you sell websites, the highest-intent signal that exists. |
| | `UNCLAIMED_LISTING` | Nobody has claimed their Google Business Profile. |
| | `REVIEW_RATING` / `REVIEW_COUNT` | Good but invisible, or visible but struggling. |
| **Profile** | `INCUMBENT_AGENCY` | Who currently has the account, credited in their own footer. Every detection builds a roster you can target as a whole book of business. |
| | `RUNNING_GOOGLE_ADS` / `RUNNING_META_ADS` | They are spending on acquisition *today*. The strongest budget signal available for free. |
| | `NO_ONLINE_BOOKING` | Leads have to phone in, so after-hours demand is lost. |
| | `NO_SCHEMA_MARKUP` | A concrete, checkable SEO gap you can name in an email. |
| | `BLOG_STALE` | Content marketing started and abandoned. |
| | `SITE_PAGE_COUNT`, `TECH_STACK`, `BLOCKS_AI_CRAWLERS` | Size, platform, AI-search visibility. |
| | `HIRING_ROLE` / `OPEN_ROLES` | What they're hiring for, and how many roles are open. When their site links a Greenhouse, Lever, Ashby or Workable board, rFlow reads that board's public feed (one request): roles matching `icp.hiring_signals` (else `icp.titles`), with department, location, posting date and the posting's URL; when the board lists none, it records "not hiring" so a closed role stops counting. Otherwise it reads the careers page. Set `hiring_signals` to the roles that mean they're buying: the `titles` fallback names who you email, so "CEO" only matches a CEO opening (never "Assistant to the CEO"), which is rarely the signal you want. |
| | `YC_BACKED`, `ACCELERATOR`, `FUNDING_ROUND` | A startup, as its own site says: YC or another accelerator (with the batch or cohort), or a raise it announced (round, amount, date). |
| **People** | `CONTACT_FOUND`, `DECISION_MAKER_TITLE`, `LIKELY_OWNER`, `REGISTRY_VERIFIED` | Who decides, and whether they own the place. |
| **Contact** | `EMAIL_PATTERN`, `EMAIL_STATUS`, `CONTACT_FORM_URL` | Whether you can actually reach them. |
| | `BUSINESS_CONTACT` | Public phones, emails, contact pages/forms, addresses and opening hours. Each JSON finding keeps its published/normalized value, page URL and observation timestamp; phones also retain their original formatting. Published does not mean verified. |

### Then a cohort is a query, not a list

Once signals are confirmed, the dashboard's cohort builder turns them into a target set — pick what a good prospect **must have**, what **disqualifies** them, and a **range** for numeric signals (organic rank 11 to 30), and it counts the matches live:

```
Has a marketing agency  AND  running Google Ads  AND NOT  already has online booking
→ 23 companies
```

That is a campaign with a reason behind it. You know exactly why each of those 23 is on the list, and so does the email rFlow writes them.

---

## Local-business discovery and contact-only enrichment

Opt in explicitly in the config file rFlow reads (`rflow.local.yaml`
wins over `rflow.yaml`). Do not change mailbox, approval or sending settings
to configure discovery. For example, an initial two-query Czech trial:

```yaml
icp:
  # Keep your other ICP fields, including titles and company_size.
  industries: ["Fictional Company 151", "fyzioterapie"]
  geography: ["Praha, Czech Republic"]
  local_business: true
  country_code: CZ
  language_code: cs
```

Industries are search phrases, not verified classifications. Use the words
local customers search for. `keyword_variants` adds searches; it does not
replace the industry phrase. Country-only geography entries also produce
searches, so omit them for a city-specific trial.

Local mode keeps uncertain hits for review and excludes only clear
nonbusiness/directory evidence. It does not reject unknown size, a basic
website, missing schema, or a non-country TLD. Serper uses the explicit
country/language options and respects both depth and per-query limit, with
at most ten results per request. Query cost is an estimate of submitted
requests, not a billing receipt; the spend guard uses it even when billing
information is unavailable.

Every retained hit gets a discovery-source row carrying its query, provider,
title, snippet, URL and timestamp, including repeat hits. Existing businesses
are not deleted or replaced.

```bash
rflow discover --provider serper --city "Praha, Czech Republic" \
  --depth 10 --limit 10 --max-spend 0.002 --no-profile --estimate
```

This estimate is offline and does not initialize/migrate the database.
It must show **two** queries and **$0.002** for the example above. Only after
authorizing the API credit use, repeat without `--estimate`. That produces at
most 20 raw hits, not a guarantee of 20 qualified businesses.

Confirm `BUSINESS_CONTACT` yourself before collecting public contact details.
Explicit code confirmation seeds only the requested definitions, not other
missing catalog entries. `all`, `free` and catalog display still seed the full
catalog. Confirmation writes production data and needs separate approval.
Then use the discovery run ID shown in the run log to keep profiling scoped:

```bash
rflow signals --confirm BUSINESS_CONTACT
rflow profile --run-id DISCOVERY_RUN_ID --limit 20 --force
rflow qualify --run-id DISCOVERY_RUN_ID
```

`--force` bypasses freshness only within an explicit discovery run; without
`--run-id` it is refused. Unknown or non-discovery run IDs are errors. The
selected run supplies the service phrase and target location even for an
existing company previously found elsewhere. The CLI reports the selected,
limit-capped count rather than the global backlog.

`qualify` is a read-only private JSON report, with no database initialization,
network call, prospect creation or legal authorization. It uses only profiles
explicitly linked to the requested discovery run, preserving source URLs and
timestamps. Categories are relevant with published email, relevant without
email, manual review, and rejected identity. Target location is separate from
the company's known location. Missing domain/deliverability checks remain
unknown/unverified; syntax alone never establishes deliverability or consent.
Keep this report private; never publish its live contact data.

The separate contacts command below creates prospects. Do not run it for a
discovery/contact-only trial:

```bash
rflow contacts --run-id DISCOVERY_RUN_ID --limit 20
```

Actual collector commands initialize/upgrade the database; get approval and
take an SQLite online backup before using them on an existing installation.
The additive migration preserves historical records. No migration is needed
for estimate-only discovery.

Profiling uses three workers, per-domain request spacing, URL-result caching,
two attempts for transient failures, a 1.5 MB response cap, and request and
per-company deadlines. Local passes have a 16-request/90-second company
budget; generic passes have a 40-request/180-second budget. Unsafe targets,
permanent HTTP errors and bot challenges are not retried.

Local identity needs evidence that the business itself provides the requested
service, not simply that it markets or sells software/equipment to that industry.
The homepage and relevant contact pages contribute service and location evidence;
ambiguous claims stay in review. This remains a conservative website check, not
proof of ownership or a registry lookup.

Local passes collect identity and contact evidence before optional signals.
Optional reads have at most 20 seconds within the existing company deadline.
Exhausting their remaining request/time budget stops optional collection without
inventing negative startup, funding or hiring observations. A validated contact
profile can remain completed with an `optional_request_budget_exhausted` or
`optional_deadline_exceeded` note. Exhaustion during the core reads still needs
review; it is not evidence that the business fails the identity check.

`profile_checked_at` still means **attempted**, not successful. The run log
tracks attempted/completed/failed/review counts, observation counts and
heartbeats. Per-company attempts expose reachability, identity status,
contact count, source URL, failure reason and timestamps. Consistent service,
location and contact evidence is validation for this workflow, not a legal
registry check. Missing evidence stays reviewable; a 200 response alone does
not establish identity. Partial/failed CLI profiling exits nonzero.

`contacts` reads already validated, completed profiles. It creates ICP-matched
named contacts from confirmed people observations, or same-domain published
general inboxes from confirmed contact observations. It performs **no**
discovery, model calls, verification, SMTP probing, drafting, campaigns or
sending. Addresses remain `guess`, not writable/sendable; named people
without an email remain unsendable. Phone-only businesses stay company leads,
not fabricated people. Existing Scout qualification and sending gates are
unchanged.

Czech national phones need explicit country context or the site's structured
country; international numbers are validated and normalized to E.164.
Addresses and hours are stored only as published; missing details are not
invented. JavaScript-only content, third-party booking widgets and obfuscation
formats not supported by the parser can still require manual review.

`rflow profile --recover-stale` explicitly sweeps expired run ownership
before profiling. It preserves live local owners and owners on other hosts,
and leaves the historical row with a stale status/reason. Legacy rows lacking
ownership expire after six hours. Recovery must not be used as proof of a
specific historical crash; cancellation and process termination are distinct.

---

## The prospecting pipeline

Four stages. Each one runs independently, re-runs safely, and states its cost.

### 1. DISCOVER — who exists

The only stage that spends money, so it always estimates first and never calls anything until you press go.

```bash
rflow discover --providers   # the menu, with real prices
rflow discover --estimate    # projected spend, then exits
rflow discover               # go
```

| Source | Cost | Free tier | Best for |
|---|---|---|---|
| **OpenStreetMap** *(default)* | free | unlimited, no account | Trying the whole pipeline before paying anyone. Coverage is thin for businesses without a storefront: OSM maps premises, so whole trades are barely present (under 2,000 roofers and under 2,300 plumbers in the entire US). rFlow says so in the UI rather than quietly under-delivering. |
| **TinyFish** | free | 30 searches a minute, 500 an hour, no card | Finding businesses by phrase (including the startup and hiring presets) at no cost. Records no search rank: its ordering isn't Google's and it takes no location, so use Serper or DataForSEO SERP for rank signals. |
| **DataForSEO Business Listings** | $0.372 / 1,000 | $1 credit | Local trades, clinics, contractors. Phone, domain, rating, claimed status — and it can filter for businesses with **no website at all**. |
| **DataForSEO SERP** | $0.006 / search at depth 30 (Live, $0.002 per 10 results) | $1 credit + free sandbox | Organic rank as the buying signal, plus who holds the local 3-pack, searched from the city centre. |
| **DataForSEO Google Maps** | $0.002 / search (up to 100 results) | $1 credit + free sandbox | Map rank, rating, category and claimed status, including businesses with no website. |
| **Serper** | ~$0.30–1.00 / 1,000 | 2,500 free, no card | The easiest paid one to try. |
| **Scavio Google Maps** | $0.01 / page (up to 20 listings) | 50 credits, no card | Google Maps listings around each city: phone, website, category, rating and reviews, including businesses with no website. |
| **Scavio Google Search** | ~$0.03 / depth-30 search | same 50 credits | Rank as the signal, on the same key as Scavio Google Maps. |

OpenStreetMap reports categories it cannot map and continues with later
supported queries; the resulting run is incomplete, not full ICP coverage.
Its searches cover a radius around a resolved location, not an entire country.
A query whose location cannot be resolved is reported as an error, not counted
as a successful search with zero results.

**Selling to startups?** rFlow has a built-in startup skill, made of three
parts:

- **The searches** (each a web search, so Serper or DataForSEO SERP):

  | Preset | Finds | Signal |
  |---|---|---|
  | `yc` (*YC startups*) | Companies whose own site says they're backed by Y Combinator | `YC_BACKED`, with the batch (W24, S23) |
  | `accelerator` (*Accelerator startups*) | Ones backed by Techstars, 500 Global, Antler, Entrepreneur First, South Park Commons, Neo, AI Grant, a16z speedrun or Plug and Play (two searches per industry; the signal also reads Pioneer) | `ACCELERATOR`, with the program and cohort ("Techstars 2024") |
  | `funding` (*Recently funded*) | Companies announcing their own raise ("we raised", "announces $X Series A") in the last 18 months, news sites and funding databases excluded | `FUNDING_ROUND`: round, amount and date |

  `rflow discover --preset accelerator --provider serper`, or the *Look for*
  menu on the Discover tab.
- **The signals:** turn them on in the Signals tab. They read the homepage and
  About page (and for a raise, the page the search found on their own site and
  their press or news page) for a line where the company says it about itself
  ("we went through Y Combinator", "Acme (Techstars '24)", "we raised a $4M
  seed round"), a "Backed by" logo wall, or a link to its own YC page. Customer
  and audience lines ("trusted by YC-backed startups", "we help founders raise
  their seed round") don't count. Many startups never say it on their site, so
  these find the ones that do; a YC or accelerator preset hit counts as a yes too.
  A raise's date comes from its own clause, or from the publish date of a
  press, news or blog post. Money that isn't a raise (loans closed, verdicts
  won, money raised for a charity, an investor's round in another company)
  doesn't count.
- **The writing:** the writer and reply handler use
  `skills/selling_to_startups.md`, a playbook for writing to founders with a
  section on companies that just raised, for YC- and accelerator-backed
  companies and for raises dated within the last 18 months. An older or
  undated raise alone doesn't bring the playbook, and is never written to as
  news.

rFlow never reads ycombinator.com, the accelerators' directories, Crunchbase,
PitchBook or LinkedIn, whose terms forbid scraping them; everything comes from
the companies' own sites and your search provider.

**Looking for companies hiring a role?** `rflow discover --preset hiring
--provider serper` (or *Look for: Companies hiring for your roles*) searches
your industries for companies whose own careers pages list one of your
`icp.hiring_signals` roles (else `icp.titles`). Hosted boards and job sites
are left out of the search, since a board page names a board, not a website
to profile. Confirm `HIRING_ROLE` and profiling reads the board their site links
to and records the role; the search hit alone records nothing.

Cities geocode themselves (cached forever, one lookup each). Directories, aggregators and institutions are filtered by pattern, not a blocklist — `en.wikipedia.org` and `biz.yelp.com` never make it in.

> **Depth 20–30, not 100.** Google removed 100-results-per-page in September 2025, so depth 100 is now billed as ten pages nearly everywhere. Below rank 30 it is mostly directories anyway.

### 2. PROFILE — what they are

**Free.** Three HTTP requests per business. No browser, no model call. This is the highest value-per-effort stage in the whole system, because it produces the facts that make an email specific.

Website requests from Scout, Profile, and the local training crawler are limited
to public HTTP(S) destinations. Every DNS answer and redirect is checked; local,
private, link-local, and metadata addresses are rejected. Connections use a
validated IP while preserving the website's TLS identity. These website clients
ignore environment proxies, so proxy routing cannot bypass that boundary.

Homepage, `robots.txt`, `sitemap.xml`, plus the team and careers pages when they exist — then regex over HTML already in hand. Out comes the incumbent agency, the ad pixels, the missing schema, the abandoned blog, the open roles, the named humans.

Agency detection is the compounding one. Almost every agency credits itself in the footer, and rFlow scores the wording: *"Powered by"* / *"Website by"* → 0.9 confidence; a bare descriptive link → 0.75; an unlabelled link → 0.35 and **not recorded**. A wrong incumbent in an email is worse than saying nothing.

### 3. ENRICH — who decides

The owner, from the company's own site. rFlow reads the homepage and follows the site's own menu to the pages where people are named — team, about, our story, meet the dentists, attorneys, contact — six pages at most, skipping links that land back on the homepage. On those pages it reads:

- **cards and lists**: a name with a title under it, even when the title is only a `<br>` away inside a span;
- **sentences**: "owned and operated by Gary Pruitt", "led today by President Ilan Brooks", "Ines Varga started Countwise";
- **schema.org**: the business's own `founder` and `employee` entries (a blog post's author is not staff);
- **the name on the door**: when two people both have owner titles, the one whose surname is in the business name comes first. A surname alone never makes anyone the owner: Linda Smith, Office Manager, at Smith & Sons isn't one.

Owners rank first, and at most two people per company become prospects. Headings made of ordinary words ("Team of Experts"), customers quoted in testimonials or tweets ("Founder at Quillnest"), other organisations' officers ("KTR President Vic Hale"), former or late owners ("Past President", "the late Harold Smith"), and taglines are not people. Titles match your ICP by whole word: "Vice President" doesn't count as "President" unless you list it, and Proprietor, Principal, Managing Partner, Founder and CEO all count as an owner. With `LIKELY_OWNER` confirmed, each owner is recorded as an observation with the evidence that says so.

When a company's site names nobody, or names an owner whose address is only a guess, and rFlow has no contact there yet — common for small trades — it also uses a general address the company prints on its own pages (only general mailboxes such as `owner@`, `office@`, `info@` or `hello@`, never a person's own address). rFlow reads whole pages for it, including schema.org and addresses hidden from scrapers, and accepts an address on another domain only when that domain leads to the company's own site. It is never guessed, it is verified like any other address, and those emails greet the company's team instead of a first name.

A site behind a bot challenge (SiteGround's "sgcaptcha", Cloudflare's "Just a moment…") is reported as challenged, not unreachable, and isn't retried.

### 4. VERIFY — can you reach them

rFlow learns each company's **address pattern** and verifies one candidate, rather than brute-forcing name variations. Any address the site publishes can teach it: `nvale@` next to Nora Vale is `{first initial}{last}`, and `j.smith@` is an initial and surname. A lone dotless address no named person owns (`kmorrow@`: Kmorrow, or K. Morrow?) is ambiguous and teaches nothing. An address two named people could own (`jsmith@` when John and Jane Smith both work there) is format evidence only, and rFlow never guesses or verifies an address another named person could own: a verifier would confirm *their* mailbox. It decodes the usual hiding tricks (Cloudflare email protection, a mail link's `data-user`/`data-domain` attributes, `name [at] domain [dot] com`) and never invents an address from ordinary text. A person's own published address is used as is. With no evidence at all, it guesses `first.last@`, or `first@` when something besides the website says the company is small (your ICP's company size, or a local-business listing as its source). A cached guess never stops a real address or a Hunter lookup from replacing it, and Hunter is asked once per domain (a timeout or rate limit doesn't count). Raw SMTP probing is not viable from a laptop — outbound port 25 is usually blocked, and Google Workspace and Microsoft 365 accept everything from an unknown IP.

Every address is tagged honestly: `verified` / `risky` (catch-all) / `guess` / `invalid`. **Only deliverable ones are ever sent to.** A guess is never treated as a win.

> rFlow is worth running even if you never let it send. `rflow export` writes a sequencer-ready CSV of everything it found.
