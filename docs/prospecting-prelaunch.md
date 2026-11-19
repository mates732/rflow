# Pre-launch prospecting: research, not sending

The `prospecting` command creates a **private JSON research queue**, separate
from the sending Outbox. It never approves or sends email, changes activation,
or enables the scheduler. `draft_ready` means only that a model draft is
available for human factual review. It does not mean approved for sending.
The queue is a snapshot, not an authorization or a sending permit.

## Explicit discovery and preparation

Use the currently configured ICP. These commands do not change it:

```bash
source .venv/bin/activate
sellbird signals --confirm BUSINESS_CONTACT
sellbird discover --provider osm --limit 20 --max-spend 0 --no-profile --estimate
sellbird discover --provider osm --limit 20 --total-limit 20 --max-spend 0 --no-profile
```

Confirmation writes the signal status to the local database. Discovery is
explicit; OSM is free but coverage may be sparse. Inspect the estimate first.
`--limit` is per query; `--total-limit` caps results collected across the
entire run, including duplicates and records later filtered out. Estimates
remain conservative and can include queries the total limit will skip.
The command prints a discovery run ID. Replace `DISCOVERY_RUN_ID` with that ID:

```bash
sellbird profile --run-id DISCOVERY_RUN_ID --limit 20
mkdir -p -m 700 ~/sellbird-private
sellbird prospecting queue --run-id DISCOVERY_RUN_ID --output ~/sellbird-private/queue.json
sellbird prospecting draft --run-id DISCOVERY_RUN_ID --limit 5 --output ~/sellbird-private/drafts.json
```

Profiling collects confirmed `BUSINESS_CONTACT` observations and records their
source; the queue reads them without creating a sendable contact. Recent
profiles are normally skipped rather than repeatedly fetched; a skipped profile
without evidence linked to this run remains a review item rather than being
silently treated as current evidence. The queue includes qualification
category/score, source, verification status, and outstanding requirements.
All observed public emails are listed; the primary contact prefers an address
that is not suppressed or on the do-not-contact list. This does not establish
permission to contact any address.
Qualification is based on validated service/location and public contact
evidence; it does **not** establish that the business misses calls or wants the
product.

## Dashboard acquisition engine

The Acquisition tab's **Go · Next stage** button starts one persisted stage
only after an operator clicks it. It selects due work in this order: profile
businesses, collect already-published business emails from validated profiles,
verify unchecked addresses, prepare eligible drafts, then run discovery when
no earlier stage has eligible work. Discovery uses the configured source
allowlist and daily spend cap; contact collection still requires the operator
to confirm `BUSINESS_CONTACT`.

The job and its progress are stored in the existing SQLite database. Refreshing
the dashboard does not lose progress. After an application interruption,
resume is explicit; a stage retries against its existing records and
deduplication rules. Pause and Stop affect this acquisition job only: they do
not modify Pause All, discovery settings, or the sending kill switch. Pause All
and the stage's Operator Control Center permission are rechecked while work
runs. A provider request already in progress is allowed to finish before the
worker observes a pause or stop.

Verification records deliverability evidence only. A public address, a
verified address, and a generated draft do not grant permission to send. Drafts
remain in the existing review workflow, and this engine never sends email or
starts follow-ups.

The `draft` step calls the configured model and uses the existing private
`skills/email_rules.md` instructions. It sends business facts to that model,
not the recipient email or authorization record. It does not fetch more web
pages. With only industry/location evidence, drafts are necessarily limited;
the model is instructed not to invent operational details. Factual review is
always required. The model must be configured and available; there is no
silent provider fallback.

For more specific drafts, supply a private sourced research JSON via
`--research /private/path/research.json`. The existing format is described in
[czech-outreach.md](czech-outreach.md): each selected company needs two to ten
dated facts from its own HTTPS website, and the file must match exactly the
companies selected for drafting. Model citations do not establish factual
truth; a person must review the source and draft.

Each output file is created with private permissions and must not already
exist. Pick a new name for each run; preserve the JSON privately because it can
contain contact and business information. `report` contains counts for the
selected discovery run. `already_known_companies` is the number of matches
against existing companies, not necessarily every duplicate returned by a
provider. Earlier runs that did not record the new/known breakdown show `null`,
not invented counts. Profile failures are per-company failed/cancelled
attempts; items needing review include incomplete and ambiguous profiles.

## Reoon is separate and gated

```bash
sellbird prospecting verify --run-id DISCOVERY_RUN_ID --limit 5
```

This is an explicit, potentially credit-consuming Reoon operation. It runs the
existing strict Czech verifier path, which requires the full reviewed Czech
configuration, a verified source on the business's own domain, no suppression,
and reviewed processor/transfer evidence before disclosing an address to
Reoon. Recipient-specific marketing authorization is a separate requirement
for sending; it is not inferred from a public address and is not required to
research, draft or verify deliverability. Processor review and a genuine
evidence reference are mandatory; they are not created by this command.
Pre-launch research and drafts do not depend on them. `--limit` bounds
companies considered, not verifier calls:
one company can have multiple public addresses. The displayed creation count
does not include refreshed existing contacts or prove that a call occurred.

The strict path records the verdict, timestamp, and verifier in one database
transaction. Historical checks made before provider attribution show
`verification_provider: not_recorded`, rather than falsely claiming Reoon.
Catch-all and inconclusive results are not verified. Reoon establishes only
deliverability, never consent or marketing permission. The command can create
a verified prospect under the existing strict rules; it does not activate or
send. Re-run `prospecting queue` with a **new output filename** to see
subsequent results.

## Safety boundaries

Keep email and daily workflow disabled, follow-ups and risky sending disabled,
the daily cap at five, and approval required. No company, registration number,
privacy URL, consent, processor review, or activation is invented. Do not copy
a draft into the sending Outbox or contact anyone until all separate legal,
recipient-specific, activation and human review requirements are fulfilled.
See [czech-outreach.md](czech-outreach.md) and
[Reoon review](reoon-processor-review.md).
