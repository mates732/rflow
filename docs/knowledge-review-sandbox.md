# Isolated knowledge review dashboard

The local review dashboard is a separate, loopback-only application. It uses
`data/knowledge-review-isolated/knowledge-review.sqlite3`, never the regular
Sellbird database, and exposes no mail, AI, campaign, scheduler, or automation
routes. Its private review seed and database are ignored by Git.

Start it from the repository root after installing the project dependencies:

```bash
.venv/bin/python -m sellbird.knowledge_review_sandbox
```

Open `http://127.0.0.1:5567/`, then enter the private token from
`data/knowledge-review-isolated/dashboard-token` in your browser. The token is
not part of the URL and is not sent outside this localhost dashboard. Do not
paste it into chat. Stop the server with `Ctrl+C`.

The first run initializes the isolated database through the current schema
migrations and stages the fourteen current, allowlisted Source of Truth
excerpts as pending and unverified. It refuses to open an existing database
without its sandbox marker, to use the production database path, or to
overwrite a review database after its local seed changes. A changed Source of
Truth excerpt cannot be approved. The Source of Truth file itself is read-only
to this workflow.

The interface records each decision, reviewer name, note, content snapshot,
and source provenance in the isolated database. Approval requires a typed
reviewer name and explicit confirmation. No identity is prefilled. Decisions
in this sandbox do not approve or activate knowledge in the production
database.
