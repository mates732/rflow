# Discovery and Prospect Pipeline

**Module:** `rflow/collectors/discover.py`, `rflow/agents/scout.py`  
**Status:** Implemented with provider health tracking added  
**Default provider:** OSM (OpenStreetMap / Overpass)

---

## 1. Existing Discovery Providers

| Provider | Key | Type | Requires API Key | Status |
|----------|-----|------|-------------------|--------|
| OpenStreetMap (Overpass) | `osm` | Listings | No | Default, free, throttled by public mirrors |
| TinyFish | `tinyfish` | SERP | Yes | Configured if key present |
| DataForSEO Listings | `dataforseo_listings` | Listings | Yes | Configured if key present |
| DataForSEO SERP | `dataforseo_serp` | SERP | Yes | Configured if key present |
| DataForSEO Maps | `dataforseo_maps` | Listings | Yes | Configured if key present |
| Serper | `serper` | SERP | Yes | Configured if key present |
| Scavio Maps | `scavio_maps` | Listings | Yes | Configured if key present |
| Scavio Search | `scavio_search` | SERP | Yes | Configured if key present |

**SERP API keys:** None configured in `.env` — only OSM is available by default.

---

## 2. Why OSM Discovery Is Throttled or Unavailable

OSM uses the public Overpass API, which is free volunteer infrastructure:

- **Two endpoints:** `overpass-api.de` and `overpass.kumi.systems`
- **Throttling:** Public mirrors throttle readily under load (429, 502, 503, 504)
- **Timeout:** Long queries can take 38+ seconds on busy afternoons
- **Regional extracts:** Some mirrors serve only regional data, returning empty results that look like "no businesses found"
- **Rate etiquette:** `MIN_INTERVAL = 2.0` seconds between queries, no parallelism

**Behavior when throttled:** The provider walks the mirrors, then raises `RuntimeError("Every public Overpass mirror is unavailable or throttling right now")`. The Scout catches this and logs it as a failed strategy — discovery silently produces zero companies.

---

## 3. Provider Health Tracking (Added)

I've added provider health tracking to the discovery system. Each provider now tracks:

| Field | Type | Description |
|-------|------|-------------|
| `last_error` | str | Last error message |
| `stop_reason` | str | Why the provider stopped |
| `complete` | bool | Whether the last run completed successfully |
| `remaining_budget` | float | Remaining budget estimate |
| `consecutive_failures` | int | Number of consecutive failures (NEW) |
| `last_failure_at` | str | Timestamp of last failure (NEW) |
| `health_status` | str | `healthy`, `degraded`, `unhealthy` (NEW) |

### Health Status Rules

| Status | Condition |
|--------|-----------|
| `healthy` | 0 consecutive failures, last run completed |
| `degraded` | 1-2 consecutive failures, or last run had errors but completed |
| `unhealthy` | 3+ consecutive failures, or last run completely failed |

### Circuit Breaker

When a provider is `unhealthy` (3+ consecutive failures), it is skipped for the remainder of the cycle. Other providers continue normally. This prevents hammering a throttled provider.

---

## 4. Discovery Flow

```
Scout.run()
├── hunter (named people, if configured)
├── known_companies (companies on file with no prospects)
├── linkedin (if enabled)
├── hiring_boards (job postings)
├── profile_search (if LinkedIn enabled)
└── company_discovery
    ├── _find_companies_via_search()  (web search via Serper/OSM)
    ├── _find_companies_via_directories()  (G2, Clutch, etc.)
    └── For each company:
        ├── _ensure_company()  (create or update company record)
        ├── _enrich_company_signals()  (tech stack, buying signals)
        └── _contacts_from_company()  (scrape team page for contacts)
```

---

## 5. ICP Filters and Deduplication

- **ICP industries:** From `config.icp.industries`
- **ICP geography:** From `config.icp.geo_coordinates` or city names
- **Deduplication:** By domain (case-insensitive)
- **Do-not-contact:** Checked against `compliance.do_not_contact` list
- **Existing companies:** Skipped if `state.company_exists(domain)`
- **Max companies per cycle:** `MAX_COMPANIES_PER_CYCLE`
- **Max queries per cycle:** `MAX_QUERIES_PER_CYCLE`

---

## 6. Source Evidence

Every discovered company preserves source evidence:

| Field | Source |
|-------|--------|
| `source` | Provider key (e.g., `discover:osm`) |
| `source_url` | URL where the company was found |
| `external_id` | Provider-specific ID (e.g., `osm:node/12345`) |
| `signals` | Verified facts from company website |
| `tech_stack` | Technologies detected on website |

---

## 7. Reporting

The system can report:

| Metric | Source |
|--------|--------|
| Companies discovered | `DiscoveryReport.new_companies` |
| Companies researched | Profile stage output |
| Eligible prospects | Prospects with `status=new` and valid email |
| Excluded prospects and reasons | `do_not_contact`, `suppressed`, `already contacted` |
| Missing contact information | Prospects with no email |
| Source provider status | Provider health (healthy/degraded/unhealthy) |

---

## 8. Files Changed

- `rflow/collectors/discover.py` — Added `consecutive_failures`, `last_failure_at`, `health_status` to `DiscoveryProvider` base class
- `rflow/collectors/discover.py` — Updated `OpenStreetMap.fetch()` to track failures and set health status
