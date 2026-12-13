"""SQLite state manager. All of rFlow's memory lives here.

Concurrency: the DB runs in WAL mode (set persistently at init) so the
dashboard can read while the agent writes. Every connection gets a busy
timeout so concurrent writers wait instead of raising "database is locked".

Migrations: schema changes are applied via a linear, idempotent migration
list tracked with SQLite's ``PRAGMA user_version`` so existing user DBs
upgrade cleanly in place.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import aiosqlite

from rflow.evidence import (
    DEFAULT_FRESHNESS_DAYS,
    VALID_VERIFICATION,
    build_evidence_package,
    classify_source,
    source_domain,
    validate_email_claims,
)
from rflow.models.campaign import Campaign, EmailStep
from rflow.models.company import Company
from rflow.models.conversation import Conversation, Message
from rflow.models.prospect import Prospect
from rflow.paths import PROJECT_ROOT
from rflow.database_config import main_locator, validate_sqlite_path
from rflow.startups import parse_funding

DB_PATH = PROJECT_ROOT / "data" / "rflow.db"


async def _notify_operator(
    event: str,
    reference: str,
    *,
    state=None,
    category: str | None = None,
    company: str = "",
    contact: str = "",
    subject: str = "",
    summary: str = "",
    reason: str = "",
    next_action: str = "",
) -> None:
    from rflow.integrations.telegram import (
        TelegramConfigurationError,
        TelegramDeliveryError,
        notify_operator,
    )
    from rflow.notifications import (
        CATEGORY_BY_EVENT as _CAT_BY_EVENT,
        NotificationService as _NS,
    )

    # Dedup / cooldown when a StateManager instance is provided.
    service = None
    if state is not None:
        try:
            service = _NS(state)
            if not await service.should_notify(event, reference):
                return
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "Notification dedup check failed (event=%s, reference=%s): %s",
                event, reference, exc,
            )

    text = None
    if any([company, contact, subject, summary, reason, next_action]):
        text = _NS.format_message(
            category or _CAT_BY_EVENT.get(event, "system_status"),
            company=company,
            contact=contact,
            subject=subject,
            summary=summary,
            reason=reason,
            next_action=next_action,
            reference=reference,
        )
    try:
        ok = await notify_operator(event, reference, text=text)
        if state is not None and ok:
            await service.record_sent(
                event, reference, category or _CAT_BY_EVENT.get(event, "system_status")
            )
    except (TelegramConfigurationError, TelegramDeliveryError) as exc:
        logger.error(
            "Operator notification failed (event=%s, reference=%s): %s",
            event, reference, exc,
        )
logger = logging.getLogger("rflow.state")


async def _enable_wal(db):
    for attempt in range(5):
        try:
            async with db.execute("PRAGMA journal_mode=WAL") as cursor:
                row = await cursor.fetchone()
            if row is None or row[0].lower() != "wal":
                raise RuntimeError("SQLite refused WAL mode")
            return
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or attempt == 4:
                raise
            logger.warning("SQLite WAL initialization busy; retrying (%d/5)", attempt+1)
            await asyncio.sleep(0.05 * (2 ** attempt))

# How long (seconds) a connection waits on a locked database before failing.
from rflow import storage
from rflow.storage import BUSY_TIMEOUT_SECONDS

# Email statuses the Writer drafts for. Shared with the heartbeat so it only
# chooses write_campaign when there is something the Writer will act on.
WRITABLE_EMAIL_STATUSES = ("verified", "risky")
# Settings key, per prospect: the user emailed them by hand from the
# dashboard. Its value is the status they had before, so undo is exact; its
# presence tells the Sender never to email them as well.
MANUAL_SEND_KEY = "manual_send:"
# Outbox cancel reason for mail the user sent by hand instead; undo restores it.
HAND_SENT_REASON = "sent_by_hand"
# Set when you undo someone's opt-out: rFlow's first reply to them after
# that waits for your approval, even on autopilot. Cleared once it has.
REVIEW_NEXT_REPLY_KEY = "review_next_reply:"
# Outbox error prefix for an email autopilot held for a human (gate.
# autopilot_review): approve-all skips these, they're approved one by one.
HELD_FOR_REVIEW = "held for your review: "
# Set while the heartbeat holds sending because replies couldn't all be read
# (JSON: since, last_seen, reason), so Today and `rflow status` can say so.
SENDS_HELD_KEY = "sends_held"
# Outbox error on a sequence email cancelled because someone else at the
# company replied: one answer from a company stops the cold email to all of it.
COLLEAGUE_REPLIED = "a colleague replied"
# Setting set (to their name) when someone's reply stops their company.
# An out-of-office or a "wrong person" doesn't set it.
COMPANY_STOP_KEY = "company_stop:"
SCOPE_PAUSE_PREFIX = "operator_center.scope_pause:"
# Shared mailbox providers: two people on one aren't colleagues.
FREE_MAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "hotmail.com",
    "outlook.com", "live.com", "msn.com", "aol.com", "icloud.com", "me.com",
    "mac.com", "proton.me", "protonmail.com", "gmx.com", "gmx.de", "web.de",
    "mail.com", "zoho.com", "yandex.com", "yandex.ru", "qq.com", "163.com",
    "comcast.net", "att.net", "verizon.net", "sbcglobal.net", "bellsouth.net",
    "cox.net", "charter.net", "hey.com", "fastmail.com", "pm.me", "rr.com",
    "earthlink.net", "frontier.com", "frontiernet.net", "windstream.net",
    "centurylink.net", "optonline.net", "roadrunner.com", "juno.com",
    "netzero.net", "mindspring.com", "embarqmail.com", "suddenlink.net",
    "yahoo.co.uk", "yahoo.ca", "yahoo.com.au", "hotmail.co.uk", "hotmail.ca",
    "live.co.uk", "live.ca", "btinternet.com", "sky.com", "virginmedia.com",
    "talktalk.net", "ntlworld.com", "shaw.ca", "rogers.com", "sympatico.ca",
    "telus.net", "bigpond.com", "optusnet.com.au", "orange.fr", "free.fr",
    "wanadoo.fr", "laposte.net", "t-online.de", "libero.it", "mail.ru",
    "naver.com", "seznam.cz", "wp.pl", "o2.pl", "tutanota.com", "tuta.io",
})


def _email_domain(alias: str) -> str:
    return f"lower(substr({alias}.email, instr({alias}.email, '@') + 1))"


def _colleagues(p: str, c: str) -> str:
    """SQL: prospect ``c`` works with prospect ``p``. The same company; or,
    when either has no company, the same email domain, never a shared one
    and never one that isn't the known side's own company domain."""
    domain = _email_domain(p)
    free = ", ".join(f"'{d}'" for d in sorted(FREE_MAIL_DOMAINS))
    own = ("(SELECT lower(co.domain) FROM companies co WHERE co.id = {x}.company_id)")
    p_company = f"COALESCE({p}.company_id, '')"
    c_company = f"COALESCE({c}.company_id, '')"
    return (
        f"{c}.id != {p}.id AND ("
        f"({p_company} != '' AND {c_company} = {p_company}) OR "
        f"(({p_company} = '' OR {c_company} = '') "
        f"AND instr({p}.email, '@') > 0 AND {domain} != '' AND {domain} NOT IN ({free}) "
        f"AND {_email_domain(c)} = {domain} "
        f"AND ({p_company} = '' OR {domain} = {own.format(x=p)}) "
        f"AND ({c_company} = '' OR {domain} = {own.format(x=c)})))"
    )


def _company_answered(p: str) -> str:
    """SQL: someone at prospect ``p``'s company has replied."""
    return (f"EXISTS (SELECT 1 FROM prospects c, settings s "
            f"WHERE s.key = '{COMPANY_STOP_KEY}' || c.id AND {_colleagues(p, 'c')})")
# Outbox error on what autopilot had approved when it was turned off.
AUTOPILOT_OFF_REASON = "waiting for you: autopilot was turned off before it went out"
# Outbox error on an approved cold email the compliance check couldn't answer
# for: it was moved back and is tried again then (sender: _retry_later).
RECHECK_PREFIX = "Precleared couldn't check this address; trying again after "
# Outbox error on an approved cold email Precleared answered "unknown" for (a
# fact it couldn't establish): moved back and asked again then, with what
# would settle it (sender: _retry_later).
UNKNOWN_HOLD_PREFIX = "Precleared couldn't settle this address; trying again after "
# Both notes mean "moved back by the check", and are cleared the same way.
MOVED_BACK_PREFIXES = (RECHECK_PREFIX, UNKNOWN_HOLD_PREFIX)
# Outbox errors starting with this: the send was cut off and the email may
# have reached them. Never retried, and counted as rFlow's mail, so the
# dashboard never offers a second one by hand.
MAYBE_SENT_PREFIX = "may have gone out: "
STALE_SENDING_ERROR = (
    MAYBE_SENT_PREFIX + "rFlow stopped in the middle of sending it; check "
    "your Sent folder before emailing them again"
)
# A claimed email still not finished after this long was cut off mid-send (a
# send itself takes seconds, and a whole cycle is stopped after 10 minutes).
# Long enough never to catch another sender's email in flight.
STALE_SENDING_AFTER = timedelta(minutes=15)


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _utcnow() -> datetime:
    """Naive UTC now (matches how timestamps are stored in the DB)."""
    return datetime.now(UTC).replace(tzinfo=None)


def _norm(value: str | None) -> str:
    """Normalize an identity key (email/domain) for dedup: strip + lowercase."""
    return (value or "").strip().lower()


def _normalize_message_id(value: str | None) -> str:
    """Normalize Message-ID syntax for secondary inbound deduplication."""
    return str(value or "").strip().strip("<> \t\r\n").lower()


def _outbox_content_hash(to_email: str, subject: str, body: str) -> str:
    payload = json.dumps(
        [_norm(to_email), str(subject or ""), str(body or "")],
        ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _message_id_tokens(*values: str) -> list[str]:
    tokens = []
    for value in values:
        raw = str(value or "").strip()
        if not raw:
            continue
        parts = [part for part in re.split(r"[\s,]+", raw) if part]
        if not parts:
            continue
        if any(
            ("<" in part or ">" in part)
            and not (
                part.startswith("<") and part.endswith(">")
                and part.count("<") == 1 and part.count(">") == 1
                and len(part) > 2
            )
            for part in parts
        ):
            continue
        tokens.extend(parts)
    return list(dict.fromkeys(tokens))


def _message_id_variants(value: str) -> set[str]:
    token = value.strip()
    bare = token[1:-1] if token.startswith("<") and token.endswith(">") else token
    return {token, bare, f"<{bare}>"}


def _scope_pause_active(raw: str) -> tuple[bool, str]:
    if not raw:
        return False, ""
    try:
        record = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("operator scope pause is corrupt; refusing to guess") from exc
    if (
        not isinstance(record, dict)
        or record.get("paused") is not True
        or not isinstance(record.get("reason"), str)
        or not record["reason"].strip()
    ):
        raise RuntimeError("operator scope pause is invalid; refusing to guess")
    return True, record["reason"].strip()


# ── Schema migrations ─────────────────────────────────────────────────
# Each entry is an idempotent SQL script. The index into this list + 1 is
# the schema version stored in PRAGMA user_version. Never edit or reorder
# released migrations — append new ones.

MIGRATIONS: list[str] = [
    # ── v1: base schema (idempotent, so pre-migration DBs adopt cleanly) ──
    """
    CREATE TABLE IF NOT EXISTS companies (
        id TEXT PRIMARY KEY,
        name TEXT DEFAULT '',
        domain TEXT DEFAULT '',
        website TEXT DEFAULT '',
        description TEXT DEFAULT '',
        industry TEXT DEFAULT '',
        company_size TEXT DEFAULT '',
        location TEXT DEFAULT '',
        source TEXT DEFAULT '',
        source_url TEXT DEFAULT '',
        notes TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS prospects (
        id TEXT PRIMARY KEY,
        company_id TEXT DEFAULT '' REFERENCES companies(id),
        first_name TEXT DEFAULT '',
        last_name TEXT DEFAULT '',
        email TEXT DEFAULT '',
        email_verified INTEGER DEFAULT 0,
        phone TEXT DEFAULT '',
        phone_verified INTEGER DEFAULT 0,
        linkedin_url TEXT DEFAULT '',
        title TEXT DEFAULT '',
        seniority TEXT DEFAULT '',
        department TEXT DEFAULT '',
        source TEXT DEFAULT '',
        source_url TEXT DEFAULT '',
        status TEXT DEFAULT 'new',
        score INTEGER DEFAULT 0,
        personalization_notes TEXT DEFAULT '',
        company TEXT DEFAULT '',
        industry TEXT DEFAULT '',
        company_size TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS campaigns (
        id TEXT PRIMARY KEY,
        name TEXT DEFAULT '',
        channel TEXT DEFAULT 'email',
        instantly_campaign_id TEXT DEFAULT '',
        sequence_json TEXT DEFAULT '[]',
        prospect_ids_json TEXT DEFAULT '[]',
        status TEXT DEFAULT 'draft',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS conversations (
        id TEXT PRIMARY KEY,
        prospect_id TEXT REFERENCES prospects(id),
        campaign_id TEXT DEFAULT '',
        channel TEXT DEFAULT 'email',
        thread_json TEXT DEFAULT '[]',
        intent TEXT DEFAULT '',
        stage TEXT DEFAULT 'initial_outreach',
        status TEXT DEFAULT 'open',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS feedback (
        id TEXT PRIMARY KEY,
        entity_type TEXT DEFAULT '',
        entity_id TEXT DEFAULT '',
        comment TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS actions (
        id TEXT PRIMARY KEY,
        action_type TEXT,
        agent TEXT,
        details_json TEXT DEFAULT '{}',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS usage_log (
        id TEXT PRIMARY KEY,
        date TEXT UNIQUE,
        claude_calls INTEGER DEFAULT 0,
        usage_percent REAL DEFAULT 0.0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS processed_replies (
        reply_id TEXT PRIMARY KEY,
        processed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE INDEX IF NOT EXISTS idx_companies_domain ON companies(domain);
    CREATE INDEX IF NOT EXISTS idx_prospects_company_id ON prospects(company_id);
    CREATE INDEX IF NOT EXISTS idx_prospects_status ON prospects(status);
    CREATE INDEX IF NOT EXISTS idx_prospects_email ON prospects(email);
    CREATE INDEX IF NOT EXISTS idx_campaigns_status ON campaigns(status);
    CREATE INDEX IF NOT EXISTS idx_conversations_status ON conversations(status);
    CREATE INDEX IF NOT EXISTS idx_feedback_entity ON feedback(entity_type, entity_id);
    CREATE INDEX IF NOT EXISTS idx_usage_date ON usage_log(date);
    """,
    # ── v2: normalize identity keys, dedup, uniqueness, hot-path indexes ──
    """
    -- Normalize emails/domains so uniqueness is case-insensitive going forward.
    UPDATE prospects SET email = LOWER(TRIM(email)) WHERE email != LOWER(TRIM(email));
    UPDATE companies SET domain = LOWER(TRIM(domain)) WHERE domain != LOWER(TRIM(domain));

    -- Dedup existing rows (keep the earliest) so unique indexes can be built.
    DELETE FROM prospects WHERE email != '' AND rowid NOT IN (
        SELECT MIN(rowid) FROM prospects WHERE email != '' GROUP BY email
    );
    DELETE FROM prospects WHERE linkedin_url != '' AND rowid NOT IN (
        SELECT MIN(rowid) FROM prospects WHERE linkedin_url != '' GROUP BY linkedin_url
    );
    DELETE FROM companies WHERE domain != '' AND rowid NOT IN (
        SELECT MIN(rowid) FROM companies WHERE domain != '' GROUP BY domain
    );

    -- Enforce uniqueness at the DB level (partial: blank values allowed).
    CREATE UNIQUE INDEX IF NOT EXISTS uq_prospects_email
        ON prospects(email) WHERE email != '';
    CREATE UNIQUE INDEX IF NOT EXISTS uq_prospects_linkedin
        ON prospects(linkedin_url) WHERE linkedin_url != '';
    CREATE UNIQUE INDEX IF NOT EXISTS uq_companies_domain
        ON companies(domain) WHERE domain != '';

    -- Hot-path indexes: campaign stats subqueries, reply handling, dedup checks.
    CREATE INDEX IF NOT EXISTS idx_conversations_campaign_id ON conversations(campaign_id);
    CREATE INDEX IF NOT EXISTS idx_conversations_prospect_id ON conversations(prospect_id);
    CREATE INDEX IF NOT EXISTS idx_conversations_intent ON conversations(intent);
    CREATE INDEX IF NOT EXISTS idx_prospects_name_company
        ON prospects(LOWER(first_name), LOWER(last_name), LOWER(company));
    CREATE INDEX IF NOT EXISTS idx_prospects_status_updated ON prospects(status, updated_at);
    CREATE INDEX IF NOT EXISTS idx_actions_created_at ON actions(created_at);
    """,
    # ── v3: per-call usage accounting (tokens, cost, attribution) ──
    """
    CREATE TABLE IF NOT EXISTS usage_events (
        id TEXT PRIMARY KEY,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        agent TEXT DEFAULT '',
        task TEXT DEFAULT '',
        session_id TEXT DEFAULT '',
        request_key TEXT DEFAULT '',
        model TEXT DEFAULT '',
        input_tokens INTEGER DEFAULT 0,
        output_tokens INTEGER DEFAULT 0,
        cache_read_tokens INTEGER DEFAULT 0,
        cache_creation_tokens INTEGER DEFAULT 0,
        cost_usd REAL DEFAULT 0.0,
        duration_ms INTEGER DEFAULT 0,
        num_turns INTEGER DEFAULT 0,
        is_error INTEGER DEFAULT 0,
        source TEXT DEFAULT 'result_json'
    );

    CREATE INDEX IF NOT EXISTS idx_usage_events_created ON usage_events(created_at);
    CREATE INDEX IF NOT EXISTS idx_usage_events_agent ON usage_events(agent);
    CREATE INDEX IF NOT EXISTS idx_usage_events_session ON usage_events(session_id);
    -- Transcript-backfilled rows carry a request_key; uniqueness makes
    -- reconciliation idempotent (INSERT OR IGNORE).
    CREATE UNIQUE INDEX IF NOT EXISTS uq_usage_events_request
        ON usage_events(request_key) WHERE request_key != '';
    """,
    # ── v4: honest email statuses + per-domain pattern cache ──
    """
    -- verified: a provider confirmed the mailbox exists
    -- risky:    catch-all / accept-all domain — sendable only in low volume
    -- guess:    pattern guess, never verified — never auto-sent
    -- invalid:  provider said undeliverable
    ALTER TABLE prospects ADD COLUMN email_status TEXT DEFAULT '';

    -- Backfill: the old email_verified flag over-reported (pattern guesses
    -- at any MX-bearing domain were marked verified), so every existing
    -- address is downgraded to an honest 'guess' and must re-verify.
    UPDATE prospects SET email_status = 'guess', email_verified = 0
        WHERE email != '';

    CREATE TABLE IF NOT EXISTS email_patterns (
        domain TEXT PRIMARY KEY,
        pattern TEXT DEFAULT '',
        source TEXT DEFAULT '',
        confidence REAL DEFAULT 0.0,
        mx_type TEXT DEFAULT '',
        is_catch_all INTEGER DEFAULT -1,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """,
    # ── v5: buying signals on companies (tech stack, hiring, etc.) ──
    """
    ALTER TABLE companies ADD COLUMN tech_stack_json TEXT DEFAULT '[]';
    ALTER TABLE companies ADD COLUMN signals_json TEXT DEFAULT '[]';
    """,
    # ── v6: outbox (approval ladder + native sending) and settings KV ──
    """
    -- Every outgoing email becomes an outbox row first. Status ladder:
    --   pending_review -> approved -> sent
    --   (or rejected / cancelled / failed)
    -- The unique index on (campaign_id, prospect_id, step) is the
    -- double-send guard: retries and re-stages physically cannot
    -- duplicate a send.
    CREATE TABLE IF NOT EXISTS outbox (
        id TEXT PRIMARY KEY,
        campaign_id TEXT DEFAULT '',
        prospect_id TEXT DEFAULT '',
        conversation_id TEXT DEFAULT '',
        step INTEGER DEFAULT 1,
        kind TEXT DEFAULT 'sequence',
        to_email TEXT DEFAULT '',
        subject TEXT DEFAULT '',
        body TEXT DEFAULT '',
        status TEXT DEFAULT 'pending_review',
        send_at TIMESTAMP,
        sent_at TIMESTAMP,
        provider TEXT DEFAULT '',
        message_id TEXT DEFAULT '',
        thread_ref TEXT DEFAULT '',
        in_reply_to TEXT DEFAULT '',
        error TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    CREATE UNIQUE INDEX IF NOT EXISTS uq_outbox_campaign_step
        ON outbox(campaign_id, prospect_id, step)
        WHERE campaign_id != '' AND kind = 'sequence';
    CREATE INDEX IF NOT EXISTS idx_outbox_status_send_at ON outbox(status, send_at);
    CREATE INDEX IF NOT EXISTS idx_outbox_prospect ON outbox(prospect_id);

    -- Revision history for outbox drafts: every edit is recorded so the
    -- operator can see what changed and approvals can be invalidated.
    CREATE TABLE IF NOT EXISTS outbox_revisions (
        id TEXT PRIMARY KEY,
        outbox_id TEXT NOT NULL,
        old_subject TEXT DEFAULT '',
        new_subject TEXT DEFAULT '',
        old_body TEXT DEFAULT '',
        new_body TEXT DEFAULT '',
        old_to_email TEXT DEFAULT '',
        new_to_email TEXT DEFAULT '',
        reason TEXT DEFAULT '',
        actor TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (outbox_id) REFERENCES outbox(id)
    );
    CREATE INDEX IF NOT EXISTS idx_outbox_revisions_outbox ON outbox_revisions(outbox_id);

    -- Test delivery records: isolates test sends from real prospect delivery.
    -- The prospect's address is never used as the SMTP recipient.
    CREATE TABLE IF NOT EXISTS test_deliveries (
        id TEXT PRIMARY KEY,
        outbox_id TEXT NOT NULL,
        prospect_id TEXT NOT NULL,
        intended_prospect_email TEXT NOT NULL,
        actual_smtp_recipient TEXT NOT NULL,
        test_recipient_source TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        subject TEXT DEFAULT '',
        body TEXT DEFAULT '',
        status TEXT DEFAULT 'prepared',
        smtp_result TEXT,
        sent_at TIMESTAMP,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (outbox_id) REFERENCES outbox(id)
    );
    CREATE INDEX IF NOT EXISTS idx_test_deliveries_outbox ON test_deliveries(outbox_id);
    CREATE INDEX IF NOT EXISTS idx_test_deliveries_idempotency ON test_deliveries(idempotency_key);

    -- Simple key/value store for operational flags (kill switch, counters).
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT DEFAULT '',
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """,
    # ── v7: observation model — every fact is a row, never a column ──
    """
    -- The governed vocabulary. A collector may only emit a code that exists
    -- here (enforced by the observations FK), so a typo fails loudly instead
    -- of quietly inventing a junk signal. `status` is the user-confirmation
    -- gate: rFlow PROPOSES signals, the user confirms which ones to
    -- prospect against, and only confirmed signals get collected.
    CREATE TABLE IF NOT EXISTS signal_codes (
        code TEXT PRIMARY KEY,
        label TEXT DEFAULT '',
        description TEXT DEFAULT '',
        category TEXT DEFAULT '',
        value_type TEXT DEFAULT 'text',
        collector TEXT DEFAULT '',
        cost_note TEXT DEFAULT '',
        status TEXT DEFAULT 'proposed',
        confidence_floor REAL DEFAULT 0.0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

    -- One row per fact. Confidence and provenance travel WITH the fact, and
    -- re-observing the same signal over time is a free time series.
    CREATE TABLE IF NOT EXISTS observations (
        id TEXT PRIMARY KEY,
        company_id TEXT DEFAULT '',
        prospect_id TEXT DEFAULT '',
        signal_code TEXT NOT NULL,
        collector TEXT DEFAULT '',
        value_num REAL,
        value_text TEXT DEFAULT '',
        confidence REAL DEFAULT 1.0,
        evidence_url TEXT DEFAULT '',
        observed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        run_id TEXT DEFAULT ''
    );

    CREATE INDEX IF NOT EXISTS idx_obs_company ON observations(company_id);
    CREATE INDEX IF NOT EXISTS idx_obs_signal ON observations(signal_code);
    CREATE INDEX IF NOT EXISTS idx_obs_company_signal
        ON observations(company_id, signal_code, observed_at);
    CREATE INDEX IF NOT EXISTS idx_obs_run ON observations(run_id);

    -- The governed-vocabulary guarantee. A trigger (not a foreign key) so it
    -- holds regardless of the per-connection foreign_keys pragma, and applies
    -- only here: the legacy tables default several id columns to '' and would
    -- break under blanket FK enforcement.
    CREATE TRIGGER IF NOT EXISTS trg_observations_signal_known
    BEFORE INSERT ON observations
    FOR EACH ROW
    WHEN NEW.signal_code NOT IN (SELECT code FROM signal_codes)
    BEGIN
        SELECT RAISE(ABORT, 'unknown signal_code: not in signal_codes vocabulary');
    END;

    -- A log of what ran, when, how much it produced and cost. Purely a
    -- record: spend is capped inside the collector, never here.
    CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY,
        stage TEXT DEFAULT '',
        status TEXT DEFAULT 'running',
        provider TEXT DEFAULT '',
        records INTEGER DEFAULT 0,
        cost_usd REAL DEFAULT 0.0,
        params_json TEXT DEFAULT '{}',
        error TEXT DEFAULT '',
        started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        ended_at TIMESTAMP
    );

    CREATE INDEX IF NOT EXISTS idx_runs_stage_started ON runs(stage, started_at);
    """,
    # ── v8: discovery — entity resolution for businesses without a website ──
    """
    -- The best prospect for anyone selling websites is a business that has
    -- none, so `domain` cannot be the only identity key. `external_id` holds
    -- the provider's stable id ("dataforseo:ChIJ...", "osm:node/123") and is
    -- what dedups a re-run for those records.
    ALTER TABLE companies ADD COLUMN external_id TEXT DEFAULT '';
    ALTER TABLE companies ADD COLUMN phone TEXT DEFAULT '';

    CREATE UNIQUE INDEX IF NOT EXISTS uq_companies_external
        ON companies(external_id) WHERE external_id != '';
    """,

    # ── v9: track prospect-backfill attempts on known companies ──
    """
    -- Without this, a company that gets scraped for contacts and comes up
    -- empty (no team page, site blocked, etc.) is indistinguishable from one
    -- never attempted, so the backfill pass would retry the same handful of
    -- companies forever instead of rotating through the rest.
    ALTER TABLE companies ADD COLUMN prospects_checked_at TIMESTAMP DEFAULT NULL;
    """,

    # ── v10: same fix, for the profile collector ──
    """
    -- The profile collector only ever wrote an observation on a SUCCESSFUL
    -- fetch; an unreachable site produced zero rows despite the code's own
    -- comment claiming "a failure IS an observation." Staleness was judged
    -- purely from observations, so an unreachable company never looked
    -- checked and the same handful got retried every cycle forever.
    -- Backfill from existing observations so already-profiled companies
    -- aren't treated as unchecked just because this column is new.
    ALTER TABLE companies ADD COLUMN profile_checked_at TIMESTAMP DEFAULT NULL;

    UPDATE companies SET profile_checked_at = (
        SELECT MAX(observed_at) FROM observations
        WHERE observations.company_id = companies.id
          AND observations.collector = 'profile'
    ) WHERE id IN (
        SELECT DISTINCT company_id FROM observations WHERE collector = 'profile'
    );
    """,
    # ── v11: which subscription each call ran on (claude | codex) ──
    """
    -- Every row before this migration was a Claude call.
    ALTER TABLE usage_events ADD COLUMN provider TEXT DEFAULT 'claude';
    CREATE INDEX IF NOT EXISTS idx_usage_events_provider ON usage_events(provider);

    -- claude_calls keeps meaning Claude calls; Codex calls count separately
    -- so one subscription's budget never consumes the other's.
    ALTER TABLE usage_log ADD COLUMN codex_calls INTEGER DEFAULT 0;
    """,
    # ── v12: look actions up by type (opt-out history, undone opt-outs) ──
    """
    CREATE INDEX IF NOT EXISTS idx_actions_type_created ON actions(action_type, created_at);
    """,
    # ── v13: who approved an outbox row: 'you' (a human), 'autopilot',
    # 'earlier' (approved before this was recorded), '' (not approved) ──
    """
    ALTER TABLE outbox ADD COLUMN approved_by TEXT DEFAULT '';
    UPDATE outbox SET approved_by = 'earlier' WHERE status IN ('approved', 'sending');
    """,
    # ── v14: each recipient's time zone, for the send window ──
    """
    -- An IANA name such as 'Europe/Oslo', worked out once from what rFlow
    -- knows about the recipient. Empty until then.
    ALTER TABLE prospects ADD COLUMN timezone TEXT DEFAULT '';
    """,
    # ── v15: suppressions ──
    # Addresses and whole domains that are never emailed, whoever asks:
    # opt-outs, bounces, complaints, and what the user (or their agent)
    # adds. A suppressed domain covers its subdomains. Only the user removes
    # one. compliance.do_not_contact in rflow.yaml is the hand-kept list;
    # this is the one rFlow keeps itself.
    """
    CREATE TABLE IF NOT EXISTS suppressions (id TEXT PRIMARY KEY, kind TEXT NOT NULL,
      value TEXT NOT NULL, reason TEXT DEFAULT 'manual', source TEXT DEFAULT '',
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    CREATE UNIQUE INDEX IF NOT EXISTS uq_suppressions_kind_value ON suppressions(kind, value);
    """,
    # ── v16: several sending inboxes ──
    # Inboxes the user already owns, besides the main mailbox (channels.email
    # .provider). The main mailbox is never a row: an outbox row or
    # conversation with mailbox_id '' is the main mailbox's, so an install
    # with one inbox is unchanged. Sign-ins and passwords live in the system
    # keychain; credential_ref names the entry and settings_json keeps only
    # public server settings. A campaign with rows in campaign_mailboxes
    # sends from those inboxes only ('' = the main mailbox).
    """
    CREATE TABLE IF NOT EXISTS mailboxes (id TEXT PRIMARY KEY, address TEXT NOT NULL UNIQUE,
      display_name TEXT DEFAULT '', provider TEXT NOT NULL, connection TEXT NOT NULL,
      state TEXT DEFAULT 'active', paused_reason TEXT DEFAULT '', cap_override INTEGER,
      credential_ref TEXT DEFAULT '', settings_json TEXT DEFAULT '{}',
      warmup_started_at TIMESTAMP, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS campaign_mailboxes (campaign_id TEXT NOT NULL,
      mailbox_id TEXT NOT NULL, PRIMARY KEY (campaign_id, mailbox_id));
    ALTER TABLE outbox ADD COLUMN mailbox_id TEXT DEFAULT '';
    ALTER TABLE conversations ADD COLUMN mailbox_id TEXT DEFAULT '';
    CREATE INDEX IF NOT EXISTS idx_outbox_mailbox_sent ON outbox(mailbox_id, status, sent_at);
    """,
    """
    ALTER TABLE runs ADD COLUMN heartbeat_at TIMESTAMP;
    ALTER TABLE runs ADD COLUMN owner_pid INTEGER DEFAULT 0;
    ALTER TABLE runs ADD COLUMN owner_host TEXT DEFAULT '';
    ALTER TABLE runs ADD COLUMN attempted INTEGER DEFAULT 0;
    ALTER TABLE runs ADD COLUMN succeeded INTEGER DEFAULT 0;
    ALTER TABLE runs ADD COLUMN failed INTEGER DEFAULT 0;
    ALTER TABLE runs ADD COLUMN review INTEGER DEFAULT 0;
    CREATE TABLE discovery_sources (
      company_id TEXT NOT NULL, run_id TEXT NOT NULL, query TEXT NOT NULL,
      source_url TEXT NOT NULL, provider TEXT NOT NULL, title TEXT DEFAULT '',
      snippet TEXT DEFAULT '', relevance TEXT DEFAULT 'review',
      query_location TEXT DEFAULT '',
      observed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY (company_id, run_id, query, source_url));
    CREATE TABLE profile_attempts (
      id TEXT PRIMARY KEY, company_id TEXT NOT NULL, run_id TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'running', reachable INTEGER DEFAULT 0,
      identity_status TEXT DEFAULT 'unknown', contact_count INTEGER DEFAULT 0,
      source_url TEXT DEFAULT '', error TEXT DEFAULT '',
      started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, ended_at TIMESTAMP);
    CREATE INDEX idx_profile_attempts_company ON profile_attempts(company_id, started_at);
    """,
    # v18: opt-in Czech outreach evidence and conservative send reservations.
    """
    CREATE TABLE outreach_authorizations (
      id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL, evidence_json TEXT NOT NULL,
      updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    CREATE INDEX idx_outreach_authorizations_email ON outreach_authorizations(email, id);
    CREATE TABLE outreach_email_checks (
      company_id TEXT NOT NULL, email TEXT NOT NULL, source_url TEXT NOT NULL,
      syntax_valid INTEGER NOT NULL, domain_valid INTEGER NOT NULL,
      verdict TEXT NOT NULL, checked_at TEXT NOT NULL,
      PRIMARY KEY (company_id, email));
    CREATE TABLE outreach_send_attempts (
      outbox_id TEXT PRIMARY KEY, company_id TEXT NOT NULL UNIQUE,
      day TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'attempted',
      error TEXT DEFAULT '', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE outreach_policy (
      id INTEGER PRIMARY KEY CHECK(id=1),
      czech_required INTEGER NOT NULL DEFAULT 0 CHECK(czech_required IN (0,1)),
      activation_json TEXT NOT NULL DEFAULT '');
    INSERT INTO outreach_policy(id) VALUES(1);
    CREATE TRIGGER outreach_policy_no_downgrade BEFORE UPDATE OF czech_required ON outreach_policy
      WHEN OLD.czech_required=1 AND NEW.czech_required=0
      BEGIN SELECT RAISE(ABORT, 'Czech outreach policy cannot be downgraded'); END;
    CREATE TRIGGER outreach_policy_no_delete BEFORE DELETE ON outreach_policy
      BEGIN SELECT RAISE(ABORT, 'Outreach policy cannot be deleted'); END;
    """,
    # v19: durable inbox sync, read state, and operator knowledge base.
    """
    CREATE TABLE IF NOT EXISTS inbox_messages (
      id TEXT PRIMARY KEY, mailbox_id TEXT NOT NULL DEFAULT '',
      provider_id TEXT NOT NULL, from_email TEXT NOT NULL DEFAULT '',
      subject TEXT NOT NULL DEFAULT '', body TEXT NOT NULL DEFAULT '',
      message_id TEXT NOT NULL DEFAULT '', in_reply_to TEXT NOT NULL DEFAULT '',
      thread_ref TEXT NOT NULL DEFAULT '', received_at TEXT NOT NULL DEFAULT '',
      is_bounce INTEGER NOT NULL DEFAULT 0, headers_json TEXT NOT NULL DEFAULT '{}',
      folder TEXT NOT NULL DEFAULT 'inbox', is_read INTEGER NOT NULL DEFAULT 0,
      category TEXT NOT NULL DEFAULT 'unknown', analysis_json TEXT NOT NULL DEFAULT '{}',
      prospect_id TEXT NOT NULL DEFAULT '', conversation_id TEXT NOT NULL DEFAULT '',
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
      updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
      UNIQUE(mailbox_id, provider_id));
    CREATE INDEX IF NOT EXISTS idx_inbox_messages_folder_date
      ON inbox_messages(folder, received_at);
    CREATE INDEX IF NOT EXISTS idx_inbox_messages_sender
      ON inbox_messages(from_email, received_at);
    CREATE TABLE IF NOT EXISTS inbox_sync_runs (
      id TEXT PRIMARY KEY, mailbox_id TEXT NOT NULL DEFAULT '',
      status TEXT NOT NULL, received_count INTEGER NOT NULL DEFAULT 0,
      error TEXT NOT NULL DEFAULT '', started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
      completed_at TIMESTAMP);
    CREATE TABLE IF NOT EXISTS knowledge_entries (
      id TEXT PRIMARY KEY, title TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'general',
      content TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0,
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
      updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
    CREATE INDEX IF NOT EXISTS idx_knowledge_entries_approved
      ON knowledge_entries(approved, category);
    """,
    # v20: retryable inbound safety processing without losing provider messages.
    """
    ALTER TABLE inbox_messages ADD COLUMN processed INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE inbox_messages ADD COLUMN process_error TEXT NOT NULL DEFAULT '';
    """,
    # v21: cap automatic retries for failed inbound safety processing.
    """
    ALTER TABLE inbox_messages ADD COLUMN process_attempts INTEGER NOT NULL DEFAULT 0;
    """,
    # v22: retry Claude analysis separately from inbound safety processing.
    """
    ALTER TABLE inbox_messages ADD COLUMN analysis_attempts INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE inbox_messages ADD COLUMN analysis_error TEXT NOT NULL DEFAULT '';
    """,
    # v23: metadata-only index of operator-allowlisted project sources.
    """
    CREATE TABLE IF NOT EXISTS project_file_sources (
      path TEXT PRIMARY KEY, indexed_at TEXT NOT NULL,
      file_size INTEGER NOT NULL DEFAULT 0, sha256 TEXT NOT NULL DEFAULT '',
      modified_ns INTEGER NOT NULL DEFAULT 0,
      status TEXT NOT NULL DEFAULT 'indexed', error TEXT NOT NULL DEFAULT '');
    CREATE INDEX IF NOT EXISTS idx_project_file_sources_status
      ON project_file_sources(status, indexed_at);
    """,
    # v24: retain inbound recipient headers for operator review.
    """
    ALTER TABLE inbox_messages ADD COLUMN to_email TEXT NOT NULL DEFAULT '';
    """,
    # v25: durable dual-review audit and operator-approved reply pilot tracking.
    """
    CREATE TABLE IF NOT EXISTS inbox_reply_reviews (
      message_id TEXT NOT NULL, attempt INTEGER NOT NULL,
      conversation_id TEXT NOT NULL DEFAULT '',
      generation_model TEXT NOT NULL DEFAULT '',
      review_model TEXT NOT NULL DEFAULT '',
      generation_prompt_version TEXT NOT NULL DEFAULT '',
      review_prompt_version TEXT NOT NULL DEFAULT '',
      category TEXT NOT NULL DEFAULT 'unknown',
      source_ids_json TEXT NOT NULL DEFAULT '[]',
      generation_status TEXT NOT NULL DEFAULT 'ok',
      generation_confidence REAL NOT NULL DEFAULT 0,
      generation_summary TEXT NOT NULL DEFAULT '',
      generation_reason TEXT NOT NULL DEFAULT '',
      decision TEXT NOT NULL DEFAULT 'REVIEW',
      confidence REAL NOT NULL DEFAULT 0,
      checks_json TEXT NOT NULL DEFAULT '{}',
      issues_json TEXT NOT NULL DEFAULT '[]',
      required_changes_json TEXT NOT NULL DEFAULT '[]',
      reasoning_summary TEXT NOT NULL DEFAULT '',
      draft_sha256 TEXT NOT NULL DEFAULT '',
      outbox_id TEXT NOT NULL DEFAULT '',
      pilot_id TEXT NOT NULL DEFAULT '',
      operator_decision TEXT NOT NULL DEFAULT '',
      pilot_eligible INTEGER NOT NULL DEFAULT 0,
      smtp_result TEXT NOT NULL DEFAULT '',
      sent_at TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY(message_id, attempt));
    CREATE INDEX IF NOT EXISTS idx_inbox_reply_reviews_recent
      ON inbox_reply_reviews(created_at);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_inbox_reply_reviews_outbox
      ON inbox_reply_reviews(outbox_id) WHERE outbox_id != '';
    """,
    # ── v26: persistent, operator-controlled acquisition jobs ──
    """
    CREATE TABLE IF NOT EXISTS acquisition_jobs (
      id TEXT PRIMARY KEY,
      status TEXT NOT NULL CHECK(status IN
        ('running', 'paused', 'completed', 'failed', 'cancelled')),
      stage TEXT NOT NULL,
      progress_json TEXT NOT NULL DEFAULT '{}',
      result_json TEXT NOT NULL DEFAULT '{}',
      error TEXT NOT NULL DEFAULT '',
      worker_pid INTEGER NOT NULL DEFAULT 0,
      worker_active INTEGER NOT NULL DEFAULT 1 CHECK(worker_active IN (0,1)),
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      finished_at TEXT NOT NULL DEFAULT '');
    CREATE INDEX IF NOT EXISTS idx_acquisition_jobs_recent
      ON acquisition_jobs(created_at DESC);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_acquisition_jobs_single_active
      ON acquisition_jobs((1)) WHERE worker_active=1;
    """,
    # ── v27: AI cost control — model pricing, budgets, reservations ──
    """
    CREATE TABLE IF NOT EXISTS ai_model_pricing (
        id TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        input_per_1m_usd REAL NOT NULL DEFAULT 0,
        output_per_1m_usd REAL NOT NULL DEFAULT 0,
        cached_input_per_1m_usd REAL NOT NULL DEFAULT 0,
        currency TEXT NOT NULL DEFAULT 'USD',
        effective_from TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        source TEXT DEFAULT '',
        UNIQUE(provider, model)
    );
    CREATE INDEX IF NOT EXISTS idx_ai_model_pricing_provider
        ON ai_model_pricing(provider, model);

    CREATE TABLE IF NOT EXISTS ai_budget_config (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS ai_budget_reservations (
        id TEXT PRIMARY KEY,
        job_id TEXT DEFAULT '',
        company_id TEXT DEFAULT '',
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        reserved_usd REAL NOT NULL DEFAULT 0,
        used_usd REAL NOT NULL DEFAULT 0,
        released_usd REAL NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        reconciled_at TEXT DEFAULT '',
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_ai_budget_reservations_job
        ON ai_budget_reservations(job_id);
    CREATE INDEX IF NOT EXISTS idx_ai_budget_reservations_company
        ON ai_budget_reservations(company_id);
    CREATE INDEX IF NOT EXISTS idx_ai_budget_reservations_created
        ON ai_budget_reservations(created_at);

    CREATE TABLE IF NOT EXISTS ai_cost_control_state (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    """,
    # ── v28: traceable knowledge provenance and explicit review state ──
    """
    ALTER TABLE knowledge_entries ADD COLUMN source_ref TEXT NOT NULL DEFAULT '';
    ALTER TABLE knowledge_entries ADD COLUMN source_path TEXT NOT NULL DEFAULT '';
    ALTER TABLE knowledge_entries ADD COLUMN source_section TEXT NOT NULL DEFAULT '';
    ALTER TABLE knowledge_entries ADD COLUMN source_sha256 TEXT NOT NULL DEFAULT '';
    ALTER TABLE knowledge_entries ADD COLUMN ingested_at TEXT NOT NULL DEFAULT '';
    ALTER TABLE knowledge_entries ADD COLUMN verification_status TEXT NOT NULL DEFAULT 'unverified';
    ALTER TABLE knowledge_entries ADD COLUMN review_status TEXT NOT NULL DEFAULT 'pending';
    ALTER TABLE knowledge_entries ADD COLUMN reviewed_at TEXT NOT NULL DEFAULT '';
    ALTER TABLE knowledge_entries ADD COLUMN reviewed_by TEXT NOT NULL DEFAULT '';
    UPDATE knowledge_entries SET approved=0, review_status='pending'
      WHERE approved=1 AND source_ref='';
    CREATE INDEX IF NOT EXISTS idx_knowledge_entries_review
      ON knowledge_entries(review_status, category);
    """,
    # ── v29: signed telephony call summaries and idempotent event intake ──
    """
    CREATE TABLE IF NOT EXISTS telephony_call_events (
      source TEXT NOT NULL,
      event_id TEXT NOT NULL,
      payload_sha256 TEXT NOT NULL,
      prospect_id TEXT NOT NULL,
      conversation_id TEXT NOT NULL,
      call_started_at TEXT NOT NULL,
      call_ended_at TEXT NOT NULL DEFAULT '',
      outcome TEXT NOT NULL DEFAULT 'unknown',
      callback_requested INTEGER NOT NULL DEFAULT 0,
      callback_window TEXT NOT NULL DEFAULT '',
      human_requested INTEGER NOT NULL DEFAULT 0,
      received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY (source, event_id)
    );
    CREATE INDEX IF NOT EXISTS idx_telephony_call_events_received
      ON telephony_call_events(received_at);
    CREATE INDEX IF NOT EXISTS idx_telephony_call_events_conversation
      ON telephony_call_events(conversation_id);
    """,
    # ── v30: append-only knowledge review snapshots ──
    """
    CREATE TABLE IF NOT EXISTS knowledge_review_history (
        id TEXT PRIMARY KEY,
        entry_id TEXT NOT NULL,
        decision TEXT NOT NULL CHECK(
            decision IN (
                'approved', 'rejected', 'needs_revision', 'pending', 'edited',
                'legacy_snapshot'
            )
        ),
        reviewed_by TEXT NOT NULL,
        reviewed_at TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL,
        category TEXT NOT NULL,
        content TEXT NOT NULL,
        content_sha256 TEXT NOT NULL,
        source_ref TEXT NOT NULL,
        source_path TEXT NOT NULL,
        source_section TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        verification_status TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_knowledge_review_history_entry
      ON knowledge_review_history(entry_id, reviewed_at, id);
    """,
    # ── v31: normalized contacts, durable history import, and send evidence ──
    """
    ALTER TABLE prospects ADD COLUMN contact_id TEXT DEFAULT '';
    ALTER TABLE prospects ADD COLUMN source_lead_id TEXT DEFAULT '';
    ALTER TABLE companies ADD COLUMN identity_status TEXT NOT NULL DEFAULT 'unverified';
    ALTER TABLE companies ADD COLUMN domain_verified INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE conversations ADD COLUMN company_id TEXT DEFAULT '';
    ALTER TABLE conversations ADD COLUMN contact_id TEXT DEFAULT '';
    ALTER TABLE outbox ADD COLUMN approved_recipient TEXT DEFAULT '';
    ALTER TABLE outbox ADD COLUMN content_sha256 TEXT DEFAULT '';
    ALTER TABLE outbox ADD COLUMN approved_content_sha256 TEXT DEFAULT '';
    ALTER TABLE outbox ADD COLUMN delivery_state TEXT NOT NULL DEFAULT 'not_sent';
    ALTER TABLE outbox ADD COLUMN references_header TEXT NOT NULL DEFAULT '';
    ALTER TABLE inbox_messages ADD COLUMN uidvalidity TEXT NOT NULL DEFAULT '';
    ALTER TABLE inbox_messages ADD COLUMN uid TEXT NOT NULL DEFAULT '';
    CREATE UNIQUE INDEX IF NOT EXISTS uq_inbox_messages_imap_uid
      ON inbox_messages(mailbox_id,folder,uidvalidity,uid) WHERE uid!='';
    CREATE INDEX IF NOT EXISTS idx_inbox_messages_mailbox_message_id
      ON inbox_messages(mailbox_id,message_id) WHERE message_id!='';
    ALTER TABLE outreach_authorizations ADD COLUMN company_id TEXT NOT NULL DEFAULT '';
    ALTER TABLE suppressions ADD COLUMN active INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE outreach_authorizations ADD COLUMN status TEXT NOT NULL DEFAULT 'unverified';
    ALTER TABLE outreach_authorizations ADD COLUMN recipient_email TEXT NOT NULL DEFAULT '';
    ALTER TABLE outreach_authorizations ADD COLUMN evidence_source TEXT NOT NULL DEFAULT '';
    ALTER TABLE outreach_authorizations ADD COLUMN verified_at TEXT NOT NULL DEFAULT '';
    ALTER TABLE outreach_authorizations ADD COLUMN expires_at TEXT NOT NULL DEFAULT '';
    ALTER TABLE outreach_authorizations ADD COLUMN scope TEXT NOT NULL DEFAULT '';
    ALTER TABLE outreach_authorizations ADD COLUMN jurisdiction TEXT NOT NULL DEFAULT '';
    CREATE TRIGGER IF NOT EXISTS suppressions_no_update
      BEFORE UPDATE ON suppressions
      BEGIN SELECT RAISE(ABORT, 'Suppressions are append-only'); END;
    CREATE TRIGGER IF NOT EXISTS suppressions_no_delete
      BEFORE DELETE ON suppressions
      BEGIN SELECT RAISE(ABORT, 'Suppressions are append-only'); END;

    CREATE TABLE IF NOT EXISTS contacts (
      id TEXT PRIMARY KEY, company_id TEXT DEFAULT NULL REFERENCES companies(id),
      full_name TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '',
      contact_type TEXT NOT NULL DEFAULT 'unknown'
        CHECK(contact_type IN ('person','shared_mailbox','unknown')),
      identity_status TEXT NOT NULL DEFAULT 'unresolved'
        CHECK(identity_status IN ('unresolved','verified','rejected')),
      source TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_contacts_company ON contacts(company_id);

    CREATE TABLE IF NOT EXISTS contact_addresses (
      id TEXT PRIMARY KEY, contact_id TEXT NOT NULL REFERENCES contacts(id),
      address TEXT NOT NULL, normalized_address TEXT NOT NULL,
      address_type TEXT NOT NULL DEFAULT 'email'
        CHECK(address_type IN ('email','phone','other')),
      verification_status TEXT NOT NULL DEFAULT 'unknown',
      is_shared INTEGER NOT NULL DEFAULT 0 CHECK(is_shared IN (0,1)),
      source TEXT NOT NULL DEFAULT '', verified_at TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      UNIQUE(contact_id, normalized_address)
    );
    CREATE INDEX IF NOT EXISTS idx_contact_addresses_normalized
      ON contact_addresses(address_type, normalized_address);

    CREATE TABLE IF NOT EXISTS company_contacts (
      company_id TEXT NOT NULL REFERENCES companies(id),
      contact_id TEXT NOT NULL REFERENCES contacts(id),
      role TEXT NOT NULL DEFAULT '', relationship_status TEXT NOT NULL DEFAULT 'unverified',
      source TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY(company_id, contact_id)
    );

    CREATE TABLE IF NOT EXISTS company_profiles (
      company_id TEXT PRIMARY KEY REFERENCES companies(id),
      current_version INTEGER NOT NULL DEFAULT 0,
      updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS company_profile_versions (
      id TEXT PRIMARY KEY, company_id TEXT NOT NULL REFERENCES companies(id),
      version INTEGER NOT NULL, profile_json TEXT NOT NULL,
      source TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, created_by TEXT NOT NULL DEFAULT '',
      UNIQUE(company_id, version)
    );
    CREATE TABLE IF NOT EXISTS company_profile_facts (
      id TEXT PRIMARY KEY, company_id TEXT NOT NULL REFERENCES companies(id),
      version INTEGER NOT NULL,
      version_id TEXT NOT NULL REFERENCES company_profile_versions(id),
      fact_key TEXT NOT NULL, value_json TEXT NOT NULL,
      classification TEXT NOT NULL
        CHECK(classification IN ('verified','estimate','unknown')),
      source_type TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL DEFAULT '',
      observed_at TEXT NOT NULL DEFAULT '', verified_at TEXT NOT NULL DEFAULT '',
      confidence REAL CHECK(confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      CONSTRAINT ck_company_profile_facts_verified_evidence
        CHECK(classification!='verified' OR (source_url!='' AND verified_at!=''))
    );
    CREATE INDEX IF NOT EXISTS idx_company_profile_facts_version
      ON company_profile_facts(company_id, version, fact_key);

    CREATE TABLE IF NOT EXISTS messages (
      id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL DEFAULT '',
      company_id TEXT DEFAULT NULL REFERENCES companies(id),
      contact_id TEXT DEFAULT NULL REFERENCES contacts(id),
      prospect_id TEXT NOT NULL DEFAULT '', direction TEXT NOT NULL
        CHECK(direction IN ('inbound','outbound')),
      mailbox_id TEXT NOT NULL DEFAULT '', folder TEXT NOT NULL DEFAULT '',
      provider_id TEXT NOT NULL DEFAULT '', provider_uid TEXT NOT NULL DEFAULT '',
      uidvalidity TEXT NOT NULL DEFAULT '', message_id TEXT NOT NULL DEFAULT '',
      in_reply_to TEXT NOT NULL DEFAULT '', references_header TEXT NOT NULL DEFAULT '',
      from_email TEXT NOT NULL DEFAULT '', to_email TEXT NOT NULL DEFAULT '',
      subject TEXT NOT NULL DEFAULT '', body TEXT NOT NULL DEFAULT '',
      delivery_state TEXT NOT NULL DEFAULT 'received',
      sent_at TEXT NOT NULL DEFAULT '', received_at TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_messages_conversation_date
      ON messages(conversation_id, received_at, sent_at);
    CREATE UNIQUE INDEX IF NOT EXISTS uq_messages_provider_uid
      ON messages(mailbox_id, folder, uidvalidity, provider_uid)
      WHERE provider_uid != '';
    CREATE UNIQUE INDEX IF NOT EXISTS uq_messages_provider_id
      ON messages(mailbox_id, folder, provider_id)
      WHERE provider_id != '';
    CREATE INDEX IF NOT EXISTS idx_messages_mailbox_message_id
      ON messages(mailbox_id, message_id)
      WHERE message_id != '';

    CREATE TABLE IF NOT EXISTS email_attachments (
      id TEXT PRIMARY KEY, message_id TEXT NOT NULL REFERENCES messages(id),
      filename TEXT NOT NULL DEFAULT '', content_type TEXT NOT NULL DEFAULT '',
      size_bytes INTEGER NOT NULL DEFAULT 0 CHECK(size_bytes >= 0),
      sha256 TEXT NOT NULL DEFAULT '', storage_key TEXT NOT NULL,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS imap_sync_state (
      mailbox_id TEXT NOT NULL, folder TEXT NOT NULL, uidvalidity TEXT NOT NULL DEFAULT '',
      last_uid TEXT NOT NULL DEFAULT '0', sync_state TEXT NOT NULL DEFAULT 'ready',
      updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY(mailbox_id, folder)
    );

    CREATE TABLE IF NOT EXISTS reconciliation_queue (
      id TEXT PRIMARY KEY, source_table TEXT NOT NULL
        CHECK(source_table IN ('leads','historical_outreach','outreach_messages')),
      source_id TEXT NOT NULL, reason_code TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','in_review','resolved_sent','resolved_not_sent',
                         'duplicate','unresolvable')),
      assigned_operator TEXT NOT NULL DEFAULT '', decision_code TEXT NOT NULL DEFAULT '',
      decision_note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, resolved_at TEXT NOT NULL DEFAULT '',
      resolved_by TEXT NOT NULL DEFAULT '',
      UNIQUE(source_table, source_id)
    );
    CREATE INDEX IF NOT EXISTS idx_reconciliation_status
      ON reconciliation_queue(status, created_at);

    CREATE TABLE IF NOT EXISTS legacy_import_runs (
      id TEXT PRIMARY KEY, status TEXT NOT NULL
        CHECK(status IN ('started','validated','failed')),
      counts_json TEXT NOT NULL DEFAULT '{}', source_sha256 TEXT NOT NULL DEFAULT '',
      error_code TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      completed_at TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS legacy_lead_imports (
      source_id TEXT PRIMARY KEY, source_email TEXT NOT NULL DEFAULT '',
      normalized_email TEXT NOT NULL DEFAULT '', source_status TEXT NOT NULL DEFAULT '',
      source_payload TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
      identity_status TEXT NOT NULL DEFAULT 'unresolved'
        CHECK(identity_status IN ('unresolved','verified','rejected')),
      contact_id TEXT DEFAULT NULL REFERENCES contacts(id),
      imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_legacy_leads_email
      ON legacy_lead_imports(normalized_email);
    CREATE TABLE IF NOT EXISTS legacy_outreach_events (
      source_id TEXT PRIMARY KEY, normalized_email TEXT NOT NULL DEFAULT '',
      company_domain TEXT NOT NULL DEFAULT '', company_identity TEXT NOT NULL DEFAULT '',
      source_payload TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
      imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_legacy_outreach_email
      ON legacy_outreach_events(normalized_email);
    CREATE INDEX IF NOT EXISTS idx_legacy_outreach_domain
      ON legacy_outreach_events(company_domain);
    CREATE TABLE IF NOT EXISTS legacy_messages (
      source_id TEXT PRIMARY KEY, normalized_email TEXT NOT NULL DEFAULT '',
      source_status TEXT NOT NULL DEFAULT '', source_sent_at TEXT NOT NULL DEFAULT '',
      source_payload TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
      requires_reconciliation INTEGER NOT NULL DEFAULT 0
        CHECK(requires_reconciliation IN (0,1)),
      imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS legacy_source_map (
      source_table TEXT NOT NULL, source_id TEXT NOT NULL, entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY(source_table, source_id)
    );

    CREATE TABLE IF NOT EXISTS audit_log (
      id TEXT PRIMARY KEY, actor_id TEXT NOT NULL, action TEXT NOT NULL,
      entity_type TEXT NOT NULL, entity_id TEXT NOT NULL DEFAULT '',
      details_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_audit_log_entity
      ON audit_log(entity_type, entity_id, created_at);
    CREATE TRIGGER IF NOT EXISTS audit_log_no_update
      BEFORE UPDATE ON audit_log BEGIN
        SELECT RAISE(ABORT, 'audit_log is append-only');
      END;
    CREATE TRIGGER IF NOT EXISTS audit_log_no_delete
      BEFORE DELETE ON audit_log BEGIN
        SELECT RAISE(ABORT, 'audit_log is append-only');
      END;

    CREATE TABLE IF NOT EXISTS outbox_attempts (
      id TEXT PRIMARY KEY, outbox_id TEXT NOT NULL UNIQUE REFERENCES outbox(id),
      idempotency_key TEXT NOT NULL UNIQUE, status TEXT NOT NULL
        CHECK(status IN ('claimed','sent','failed','unknown_delivery')),
      provider_message_id TEXT NOT NULL DEFAULT '', error_code TEXT NOT NULL DEFAULT '',
      started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS send_policy (
      id INTEGER PRIMARY KEY CHECK(id = 1),
      sending_enabled INTEGER NOT NULL DEFAULT 0 CHECK(sending_enabled IN (0,1)),
      pause_all INTEGER NOT NULL DEFAULT 0 CHECK(pause_all IN (0,1)),
      manual_approval_required INTEGER NOT NULL DEFAULT 1
        CHECK(manual_approval_required IN (0,1)),
      updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      updated_by TEXT NOT NULL DEFAULT ''
    );
    INSERT OR IGNORE INTO send_policy(id) VALUES (1);

    CREATE TRIGGER IF NOT EXISTS legacy_lead_payload_immutable
      BEFORE UPDATE OF source_id, source_email, normalized_email, source_status,
                       source_payload, payload_sha256
      ON legacy_lead_imports BEGIN
        SELECT RAISE(ABORT, 'legacy source payload is immutable');
      END;
    CREATE TRIGGER IF NOT EXISTS legacy_outreach_payload_immutable
      BEFORE UPDATE OF source_id, source_payload, payload_sha256
      ON legacy_outreach_events BEGIN
        SELECT RAISE(ABORT, 'legacy source payload is immutable');
      END;
    CREATE TRIGGER IF NOT EXISTS legacy_message_payload_immutable
      BEFORE UPDATE OF source_id, source_payload, payload_sha256
      ON legacy_messages BEGIN
        SELECT RAISE(ABORT, 'legacy source payload is immutable');
      END;
    CREATE TRIGGER IF NOT EXISTS company_profile_version_no_update
      BEFORE UPDATE ON company_profile_versions BEGIN
        SELECT RAISE(ABORT, 'company profile versions are immutable');
      END;
    CREATE TRIGGER IF NOT EXISTS company_profile_version_no_delete
      BEFORE DELETE ON company_profile_versions BEGIN
        SELECT RAISE(ABORT, 'company profile versions are immutable');
      END;
    CREATE TRIGGER IF NOT EXISTS company_profile_fact_no_update
      BEFORE UPDATE ON company_profile_facts BEGIN
        SELECT RAISE(ABORT, 'company profile facts are immutable');
      END;
    CREATE TRIGGER IF NOT EXISTS company_profile_fact_no_delete
      BEFORE DELETE ON company_profile_facts BEGIN
        SELECT RAISE(ABORT, 'company profile facts are immutable');
      END;
    """,
    # ── v32: provenance-rich research and immutable email claim reviews ──
    """
    ALTER TABLE company_profile_facts ADD COLUMN source_domain TEXT NOT NULL DEFAULT '';
    ALTER TABLE company_profile_facts ADD COLUMN source_title TEXT NOT NULL DEFAULT '';
    ALTER TABLE company_profile_facts ADD COLUMN source_excerpt TEXT NOT NULL DEFAULT '';
    ALTER TABLE company_profile_facts ADD COLUMN expires_at TEXT NOT NULL DEFAULT '';
    ALTER TABLE company_profile_facts ADD COLUMN extraction_method TEXT NOT NULL DEFAULT '';
    ALTER TABLE company_profile_facts ADD COLUMN source_reliability TEXT NOT NULL DEFAULT 'weak_unverified';
    ALTER TABLE company_profile_facts ADD COLUMN verification_status TEXT NOT NULL DEFAULT 'unverified';
    ALTER TABLE company_profile_facts ADD COLUMN is_explicit INTEGER NOT NULL DEFAULT 0
      CHECK(is_explicit IN (0,1));
    """,
    # ── v33: Telegram notification dedup and cooldown tracking ──
    """
    CREATE TABLE IF NOT EXISTS sent_notifications (
        id TEXT PRIMARY KEY,
        event TEXT NOT NULL,
        reference TEXT NOT NULL,
        category TEXT NOT NULL DEFAULT '',
        sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        telegram_message_id INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_sent_notifications_event_ref
        ON sent_notifications(event, reference);
    CREATE INDEX IF NOT EXISTS idx_sent_notifications_sent_at
        ON sent_notifications(sent_at);
    """,
    # ── v35: decision-maker intelligence — roles, verification, evidence ──
    """
    -- Extend contacts table with decision-maker fields
    ALTER TABLE contacts ADD COLUMN decision_maker_role TEXT NOT NULL DEFAULT 'unknown'
        CHECK(decision_maker_role IN ('owner','founder','director','manager','staff','legal_representative','generic_mailbox','unknown'));
    ALTER TABLE contacts ADD COLUMN verification_state TEXT NOT NULL DEFAULT 'unverified'
        CHECK(verification_state IN ('verified','inferred','unverified','rejected'));
    ALTER TABLE contacts ADD COLUMN is_decision_maker INTEGER NOT NULL DEFAULT 0 CHECK(is_decision_maker IN (0,1));
    ALTER TABLE contacts ADD COLUMN is_influencer INTEGER NOT NULL DEFAULT 0 CHECK(is_influencer IN (0,1));
    ALTER TABLE contacts ADD COLUMN is_primary INTEGER NOT NULL DEFAULT 0 CHECK(is_primary IN (0,1));
    ALTER TABLE contacts ADD COLUMN confidence REAL NOT NULL DEFAULT 0.0 CHECK(confidence >= 0.0 AND confidence <= 1.0);
    ALTER TABLE contacts ADD COLUMN retrieved_at TEXT DEFAULT '';
    ALTER TABLE contacts ADD COLUMN last_verified_at TEXT DEFAULT NULL;
    ALTER TABLE contacts ADD COLUMN verified_by TEXT NOT NULL DEFAULT '';
    ALTER TABLE contacts ADD COLUMN evidence_json TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE contacts ADD COLUMN source_url TEXT DEFAULT '';
    ALTER TABLE contacts ADD COLUMN linkedin_url TEXT DEFAULT '';
    ALTER TABLE contacts ADD COLUMN phone TEXT DEFAULT '';
    ALTER TABLE contacts ADD COLUMN email TEXT DEFAULT '';

    -- Extend contact_addresses with decision-maker context
    ALTER TABLE contact_addresses ADD COLUMN decision_maker_id TEXT DEFAULT NULL REFERENCES contacts(id);
    ALTER TABLE contact_addresses ADD COLUMN verification_method TEXT NOT NULL DEFAULT '';

    -- Evidence table for decision-makers
    CREATE TABLE IF NOT EXISTS decision_maker_evidence (
        id TEXT PRIMARY KEY,
        contact_id TEXT NOT NULL REFERENCES contacts(id),
        source_type TEXT NOT NULL DEFAULT 'other'
            CHECK(source_type IN ('website','linkedin','ares','serp','operator','email_signature','referral','other')),
        source_url TEXT NOT NULL DEFAULT '',
        source_excerpt TEXT NOT NULL DEFAULT '',
        confidence REAL NOT NULL DEFAULT 0.5 CHECK(confidence >= 0.0 AND confidence <= 1.0),
        notes TEXT NOT NULL DEFAULT '',
        retrieved_at TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_dm_evidence_contact ON decision_maker_evidence(contact_id);
    CREATE INDEX IF NOT EXISTS idx_dm_evidence_source ON decision_maker_evidence(source_type);

    -- Writer authorization tracking
    CREATE TABLE IF NOT EXISTS draft_authorizations (
        id TEXT PRIMARY KEY,
        prospect_id TEXT NOT NULL REFERENCES prospects(id),
        company_id TEXT NOT NULL REFERENCES companies(id),
        decision_maker_id TEXT DEFAULT NULL REFERENCES contacts(id),
        level TEXT NOT NULL DEFAULT 'exploratory'
            CHECK(level IN ('exploratory','decision_maker','autonomous')),
        authorized_by TEXT NOT NULL DEFAULT '',
        authorized_at TEXT NOT NULL DEFAULT '',
        expires_at TEXT DEFAULT NULL,
        conditions_json TEXT NOT NULL DEFAULT '[]',
        used_at TEXT DEFAULT NULL,
        created_at TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_draft_auth_prospect ON draft_authorizations(prospect_id);
    CREATE INDEX IF NOT EXISTS idx_draft_auth_company ON draft_authorizations(company_id);
    CREATE INDEX IF NOT EXISTS idx_draft_auth_dm ON draft_authorizations(decision_maker_id);

    -- Scoring dimensions (separate from total score)
    CREATE TABLE IF NOT EXISTS prospect_scores (
        prospect_id TEXT PRIMARY KEY REFERENCES prospects(id),
        icp_fit INTEGER NOT NULL DEFAULT 0,
        contactability INTEGER NOT NULL DEFAULT 0,
        purchase_intent INTEGER NOT NULL DEFAULT 0,
        operational_fit INTEGER NOT NULL DEFAULT 0,
        total_score INTEGER NOT NULL DEFAULT 0,
        evidence_json TEXT NOT NULL DEFAULT '{}',
        calculated_at TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_prospect_scores_total ON prospect_scores(total_score);
    """,
    # ── v35: evidence classification for observations ──
    """
    -- Add evidence classification fields to observations table
    -- Note: confidence column already exists from v7 (observation model)
    ALTER TABLE observations ADD COLUMN classification TEXT NOT NULL DEFAULT 'unknown'
        CHECK(classification IN ('verified_fact','reasonable_inference','unverified_hypothesis','unknown'));
    ALTER TABLE observations ADD COLUMN source_type TEXT NOT NULL DEFAULT 'weak_unverified'
        CHECK(source_type IN ('official_primary','reputable_secondary','approved_internal','weak_unverified','operator','serp','ares','email_signature','referral'));
    ALTER TABLE observations ADD COLUMN source_excerpt TEXT NOT NULL DEFAULT '';
    ALTER TABLE observations ADD COLUMN reasoning TEXT NOT NULL DEFAULT '';
    ALTER TABLE observations ADD COLUMN claim TEXT NOT NULL DEFAULT '';
    
    CREATE INDEX IF NOT EXISTS idx_obs_classification ON observations(classification);
    CREATE INDEX IF NOT EXISTS idx_obs_source_type ON observations(source_type);
    """,

    # ── v36: verified_at for decision-makers and duplicate reconciliation ──
    """
    -- Add verified_at timestamp to contacts table for decision-makers
    ALTER TABLE contacts ADD COLUMN verified_at TEXT DEFAULT NULL;
    
    -- Add unique constraint to prevent duplicate decision-makers for same company
    -- (company_id + full_name + role should be unique for decision-makers)
    CREATE UNIQUE INDEX IF NOT EXISTS uq_contacts_company_dm
        ON contacts(company_id, full_name, decision_maker_role)
        WHERE is_decision_maker = 1 AND decision_maker_role != 'unknown';
    """,
    
    # ── v37: email verification history with detailed states ──
    """
    -- Email verification history with granular states and full audit trail
    CREATE TABLE IF NOT EXISTS email_verification_history (
        id TEXT PRIMARY KEY,
        company_id TEXT DEFAULT '',
        prospect_id TEXT DEFAULT '',
        email_original TEXT NOT NULL,
        email_normalized TEXT NOT NULL,
        discovery_source TEXT DEFAULT '',
        verification_provider TEXT DEFAULT '',
        verification_state TEXT NOT NULL DEFAULT 'discovered'
            CHECK(verification_state IN (
                'discovered', 'syntax_valid', 'domain_valid', 
                'mail_server_present', 'provider_verified', 
                'undeliverable', 'risky', 'unknown'
            )),
        verification_result TEXT DEFAULT '',
        confidence REAL DEFAULT 0.0 CHECK(confidence >= 0.0 AND confidence <= 1.0),
        provider_response_json TEXT DEFAULT '{}',
        error_details TEXT DEFAULT '',
        checked_at TEXT NOT NULL DEFAULT '',
        expires_at TEXT DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_email_verif_company ON email_verification_history(company_id);
    CREATE INDEX IF NOT EXISTS idx_email_verif_prospect ON email_verification_history(prospect_id);
    CREATE INDEX IF NOT EXISTS idx_email_verif_email ON email_verification_history(email_normalized);
    CREATE INDEX IF NOT EXISTS idx_email_verif_state ON email_verification_history(verification_state);
    CREATE INDEX IF NOT EXISTS idx_email_verif_checked ON email_verification_history(checked_at);
    """,
    
    # ── v38: environment isolation for demo/test/production ──
    """
    -- Add environment column to distinguish demo, test, and production records
    ALTER TABLE companies ADD COLUMN environment TEXT NOT NULL DEFAULT 'production';
    ALTER TABLE prospects ADD COLUMN environment TEXT NOT NULL DEFAULT 'production';
    ALTER TABLE prospect_scores ADD COLUMN environment TEXT NOT NULL DEFAULT 'production';
    ALTER TABLE outbox ADD COLUMN environment TEXT NOT NULL DEFAULT 'production';
    
    -- Indexes for efficient filtering
    CREATE INDEX IF NOT EXISTS idx_companies_environment ON companies(environment);
    CREATE INDEX IF NOT EXISTS idx_prospects_environment ON prospects(environment);
    CREATE INDEX IF NOT EXISTS idx_prospect_scores_environment ON prospect_scores(environment);
    CREATE INDEX IF NOT EXISTS idx_outbox_environment ON outbox(environment);
    
    -- Update existing demo records (identified by source patterns) to environment='demo'
    UPDATE companies SET environment='demo' 
        WHERE source IN ('demo', 'demo_autonomous_cycle', 'demo_test', 'demo_scout') 
        OR id LIKE 'demo-%';
    UPDATE prospects SET environment='demo' 
        WHERE source IN ('demo', 'demo_autonomous_cycle', 'demo_test', 'demo_scout')
        OR id LIKE 'demo-%';
    UPDATE prospect_scores SET environment='demo'
        WHERE prospect_id IN (SELECT id FROM prospects WHERE environment='demo');
    UPDATE outbox SET environment='demo'
        WHERE prospect_id IN (SELECT id FROM prospects WHERE environment='demo');
    """,
    
    # ── v39: environment isolation for campaigns and conversations ──
    """
    -- Add environment column to campaigns and conversations
    ALTER TABLE campaigns ADD COLUMN environment TEXT NOT NULL DEFAULT 'production';
    ALTER TABLE conversations ADD COLUMN environment TEXT NOT NULL DEFAULT 'production';
    
    -- Indexes for efficient filtering
    CREATE INDEX IF NOT EXISTS idx_campaigns_environment ON campaigns(environment);
    CREATE INDEX IF NOT EXISTS idx_conversations_environment ON conversations(environment);
    
    -- Update existing demo records to environment='demo'
    UPDATE campaigns SET environment='demo'
        WHERE name LIKE 'demo-%' OR prospect_ids_json LIKE '%demo-%';
    UPDATE conversations SET environment='demo'
        WHERE prospect_id IN (SELECT id FROM prospects WHERE environment='demo');
    """,
    
    # ── v40: environment isolation for outreach and verification tables ──
    """
    -- Add environment column to outreach_authorizations
    ALTER TABLE outreach_authorizations ADD COLUMN environment TEXT NOT NULL DEFAULT 'production';
    CREATE INDEX IF NOT EXISTS idx_outreach_auth_environment ON outreach_authorizations(environment);
    
    -- Add environment column to outreach_email_checks
    ALTER TABLE outreach_email_checks ADD COLUMN environment TEXT NOT NULL DEFAULT 'production';
    CREATE INDEX IF NOT EXISTS idx_outreach_email_checks_environment ON outreach_email_checks(environment);
    
    -- Add unique constraint for environment isolation
    CREATE UNIQUE INDEX IF NOT EXISTS uq_outreach_email_checks_env
        ON outreach_email_checks(company_id, email, environment);
    
    -- Add environment column to email_verification_history
    ALTER TABLE email_verification_history ADD COLUMN environment TEXT NOT NULL DEFAULT 'production';
    CREATE INDEX IF NOT EXISTS idx_email_verif_environment ON email_verification_history(environment);
    
    -- Update existing demo records to environment='demo'
    UPDATE outreach_authorizations SET environment='demo'
        WHERE email IN (SELECT email FROM prospects WHERE environment='demo');
    UPDATE outreach_email_checks SET environment='demo'
        WHERE company_id IN (SELECT id FROM companies WHERE environment='demo');
    UPDATE email_verification_history SET environment='demo'
        WHERE prospect_id IN (SELECT id FROM prospects WHERE environment='demo')
           OR company_id IN (SELECT id FROM companies WHERE environment='demo');
    """,
    
    # ── v41: fix unique constraints for environment isolation ──
    """
    -- Drop old unique indexes that don't include environment
    DROP INDEX IF EXISTS uq_companies_domain;
    DROP INDEX IF EXISTS uq_prospects_email;
    DROP INDEX IF EXISTS uq_prospects_linkedin;
    
    -- Create new unique indexes that include environment
    CREATE UNIQUE INDEX IF NOT EXISTS uq_companies_domain_env
        ON companies(domain, environment) WHERE domain != '';
    CREATE UNIQUE INDEX IF NOT EXISTS uq_prospects_email_env
        ON prospects(email, environment) WHERE email != '';
    CREATE UNIQUE INDEX IF NOT EXISTS uq_prospects_linkedin_env
        ON prospects(linkedin_url, environment) WHERE linkedin_url != '';
    
    -- Update existing demo records to have proper environment (already done in v38)
    -- No data migration needed since v38 already set environment column
    
    -- Fix external_id unique index
    DROP INDEX IF EXISTS uq_companies_external;
    CREATE UNIQUE INDEX IF NOT EXISTS uq_companies_external_env
        ON companies(external_id, environment) WHERE external_id != '';
    """,
    
    # ── v42: ARES enrichment persistence ──
    """
    CREATE TABLE IF NOT EXISTS ares_enrichments (
        id TEXT PRIMARY KEY,
        company_id TEXT NOT NULL REFERENCES companies(id),
        source TEXT NOT NULL DEFAULT 'ares',
        source_url TEXT NOT NULL,
        source_ref TEXT NOT NULL,
        retrieved_at TEXT NOT NULL,
        raw_data_json TEXT NOT NULL DEFAULT '{}',
        legal_name TEXT,
        legal_form TEXT,
        registered_address TEXT,
        statutory_representatives_json TEXT DEFAULT '[]',
        registration_status TEXT,
        error TEXT,
        verified INTEGER NOT NULL DEFAULT 0 CHECK(verified IN (0,1)),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        environment TEXT NOT NULL DEFAULT 'production'
    );
    CREATE INDEX IF NOT EXISTS idx_ares_company ON ares_enrichments(company_id);
    CREATE INDEX IF NOT EXISTS idx_ares_environment ON ares_enrichments(environment);
    CREATE INDEX IF NOT EXISTS idx_ares_ico ON ares_enrichments(source_ref);
    CREATE UNIQUE INDEX IF NOT EXISTS uq_ares_company_env
        ON ares_enrichments(company_id, environment);
    """,
    
    # ── v43: autonomous runtime job queue, audit, and scheduler ──
    """
    CREATE TABLE IF NOT EXISTS autonomous_jobs (
        id TEXT PRIMARY KEY,
        type TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'pending',
        priority INTEGER NOT NULL DEFAULT 50,
        idempotency_key TEXT DEFAULT '',
        scheduled_at TEXT DEFAULT '',
        started_at TEXT DEFAULT '',
        completed_at TEXT DEFAULT '',
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        last_error TEXT DEFAULT '',
        result_json TEXT DEFAULT '{}',
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at TEXT NOT NULL DEFAULT (datetime('now')),
        worker_id TEXT DEFAULT '',
        lock_expires_at TEXT DEFAULT '',
        environment TEXT NOT NULL DEFAULT 'production'
    );
    CREATE INDEX IF NOT EXISTS idx_autonomous_jobs_status_priority
        ON autonomous_jobs(status, priority DESC, scheduled_at);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_autonomous_jobs_idempotency
        ON autonomous_jobs(idempotency_key, environment) WHERE idempotency_key != '';
    CREATE INDEX IF NOT EXISTS idx_autonomous_jobs_worker
        ON autonomous_jobs(worker_id);
    CREATE INDEX IF NOT EXISTS idx_autonomous_jobs_environment
        ON autonomous_jobs(environment);

    CREATE TABLE IF NOT EXISTS autonomous_audit (
        id TEXT PRIMARY KEY,
        timestamp TEXT NOT NULL,
        worker_id TEXT NOT NULL,
        job_id TEXT NOT NULL,
        action TEXT NOT NULL,
        details_json TEXT DEFAULT '{}',
        success INTEGER NOT NULL DEFAULT 1,
        error TEXT DEFAULT '',
        environment TEXT NOT NULL DEFAULT 'production'
    );
    CREATE INDEX IF NOT EXISTS idx_autonomous_audit_job
        ON autonomous_audit(job_id);
    CREATE INDEX IF NOT EXISTS idx_autonomous_audit_worker
        ON autonomous_audit(worker_id);
    CREATE INDEX IF NOT EXISTS idx_autonomous_audit_timestamp
        ON autonomous_audit(timestamp);
    CREATE INDEX IF NOT EXISTS idx_autonomous_audit_environment
        ON autonomous_audit(environment);

    CREATE TABLE IF NOT EXISTS autonomous_schedule (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        job_type TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}',
        cron_expression TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        next_run_at TEXT DEFAULT '',
        last_run_at TEXT DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        environment TEXT NOT NULL DEFAULT 'production'
    );
    CREATE INDEX IF NOT EXISTS idx_autonomous_schedule_enabled
        ON autonomous_schedule(enabled) WHERE enabled = 1;
    CREATE INDEX IF NOT EXISTS idx_autonomous_schedule_environment
        ON autonomous_schedule(environment);
    CREATE INDEX IF NOT EXISTS idx_autonomous_schedule_next_run
        ON autonomous_schedule(next_run_at) WHERE next_run_at != '';
    """,
    # ── v44: claim classification for SOURCE_OF_TRUTH knowledge ──
    """
    ALTER TABLE knowledge_entries ADD COLUMN claim_classification TEXT NOT NULL DEFAULT 'unknown'
      CHECK(claim_classification IN ('confirmed','conditional','aspiration','requires_human','unknown'));
    CREATE INDEX IF NOT EXISTS idx_knowledge_entries_classification
      ON knowledge_entries(claim_classification, category);
    """,
    # ── v45: worker registry and runtime state for persistent autonomous runtime ──
    """
    CREATE TABLE IF NOT EXISTS worker_registry (
        id TEXT PRIMARY KEY,
        environment TEXT NOT NULL,
        process_id INTEGER,
        status TEXT NOT NULL DEFAULT 'STARTING',
        current_job_id TEXT,
        last_heartbeat TEXT NOT NULL,
        started_at TEXT NOT NULL,
        last_success_at TEXT,
        last_error_at TEXT,
        last_error TEXT,
        metadata_json TEXT DEFAULT '{}'
    );
    CREATE INDEX IF NOT EXISTS idx_worker_registry_env_status
        ON worker_registry(environment, status);
    CREATE INDEX IF NOT EXISTS idx_worker_registry_heartbeat
        ON worker_registry(last_heartbeat);

    CREATE TABLE IF NOT EXISTS runtime_state (
        id TEXT NOT NULL DEFAULT 'singleton',
        environment TEXT NOT NULL,
        lifecycle_state TEXT NOT NULL DEFAULT 'STOPPED',
        emergency_stop INTEGER NOT NULL DEFAULT 0,
        emergency_stop_reason TEXT,
        emergency_stop_actor TEXT,
        emergency_stop_at TEXT,
        started_at TEXT,
        paused_at TEXT,
        stopped_at TEXT,
        last_health_check TEXT,
        metadata_json TEXT DEFAULT '{}',
        PRIMARY KEY (id, environment)
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_runtime_state_env
        ON runtime_state(environment);

    -- Initialize runtime_state singleton for each environment
    INSERT OR IGNORE INTO runtime_state (id, environment, lifecycle_state) VALUES
        ('singleton', 'production', 'STOPPED'),
        ('singleton', 'demo', 'STOPPED'),
        ('singleton', 'test', 'STOPPED');

    CREATE TABLE IF NOT EXISTS circuit_breakers (
        id TEXT PRIMARY KEY,
        environment TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'CLOSED',
        failure_count INTEGER NOT NULL DEFAULT 0,
        success_count INTEGER NOT NULL DEFAULT 0,
        last_failure_at TEXT,
        last_success_at TEXT,
        opened_at TEXT,
        next_probe_at TEXT,
        config_json TEXT DEFAULT '{}'
    );
    CREATE INDEX IF NOT EXISTS idx_circuit_breakers_env_state
        ON circuit_breakers(environment, state);

    CREATE TABLE IF NOT EXISTS homeostasis_events (
        id TEXT PRIMARY KEY,
        timestamp TEXT NOT NULL,
        environment TEXT NOT NULL,
        event_type TEXT NOT NULL,
        severity TEXT NOT NULL DEFAULT 'INFO',
        details_json TEXT DEFAULT '{}',
        resolved INTEGER NOT NULL DEFAULT 0,
        resolved_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_homeostasis_env_time
        ON homeostasis_events(environment, timestamp);
    CREATE INDEX IF NOT EXISTS idx_homeostasis_type_severity
        ON homeostasis_events(event_type, severity);
    """,
    # ── v46: ai_budget_config environment isolation ──
    """
    ALTER TABLE ai_budget_config ADD COLUMN environment TEXT NOT NULL DEFAULT 'production';
    CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_budget_config_env
        ON ai_budget_config(key, environment);
    """,
    # ── v47: managed OutreachLedger schema ──
    """
    CREATE TABLE IF NOT EXISTS outreach_contacts (
        id TEXT PRIMARY KEY,
        normalized_email TEXT NOT NULL UNIQUE,
        original_email TEXT NOT NULL,
        company_name TEXT DEFAULT '',
        contact_name TEXT DEFAULT '',
        first_discovered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        source TEXT DEFAULT '',
        current_status TEXT DEFAULT 'discovered',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_outreach_contacts_status
        ON outreach_contacts(current_status);
    CREATE INDEX IF NOT EXISTS idx_outreach_contacts_company
        ON outreach_contacts(company_name);

    CREATE TABLE IF NOT EXISTS outreach_messages (
        id TEXT PRIMARY KEY,
        contact_id TEXT NOT NULL REFERENCES outreach_contacts(id),
        campaign_id TEXT DEFAULT '',
        message_type TEXT NOT NULL CHECK (message_type IN ('first_email', 'followup')),
        subject TEXT DEFAULT '',
        body TEXT DEFAULT '',
        provider_message_id TEXT DEFAULT '',
        in_reply_to TEXT DEFAULT '',
        references_header TEXT DEFAULT '',
        status TEXT DEFAULT 'draft'
            CHECK (status IN ('draft', 'approved', 'sending', 'sent', 'failed',
                              'cancelled', 'reserved')),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        approved_at TIMESTAMP,
        send_started_at TIMESTAMP,
        sent_at TIMESTAMP,
        delivered_at TIMESTAMP,
        failed_at TIMESTAMP,
        error_message TEXT DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_outreach_messages_contact
        ON outreach_messages(contact_id);
    CREATE INDEX IF NOT EXISTS idx_outreach_messages_campaign
        ON outreach_messages(campaign_id);
    CREATE INDEX IF NOT EXISTS idx_outreach_messages_status
        ON outreach_messages(status);

    CREATE TABLE IF NOT EXISTS outreach_events (
        id TEXT PRIMARY KEY,
        contact_id TEXT NOT NULL REFERENCES outreach_contacts(id),
        message_id TEXT,
        event_type TEXT NOT NULL,
        event_data TEXT DEFAULT '{}',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_outreach_events_contact
        ON outreach_events(contact_id);
    CREATE INDEX IF NOT EXISTS idx_outreach_events_type
        ON outreach_events(event_type);

    CREATE TABLE IF NOT EXISTS outreach_suppressions (
        id TEXT PRIMARY KEY,
        normalized_email TEXT NOT NULL UNIQUE,
        reason TEXT DEFAULT 'manual',
        source TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        active INTEGER DEFAULT 1
    );
    CREATE INDEX IF NOT EXISTS idx_outreach_suppressions_email
        ON outreach_suppressions(normalized_email);

    CREATE TABLE IF NOT EXISTS outreach_followups (
        id TEXT PRIMARY KEY,
        contact_id TEXT NOT NULL REFERENCES outreach_contacts(id),
        message_id TEXT REFERENCES outreach_messages(id),
        due_at TIMESTAMP NOT NULL,
        status TEXT DEFAULT 'scheduled'
            CHECK (status IN ('scheduled', 'claimed', 'processed', 'rejected',
                              'generated', 'sent', 'cancelled', 'failed')),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        cancelled_at TIMESTAMP,
        cancelled_reason TEXT DEFAULT '',
        draft_id TEXT DEFAULT '',
        rejection_reason TEXT DEFAULT '',
        claimed_at TIMESTAMP,
        claimed_by TEXT DEFAULT '',
        claim_expires_at TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_outreach_followups_due
        ON outreach_followups(due_at);
    CREATE INDEX IF NOT EXISTS idx_outreach_followups_status
        ON outreach_followups(status);

    CREATE TABLE IF NOT EXISTS outreach_followup_draft_queue (
        followup_id TEXT PRIMARY KEY REFERENCES outreach_followups(id),
        draft_id TEXT NOT NULL UNIQUE,
        subject TEXT NOT NULL,
        body TEXT NOT NULL
    );
    """,
    # v48: durable sync outbox; runtime workers do not create PostgreSQL schema.
    """
    CREATE TABLE IF NOT EXISTS outreach_sync_queue (
        id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}',
        status TEXT DEFAULT 'pending'
            CHECK (status IN ('pending', 'synced', 'failed', 'dead_letter')),
        attempts INTEGER DEFAULT 0,
        last_attempt_at TIMESTAMP,
        next_retry_at TIMESTAMP,
        error_message TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        synced_at TIMESTAMP,
        claim_token TEXT,
        claim_expires_at TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_sync_queue_status ON outreach_sync_queue(status);
    CREATE INDEX IF NOT EXISTS idx_sync_queue_next_retry ON outreach_sync_queue(next_retry_at);
    CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_queue_event
        ON outreach_sync_queue(entity_type, entity_id, event_type);
    """,
    # v49: persistent rate-limit counters and control state.
    """
    CREATE TABLE IF NOT EXISTS rate_limit_counters (
        id TEXT PRIMARY KEY,
        counter_type TEXT NOT NULL,
        counter_key TEXT NOT NULL,
        date TEXT NOT NULL,
        count INTEGER DEFAULT 0,
        last_action_at TIMESTAMP,
        UNIQUE(counter_type, counter_key, date)
    );
    CREATE TABLE IF NOT EXISTS rate_limit_state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """,
    # v50: fence stale autonomous workers after a job is reclaimed.
    """
    ALTER TABLE autonomous_jobs ADD COLUMN claim_token TEXT NOT NULL DEFAULT '';
    """,
    # v51: isolate runtime worker and circuit identities by environment.
    """
    ALTER TABLE worker_registry RENAME TO worker_registry_v50;
    CREATE TABLE worker_registry (
        id TEXT NOT NULL, environment TEXT NOT NULL, process_id INTEGER,
        status TEXT NOT NULL DEFAULT 'STARTING', current_job_id TEXT,
        last_heartbeat TEXT NOT NULL, started_at TEXT NOT NULL,
        last_success_at TEXT, last_error_at TEXT, last_error TEXT,
        metadata_json TEXT DEFAULT '{}', PRIMARY KEY(id, environment)
    );
    INSERT INTO worker_registry SELECT * FROM worker_registry_v50;
    DROP TABLE worker_registry_v50;
    CREATE INDEX idx_worker_registry_env_status ON worker_registry(environment, status);
    CREATE INDEX idx_worker_registry_heartbeat ON worker_registry(last_heartbeat);

    ALTER TABLE circuit_breakers RENAME TO circuit_breakers_v50;
    CREATE TABLE circuit_breakers (
        id TEXT NOT NULL, environment TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'CLOSED', failure_count INTEGER NOT NULL DEFAULT 0,
        success_count INTEGER NOT NULL DEFAULT 0, last_failure_at TEXT,
        last_success_at TEXT, opened_at TEXT, next_probe_at TEXT,
        config_json TEXT DEFAULT '{}', PRIMARY KEY(id, environment)
    );
    INSERT INTO circuit_breakers SELECT * FROM circuit_breakers_v50;
    DROP TABLE circuit_breakers_v50;
    CREATE INDEX idx_circuit_breakers_env_state ON circuit_breakers(environment, state);
    """,
    # v52: fence the single in-flight half-open circuit-breaker probe.
    """
    ALTER TABLE circuit_breakers ADD COLUMN probe_job_id TEXT NOT NULL DEFAULT '';
    ALTER TABLE circuit_breakers ADD COLUMN probe_claim_token TEXT NOT NULL DEFAULT '';
    """,
    # v53: scope inbound messages to their runtime environment.
    """
    ALTER TABLE inbox_messages ADD COLUMN environment TEXT NOT NULL DEFAULT 'production';
    """,
    # v54: ICF scoring — 4-dimension prospect scores with evidence citations.
    """
    CREATE TABLE IF NOT EXISTS prospect_scores (
        prospect_id TEXT PRIMARY KEY REFERENCES prospects(id),
        icp_fit INTEGER NOT NULL DEFAULT 0 CHECK (icp_fit >= 0 AND icp_fit <= 100),
        contactability INTEGER NOT NULL DEFAULT 0 CHECK (contactability >= 0 AND contactability <= 100),
        purchase_intent INTEGER NOT NULL DEFAULT 0 CHECK (purchase_intent >= 0 AND purchase_intent <= 100),
        operational_fit INTEGER NOT NULL DEFAULT 0 CHECK (operational_fit >= 0 AND operational_fit <= 100),
        total_score INTEGER NOT NULL DEFAULT 0 CHECK (total_score >= 0 AND total_score <= 400),
        evidence_json TEXT NOT NULL DEFAULT '{}',
        calculated_at TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT '',
        environment TEXT NOT NULL DEFAULT 'production'
    );
    CREATE INDEX IF NOT EXISTS idx_prospect_scores_total ON prospect_scores(total_score DESC);
    CREATE INDEX IF NOT EXISTS idx_prospect_scores_env ON prospect_scores(environment);
    """,
    # v55: Decision-maker verification log — audit trail for DM verification state changes.
    """
    CREATE TABLE IF NOT EXISTS decision_maker_verification_log (
        id TEXT PRIMARY KEY,
        contact_id TEXT NOT NULL REFERENCES contacts(id),
        verification_method TEXT NOT NULL CHECK (verification_method IN ('website','linkedin','ares','serp','operator','email_signature','referral','other')),
        source_url TEXT NOT NULL DEFAULT '',
        source_excerpt TEXT NOT NULL DEFAULT '',
        previous_state TEXT NOT NULL,
        new_state TEXT NOT NULL,
        confidence REAL NOT NULL DEFAULT 0.5 CHECK (confidence >= 0.0 AND confidence <= 1.0),
        operator_id TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        environment TEXT NOT NULL DEFAULT 'production'
    );
    CREATE INDEX IF NOT EXISTS idx_dmv_log_contact ON decision_maker_verification_log(contact_id);
    CREATE INDEX IF NOT EXISTS idx_dmv_log_env ON decision_maker_verification_log(environment);
    """,
    # ── v56: central ContactSuppression model with irreversible REPLIED state ──
    # One row per normalized contact email. States: ACTIVE, REPLIED,
    # UNSUBSCRIBED, BOUNCED, MANUALLY_SUPPRESSED, COMPLETED, UNCERTAIN.
    # REPLIED is irreversible: once set, no follow-up can ever be scheduled
    # or sent again for that contact. A conversation_id and thread_ref let
    # the send gate correlate outbound messages to inbound replies.
    """
    CREATE TABLE IF NOT EXISTS contact_suppressions (
        id TEXT PRIMARY KEY,
        normalized_email TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL CHECK (state IN ('ACTIVE','REPLIED','UNSUBSCRIBED','BOUNCED','MANUALLY_SUPPRESSED','COMPLETED','UNCERTAIN')),
        reason TEXT DEFAULT '',
        source TEXT DEFAULT '',
        message_id TEXT DEFAULT '',
        thread_ref TEXT DEFAULT '',
        conversation_id TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        environment TEXT NOT NULL DEFAULT 'production'
    );
    CREATE INDEX IF NOT EXISTS idx_contact_suppressions_email ON contact_suppressions(normalized_email);
    CREATE INDEX IF NOT EXISTS idx_contact_suppressions_state ON contact_suppressions(state);
    CREATE INDEX IF NOT EXISTS idx_contact_suppressions_thread ON contact_suppressions(thread_ref);
    CREATE INDEX IF NOT EXISTS idx_contact_suppressions_conv ON contact_suppressions(conversation_id);
    CREATE INDEX IF NOT EXISTS idx_contact_suppressions_env_state ON contact_suppressions(environment, state);
    """,
    # ── v57: conversation-level locks for race-condition hardening ──
    # Advisory locks on conversation_id + sender_email pairs so only one
    # worker can evaluate+send for a given conversation at a time.
    """
    CREATE TABLE IF NOT EXISTS conversation_locks (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        sender_email TEXT NOT NULL DEFAULT '',
        lock_token TEXT NOT NULL,
        acquired_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        expires_at TIMESTAMP NOT NULL,
        environment TEXT NOT NULL DEFAULT 'production'
    );
    CREATE UNIQUE INDEX IF NOT EXISTS uq_conversation_locks_conv_sender
        ON conversation_locks(conversation_id, sender_email);
    CREATE INDEX IF NOT EXISTS idx_conversation_locks_expires ON conversation_locks(expires_at);
    """,
    # ── v58: idempotency keys for send deduplication ──
    """
    CREATE TABLE IF NOT EXISTS idempotency_keys (
        key TEXT PRIMARY KEY,
        to_email TEXT NOT NULL DEFAULT '',
        subject TEXT NOT NULL DEFAULT '',
        sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        environment TEXT NOT NULL DEFAULT 'production'
    );
    CREATE INDEX IF NOT EXISTS idx_idempotency_keys_to_email ON idempotency_keys(to_email);
    ALTER TABLE outbox ADD COLUMN idempotency_key TEXT DEFAULT '';
    CREATE INDEX IF NOT EXISTS idx_outbox_idempotency_key ON outbox(idempotency_key) WHERE idempotency_key != '';
    """,
    # ── v59: atomic daily sending guard ──
    # One reservation row per attempted automated send. The guard counts
    # reserved+sending+sent rows for the Europe/Prague calendar date, so
    # concurrent senders cannot race past the daily hard maximum (the
    # check and the insert happen in one BEGIN IMMEDIATE transaction).
    # Schedule (JSON in settings): ramp [15,15,20,25] anchored 2026-12-12,
    # then a permanent ceiling of 30/day. No rollover, no auto-increase.
    """
    CREATE TABLE IF NOT EXISTS daily_reservations (
        id TEXT PRIMARY KEY,
        prague_date TEXT NOT NULL,
        outbox_id TEXT DEFAULT '',
        idempotency_key TEXT DEFAULT '',
        recipient TEXT NOT NULL DEFAULT '',
        recipient_email TEXT DEFAULT '',
        kind TEXT DEFAULT '',
        step INTEGER DEFAULT 1,
        state TEXT NOT NULL DEFAULT 'reserved' CHECK (state IN ('reserved','sending','sent','failed','cancelled')),
        failure_certainty TEXT DEFAULT '',
        provider_message_id TEXT DEFAULT '',
        environment TEXT NOT NULL DEFAULT 'production',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        sent_at TIMESTAMP DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_daily_reservations_date_state
        ON daily_reservations(prague_date, state, environment);
    CREATE INDEX IF NOT EXISTS idx_daily_reservations_idempotency
        ON daily_reservations(idempotency_key, environment) WHERE idempotency_key != '';
    CREATE INDEX IF NOT EXISTS idx_daily_reservations_outbox
        ON daily_reservations(outbox_id, environment) WHERE outbox_id != '';
    CREATE TABLE IF NOT EXISTS daily_rejections (
        prague_date TEXT NOT NULL,
        environment TEXT NOT NULL DEFAULT 'production',
        rejected_count INTEGER NOT NULL DEFAULT 0,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (prague_date, environment)
    );
    """,
    # ── v60: per-contact communication state on contact_suppressions ──
    # reply_status: '' | genuine | auto_reply | bounced | unsubscribed | uncertain
    # followup_suppressed is the durable stop-on-reply flag checked before
    # every automated follow-up send, on top of the suppression state.
    """
    ALTER TABLE contact_suppressions ADD COLUMN contact_id TEXT DEFAULT '';
    ALTER TABLE contact_suppressions ADD COLUMN first_outreach_sent_at TIMESTAMP DEFAULT '';
    ALTER TABLE contact_suppressions ADD COLUMN last_outbound_sent_at TIMESTAMP DEFAULT '';
    ALTER TABLE contact_suppressions ADD COLUMN first_reply_received_at TIMESTAMP DEFAULT '';
    ALTER TABLE contact_suppressions ADD COLUMN last_reply_received_at TIMESTAMP DEFAULT '';
    ALTER TABLE contact_suppressions ADD COLUMN reply_status TEXT DEFAULT '';
    ALTER TABLE contact_suppressions ADD COLUMN followup_suppressed INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX IF NOT EXISTS idx_contact_suppressions_followup_suppressed
        ON contact_suppressions(followup_suppressed);
    UPDATE contact_suppressions
       SET followup_suppressed = 1, reply_status = 'genuine',
           first_reply_received_at = COALESCE(NULLIF(first_reply_received_at, ''), NULLIF(updated_at, ''), created_at),
           last_reply_received_at = COALESCE(NULLIF(last_reply_received_at, ''), NULLIF(updated_at, ''), created_at)
     WHERE state = 'REPLIED';
    UPDATE contact_suppressions
       SET followup_suppressed = 1, reply_status = 'unsubscribed'
     WHERE state = 'UNSUBSCRIBED';
    UPDATE contact_suppressions
       SET followup_suppressed = 1, reply_status = 'bounced'
     WHERE state = 'BOUNCED';
    UPDATE contact_suppressions
       SET followup_suppressed = 1, reply_status = 'uncertain'
     WHERE state = 'UNCERTAIN';
    UPDATE contact_suppressions
       SET followup_suppressed = 1
     WHERE state IN ('MANUALLY_SUPPRESSED', 'COMPLETED');
    """,
    # ── v61: permanent outbound email ledger ──
    # One append-only row per individual outbound message across every
    # sending path (first outreach, follow-ups, replies, warmup, manual).
    # Written by SendGateway around the provider call: created/reserved
    # before, sending at provider start, sent/failed/uncertain after.
    # sent_at is the actual provider-acceptance moment (UTC ISO), with
    # the Europe/Prague local form and Prague calendar date alongside.
    """
    CREATE TABLE IF NOT EXISTS outbound_email_events (
        id TEXT PRIMARY KEY,
        message_id TEXT DEFAULT '',
        provider_message_id TEXT DEFAULT '',
        contact_id TEXT DEFAULT '',
        normalized_email TEXT NOT NULL DEFAULT '',
        recipient_email TEXT DEFAULT '',
        campaign_id TEXT DEFAULT '',
        campaign_name TEXT DEFAULT '',
        sequence_number INTEGER DEFAULT 1,
        email_type TEXT DEFAULT '',
        subject TEXT DEFAULT '',
        body_hash TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        reserved_at TIMESTAMP DEFAULT '',
        sending_started_at TIMESTAMP DEFAULT '',
        sent_at TIMESTAMP DEFAULT '',
        sent_at_local TIMESTAMP DEFAULT '',
        sending_date_local TEXT DEFAULT '',
        timezone TEXT NOT NULL DEFAULT 'Europe/Prague',
        delivery_status TEXT NOT NULL DEFAULT 'created' CHECK (delivery_status IN ('created','reserved','sending','sent','failed','uncertain','cancelled')),
        provider_response TEXT DEFAULT '',
        idempotency_key TEXT DEFAULT '',
        daily_reservation_id TEXT DEFAULT '',
        outbox_id TEXT DEFAULT '',
        environment TEXT NOT NULL DEFAULT 'production',
        error_message TEXT DEFAULT '',
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_outbound_events_email_sent
        ON outbound_email_events(normalized_email, sent_at);
    CREATE INDEX IF NOT EXISTS idx_outbound_events_date_status
        ON outbound_email_events(sending_date_local, delivery_status);
    CREATE INDEX IF NOT EXISTS idx_outbound_events_campaign
        ON outbound_email_events(campaign_id, sent_at);
    CREATE INDEX IF NOT EXISTS idx_outbound_events_idempotency
        ON outbound_email_events(idempotency_key, environment) WHERE idempotency_key != '';
    CREATE INDEX IF NOT EXISTS idx_outbound_events_reservation
        ON outbound_email_events(daily_reservation_id, environment) WHERE daily_reservation_id != '';
    CREATE INDEX IF NOT EXISTS idx_outbound_events_provider_msg
        ON outbound_email_events(provider_message_id, environment) WHERE provider_message_id != '';
    """,
    # ── v62: persisted four-business-day follow-up schedules ──
    # One row per (contact, first outreach) sequence. The first outreach
    # timestamps are immutable once recorded; recalculation only refreshes
    # elapsed counts and never rewrites the original send time.
    """
    CREATE TABLE IF NOT EXISTS followup_schedules (
        id TEXT PRIMARY KEY,
        contact_id TEXT DEFAULT '',
        normalized_email TEXT NOT NULL DEFAULT '',
        campaign_id TEXT DEFAULT '',
        first_message_id TEXT DEFAULT '',
        provider_message_id TEXT DEFAULT '',
        first_outreach_sent_at TIMESTAMP DEFAULT '',
        first_outreach_sent_at_local TIMESTAMP DEFAULT '',
        first_outreach_sending_date TEXT DEFAULT '',
        business_days_required INTEGER DEFAULT 4,
        business_days_elapsed INTEGER DEFAULT 0,
        calculated_followup_eligible_at TIMESTAMP DEFAULT '',
        calculated_followup_eligible_date TEXT DEFAULT '',
        next_followup_at TIMESTAMP DEFAULT '',
        followup_status TEXT DEFAULT 'pending',
        followup_sequence_number INTEGER DEFAULT 1,
        followup_id TEXT DEFAULT '',
        excluded_weekends_json TEXT DEFAULT '[]',
        excluded_holidays_json TEXT DEFAULT '[]',
        delay_reason TEXT DEFAULT '',
        cancellation_reason TEXT DEFAULT '',
        last_schedule_recalculated_at TIMESTAMP DEFAULT '',
        environment TEXT NOT NULL DEFAULT 'production',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_followup_schedules_email
        ON followup_schedules(normalized_email, environment);
    CREATE INDEX IF NOT EXISTS idx_followup_schedules_status_due
        ON followup_schedules(followup_status, next_followup_at);
    CREATE INDEX IF NOT EXISTS idx_followup_schedules_provider_msg
        ON followup_schedules(provider_message_id, environment) WHERE provider_message_id != '';
    ALTER TABLE outreach_followups ADD COLUMN first_outreach_sent_at TIMESTAMP DEFAULT '';
    ALTER TABLE outreach_followups ADD COLUMN eligible_date TEXT DEFAULT '';
    ALTER TABLE outreach_followups ADD COLUMN excluded_weekends_json TEXT DEFAULT '[]';
    ALTER TABLE outreach_followups ADD COLUMN excluded_holidays_json TEXT DEFAULT '[]';
    ALTER TABLE outreach_followups ADD COLUMN delay_reason TEXT DEFAULT '';
    ALTER TABLE outreach_followups ADD COLUMN business_days_required INTEGER DEFAULT 4;
    """,
    # ── v63: environment scoping for the actions audit log ──
    # recent_delivery_feedback scopes its denominator by environment;
    # the numerator (bounce/complaint actions) must be scoped the same
    # way so test/dev events can never pollute production statistics.
    # Existing rows predate scoping and are production history.
    """
    ALTER TABLE actions ADD COLUMN environment TEXT DEFAULT 'production';
    CREATE INDEX IF NOT EXISTS idx_actions_env_type_created
        ON actions(environment, action_type, created_at);
    """,
    # ── v64: global first-touch reservations ──
    # One row per (environment, normalized email): the durable, atomic
    # claim that a contact receives exactly one initial outreach email
    # across ALL campaigns/approval paths. Campaign IDs never create
    # separate eligibility. Enforced by UNIQUE(environment,
    # normalized_email) + BEGIN IMMEDIATE (SQLite) / advisory lock +
    # ON CONFLICT DO NOTHING (PostgreSQL). See rflow/first_touch.py.
    """
    CREATE TABLE IF NOT EXISTS first_touch_reservations (
        id TEXT PRIMARY KEY,
        environment TEXT NOT NULL DEFAULT 'production',
        normalized_email TEXT NOT NULL,
        contact_id TEXT DEFAULT '',
        campaign_id TEXT DEFAULT '',
        outbox_id TEXT DEFAULT '',
        idempotency_key TEXT DEFAULT '',
        state TEXT NOT NULL DEFAULT 'reserved'
            CHECK(state IN ('reserved','sending','sent','failed_definite','uncertain')),
        provider_message_id TEXT DEFAULT '',
        daily_reservation_id TEXT DEFAULT '',
        error_message TEXT DEFAULT '',
        sent_at TIMESTAMP DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(environment, normalized_email)
    );
    CREATE INDEX IF NOT EXISTS idx_first_touch_state
        ON first_touch_reservations(environment, state);
    CREATE INDEX IF NOT EXISTS idx_first_touch_campaign
        ON first_touch_reservations(campaign_id);
    """,
    # ── v65: company intelligence & contact verification (Phase 2) ──
    # Append-only audit history: company identity/activity/relevance
    # verifications, official contact discoveries with source evidence,
    # and Company Quality Gate decisions. Existing rows are never
    # rewritten; each research run adds new history. See
    # rflow/company_intelligence.py. Additive only; prod sending stays
    # governed by the existing gateway guards.
    """
    CREATE TABLE IF NOT EXISTS company_verification_history (
        id TEXT PRIMARY KEY,
        company_id TEXT DEFAULT '',
        prospect_id TEXT DEFAULT '',
        environment TEXT NOT NULL DEFAULT 'production',
        official_name TEXT DEFAULT '',
        official_domain TEXT DEFAULT '',
        website_url TEXT DEFAULT '',
        identity_status TEXT DEFAULT 'unknown',
        activity_status TEXT DEFAULT 'unknown',
        relevance_status TEXT DEFAULT 'unknown',
        identity_evidence_json TEXT DEFAULT '{}',
        reasons_json TEXT DEFAULT '[]',
        confidence REAL DEFAULT 0.0,
        checked_at TIMESTAMP DEFAULT '',
        expires_at TIMESTAMP DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS contact_discovery_history (
        id TEXT PRIMARY KEY,
        company_id TEXT DEFAULT '',
        prospect_id TEXT DEFAULT '',
        environment TEXT NOT NULL DEFAULT 'production',
        email_original TEXT DEFAULT '',
        email_normalized TEXT DEFAULT '',
        source_url TEXT DEFAULT '',
        source_type TEXT DEFAULT 'unknown',
        relevance_category TEXT DEFAULT 'unconfirmed',
        relevance_score INTEGER DEFAULT 0,
        relevance_reasons_json TEXT DEFAULT '[]',
        email_verification_state TEXT DEFAULT 'unknown',
        email_verification_ref TEXT DEFAULT '',
        evidence_json TEXT DEFAULT '{}',
        discovered_at TIMESTAMP DEFAULT '',
        expires_at TIMESTAMP DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS company_quality_gate_history (
        id TEXT PRIMARY KEY,
        company_id TEXT DEFAULT '',
        prospect_id TEXT DEFAULT '',
        environment TEXT NOT NULL DEFAULT 'production',
        decision TEXT DEFAULT 'unknown',
        dimensions_json TEXT DEFAULT '{}',
        reasons_json TEXT DEFAULT '[]',
        selected_email TEXT DEFAULT '',
        checked_at TIMESTAMP DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS idx_company_verif_env_company
        ON company_verification_history(environment, company_id, checked_at);
    CREATE INDEX IF NOT EXISTS idx_contact_disc_env_email
        ON contact_discovery_history(environment, email_normalized, discovered_at);
    CREATE INDEX IF NOT EXISTS idx_contact_disc_env_company
        ON contact_discovery_history(environment, company_id, discovered_at);
    CREATE INDEX IF NOT EXISTS idx_quality_gate_env_company
        ON company_quality_gate_history(environment, company_id, checked_at);
    """,
    # ── v66: Controlled Recovery canary authorization store (append-only) ──
    # Events only: AUTHORIZED / REVOKED rows per authorization_id. No row
    # is ever created by agents/schedulers; creation is an explicit
    # operator action via StateManager.create_canary_authorization()
    # (no CLI/UI in this sprint). canary_reservations is owned atomically
    # by DailySendingGuard (same DDL there). See rflow/recovery_policy.py.
    """
    CREATE TABLE IF NOT EXISTS canary_authorizations (
        id TEXT PRIMARY KEY,
        authorization_id TEXT NOT NULL DEFAULT '',
        event_type TEXT NOT NULL DEFAULT 'AUTHORIZED',
        environment TEXT NOT NULL DEFAULT 'production',
        operator TEXT DEFAULT '',
        policy_version TEXT DEFAULT '',
        approval_reason TEXT DEFAULT '',
        max_total_messages INTEGER DEFAULT 0,
        max_daily_messages INTEGER DEFAULT 0,
        allowlist_json TEXT DEFAULT '[]',
        revocation_reason TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT '',
        expires_at TIMESTAMP DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_canary_auth_env_auth
        ON canary_authorizations(environment, authorization_id, created_at);
    CREATE TABLE IF NOT EXISTS canary_reservations (
        id TEXT PRIMARY KEY,
        authorization_id TEXT NOT NULL DEFAULT '',
        prospect_id TEXT DEFAULT '',
        outbox_id TEXT DEFAULT '',
        daily_reservation_id TEXT DEFAULT '',
        prague_date TEXT DEFAULT '',
        state TEXT NOT NULL DEFAULT 'reserved',
        provider_message_id TEXT DEFAULT '',
        environment TEXT NOT NULL DEFAULT 'production',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        sent_at TIMESTAMP DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_canary_reservations_auth
        ON canary_reservations(environment, authorization_id, prague_date, state);
    CREATE INDEX IF NOT EXISTS idx_canary_reservations_daily
        ON canary_reservations(daily_reservation_id, environment);
    """,
]
KNOWLEDGE_REVIEW_HISTORY_VERSION = 30

BRAIN_PROVIDERS = ("claude", "codex")
_USAGE_LOG_COLUMN = {"claude": "claude_calls", "codex": "codex_calls"}

# When a company was last profiled: the newer of the explicit check stamp
# (set on every attempt, reachable or not) and its latest profile observation
# (written by any path, including ones that never stamp the column).
_LAST_PROFILED_JOIN = """LEFT JOIN (
                       SELECT company_id, MAX(observed_at) AS last_seen
                       FROM observations WHERE collector = 'profile'
                       GROUP BY company_id
                   ) p ON p.company_id = c.id"""
_LAST_PROFILED = (
    "(CASE WHEN p.last_seen IS NULL OR c.profile_checked_at > p.last_seen"
    " THEN c.profile_checked_at ELSE p.last_seen END)"
)

# Column whitelists for dynamic UPDATEs (prevents SQL injection via kwargs).
_CAMPAIGN_COLUMNS = frozenset({
    "name", "channel", "instantly_campaign_id",
    "sequence_json", "prospect_ids_json", "status",
})
_CONVERSATION_COLUMNS = frozenset({
    "prospect_id", "campaign_id", "channel",
    "thread_json", "intent", "stage", "status", "mailbox_id",
})
_CONVERSATION_AUTONOMY_STATES = frozenset({
    "new", "processing", "auto_reply_eligible", "auto_reply_pending",
    "auto_reply_sent", "awaiting_operator", "operator_replied", "resolved",
    "suppressed", "failed",
})
_CONVERSATION_AUTONOMY_KEY = "operator_center.conversation_autonomy:"


@dataclass
class InternalTestPermit:
    id: str
    status: str
    to_email: str


class StateManager:
    def __init__(
        self,
        db_path: str | None = None,
        environment: str | None = None,
        test_root: str | Path | None = None,
    ):
        # Environment: 'production' | 'demo' | 'test' — controls data isolation
        # Reads from RFLOW_ENV env var, defaults to 'production'
        # When no explicit environment is given (environment=None and RFLOW_ENV not set),
        # allow SQLite for backward compatibility with tests.
        env_setting = (
            environment
            if environment is not None
            else os.environ.get("RFLOW_ENV", "")
        )
        explicit_env = environment is not None or bool(
            os.environ.get("RFLOW_ENV", "").strip()
        )
        env_value = env_setting.strip().lower()
        if env_value not in ("production", "demo", "test"):
            env_value = "production"
        self.environment = env_value

        production = self.environment == "production"
        if not db_path:
            # A bare StateManager() inside a home uses that home's database,
            # never the process default (a server's other workspaces).
            from rflow.workspace_home import _HOME
            home = _HOME.get()
            db_path = (
                main_locator(DB_PATH)
                if production or home is None
                else str(home.db_path)
            )
        if test_root is not None and self.environment != "test":
            raise ValueError("An explicit test root is only valid in test mode")
        elif production and not storage.manages_schema(db_path) and explicit_env:
            if (
                os.environ.get("RFLOW_ENV", "").strip().lower() != "production"
                or not os.environ.get("RFLOW_SQLITE_PATH", "").strip()
                or os.environ.get("RFLOW_DATABASE_URL", "").strip()
            ):
                raise RuntimeError(
                    "Production StateManager instances must use the configured "
                    "PostgreSQL backend or explicit RFLOW_SQLITE_PATH."
                )
            configured_locator = main_locator(db_path)
            if configured_locator != str(db_path):
                raise RuntimeError(
                    "Production StateManager instances must use the configured "
                    "PostgreSQL backend or explicit RFLOW_SQLITE_PATH."
                )
            db_path = configured_locator
        if not storage.manages_schema(db_path):
            db_path = validate_sqlite_path(
                db_path,
                test_mode=self.environment == "test",
                test_root=test_root,
            )
        elif self.environment == "test":
            raise ValueError("Test mode requires an isolated SQLite database")
        self.db_path = db_path

    async def _ensure_internal_test_permit_table(self, db) -> None:
        await db.execute(
            """CREATE TABLE IF NOT EXISTS internal_test_permits (
                id TEXT PRIMARY KEY,
                original_message_id TEXT NOT NULL,
                to_email TEXT NOT NULL,
                sender_identity TEXT NOT NULL,
                subject_fingerprint TEXT NOT NULL,
                body_fingerprint TEXT NOT NULL,
                combined_fingerprint TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                audit_correlation_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                authorized_by TEXT,
                consumed_by TEXT,
                smtp_result TEXT,
                smtp_code INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )

    async def create_internal_test_permit(
        self,
        *,
        original_message_id: str,
        to_email: str,
        sender_identity: str,
        subject_fingerprint: str,
        body_fingerprint: str,
        combined_fingerprint: str,
        expires_at: str,
        audit_correlation_id: str,
    ) -> InternalTestPermit:
        self._require_test_permit_environment()
        permit_id = _new_id()
        now = datetime.now(UTC).isoformat()
        async with self._connect() as db:
            await self._ensure_internal_test_permit_table(db)
            await db.execute(
                """INSERT INTO internal_test_permits (
                    id,original_message_id,to_email,sender_identity,
                    subject_fingerprint,body_fingerprint,combined_fingerprint,
                    expires_at,audit_correlation_id,status,created_at,updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    permit_id, original_message_id, to_email, sender_identity,
                    subject_fingerprint, body_fingerprint, combined_fingerprint,
                    expires_at, audit_correlation_id, "pending", now, now,
                ),
            )
            await db.commit()
        return InternalTestPermit(id=permit_id, status="pending", to_email=to_email)

    async def approve_internal_test_permit(
        self, permit_id: str, *, authorized_by: str
    ) -> bool:
        self._require_test_permit_environment()
        now = datetime.now(UTC).isoformat()
        async with self._connect() as db:
            await self._ensure_internal_test_permit_table(db)
            cursor = await db.execute(
                """UPDATE internal_test_permits
                   SET status='approved', authorized_by=?, updated_at=?
                   WHERE id=? AND status='pending'""",
                (authorized_by, now, permit_id),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def consume_internal_test_permit(
        self,
        permit_id: str,
        *,
        consumed_by: str,
        smtp_result: str,
        smtp_code: int | None = None,
    ) -> InternalTestPermit | None:
        self._require_test_permit_environment()
        now = datetime.now(UTC).isoformat()
        async with self._connect() as db:
            await self._ensure_internal_test_permit_table(db)
            cursor = await db.execute(
                """UPDATE internal_test_permits
                   SET status='consumed', consumed_by=?, smtp_result=?,
                       smtp_code=?, updated_at=?
                   WHERE id=? AND status='approved'""",
                (consumed_by, smtp_result, smtp_code, now, permit_id),
            )
            await db.commit()
            if cursor.rowcount != 1:
                return None
            async with db.execute(
                "SELECT id,status,to_email FROM internal_test_permits WHERE id=?",
                (permit_id,),
            ) as result:
                row = await result.fetchone()
        return InternalTestPermit(*row) if row else None

    def _require_test_permit_environment(self) -> None:
        if self.environment != "test":
            raise ValueError("Internal test permits are restricted to test environment")

    @asynccontextmanager
    async def _connect(self):
        """Open a connection with sane concurrency settings.

        `timeout` maps to SQLite's busy handler, so writers wait for locks
        (e.g. while the dashboard holds a read) instead of erroring. The
        locator may also name a registered storage backend (rflow.storage).
        """
        async with storage.connect(self.db_path, timeout=BUSY_TIMEOUT_SECONDS) as db:
            yield db

    async def init_db(self):
        """Create/upgrade the schema. Safe to call on every startup."""
        if storage.manages_schema(self.db_path):
            # A backend that owns its schema is only checked, never migrated here.
            await storage.check_schema(self.db_path)
            return
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as db:
            # WAL is persistent in the DB file: readers (dashboard) never
            # block the writer (agent) and vice versa.
            await _enable_wal(db)
            await db.execute("PRAGMA synchronous=NORMAL")

            await db.execute("BEGIN IMMEDIATE")
            try:
                async with db.execute("PRAGMA user_version") as cursor:
                    (version,) = await cursor.fetchone()
                for target, script in enumerate(MIGRATIONS, start=1):
                    if version < target:
                        # executescript commits an open transaction. Keep DDL,
                        # triggers and the version stamp inside the same lock.
                        statement = ""
                        for char in script:
                            statement += char
                            if char == ";" and sqlite3.complete_statement(statement):
                                add_column = re.match(
                                    r"\s*ALTER\s+TABLE\s+([A-Za-z_]\w*)\s+ADD\s+COLUMN\s+"
                                    r"([A-Za-z_]\w*)\b",
                                    statement,
                                    re.IGNORECASE,
                                )
                                already_present = False
                                if add_column:
                                    async with db.execute(
                                        f'PRAGMA table_info("{add_column.group(1)}")'
                                    ) as cursor:
                                        already_present = any(
                                            row[1] == add_column.group(2)
                                            for row in await cursor.fetchall()
                                        )
                                if not already_present:
                                    await db.execute(statement)
                                statement = ""
                        if statement.strip():
                            await db.execute(statement)
                        await db.execute(f"PRAGMA user_version = {target}")
                if version < KNOWLEDGE_REVIEW_HISTORY_VERSION:
                    db.row_factory = aiosqlite.Row
                    async with db.execute(
                        """SELECT * FROM knowledge_entries
                           WHERE review_status IN ('approved','rejected','needs_revision')
                              OR approved=1"""
                    ) as cursor:
                        legacy_reviews = await cursor.fetchall()
                    for entry in legacy_reviews:
                        await self._append_knowledge_review_history(
                            db,
                            entry,
                            "legacy_snapshot",
                            entry["reviewed_by"] or "legacy-operator-unknown",
                            "Snapshot of the existing reviewed version during v30 migration; "
                            "older decision history was not available.",
                            reviewed_at=entry["reviewed_at"] or _utcnow().isoformat(),
                        )
                if 0 < version < 18:
                    # Existing installs may already have legacy Czech outreach
                    # state; require explicit re-activation after upgrading.
                    await db.execute(
                        "UPDATE outreach_policy SET czech_required=1 WHERE id=1"
                    )
                await db.commit()
                # Ensure ai_budget_reservations has input_tokens/output_tokens
                # columns (added in Phase 7.12; existing v27 databases lack them).
                async with db.execute(
                    "PRAGMA table_info(ai_budget_reservations)"
                ) as cursor:
                    existing_cols = {row[1] for row in await cursor.fetchall()}
                if "input_tokens" not in existing_cols:
                    await db.execute(
                        "ALTER TABLE ai_budget_reservations "
                        "ADD COLUMN input_tokens INTEGER NOT NULL DEFAULT 0"
                    )
                if "output_tokens" not in existing_cols:
                    await db.execute(
                        "ALTER TABLE ai_budget_reservations "
                        "ADD COLUMN output_tokens INTEGER NOT NULL DEFAULT 0"
                    )
            except BaseException:
                await asyncio.shield(db.rollback())
                raise

    async def import_legacy_history(
        self, *, leads, historical_outreach, outreach_messages, expected_counts=None,
    ):
        """Import supplied legacy rows without reading or mutating public source tables."""
        from rflow.legacy_import import import_legacy_history

        async with self._connect() as db:
            return await import_legacy_history(
                db,
                leads=leads,
                historical_outreach=historical_outreach,
                outreach_messages=outreach_messages,
                expected_counts=expected_counts,
            )

    async def record_company_profile(
        self, company_id: str, profile: dict, facts: list[dict], *,
        source: str, source_url: str = "", actor_id: str = "primary_operator",
    ) -> int:
        """Append a profile version and its sourced facts; never overwrite history."""
        if not isinstance(profile, dict) or not isinstance(facts, list):
            raise TypeError("profile and facts must be a mapping and a list")
        if not company_id or not source or not actor_id:
            raise ValueError("company, source, and actor are required")
        normalized_facts = []
        for fact in facts:
            if not isinstance(fact, dict) or not fact.get("fact_key"):
                raise ValueError("each profile fact needs a fact_key")
            classification = fact.get("classification")
            if classification not in ("verified", "estimate", "unknown"):
                raise ValueError("profile fact classification is invalid")
            fact_source = str(fact.get("source_url") or source_url or "")
            observed_at = str(fact.get("observed_at") or _utcnow().isoformat())
            confidence = fact.get("confidence")
            if confidence is not None and not 0 <= float(confidence) <= 1:
                raise ValueError("profile fact confidence must be between zero and one")
            verified_at = str(fact.get("verified_at") or "")
            if classification == "verified" and (not fact_source or not verified_at):
                raise ValueError(
                    "verified profile facts require a source and verification time"
                )
            normalized_facts.append({
                "fact_key": str(fact["fact_key"]),
                "value": fact.get("value"),
                "classification": classification,
                "source_type": str(fact.get("source_type") or ""),
                "source_url": fact_source,
                "observed_at": observed_at,
                "verified_at": verified_at,
                "confidence": confidence,
                "source_title": str(fact.get("source_title") or ""),
                "source_excerpt": str(fact.get("source_excerpt") or ""),
                "expires_at": str(fact.get("expires_at") or ""),
                "extraction_method": str(fact.get("extraction_method") or ""),
                "source_reliability": str(fact.get("source_reliability") or ""),
                "verification_status": str(fact.get("verification_status") or ""),
                "is_explicit": bool(fact.get("is_explicit", False)),
                "source_available": bool(fact.get("source_available", False)),
            })

        version_id = uuid.uuid4().hex
        now = _utcnow().isoformat()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            company = await (await db.execute(
                "SELECT id,domain FROM companies WHERE id=?", (company_id,)
            )).fetchone()
            if not company:
                await db.rollback()
                raise ValueError("company does not exist")
            current = await (await db.execute(
                "SELECT current_version FROM company_profiles WHERE company_id=?",
                (company_id,),
            )).fetchone()
            version = int(current[0]) + 1 if current else 1
            previous_version = int(current[0]) if current else 0
            previous_values = {}
            if previous_version:
                previous_rows = await (await db.execute(
                    """SELECT fact_key,value_json FROM company_profile_facts
                       WHERE company_id=? AND version=?""",
                    (company_id, previous_version),
                )).fetchall()
                for previous in previous_rows:
                    try:
                        stored = json.loads(previous[1])
                    except (TypeError, ValueError):
                        stored = previous[1]
                    previous_values.setdefault(previous[0], set()).add(
                        json.dumps(
                            stored.get("value") if isinstance(stored, dict)
                            and "_evidence" in stored else stored,
                            sort_keys=True, ensure_ascii=False, default=str,
                        )
                    )
            await db.execute(
                """INSERT INTO company_profile_versions
                   (id,company_id,version,profile_json,source,source_url,created_at,created_by)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    version_id, company_id, version,
                    json.dumps(profile, sort_keys=True, ensure_ascii=False, default=str),
                    source, source_url, now, actor_id,
                ),
            )
            await db.execute(
                """INSERT INTO company_profiles(company_id,current_version,updated_at)
                   VALUES (?,?,?)
                   ON CONFLICT(company_id) DO UPDATE SET
                     current_version=excluded.current_version,updated_at=excluded.updated_at""",
                (company_id, version, now),
            )
            changed_fact_types = []
            for fact in normalized_facts:
                key = fact["fact_key"]
                value_json = json.dumps(
                    fact["value"], sort_keys=True, ensure_ascii=False, default=str
                )
                if key not in previous_values or value_json not in previous_values[key]:
                    changed_fact_types.append(key)
                company_domain = str(company[1] or "")
                reliability = classify_source(
                    fact["source_url"], company_domain, fact["source_reliability"]
                )
                source_url_domain = source_domain(fact["source_url"])
                verification_status = fact["verification_status"].lower()
                if verification_status not in VALID_VERIFICATION:
                    verification_status = (
                        "inference" if fact["classification"] == "estimate"
                        else "unverified"
                    )
                observed_at = fact["observed_at"]
                expires_at = fact["expires_at"]
                if not expires_at:
                    try:
                        observed = datetime.fromisoformat(
                            observed_at.replace("Z", "+00:00")
                        )
                        expires_at = (
                            observed + timedelta(days=DEFAULT_FRESHNESS_DAYS.get(
                                key.lower(), 90,
                            ))
                        ).isoformat()
                    except (AttributeError, TypeError, ValueError):
                        expires_at = ""
                evidence_metadata = {
                    "source_domain": source_url_domain,
                    "source_title": fact["source_title"],
                    "source_excerpt": fact["source_excerpt"],
                    "last_verified_at": fact["verified_at"],
                    "expires_at": expires_at,
                    "expiration_is_explicit": bool(fact["expires_at"]),
                    "extraction_method": fact["extraction_method"],
                    "source_reliability": reliability,
                    "verification_status": verification_status,
                    "is_explicit": fact["is_explicit"],
                    "source_available": fact["source_available"],
                }
                await db.execute(
                    """INSERT INTO company_profile_facts
                       (id,company_id,version,version_id,fact_key,value_json,classification,
                        source_type,source_url,observed_at,verified_at,confidence,
                        source_domain,source_title,source_excerpt,expires_at,extraction_method,
                        source_reliability,verification_status,is_explicit)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        uuid.uuid4().hex, company_id, version, version_id, key,
                        json.dumps(
                            {"value": fact["value"], "_evidence": evidence_metadata},
                            sort_keys=True, ensure_ascii=False, default=str,
                        ),
                        fact["classification"], fact["source_type"], fact["source_url"],
                        observed_at, fact["verified_at"], fact["confidence"],
                        source_url_domain, fact["source_title"], fact["source_excerpt"],
                        expires_at, fact["extraction_method"], reliability,
                        verification_status, int(fact["is_explicit"]),
                    ),
                )
            await db.execute(
                """INSERT INTO audit_log
                   (id,actor_id,action,entity_type,entity_id,details_json)
                   VALUES (?,?,?,'company_profile',?,?)""",
                (
                    uuid.uuid4().hex, actor_id, "profile_version_created", company_id,
                    json.dumps({"version": version, "fact_count": len(normalized_facts)}),
                ),
            )
            if previous_version:
                await db.execute(
                    """INSERT INTO audit_log
                       (id,actor_id,action,entity_type,entity_id,details_json)
                       VALUES (?,?,?,'company_research',?,?)""",
                    (
                        uuid.uuid4().hex, actor_id, "research_version_changed",
                        company_id, json.dumps({
                            "previous_version": previous_version,
                            "current_version": version,
                            "changed_fact_types": sorted(set(changed_fact_types)),
                            "pending_drafts_revalidated": True,
                        }),
                    ),
                )
            await db.commit()
        await self._revalidate_company_pending_drafts(company_id)
        return version

    async def get_company_evidence_package(
        self, company_id: str, *, freshness_days: dict | None = None,
    ) -> dict:
        """Return the versioned, categorized evidence supplied to the Writer."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                """SELECT c.domain,COALESCE(cp.current_version,0)
                   FROM companies c LEFT JOIN company_profiles cp ON cp.company_id=c.id
                   WHERE c.id=? AND c.environment=?""",
                (company_id, self.environment),
            )).fetchone()
            if not row:
                return build_evidence_package(
                    [], company_id=company_id, freshness_days=freshness_days,
                )
            facts = await (await db.execute(
                """SELECT id,company_id,version,fact_key,value_json,classification,
                          source_type,source_url,observed_at,verified_at,confidence,
                          source_domain,source_title,source_excerpt,expires_at,
                          extraction_method,source_reliability,verification_status,
                          is_explicit
                   FROM company_profile_facts WHERE company_id=?
                   ORDER BY version,fact_key,id""",
                (company_id,),
            )).fetchall()
            rows = [dict(fact) for fact in facts]
            return build_evidence_package(
                rows, company_id=company_id, company_domain=str(row[0] or ""),
                current_version=int(row[1] or 0), freshness_days=freshness_days,
            )

    async def record_email_claim_review(
        self, *, outbox_id: str, prospect_id: str, company_id: str,
        subject: str, body: str, validation: dict, final_decision: str,
        provider_confirmation: dict | None = None,
    ) -> dict:
        """Append a reproducible claim decision to the immutable audit ledger."""
        content = {"subject": str(subject or ""), "body": str(body or "")}
        content_hash = hashlib.sha256(
            json.dumps(content, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        details = {
            "outbox_id": outbox_id,
            "prospect_id": prospect_id,
            "company_id": company_id,
            "research_version": int(validation.get("research_version") or 0),
            "snapshot_sha256": str(validation.get("snapshot_sha256") or ""),
            "evidence_ids": list(validation.get("evidence_ids") or []),
            "generated_content": content,
            "content_sha256": content_hash,
            "claims": list(validation.get("claims") or []),
            "warnings": list(validation.get("warnings") or []),
            "decision": str(validation.get("decision") or "requires_review"),
            "safe_for_automatic_send": bool(
                validation.get("safe_for_automatic_send", False)
            ),
            "validator_version": str(validation.get("validator_version") or "unknown"),
            "validated_at": _utcnow().isoformat(),
            "final_decision": str(final_decision or ""),
            "provider_confirmation": dict(provider_confirmation or {}),
        }
        encoded = json.dumps(details, sort_keys=True, ensure_ascii=False, default=str)
        if len(encoded) > 48_000:
            raise ValueError("email claim review exceeds the audit record size limit")
        async with self._connect() as db:
            latest = await (await db.execute(
                """SELECT details_json FROM audit_log
                   WHERE entity_type='email_claim_review' AND entity_id=?
                   ORDER BY created_at DESC,id DESC LIMIT 1""",
                (outbox_id,),
            )).fetchone()
            if latest:
                try:
                    previous = json.loads(latest[0])
                except (TypeError, ValueError):
                    previous = {}
                if all(previous.get(key) == details.get(key) for key in (
                    "research_version", "snapshot_sha256", "content_sha256",
                    "decision", "final_decision", "validator_version",
                )):
                    return previous
            await db.execute(
                """INSERT INTO audit_log
                   (id,actor_id,action,entity_type,entity_id,details_json,created_at)
                   VALUES (?,?,?,'email_claim_review',?,?,?)""",
                (
                    uuid.uuid4().hex, "evidence_validator", "claim_validation",
                    outbox_id, encoded, _utcnow().isoformat(),
                ),
            )
            await db.commit()
        return details

    async def get_email_claim_review(self, outbox_id: str) -> dict | None:
        async with self._connect() as db:
            row = await (await db.execute(
                """SELECT details_json FROM audit_log
                   WHERE entity_type='email_claim_review' AND entity_id=?
                   ORDER BY created_at DESC,id DESC LIMIT 1""",
                (outbox_id,),
            )).fetchone()
        if not row:
            return None
        try:
            return json.loads(row[0])
        except (TypeError, ValueError):
            return None

    async def _reply_evidence_package(
        self, item: dict, *, freshness_days: dict | None = None,
    ) -> tuple[dict, bool]:
        """Build evidence from the reviewed inbound message and its approved sources."""
        message_id = str(item.get("campaign_id") or "").removeprefix("inbox:")
        inbound = await self.get_inbox_message(message_id) if message_id else None
        empty = build_evidence_package(
            [], company_id="approved_business_knowledge",
            freshness_days=freshness_days,
        )
        if (
            not inbound or inbound.get("conversation_id") != item.get("conversation_id")
            or inbound.get("message_id") != item.get("in_reply_to")
        ):
            return empty, False

        analysis = inbound.get("analysis") or {}
        if not isinstance(analysis, dict) or not analysis:
            return empty, False
        category = str(analysis.get("category") or "")
        draft = str(analysis.get("draft_reply") or "")
        review = analysis.get("review") or {}
        policy = analysis.get("policy_evidence") or {}
        rows = []
        valid_context = False

        def append_internal_fact(
            evidence_id: str, title: str, text: str, source_ref: str,
            observed_at: str, extraction_method: str, *, value: str | None = None,
        ) -> None:
            rows.append({
                "id": evidence_id,
                "company_id": "approved_business_knowledge",
                "version": 1,
                "fact_key": "approved_knowledge",
                "value_json": json.dumps(text if value is None else value, ensure_ascii=False),
                "classification": "verified",
                "source_type": "approved_internal",
                "source_url": source_ref,
                "source_domain": "",
                "source_title": title,
                "source_excerpt": text,
                "observed_at": observed_at,
                "verified_at": observed_at,
                "confidence": 1.0,
                "source_available": True,
                "extraction_method": extraction_method,
                "source_reliability": "approved_internal",
                "verification_status": "verified",
                "is_explicit": True,
            })

        if (
            review.get("decision") == "PASS"
            and review.get("approved_response") == draft
            and draft
        ):
            if category == "acknowledgement":
                from rflow.operator_center import controls

                current = await controls(self)
                language = str(policy.get("language") or "")
                template = current["acknowledgement_templates"].get(language, "")
                digest = hashlib.sha256(template.encode("utf-8")).hexdigest()
                if (
                    policy.get("kind") == "acknowledgement_template"
                    and policy.get("sha256") == digest
                    and template == draft
                ):
                    for index, sentence in enumerate(filter(
                        None, (part.strip() for part in re.split(r"(?<=[.!?])\s+", template))
                    )):
                        append_internal_fact(
                            f"operator_policy:acknowledgement:{digest}:{index}",
                            "Current operator-approved acknowledgement template",
                            template, "operator-policy:acknowledgement-template",
                            str(inbound.get("received_at") or _utcnow().isoformat()),
                            "operator_approved_policy", value=sentence,
                        )
                    valid_context = True
            elif category == "availability":
                from rflow.operator_center import automatic_reply_allowed

                if await automatic_reply_allowed(self, category, analysis=analysis):
                    booking_url = str(policy.get("booking_url") or "")
                    booking_source = f"Book a meeting using {booking_url}. {draft}"
                    booking_digest = hashlib.sha256(booking_url.encode("utf-8")).hexdigest()
                    for index, sentence in enumerate(filter(
                        None, (part.strip() for part in re.split(
                            r"(?<=[.!?])\s+", booking_source
                        ))
                    )):
                        append_internal_fact(
                            f"operator_policy:booking_link:{booking_digest}:{index}",
                            "Current operator-approved booking policy",
                            booking_source, "operator-policy:booking-link",
                            str(inbound.get("received_at") or _utcnow().isoformat()),
                            "operator_approved_policy", value=sentence,
                        )
                    valid_context = True
            else:
                from rflow.knowledge_ingest import load_current_approved_knowledge

                source_ids = analysis.get("source_ids")
                if isinstance(source_ids, list) and source_ids:
                    approved = {
                        entry["id"]: entry
                        for entry in await load_current_approved_knowledge(self)
                    }
                    used = [
                        approved[source_id] for source_id in source_ids
                        if isinstance(source_id, str) and source_id in approved
                    ]
                    if used:
                        for entry in used:
                            content = str(entry.get("content") or "")
                            parts = list(filter(
                                None, (
                                    part.strip() for part in re.split(
                                        r"(?<=[.!?])\s+|\n+", content
                                    )
                                )
                            ))
                            for index, sentence in enumerate(parts):
                                append_internal_fact(
                                    f"{entry['id']}:{index}", str(entry.get("title") or ""),
                                    content, str(entry.get("source_ref") or ""),
                                    str(entry.get("reviewed_at") or entry.get("updated_at") or ""),
                                    "operator_approved_knowledge", value=sentence,
                                )
                        valid_context = True

        package = build_evidence_package(
            rows, company_id="approved_business_knowledge",
            current_version=1 if rows else 0,
            freshness_days=freshness_days,
        )
        return package, valid_context

    async def validate_outbox_claims(
        self, outbox_id: str, *, freshness_days: dict | None = None,
        final_decision: str = "pre_send_revalidation",
        subject: str | None = None, body: str | None = None,
        provider_confirmation: dict | None = None,
    ) -> dict:
        """Validate the exact current Outbox content against its evidence snapshot."""
        item = await self.get_outbox_item(outbox_id)
        if not item:
            return {
                "decision": "requires_review",
                "safe_for_automatic_send": False,
                "warnings": ["outbox item is missing"],
                "claims": [],
                "evidence_ids": [],
                "research_version": 0,
                "snapshot_sha256": "",
                "validator_version": "unknown",
            }
        prospect = await self.get_prospect(item["prospect_id"])
        if not prospect:
            validation = {
                "decision": "requires_review",
                "safe_for_automatic_send": False,
                "warnings": ["recipient record is missing"],
                "claims": [],
                "evidence_ids": [],
                "research_version": 0,
                "snapshot_sha256": "",
                "validator_version": "unknown",
            }
            await self.record_email_claim_review(
                outbox_id=outbox_id, prospect_id=str(item.get("prospect_id") or ""),
                company_id="", subject=str(item.get("subject") or ""),
                body=str(item.get("body") or ""), validation=validation,
                final_decision=final_decision,
                provider_confirmation=provider_confirmation,
            )
            return validation
        if item.get("kind") == "reply":
            package, reply_context_valid = await self._reply_evidence_package(
                item, freshness_days=freshness_days,
            )
        else:
            package = await self.get_company_evidence_package(
                prospect.company_id or "", freshness_days=freshness_days,
            )
            reply_context_valid = True
        current_subject = str(item.get("subject") or "") if subject is None else subject
        current_body = str(item.get("body") or "") if body is None else body
        validation = validate_email_claims(
            current_subject, current_body, package,
            company_name="" if item.get("kind") == "reply" else prospect.company,
            contact_name=prospect.full_name(),
        )
        if not reply_context_valid:
            validation["decision"] = "requires_review"
            validation["safe_for_automatic_send"] = False
            validation["warnings"] = sorted({
                *(validation.get("warnings") or []),
                "current approved reply evidence is unavailable",
            })
        await self.record_email_claim_review(
            outbox_id=outbox_id, prospect_id=prospect.id,
            company_id=prospect.company_id or "", subject=current_subject,
            body=current_body, validation=validation,
            final_decision=final_decision,
            provider_confirmation=provider_confirmation,
        )
        return validation

    async def _revalidate_company_pending_drafts(self, company_id: str) -> None:
        package = await self.get_company_evidence_package(company_id)
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                """SELECT o.id,o.prospect_id,o.subject,o.body,o.status,
                          p.company,p.first_name,p.last_name
                   FROM outbox o JOIN prospects p ON p.id=o.prospect_id
                   WHERE p.company_id=? AND o.status IN ('pending_review','approved')""",
                (company_id,),
            )).fetchall()
        for row in rows:
            validation = validate_email_claims(
                row["subject"], row["body"], package,
                company_name=str(row["company"] or ""),
                contact_name=" ".join(filter(None, (
                    row["first_name"], row["last_name"],
                ))),
            )
            await self.record_email_claim_review(
                outbox_id=row["id"], prospect_id=row["prospect_id"],
                company_id=company_id, subject=row["subject"], body=row["body"],
                validation=validation,
                final_decision=(
                    "research_refresh_revalidation_passed"
                    if validation["safe_for_automatic_send"]
                    else "research_refresh_requires_review"
                ),
            )
            if not validation["safe_for_automatic_send"]:
                warning = "; ".join(validation["warnings"])[:250] or (
                    "research changed; claims require review"
                )
                await self.update_outbox_item(
                    row["id"], status="pending_review",
                    error=("claim validation: " + warning)[:300],
                )
            elif str(row["status"]) == "pending_review":
                await self.update_outbox_item(row["id"], error="")

    async def _prior_outreach_blocker(
        self, db, *, email: str, company_id: str, contact_id: str,
        company_name: str, domain: str, exclude_outbox_id: str = "",
    ) -> str | None:
        """Find prior contact across archived and managed history, conservatively."""
        addresses = {_norm(email)} if email else set()
        if company_id:
            rows = await (await db.execute(
                """SELECT DISTINCT ca.normalized_address
                   FROM contact_addresses ca
                   JOIN company_contacts cc ON cc.contact_id=ca.contact_id
                   WHERE cc.company_id=? AND cc.relationship_status='verified'
                     AND ca.address_type='email'
                     AND ca.verification_status='verified'""",
                (company_id,),
            )).fetchall()
            addresses.update(_norm(row[0]) for row in rows if _norm(row[0]))
        addresses = {address for address in addresses if address}
        placeholders = ",".join("?" for _ in addresses) or "''"
        address_values = tuple(sorted(addresses))

        if addresses:
            previous = await (await db.execute(
                f"""SELECT 1 FROM legacy_outreach_events
                    WHERE normalized_email IN ({placeholders})
                    UNION ALL
                    SELECT 1 FROM legacy_messages
                    WHERE normalized_email IN ({placeholders})
                      AND lower(source_status)='sent'
                    UNION ALL
                    SELECT 1 FROM messages
                    WHERE direction='outbound'
                      AND delivery_state IN ('sent','unknown_delivery')
                      AND lower(to_email) IN ({placeholders})
                    UNION ALL
                    SELECT 1 FROM outbox
                    WHERE lower(to_email) IN ({placeholders})
                      AND status IN ('sent','unknown_delivery','sending')
                      AND id!=?
                    LIMIT 1""",
                (*address_values, *address_values, *address_values,
                 *address_values, exclude_outbox_id),
            )).fetchone()
            if previous:
                return "prior_outreach_found"

        if company_id or contact_id:
            previous = await (await db.execute(
                """SELECT 1 FROM messages
                   WHERE direction='outbound'
                     AND delivery_state IN ('sent','unknown_delivery')
                     AND (company_id=? OR contact_id=? OR prospect_id IN
                       (SELECT id FROM prospects
                        WHERE company_id=? OR contact_id=?))
                   UNION ALL
                   SELECT 1 FROM outbox o JOIN prospects p ON p.id=o.prospect_id
                   WHERE o.status IN ('sent','unknown_delivery','sending')
                     AND o.id!=? AND (p.company_id=? OR p.contact_id=?)
                   UNION ALL
                   SELECT 1 FROM inbox_messages i
                   WHERE i.environment=? AND (
                     i.from_email IN
                       (SELECT ca.normalized_address FROM contact_addresses ca
                        JOIN company_contacts cc ON cc.contact_id=ca.contact_id
                        WHERE cc.company_id=? AND cc.relationship_status='verified'
                          AND ca.address_type='email'
                          AND ca.verification_status='verified')
                     OR i.conversation_id IN
                        (SELECT id FROM conversations
                         WHERE (company_id=? OR contact_id=?) AND environment=?))
                    LIMIT 1""",
                (company_id, contact_id, company_id, contact_id,
                 exclude_outbox_id, company_id, contact_id,
                 self.environment, company_id, company_id, contact_id,
                 self.environment),
            )).fetchone()
            if previous:
                return "prior_outreach_found"

        normalized_domain = _norm(domain)
        if normalized_domain and normalized_domain not in FREE_MAIL_DOMAINS:
            previous = await (await db.execute(
                """SELECT 1 FROM legacy_outreach_events
                   WHERE company_domain=? AND company_domain!=''
                   UNION ALL
                   SELECT 1 FROM messages m JOIN companies c ON c.id=m.company_id
                   WHERE m.direction='outbound'
                     AND m.delivery_state IN ('sent','unknown_delivery')
                     AND lower(c.domain)=?
                   UNION ALL
                   SELECT 1 FROM outbox o JOIN prospects p ON p.id=o.prospect_id
                     JOIN companies c ON c.id=p.company_id
                   WHERE o.id!=? AND o.status IN ('sent','unknown_delivery','sending')
                     AND lower(c.domain)=?
                   LIMIT 1""",
                (normalized_domain, normalized_domain, exclude_outbox_id,
                 normalized_domain),
            )).fetchone()
            if previous:
                return "prior_outreach_found"

        identity = _norm(company_name)
        if identity:
            matching = await (await db.execute(
                """SELECT DISTINCT company_domain FROM legacy_outreach_events
                   WHERE company_identity=? AND company_identity!=''""",
                (identity,),
            )).fetchall()
            for row in matching:
                previous_domain = _norm(row[0])
                if not previous_domain or not normalized_domain:
                    return "prior_outreach_identity_ambiguous"
                if previous_domain == normalized_domain:
                    return "prior_outreach_found"
        return None

    async def get_outreach_context_for_draft(
        self, prospect_id: str, *, require_identity_review: bool = True,
        require_authorization: bool = True,
    ) -> dict:
        """Load and validate all recipient-specific evidence required for a draft."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                """SELECT p.id,p.email,p.company_id,p.contact_id,p.status,
                          c.name,c.domain,c.website,c.identity_status,c.domain_verified,
                          ct.full_name,ct.role,ct.identity_status AS contact_identity_status,
                          cp.current_version
                   FROM prospects p
                   LEFT JOIN companies c ON c.id=p.company_id AND c.environment=?
                   LEFT JOIN contacts ct ON ct.id=p.contact_id
                   LEFT JOIN company_profiles cp ON cp.company_id=p.company_id
                   WHERE p.id=? AND p.environment=?""",
                (self.environment, prospect_id, self.environment),
            )).fetchone()
            if not row:
                return {"eligible": False, "blockers": ["prospect_missing"]}
            email = _norm(row["email"])
            company_id = row["company_id"] or ""
            contact_id = row["contact_id"] or ""
            domain = _norm(row["domain"])
            blockers = []
            if not email or "@" not in email:
                blockers.append("recipient_email_missing")
            if not company_id or (require_identity_review and row["identity_status"] != "verified"):
                blockers.append("company_identity_unverified")
            if not domain or not row["domain_verified"]:
                blockers.append("company_domain_unverified")
            if not contact_id or (require_identity_review and row["contact_identity_status"] != "verified"):
                blockers.append("contact_identity_unverified")
            if not row["current_version"]:
                blockers.append("company_profile_missing")

            address = await (await db.execute(
                """SELECT 1 FROM contact_addresses
                   WHERE contact_id=? AND normalized_address=?
                     AND address_type='email' AND verification_status='verified'""",
                (contact_id, email),
            )).fetchone()
            if not address:
                blockers.append("recipient_address_unverified")
            relationship = await (await db.execute(
                """SELECT 1 FROM company_contacts
                   WHERE company_id=? AND contact_id=?
                     AND (?=0 OR relationship_status='verified')""",
                (company_id, contact_id, int(require_identity_review)),
            )).fetchone()
            if not relationship:
                blockers.append("company_contact_relationship_unverified")

            auth = await (await db.execute(
                """SELECT 1 FROM outreach_authorizations
                   WHERE lower(email)=? AND company_id=? AND status='verified'
                     AND recipient_email=? AND verified_at != ''
                     AND (expires_at='' OR datetime(expires_at)>datetime('now'))
                   ORDER BY id DESC LIMIT 1""",
                (email, company_id, email),
            )).fetchone()
            if require_authorization and not auth:
                blockers.append("recipient_authorization_missing")
            if not require_authorization:
                latest_auth = await (await db.execute(
                    """SELECT status FROM outreach_authorizations
                       WHERE lower(email)=? AND environment=? ORDER BY id DESC LIMIT 1""",
                    (email, self.environment),
                )).fetchone()
                if latest_auth and latest_auth[0] == "revoked":
                    blockers.append("recipient_authorization_revoked")

            domain_labels = domain.split(".") if domain else []
            blocked_domains = (
                [".".join(domain_labels[index:]) for index in range(len(domain_labels) - 1)]
                if domain and domain not in FREE_MAIL_DOMAINS else []
            )
            suppression_keys = [("address", email)] + [
                ("domain", value) for value in blocked_domains
            ]
            for kind, value in suppression_keys:
                if await (await db.execute(
                    "SELECT 1 FROM suppressions WHERE kind=? AND value=? AND active=1",
                    (kind, value),
                )).fetchone():
                    blockers.append("active_suppression")
                    break

            prior_outreach = await self._prior_outreach_blocker(
                db, email=email, company_id=company_id, contact_id=contact_id,
                company_name=row["name"] or "", domain=domain,
            )
            if prior_outreach:
                blockers.append(prior_outreach)

            profile = None
            profile_history = []
            facts = []
            if row["current_version"]:
                profile = await (await db.execute(
                    """SELECT profile_json FROM company_profile_versions
                       WHERE company_id=? AND version=?""",
                    (company_id, row["current_version"]),
                )).fetchone()
                profile_history = await (await db.execute(
                    """SELECT version,profile_json,source,source_url,created_at
                       FROM company_profile_versions WHERE company_id=?
                       ORDER BY version DESC""",
                    (company_id,),
                )).fetchall()
                facts = await (await db.execute(
                    """SELECT fact_key,value_json,classification,source_type,source_url,
                              observed_at,verified_at,confidence
                       FROM company_profile_facts WHERE company_id=? AND version=?
                       ORDER BY fact_key""",
                    (company_id, row["current_version"]),
                )).fetchall()

            messages = await (await db.execute(
                """SELECT id,direction,from_email,to_email,subject,body,message_id,
                          in_reply_to,references_header,sent_at,received_at,
                          delivery_state,prospect_id,conversation_id
                   FROM messages
                   WHERE company_id=? OR contact_id=? OR prospect_id IN
                     (SELECT id FROM prospects
                      WHERE company_id=? OR contact_id=? OR id=?)
                   ORDER BY coalesce(nullif(received_at,''),sent_at) DESC""",
                (company_id, contact_id, company_id, contact_id, prospect_id),
)).fetchall() if company_id or contact_id else []
            conversations = await (await db.execute(
                   """SELECT id,prospect_id,thread_json,intent,stage,status,updated_at
                      FROM conversations WHERE (prospect_id=? OR company_id=? OR contact_id=?) AND environment=?
                      ORDER BY updated_at DESC""",
                   (prospect_id, company_id, contact_id, self.environment),
             )).fetchall()
            inbox_history = await (await db.execute(
                   """SELECT id,mailbox_id,from_email,to_email,subject,body,message_id,
                             in_reply_to,thread_ref,received_at,conversation_id
                      FROM inbox_messages i
                      WHERE i.environment=? AND (prospect_id=? OR conversation_id IN
                        (SELECT id FROM conversations
                         WHERE (prospect_id=? OR company_id=? OR contact_id=?) AND environment=?)
                        OR EXISTS (SELECT 1 FROM prospects p
                                   WHERE p.id=i.prospect_id
                                     AND p.environment=i.environment
                                     AND (p.company_id=? OR p.contact_id=?)))
                      ORDER BY received_at DESC""",
                   (self.environment, prospect_id, prospect_id, company_id, contact_id,
                    self.environment, company_id, contact_id),
             )).fetchall()
            outbox_history = await (await db.execute(
                   """SELECT o.id,o.prospect_id,o.to_email,o.subject,o.body,o.status,
                             o.message_id,o.thread_ref,o.in_reply_to,o.sent_at,o.approved_by
                      FROM outbox o JOIN prospects p ON p.id=o.prospect_id
                      WHERE o.prospect_id=? OR p.company_id=? OR p.contact_id=?
                      ORDER BY o.created_at DESC""",
                   (prospect_id, company_id, contact_id),
            )).fetchall()
            return {
                "eligible": not blockers,
                "blockers": list(dict.fromkeys(blockers)),
                "company": {
                    "id": company_id, "name": row["name"] or "", "domain": domain,
                    "website": row["website"] or "",
                },
                "contact": {
                    "id": contact_id, "email": email,
                    "name": row["full_name"] or "", "role": row["role"] or "",
                },
                "profile": json.loads(profile[0]) if profile else None,
                "profile_history": [dict(item) for item in profile_history],
                "profile_facts": [dict(item) for item in facts],
                "messages": [dict(item) for item in messages],
                "conversations": [dict(item) for item in conversations],
                "inbox_history": [dict(item) for item in inbox_history],
                "outbox_history": [dict(item) for item in outbox_history],
            }

    async def store_outreach_authorization(self, authorization):
        authorization_data = authorization.model_dump(mode="json")
        async with self._connect() as db:
            evidence = json.dumps(authorization_data, sort_keys=True)
            if storage.manages_schema(self.db_path):
                authorizer_dsn = os.environ.get(
                    "RFLOW_AUTHORIZER_DATABASE_URL", "",
                ).strip()
                if not authorizer_dsn:
                    raise RuntimeError(
                        "PostgreSQL authorization requires a separately provisioned "
                        "RFLOW_AUTHORIZER_DATABASE_URL."
                    )
                _, app_dsn = storage.split(self.db_path)
                authorizer_target = urlsplit(authorizer_dsn)
                app_target = urlsplit(app_dsn)
                if (
                    authorizer_target.scheme not in {"postgres", "postgresql"}
                    or not authorizer_target.hostname
                    or (
                        authorizer_target.hostname,
                        authorizer_target.port,
                        authorizer_target.path,
                    )
                    != (
                        app_target.hostname,
                        app_target.port,
                        app_target.path,
                    )
                ):
                    raise RuntimeError(
                        "The PostgreSQL authorizer must connect to the same database."
                    )
                if (
                    os.environ.get("RFLOW_ENV", "").strip().lower() == "production"
                    and authorizer_target.hostname not in {"localhost", "127.0.0.1", "::1"}
                    and parse_qs(authorizer_target.query).get("sslmode") != ["verify-full"]
                ):
                    raise RuntimeError(
                        "The PostgreSQL authorizer must use sslmode=verify-full."
                    )
                async with storage.connect(f"pg:{authorizer_dsn}") as authorization_db:
                    await authorization_db.execute(
                        "SELECT rflow.record_outreach_authorization(?::jsonb)",
                        (evidence,),
                    )
                    await authorization_db.commit()
            else:
                status = "revoked" if authorization.revoked else "verified"
                await db.execute(
                    """INSERT INTO outreach_authorizations
                       (email,evidence_json,status,recipient_email,evidence_source,verified_at,
                        expires_at,scope,company_id,environment)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        authorization.email, evidence, status, authorization.email,
                        authorization.evidence_ref, authorization.verified_at.isoformat(),
                        authorization.expires_at.isoformat(), authorization.purpose,
                        authorization.company_id,
                        self.environment,
                    ),
                )
            await db.commit()

    async def verify_outreach_recipient_identity(
        self, prospect_id: str, *, company_source: str, contact_source: str,
        actor_id: str = "primary_operator",
    ) -> None:
        """Record operator evidence for a named contact at a verified company."""
        if not prospect_id or not company_source.strip() or not contact_source.strip():
            raise ValueError("company and contact evidence sources are required")
        now = _utcnow().isoformat()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                """SELECT p.company_id,p.contact_id,p.email,c.domain,ct.contact_type
                   FROM prospects p JOIN companies c ON c.id=p.company_id
                   JOIN contacts ct ON ct.id=p.contact_id WHERE p.id=?""",
                (prospect_id,),
            )).fetchone()
            if not row or not row[0] or not row[1] or not row[2]:
                await db.rollback()
                raise ValueError("prospect needs a company, contact, and email")
            company_id, contact_id, email, domain, contact_type = row
            email = _norm(email)
            if not domain or "@" not in email:
                await db.rollback()
                raise ValueError("company domain and recipient email are required")
            if contact_type != "person":
                await db.rollback()
                raise ValueError("shared or unresolved mailboxes cannot be verified as people")
            address = await (await db.execute(
                """SELECT id FROM contact_addresses WHERE contact_id=?
                   AND normalized_address=? AND address_type='email'""",
                (contact_id, email),
            )).fetchone()
            if not address:
                await db.rollback()
                raise ValueError("recipient address is not linked to the contact")
            await db.execute(
                """UPDATE companies SET identity_status='verified',domain_verified=1,
                   updated_at=? WHERE id=?""",
                (now, company_id),
            )
            await db.execute(
                """UPDATE contacts SET identity_status='verified',source=?,updated_at=?
                   WHERE id=?""",
                (contact_source[:2000], now, contact_id),
            )
            await db.execute(
                """UPDATE contact_addresses SET verification_status='verified',
                   source=?,verified_at=? WHERE id=?""",
                (contact_source[:2000], now, address[0]),
            )
            await db.execute(
                """INSERT INTO company_contacts
                   (company_id,contact_id,role,relationship_status,source)
                   SELECT ?,?,?, 'verified',? WHERE NOT EXISTS (
                     SELECT 1 FROM company_contacts WHERE company_id=? AND contact_id=?)""",
                (
                    company_id, contact_id, "", contact_source[:2000],
                    company_id, contact_id,
                ),
            )
            await db.execute(
                """UPDATE company_contacts SET relationship_status='verified',source=?
                   WHERE company_id=? AND contact_id=?""",
                (company_source[:2000], company_id, contact_id),
            )
            await db.execute(
                """INSERT INTO audit_log
                   (id,actor_id,action,entity_type,entity_id,details_json)
                   VALUES (?,?,?,'outreach_identity',?,?)""",
                (
                    uuid.uuid4().hex, actor_id, "recipient_identity_verified",
                    prospect_id, json.dumps({
                        "company_id": company_id, "contact_id": contact_id,
                        "company_source": company_source[:2000],
                        "contact_source": contact_source[:2000], "verified_at": now,
                    }, sort_keys=True),
                ),
            )
            await db.commit()

    async def get_outreach_authorization(self, email):
        async with self._connect() as db:
            row = await (await db.execute(
                "SELECT evidence_json FROM outreach_authorizations WHERE email=? AND environment=? ORDER BY id DESC LIMIT 1",
                (email, self.environment))).fetchone()
            return row[0] if row else None

    async def store_outreach_email_check(self, company_id, email, source_url, syntax, domain, verdict,
                                         verifier=""):
        checked_at = _utcnow().isoformat()
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO outreach_email_checks
                   (company_id, email, source_url, syntax_valid, domain_valid, verdict, checked_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(company_id,email,environment) DO UPDATE SET
                   source_url=excluded.source_url,
                   syntax_valid=excluded.syntax_valid,
                   domain_valid=excluded.domain_valid,
                   verdict=excluded.verdict,
                   checked_at=excluded.checked_at""",
                (company_id, email, source_url, int(syntax), int(domain), verdict, checked_at, self.environment))
            if verifier:
                from rflow.outreach import verifier_evidence_key
                await db.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
                    (verifier_evidence_key(company_id, email),
                     json.dumps({"provider": verifier, "checked_at": checked_at})))
            await db.commit()

    async def bind_outreach_policy(self, config):
        from rflow import outreach
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            if outreach.enabled(config):
                await db.execute("UPDATE outreach_policy SET czech_required=1 WHERE id=1")
            row = await (await db.execute(
                "SELECT czech_required FROM outreach_policy WHERE id=1")).fetchone()
            if row is None:
                raise RuntimeError("Missing outreach policy; sending blocked")
            await db.commit()
        config._czech_policy_required = bool(row[0])
        return config._czech_policy_required

    async def get_outreach_activation(self):
        async with self._connect() as db:
            row = await (await db.execute(
                "SELECT activation_json FROM outreach_policy WHERE id=1")).fetchone()
            if row is None:
                raise RuntimeError("Missing outreach policy; sending blocked")
            return row[0]

    async def activate_czech_outreach(self, config, evidence):
        from rflow import outreach
        problems = outreach.configuration_problems(config)
        if problems:
            raise ValueError("; ".join(problems))
        if not outreach.enabled(config):
            raise ValueError("Czech policy is required for this activation")
        evidence = outreach.Activation.model_validate(evidence)
        if evidence.config_digest != outreach.config_digest(config) or not outreach.fresh_activation(evidence):
            raise ValueError("Activation evidence does not cover the current configuration/time")
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            remote = await (await db.execute(
                "SELECT 1 FROM campaigns WHERE instantly_campaign_id != '' "
                "AND status NOT IN ('paused','completed','cancelled') AND environment = ? LIMIT 1",
                (self.environment,))).fetchone()
            if remote:
                raise ValueError("Tracked remote campaigns must be stopped and reconciled before activation")
            await db.execute(
                "UPDATE outreach_policy SET czech_required=1, activation_json=? WHERE id=1",
                (evidence.model_dump_json(),))
            await db.commit()
        config._czech_policy_required = True

    async def get_outreach_email_check(self, company_id, email):
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM outreach_email_checks WHERE company_id=? AND email=? AND environment=?",
                (company_id, email, self.environment))).fetchone()
            return dict(row) if row else None

    async def refresh_outreach_prospect(self, prospect_id, source_url):
        async with self._connect() as db:
            await db.execute(
                "UPDATE prospects SET source_url=?, updated_at=? "
                "WHERE id=? AND status IN ('new','queued','outreach_hold')",
                (source_url, _utcnow().isoformat(), prospect_id))
            await db.commit()

    async def reserve_outreach_send(self, item, company_id, day, cap):
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            paused = await (await db.execute(
                "SELECT value FROM settings WHERE key='sending_paused'")).fetchone()
            count = await self._outreach_daily_count(db, day)
            historical = await self._outreach_history(db, company_id)
            if (paused and paused[0]) or count >= cap or historical:
                await db.rollback()
                return False
            cursor = await db.execute(
                "INSERT OR IGNORE INTO outreach_send_attempts (outbox_id,company_id,day) VALUES (?,?,?)",
                (item["id"], company_id, day))
            await db.commit()
            return cursor.rowcount == 1

    @staticmethod
    async def _outreach_daily_count(db, day):
        count = (await (await db.execute(
            "SELECT COUNT(*) FROM outreach_send_attempts WHERE day=?", (day,))).fetchone())[0]
        # Untracked old sends have UTC timestamps. Include adjacent days
        # conservatively rather than undercount at a timezone boundary.
        old = (await (await db.execute(
            """SELECT COUNT(*) FROM outbox o
               WHERE NOT EXISTS (SELECT 1 FROM outreach_send_attempts a WHERE a.outbox_id=o.id)
               AND (o.status='sent' OR o.error LIKE ? OR o.error=?)
               AND (date(COALESCE(o.sent_at, o.updated_at)) IS NULL
                 OR date(COALESCE(o.sent_at, o.updated_at)) BETWEEN date(?,'-1 day') AND date(?,'+1 day'))""",
            (MAYBE_SENT_PREFIX + "%", HAND_SENT_REASON, day, day)
        )).fetchone())[0]
        return count + old

    @staticmethod
    async def _outreach_history(db, company_id):
        row = await (await db.execute(
            """SELECT 1 FROM outbox o JOIN prospects p ON p.id=o.prospect_id
               WHERE p.company_id=? AND (
                 o.status='sent' OR o.error LIKE ? OR o.error=?)
               UNION ALL SELECT 1 FROM prospects p
               LEFT JOIN settings s ON s.key=? || p.id
               WHERE p.company_id=? AND (s.value IS NOT NULL OR
                 p.status IN ('contacted','replied','opted_out','lost','meeting','closed'))
               LIMIT 1""",
            (company_id, MAYBE_SENT_PREFIX + "%", HAND_SENT_REASON, MANUAL_SEND_KEY, company_id)
        )).fetchone()
        return row is not None

    async def outreach_history_exists(self, company_id):
        async with self._connect() as db:
            return await self._outreach_history(db, company_id)

    async def consume_outreach_permit(self, item_id, company_id, day, cap):
        """A transport permit is single-use, after the Sender's reservation."""
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            paused = await (await db.execute(
                "SELECT value FROM settings WHERE key='sending_paused'")).fetchone()
            count = await self._outreach_daily_count(db, day)
            if (paused and paused[0]) or not 0 < count <= cap or await self._outreach_history(db, company_id):
                await db.rollback()
                return False
            cursor = await db.execute(
                "UPDATE outreach_send_attempts SET status='dispatching' "
                "WHERE outbox_id=? AND company_id=? AND day=? AND status='attempted'",
                (item_id, company_id, day))
            await db.commit()
            return cursor.rowcount == 1

    async def finish_outreach_send(self, item_id, status, error=""):
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            from rflow.reviewed_sending import finish
            await finish(db, item_id, status, error)
            await db.execute(
                "UPDATE outreach_send_attempts SET status=?, error=? WHERE outbox_id=?",
                (status, error[:300], item_id))
            await db.commit()

    # ── Companies ──

    @staticmethod
    def _company_from_row(row: aiosqlite.Row) -> Company:
        d = dict(row)
        for json_col, field in (("tech_stack_json", "tech_stack"), ("signals_json", "signals")):
            raw = d.pop(json_col, None)
            try:
                parsed = json.loads(raw) if raw else []
            except (json.JSONDecodeError, TypeError):
                parsed = []
            d[field] = parsed if isinstance(parsed, list) else []
        return Company(**d)

    async def add_company(self, company: Company) -> str:
        """Insert a company, or return the id of the one already recorded.

        Identity is the normalised domain when there is one, and the
        provider's ``external_id`` when there isn't — a business with no
        website still has to dedup across re-runs, and for anyone selling
        websites those are the best prospects on the list.
        """
        if not company.id:
            company.id = _new_id()
        company.domain = _norm(company.domain)
        # Enforce environment isolation: use StateManager's environment
        env = self.environment
        async with self._connect() as db:
            cursor = await db.execute(
                """INSERT OR IGNORE INTO companies
                   (id, name, domain, website, description, industry,
                    company_size, location, phone, source, source_url,
                    external_id, notes, tech_stack_json, signals_json,
                    created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    company.id, company.name, company.domain, company.website,
                    company.description, company.industry, company.company_size,
                    company.location, company.phone, company.source,
                    company.source_url, company.external_id, company.notes,
                    json.dumps(company.tech_stack), json.dumps(company.signals),
                    company.created_at.isoformat(),
                    company.updated_at.isoformat(),
                    env,
                ),
            )
            await db.commit()
            if cursor.rowcount == 0:
                # Uniqueness conflict: hand back the existing record's id.
                for column, value in (("domain", company.domain),
                                      ("external_id", company.external_id)):
                    if not value:
                        continue
                    async with db.execute(
                        f"SELECT id FROM companies WHERE {column} = ? AND environment = ?", (value, env)
                    ) as cur:
                        row = await cur.fetchone()
                        if row:
                            company.id = row[0]
                            break
        return company.id

    async def update_company_signals(
        self,
        company_id: str,
        tech_stack: list[str] | None = None,
        new_signals: list[dict] | None = None,
    ):
        """Merge freshly-detected tech + signals into a company record.

        Signals are appended with dedup on (type, detail) so re-scans
        don't multiply the same finding.
        """
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT tech_stack_json, signals_json FROM companies WHERE id = ?",
                (company_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                return

            def _load(raw):
                try:
                    parsed = json.loads(raw) if raw else []
                except (json.JSONDecodeError, TypeError):
                    parsed = []
                return parsed if isinstance(parsed, list) else []

            tech = _load(row["tech_stack_json"])
            signals = _load(row["signals_json"])

            for t in tech_stack or []:
                if t not in tech:
                    tech.append(t)
            seen = {(s.get("type"), s.get("detail")) for s in signals if isinstance(s, dict)}
            for s in new_signals or []:
                if not isinstance(s, dict):
                    continue
                if (s.get("type"), s.get("detail")) in seen:
                    continue
                signals.append(s)
                seen.add((s.get("type"), s.get("detail")))

            await db.execute(
                "UPDATE companies SET tech_stack_json = ?, signals_json = ?, "
                "updated_at = ? WHERE id = ?",
                (json.dumps(tech), json.dumps(signals),
                 _utcnow().isoformat(), company_id),
            )
            await db.commit()

    async def get_company(self, company_id: str) -> Company | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM companies WHERE id = ? AND environment = ?", (company_id, self.environment)
            ) as cursor:
                row = await cursor.fetchone()
                return self._company_from_row(row) if row else None

    async def get_company_by_domain(self, domain: str) -> Company | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM companies WHERE domain = ? AND environment = ?", (_norm(domain), self.environment)
            ) as cursor:
                row = await cursor.fetchone()
                return self._company_from_row(row) if row else None

    async def get_company_by_external_id(self, external_id: str) -> Company | None:
        """Look a company up by its provider-stable id.

        The identity path for businesses with no website — which is exactly
        the cohort worth the most to anyone selling one.
        """
        if not external_id:
            return None
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM companies WHERE external_id = ? AND environment = ?", (external_id, self.environment)
            ) as cursor:
                row = await cursor.fetchone()
                return self._company_from_row(row) if row else None

    async def get_contacts_for_company(self, company_id: str) -> list[dict]:
        """Get contacts for a company with decision-maker fields.
        
        Returns dicts (not Prospect objects) to include contact-specific fields
        like decision_maker_role, verification_state, confidence, etc.
        """
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT p.*, c.decision_maker_role, c.verification_state, c.is_decision_maker,
                          c.is_influencer, c.is_primary, c.confidence, c.evidence_json,
                          c.retrieved_at, c.verified_at, c.verified_by, c.last_verified_at,
                          c.source_url as contact_source_url, c.linkedin_url as contact_linkedin_url,
                          c.phone as contact_phone, c.email as contact_email, c.full_name
                   FROM prospects p
                   LEFT JOIN contacts c ON p.contact_id = c.id
                   WHERE p.company_id = ? AND p.environment = ?
                   ORDER BY p.score DESC""",
                (company_id, self.environment),
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(r) for r in rows]

    async def get_ares_enrichments(self, company_id: str) -> list[dict]:
        """Get ARES enrichments for a company, most recent first."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT * FROM ares_enrichments 
                   WHERE company_id = ? AND environment = ? 
                   ORDER BY retrieved_at DESC""",
                (company_id, self.environment),
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(r) for r in rows]

    async def company_exists(self, domain: str) -> bool:
        async with self._connect() as db, db.execute(
            "SELECT 1 FROM companies WHERE domain = ? AND environment = ?", (_norm(domain), self.environment)
        ) as cursor:
            return bool(await cursor.fetchone())

    # ── Prospects (Contacts) ──

    @staticmethod
    def _prospect_from_row(row: aiosqlite.Row) -> Prospect:
        d = dict(row)
        d["company_id"] = d.get("company_id") or ""
        d["email_verified"] = bool(d.get("email_verified", 0))
        d["phone_verified"] = bool(d.get("phone_verified", 0))
        d["email_status"] = d.get("email_status") or ""
        d["timezone"] = d.get("timezone") or ""
        return Prospect(**d)

    async def add_prospect(self, prospect: Prospect) -> str:
        """Insert a prospect. Duplicates (same email or LinkedIn URL) are not
        re-inserted; the existing record's id is returned instead."""
        if not prospect.id:
            prospect.id = _new_id()
        prospect.email = _norm(prospect.email)
        prospect.linkedin_url = (prospect.linkedin_url or "").strip()
        # Enforce environment isolation: use StateManager's environment
        env = self.environment
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            company_id = prospect.company_id or None
            if company_id:
                company = await (await db.execute(
                    "SELECT 1 FROM companies WHERE id=? AND environment=?",
                    (company_id, env),
                )).fetchone()
                if not company:
                    await db.rollback()
                    raise ValueError("Prospect company not found in this environment")
            cursor = await db.execute(
                """INSERT OR IGNORE INTO prospects
                   (id, company_id, first_name, last_name, email, email_verified,
                    email_status, phone, phone_verified, linkedin_url, title,
                    seniority, department, source, source_url, status, score,
                    personalization_notes, company, industry, company_size,
                    created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    prospect.id, company_id,
                    prospect.first_name, prospect.last_name,
                    prospect.email, int(prospect.email_verified),
                    prospect.email_status,
                    prospect.phone, int(prospect.phone_verified),
                    prospect.linkedin_url, prospect.title,
                    prospect.seniority, prospect.department,
                    prospect.source, prospect.source_url,
                    prospect.status, prospect.score,
                    prospect.personalization_notes,
                    prospect.company, prospect.industry, prospect.company_size,
                    prospect.created_at.isoformat(),
                    prospect.updated_at.isoformat(),
                    env,
                ),
            )
            if cursor.rowcount == 0:
                # Unique-constraint conflict: resolve to the existing record.
                for column, value in (
                    ("email", prospect.email),
                    ("linkedin_url", prospect.linkedin_url),
                    ("id", prospect.id),
                ):
                    if not value:
                        continue
                    async with db.execute(
                        f"SELECT id FROM prospects WHERE {column} = ? AND environment = ?", (value, env)
                    ) as cur:
                        row = await cur.fetchone()
                        if row:
                            prospect.id = row[0]
                            break
                if not prospect.id:
                    await db.rollback()
                    raise RuntimeError("prospect conflict could not be resolved")

            existing = await (await db.execute(
                "SELECT contact_id FROM prospects WHERE id=? AND environment=?", (prospect.id, env)
            )).fetchone()
            contact_id = existing[0] if existing else ""
            company_exists = bool(company_id)
            if not contact_id:
                contact_id = _new_id()
                contact_type = (
                    "shared_mailbox" if prospect.is_company_inbox
                    else "person" if prospect.first_name or prospect.last_name
                    else "unknown"
                )
                full_name = " ".join(
                    part for part in (prospect.first_name, prospect.last_name) if part
                ).strip()
                await db.execute(
                    """INSERT INTO contacts
                       (id,company_id,full_name,role,contact_type,identity_status,source)
                       VALUES (?,?,?,?,?,'unresolved',?)""",
                    (
                        contact_id, company_id if company_exists else None,
                        full_name, prospect.title, contact_type,
                        prospect.source_url or prospect.source,
                    ),
                )
                if prospect.email:
                    await db.execute(
                        """INSERT INTO contact_addresses
                           (id,contact_id,address,normalized_address,address_type,
                            verification_status,is_shared,source,verified_at)
                           VALUES (?,?,?,?,'email',?,?,?,?)""",
                        (
                            _new_id(), contact_id, prospect.email, prospect.email,
                            "verified" if prospect.email_verified
                            and prospect.email_status == "verified" else "unknown",
                            int(contact_type == "shared_mailbox"),
                            prospect.source_url or prospect.source,
                            _utcnow().isoformat()
                            if prospect.email_verified and prospect.email_status == "verified"
                            else "",
                        ),
                    )
                if company_exists:
                    await db.execute(
                        """INSERT INTO company_contacts
                           (company_id,contact_id,role,relationship_status,source)
                           VALUES (?,?,?,'unverified',?)""",
                        (
                            company_id, contact_id, prospect.title,
                            prospect.source_url or prospect.source,
                        ),
                    )
                await db.execute(
                    "UPDATE prospects SET contact_id=? WHERE id=?",
                    (contact_id, prospect.id),
                )
            await db.commit()
            prospect.contact_id = contact_id
        return prospect.id

    async def get_prospect(self, prospect_id: str) -> Prospect | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM prospects WHERE id = ? AND environment = ?", (prospect_id, self.environment)
            ) as cursor:
                row = await cursor.fetchone()
                return self._prospect_from_row(row) if row else None

    async def get_prospects_by_status(self, status: str) -> list[Prospect]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM prospects WHERE status = ? AND environment = ? ORDER BY created_at DESC",
                (status, self.environment),
            ) as cursor:
                rows = await cursor.fetchall()
                return [self._prospect_from_row(r) for r in rows]

    async def set_prospect_timezone(self, prospect_id: str, zone: str):
        """Remember a recipient's time zone. Leaves updated_at alone: it
        isn't a change anyone made to the prospect."""
        async with self._connect() as db:
            await db.execute(
                "UPDATE prospects SET timezone = ? WHERE id = ?", (zone, prospect_id)
            )
            await db.commit()

    async def update_prospect_status(self, prospect_id: str, status: str):
        # An opt-out is permanent: nothing rFlow does later (a reply, a
        # send, a retry) may move someone off it and back into outreach.
        async with self._connect() as db:
            await db.execute(
                "UPDATE prospects SET status = ?, updated_at = ? "
                "WHERE id = ? AND status IS NOT 'opted_out' AND environment = ?",
                (status, _utcnow().isoformat(), prospect_id, self.environment),
            )
            await db.commit()

    async def undo_opt_out(self, prospect_id: str, details: dict | None = None) -> bool:
        """Correct an opt-out status only when no active suppression exists.

        A suppression is append-only and cannot be lifted by the runtime
        application. The prospect can return to a replied state only when the
        corresponding active suppression is already absent.
        """
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                "SELECT email FROM prospects WHERE id=? AND status='opted_out' AND environment = ?",
                (prospect_id, self.environment),
            )).fetchone()
            if not row:
                await db.rollback()
                return False
            email = self.suppression_key("address", row[0] or "")
            if email and await (await db.execute(
                """SELECT 1 FROM suppressions
                   WHERE kind='address' AND value=? AND reason='opted_out'
                     AND active=1 LIMIT 1""",
                (email,),
            )).fetchone():
                await db.rollback()
                raise PermissionError(
                    "The active opt-out suppression is permanent and cannot be undone by the app."
                )
            cursor = await db.execute(
                "UPDATE prospects SET status = 'replied', updated_at = ? "
                "WHERE id = ? AND status = 'opted_out' AND environment = ?",
                (_utcnow().isoformat(), prospect_id, self.environment),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return False
            await db.execute(
                """INSERT INTO settings (key, value, updated_at)
                   VALUES (?, '1', CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET
                       value = excluded.value, updated_at = CURRENT_TIMESTAMP""",
                (REVIEW_NEXT_REPLY_KEY + prospect_id,),
            )
            await db.execute(
                "INSERT INTO actions (id, action_type, agent, details_json) VALUES (?, ?, ?, ?)",
                (_new_id(), "opt_out_undone", "dashboard",
                 json.dumps({"prospect_id": prospect_id, **(details or {})})),
            )
            await db.commit()
            return True

    async def opt_out_history(self, prospect_id: str) -> list[dict]:
        """Every opt-out and undo recorded for this person, oldest first."""
        async with self._connect() as db, db.execute(
            "SELECT action_type, details_json, created_at FROM actions "
            "WHERE action_type IN ('opt_out', 'opt_out_undone') "
            "AND json_valid(details_json) "
            "AND json_extract(details_json, '$.prospect_id') = ? "
            "ORDER BY created_at, rowid",
            (prospect_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [{**json.loads(d), "action": a, "at": str(at or "")} for a, d, at in rows]

    async def queue_prospect_if_unsent(self, prospect_id: str) -> bool:
        """Mark a prospect 'queued' unless something moved them on meanwhile.

        Conditional, so a status set while a campaign was being staged (the
        user marking them sent by hand, a reply) is never overwritten.
        """
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE prospects SET status = 'queued', updated_at = ? "
                "WHERE id = ? AND status IN ('new', 'queued') AND environment = ?",
                (_utcnow().isoformat(), prospect_id, self.environment),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def get_prospect_by_email(self, email: str) -> Prospect | None:
        """Look up a prospect by email address (indexed, case-insensitive)."""
        email = _norm(email)
        if not email:
            return None
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM prospects WHERE email = ? AND environment = ?", (email, self.environment)
            ) as cursor:
                row = await cursor.fetchone()
                return self._prospect_from_row(row) if row else None

    async def update_prospect_email(
        self, prospect_id: str, email: str, email_status: str
    ):
        """Set a prospect's email + honesty status (verified/risky/guess/invalid)."""
        async with self._connect() as db:
            await db.execute(
                """UPDATE prospects
                   SET email = ?, email_status = ?, email_verified = ?, updated_at = ?
                   WHERE id = ? AND environment = ?""",
                (
                    _norm(email), email_status,
                    1 if email_status == "verified" else 0,
                    _utcnow().isoformat(), prospect_id, self.environment,
                ),
            )
            await db.commit()

    PROFILE_EDITABLE_COLUMNS = ("first_name", "last_name", "email", "phone",
                               "title", "company")

    async def update_prospect_profile(self, prospect_id: str, **fields) -> dict | None:
        """Operator edits to the lead's own details (never its pipeline status).

        A changed address goes back to `guess`: the new one was never verified,
        and an unverified address is not sent to. Returns the updated row, or
        None when the prospect doesn't exist in this environment.
        """
        invalid = set(fields) - set(self.PROFILE_EDITABLE_COLUMNS)
        if invalid:
            raise ValueError(f"Invalid prospect column(s): {sorted(invalid)}")
        if not fields:
            return None
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT email FROM prospects WHERE id = ? AND environment = ?",
                (prospect_id, self.environment),
            ) as cursor:
                current = await cursor.fetchone()
            if not current:
                return None
            sets = [f"{key} = ?" for key in fields]
            values = list(fields.values())
            if "email" in fields and _norm(fields["email"]) != _norm(current["email"]):
                sets += ["email_status = ?", "email_verified = ?"]
                values += ["guess", 0]
            sets.append("updated_at = ?")
            values.append(_utcnow().isoformat())
            await db.execute(
                f"UPDATE prospects SET {', '.join(sets)} WHERE id = ? AND environment = ?",
                (*values, prospect_id, self.environment),
            )
            await db.commit()
            async with db.execute(
                "SELECT * FROM prospects WHERE id = ? AND environment = ?",
                (prospect_id, self.environment),
            ) as cursor:
                row = await cursor.fetchone()
        return dict(row) if row else None

    # ── Decision-Maker Intelligence ──

    @staticmethod
    def _decision_maker_from_row(row: aiosqlite.Row) -> "DecisionMaker":
        """Convert a contacts row to a DecisionMaker model."""
        from rflow.models.decision_maker import (
            DecisionMaker,
            DecisionMakerEvidence,
            DecisionMakerRole,
            EvidenceSource,
            VerificationState,
        )
        d = dict(row)
        d["decision_maker_role"] = d.get("decision_maker_role") or "unknown"
        d["verification_state"] = d.get("verification_state") or "unverified"
        d["is_decision_maker"] = bool(d.get("is_decision_maker", 0))
        d["is_influencer"] = bool(d.get("is_influencer", 0))
        d["is_primary"] = bool(d.get("is_primary", 0))
        d["confidence"] = float(d.get("confidence", 0.0))
        d["retrieved_at"] = d.get("retrieved_at") or _utcnow().isoformat()
        d["last_verified_at"] = d.get("last_verified_at")
        d["verified_by"] = d.get("verified_by") or ""
        d["evidence_json"] = d.get("evidence_json") or "[]"
        d["source"] = d.get("source") or ""
        d["source_url"] = d.get("source_url") or ""
        try:
            evidence_list = json.loads(d["evidence_json"])
        except (json.JSONDecodeError, TypeError):
            evidence_list = []
        evidence = [
            DecisionMakerEvidence(
                source_type=EvidenceSource(e.get("source_type", "other")),
                source_url=e.get("source_url", ""),
                source_excerpt=e.get("source_excerpt", ""),
                retrieved_at=datetime.fromisoformat(e.get("retrieved_at", _utcnow().isoformat())),
                confidence=e.get("confidence", 0.5),
                notes=e.get("notes", ""),
            )
            for e in evidence_list
        ]
        return DecisionMaker(
            id=d.get("id", ""),
            company_id=d.get("company_id", ""),
            full_name=d.get("full_name", ""),
            role=DecisionMakerRole(d["decision_maker_role"]),
            verification_state=VerificationState(d["verification_state"]),
            email=d.get("email", ""),
            phone=d.get("phone", ""),
            linkedin_url=d.get("linkedin_url", ""),
            evidence=evidence,
            confidence=d["confidence"],
            retrieved_at=datetime.fromisoformat(d["retrieved_at"]),
            last_verified_at=(
                datetime.fromisoformat(d["last_verified_at"])
                if d["last_verified_at"]
                else None
            ),
            verified_by=d["verified_by"],
            source=d["source"],
            source_url=d["source_url"],
            is_primary=d["is_primary"],
            is_decision_maker=d["is_decision_maker"],
            is_influencer=d["is_influencer"],
            contact_id=d.get("id", ""),
            created_at=datetime.fromisoformat(d.get("created_at", _utcnow().isoformat())),
            updated_at=datetime.fromisoformat(d.get("updated_at", _utcnow().isoformat())),
        )

    async def get_decision_makers_for_company(
        self, company_id: str, verified_only: bool = False
    ) -> list["DecisionMaker"]:
        """Get all decision-makers for a company, optionally filtered by verification."""
        from rflow.models.decision_maker import DecisionMaker, VerificationState

        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            query = """
                SELECT c.*, ca.address as email, ca.normalized_address as email_normalized
                FROM contacts c
                LEFT JOIN contact_addresses ca ON ca.contact_id = c.id
                    AND ca.address_type = 'email'
                JOIN companies co ON co.id = c.company_id
                WHERE c.company_id = ? AND co.environment = ?
            """
            params = [company_id, self.environment]
            if verified_only:
                query += " AND c.verification_state = 'verified'"
            query += " ORDER BY c.is_primary DESC, c.is_decision_maker DESC, c.confidence DESC"
            async with db.execute(query, params) as cursor:
                rows = await cursor.fetchall()
                return [self._decision_maker_from_row(r) for r in rows]

    async def add_decision_maker(self, dm: "DecisionMaker") -> str:
        """Insert a new decision-maker contact."""
        from rflow.models.decision_maker import (
            DecisionMaker,
            DecisionMakerEvidence,
            DecisionMakerRole,
            EvidenceSource,
            VerificationState,
        )
        if not dm.id:
            dm.id = _new_id()
        dm.email = _norm(dm.email)
        dm.linkedin_url = (dm.linkedin_url or "").strip()

        # Validate that the company exists in this environment
        async with self._connect() as db:
            async with db.execute(
                "SELECT 1 FROM companies WHERE id = ? AND environment = ?", (dm.company_id, self.environment)
            ) as cursor:
                if not await cursor.fetchone():
                    raise ValueError(f"Company {dm.company_id} not found in environment {self.environment}")

        evidence_json = json.dumps(
            [
                {
                    "source_type": e.source_type.value,
                    "source_url": e.source_url,
                    "source_excerpt": e.source_excerpt,
                    "retrieved_at": e.retrieved_at.isoformat(),
                    "confidence": e.confidence,
                    "notes": e.notes,
                }
                for e in dm.evidence
            ]
        )

        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                """INSERT INTO contacts
                   (id, company_id, full_name, role, contact_type, decision_maker_role,
                    verification_state, is_decision_maker, is_influencer, is_primary,
                    confidence, source, source_url, evidence_json, retrieved_at,
                    last_verified_at, verified_by, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    dm.id,
                    dm.company_id,
                    dm.full_name,
                    dm.role.value,
                    "person" if dm.role != DecisionMakerRole.GENERIC_MAILBOX else "shared_mailbox",
                    dm.role.value,
                    dm.verification_state.value,
                    int(dm.is_decision_maker),
                    int(dm.is_influencer),
                    int(dm.is_primary),
                    dm.confidence,
                    dm.source,
                    dm.source_url,
                    evidence_json,
                    dm.retrieved_at.isoformat(),
                    dm.last_verified_at.isoformat() if dm.last_verified_at else None,
                    dm.verified_by,
                    dm.created_at.isoformat(),
                    dm.updated_at.isoformat(),
                ),
            )

            if dm.email:
                await db.execute(
                    """INSERT INTO contact_addresses
                       (id, contact_id, address, normalized_address, address_type,
                        verification_status, is_shared, source, verified_at,
                        decision_maker_id, verification_method)
                       VALUES (?, ?, ?, ?, 'email', ?, ?, ?, ?, ?, ?)""",
                    (
                        _new_id(),
                        dm.id,
                        dm.email,
                        dm.email,
                        "verified" if dm.email_verified else "unknown",
                        int(dm.role == DecisionMakerRole.GENERIC_MAILBOX),
                        dm.source_url or dm.source,
                        dm.last_verified_at.isoformat() if dm.last_verified_at else "",
                        dm.id,
                        dm.email_verification_method,
                    ),
                )

            if dm.company_id:
                await db.execute(
                    """INSERT OR IGNORE INTO company_contacts
                       (company_id, contact_id, role, relationship_status, source)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        dm.company_id,
                        dm.id,
                        dm.role.value,
                        dm.verification_state.value,
                        dm.source_url or dm.source,
                    ),
                )

            for evidence in dm.evidence:
                await db.execute(
                    """INSERT INTO decision_maker_evidence
                       (id, contact_id, source_type, source_url, source_excerpt,
                        confidence, notes, retrieved_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        _new_id(),
                        dm.id,
                        evidence.source_type.value,
                        evidence.source_url,
                        evidence.source_excerpt,
                        evidence.confidence,
                        evidence.notes,
                        evidence.retrieved_at.isoformat(),
                    ),
                )

            await db.commit()
        return dm.id

    async def update_decision_maker_verification(
        self,
        contact_id: str,
        verification_state: "VerificationState",
        verified_by: str = "operator",
        evidence: list["DecisionMakerEvidence"] | None = None,
    ) -> bool:
        """Update a decision-maker's verification state."""
        from rflow.models.decision_maker import DecisionMakerEvidence, VerificationState

        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")

            # Verify the contact belongs to a company in this environment
            async with db.execute(
                """SELECT c.evidence_json FROM contacts c
                   JOIN companies co ON co.id = c.company_id
                   WHERE c.id = ? AND co.environment = ?""",
                (contact_id, self.environment)
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    await db.rollback()
                    return False
                current_evidence = json.loads(row[0] or "[]")

            if evidence:
                for e in evidence:
                    current_evidence.append(
                        {
                            "source_type": e.source_type.value,
                            "source_url": e.source_url,
                            "source_excerpt": e.source_excerpt,
                            "retrieved_at": e.retrieved_at.isoformat(),
                            "confidence": e.confidence,
                            "notes": e.notes,
                        }
                    )
                    await db.execute(
                        """INSERT INTO decision_maker_evidence
                           (id, contact_id, source_type, source_url, source_excerpt,
                            confidence, notes, retrieved_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            _new_id(),
                            contact_id,
                            e.source_type.value,
                            e.source_url,
                            e.source_excerpt,
                            e.confidence,
                            e.notes,
                            e.retrieved_at.isoformat(),
                        ),
                    )

            await db.execute(
                """UPDATE contacts
                   SET verification_state = ?,
                       verified_by = ?,
                       last_verified_at = ?,
                       evidence_json = ?,
                       confidence = ?,
                       updated_at = ?
                   WHERE id = ?""",
                (
                    verification_state.value,
                    verified_by,
                    _utcnow().isoformat(),
                    json.dumps(current_evidence),
                    (
                        sum(e["confidence"] for e in current_evidence) / len(current_evidence)
                        if current_evidence
                        else 0.0
                    ),
                    _utcnow().isoformat(),
                    contact_id,
                ),
            )

            await db.execute(
                """UPDATE company_contacts
                   SET relationship_status = ?
                   WHERE contact_id = ?""",
                (verification_state.value, contact_id),
            )

            await db.commit()
        return True

    async def reject_decision_maker(self, contact_id: str, reason: str) -> bool:
        """Reject a decision-maker identity match."""
        from rflow.models.decision_maker import (
            DecisionMakerEvidence,
            EvidenceSource,
            VerificationState,
        )

        return await self.update_decision_maker_verification(
            contact_id,
            VerificationState.REJECTED,
            verified_by="operator",
            evidence=[
                DecisionMakerEvidence(
                    source_type=EvidenceSource.OPERATOR,
                    source_url="",
                    source_excerpt=f"REJECTED: {reason}",
                    confidence=0.0,
                )
            ],
        )

    async def set_primary_decision_maker(self, company_id: str, contact_id: str) -> bool:
        """Mark a contact as the primary decision-maker for a company."""
        # Validate that the company exists in this environment
        async with self._connect() as db:
            async with db.execute(
                "SELECT 1 FROM companies WHERE id = ? AND environment = ?", (company_id, self.environment)
            ) as cursor:
                if not await cursor.fetchone():
                    return False
            
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                """UPDATE contacts SET is_primary = 0 WHERE company_id = ?""",
                (company_id,),
            )
            await db.execute(
                """UPDATE contacts SET is_primary = 1, is_decision_maker = 1 WHERE id = ?""",
                (contact_id,),
            )
            await db.commit()
        return True

    async def get_decision_maker_evidence(self, contact_id: str) -> list["DecisionMakerEvidence"]:
        """Get all evidence for a decision-maker."""
        from rflow.models.decision_maker import DecisionMakerEvidence, EvidenceSource

        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            # Verify the contact belongs to a company in this environment
            async with db.execute(
                """SELECT 1 FROM contacts c
                   JOIN companies co ON co.id = c.company_id
                   WHERE c.id = ? AND co.environment = ?""",
                (contact_id, self.environment)
            ) as cursor:
                if not await cursor.fetchone():
                    return []
            
            async with db.execute(
                """SELECT * FROM decision_maker_evidence WHERE contact_id = ?
                   ORDER BY retrieved_at DESC""",
                (contact_id,),
            ) as cursor:
                rows = await cursor.fetchall()
                return [
                    DecisionMakerEvidence(
                        source_type=EvidenceSource(r["source_type"]),
                        source_url=r["source_url"],
                        source_excerpt=r["source_excerpt"],
                        retrieved_at=datetime.fromisoformat(r["retrieved_at"]),
                        confidence=r["confidence"],
                        notes=r["notes"],
                    )
                    for r in rows
                ]

    # ── Writer Authorization ──

    async def grant_draft_authorization(
        self,
        prospect_id: str,
        company_id: str,
        level: "WriterAuthorizationLevel",
        decision_maker_id: str = "",
        authorized_by: str = "operator",
        expires_at: datetime | None = None,
        conditions: list[str] | None = None,
    ) -> str:
        """Grant authorization to draft an email at a specific level."""
        from rflow.models.decision_maker import DraftAuthorization, WriterAuthorizationLevel

        auth_id = _new_id()
        auth = DraftAuthorization(
            id=auth_id,
            prospect_id=prospect_id,
            company_id=company_id,
            decision_maker_id=(decision_maker_id or "").strip(),
            level=level,
            authorized_by=authorized_by,
            authorized_at=_utcnow(),
            expires_at=expires_at,
            conditions=conditions or [],
        )

        async with self._connect() as db:
            if auth.decision_maker_id:
                contact = await (await db.execute(
                    "SELECT 1 FROM contacts WHERE id=?", (auth.decision_maker_id,)
                )).fetchone()
                if not contact:
                    raise ValueError("Decision-maker contact not found")
            await db.execute(
                """INSERT INTO draft_authorizations
                   (id, prospect_id, company_id, decision_maker_id, level,
                    authorized_by, authorized_at, expires_at, conditions_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    auth.id,
                    auth.prospect_id,
                    auth.company_id,
                    auth.decision_maker_id or None,
                    auth.level.value,
                    auth.authorized_by,
                    auth.authorized_at.isoformat(),
                    auth.expires_at.isoformat() if auth.expires_at else None,
                    json.dumps(auth.conditions),
                ),
            )
            await db.commit()
        return auth.id

    async def get_draft_authorization(
        self, prospect_id: str, level: "WriterAuthorizationLevel | None" = None
    ) -> "list[DraftAuthorization]":
        """Get draft authorizations for a prospect."""
        from rflow.models.decision_maker import DraftAuthorization, WriterAuthorizationLevel

        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            query = "SELECT * FROM draft_authorizations WHERE prospect_id = ?"
            params = [prospect_id]
            if level:
                query += " AND level = ?"
                params.append(level.value)
            query += " ORDER BY authorized_at DESC"
            async with db.execute(query, params) as cursor:
                rows = await cursor.fetchall()
                return [
                    DraftAuthorization(
                        id=r["id"],
                        prospect_id=r["prospect_id"],
                        company_id=r["company_id"],
                        decision_maker_id=r["decision_maker_id"] or "",
                        level=WriterAuthorizationLevel(r["level"]),
                        authorized_by=r["authorized_by"],
                        authorized_at=datetime.fromisoformat(r["authorized_at"]),
                        expires_at=(
                            datetime.fromisoformat(r["expires_at"])
                            if r["expires_at"]
                            else None
                        ),
                        conditions=json.loads(r["conditions_json"] or "[]"),
                    )
                    for r in rows
                ]

    async def check_draft_authorization(
        self,
        prospect_id: str,
        required_level: "WriterAuthorizationLevel",
    ) -> tuple[bool, str | None]:
        """Check if a prospect has authorization for a given draft level."""
        from rflow.models.decision_maker import WriterAuthorizationLevel

        level_order = {
            WriterAuthorizationLevel.EXPLORATORY: 0,
            WriterAuthorizationLevel.DECISION_MAKER: 1,
            WriterAuthorizationLevel.AUTONOMOUS: 2,
        }
        required_rank = level_order[required_level]

        authorizations = await self.get_draft_authorization(prospect_id)
        for auth in authorizations:
            if level_order[auth.level] >= required_rank:
                if auth.expires_at:
                    # Handle both naive and aware datetimes
                    expires = auth.expires_at
                    now = _utcnow()
                    if expires.tzinfo is not None and now.tzinfo is None:
                        now = now.replace(tzinfo=UTC)
                    elif expires.tzinfo is None and now.tzinfo is not None:
                        expires = expires.replace(tzinfo=UTC)
                    if expires < now:
                        continue
                return True, auth.id
        return False, None

    # ── Scoring Dimensions ──

    async def save_prospect_scores(
        self,
        prospect_id: str,
        icp_fit: int,
        contactability: int,
        purchase_intent: int,
        operational_fit: int,
        evidence: dict | None = None,
    ) -> None:
        """Save the four scoring dimensions for a prospect."""
        total = icp_fit + contactability + purchase_intent + operational_fit
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO prospect_scores
                   (prospect_id, icp_fit, contactability, purchase_intent,
                    operational_fit, total_score, evidence_json, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?)
                   ON CONFLICT(prospect_id) DO UPDATE SET
                       icp_fit = excluded.icp_fit,
                       contactability = excluded.contactability,
                       purchase_intent = excluded.purchase_intent,
                       operational_fit = excluded.operational_fit,
                       total_score = excluded.total_score,
                       evidence_json = excluded.evidence_json,
                       updated_at = CURRENT_TIMESTAMP""",
                (
                    prospect_id,
                    icp_fit,
                    contactability,
                    purchase_intent,
                    operational_fit,
                    total,
                    json.dumps(evidence or {}),
                    self.environment,
                ),
            )
            await db.commit()

    async def get_prospect_scores(self, prospect_id: str) -> dict | None:
        """Get the four scoring dimensions for a prospect."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM prospect_scores WHERE prospect_id = ? AND environment = ?", (prospect_id, self.environment)
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    # ── Email pattern cache (per-domain) ──

    async def get_email_pattern(self, domain: str) -> dict | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM email_patterns WHERE domain = ?", (_norm(domain),)
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    async def save_email_pattern(
        self,
        domain: str,
        pattern: str = "",
        source: str = "",
        confidence: float = 0.0,
        mx_type: str = "",
        is_catch_all: int | None = None,
    ):
        """Upsert what we've learned about a domain's email conventions.

        Only overwrites the stored pattern when the new one has equal or
        higher confidence; mx_type/is_catch_all always refresh.
        """
        domain = _norm(domain)
        if not domain:
            return
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO email_patterns
                       (domain, pattern, source, confidence, mx_type, is_catch_all, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(domain) DO UPDATE SET
                       pattern = CASE WHEN excluded.confidence >= email_patterns.confidence
                                       AND excluded.pattern != ''
                                      THEN excluded.pattern ELSE email_patterns.pattern END,
                       source = CASE WHEN excluded.confidence >= email_patterns.confidence
                                      AND excluded.pattern != ''
                                     THEN excluded.source ELSE email_patterns.source END,
                       confidence = MAX(email_patterns.confidence, excluded.confidence),
                       mx_type = CASE WHEN excluded.mx_type != ''
                                      THEN excluded.mx_type ELSE email_patterns.mx_type END,
                       is_catch_all = CASE WHEN excluded.is_catch_all != -1
                                           THEN excluded.is_catch_all
                                           ELSE email_patterns.is_catch_all END,
                       updated_at = CURRENT_TIMESTAMP""",
                (
                    domain, pattern, source, float(confidence), mx_type,
                    -1 if is_catch_all is None else int(is_catch_all),
                ),
            )
            await db.commit()

    async def save_email_verification_history(
        self,
        *,
        id: str,
        company_id: str = "",
        prospect_id: str = "",
        email_original: str,
        email_normalized: str,
        discovery_source: str = "",
        verification_provider: str = "",
        verification_state: str = "discovered",
        verification_result: str = "",
        confidence: float = 0.0,
        provider_response_json: str = "{}",
        error_details: str = "",
        checked_at: str = "",
        expires_at: str | None = None,
    ):
        """Record an email verification attempt with full audit trail.

        This creates a permanent record of every verification check,
        enabling replay, debugging, and compliance reporting.
        """
        if not id:
            return
        if not email_original or not email_normalized:
            return
        import json
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO email_verification_history
                   (id, company_id, prospect_id, email_original, email_normalized,
                    discovery_source, verification_provider, verification_state,
                    verification_result, confidence, provider_response_json,
                    error_details, checked_at, expires_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    id,
                    company_id,
                    prospect_id,
                    email_original,
                    email_normalized,
                    discovery_source,
                    verification_provider,
                    verification_state,
                    verification_result,
                    float(confidence),
                    provider_response_json,
                    error_details,
                    checked_at,
                    expires_at,
                    self.environment,
                ),
            )
            await db.commit()

    async def save_company_verification_history(
        self,
        *,
        id: str,
        company_id: str = "",
        prospect_id: str = "",
        official_name: str = "",
        official_domain: str = "",
        website_url: str = "",
        identity_status: str = "unknown",
        activity_status: str = "unknown",
        relevance_status: str = "unknown",
        identity_evidence_json: str = "{}",
        reasons_json: str = "[]",
        confidence: float = 0.0,
        checked_at: str = "",
        expires_at: str = "",
    ):
        """Append one Phase-2 company identity/activity/relevance result."""
        if not id:
            return
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO company_verification_history
                   (id, company_id, prospect_id, environment, official_name,
                    official_domain, website_url, identity_status,
                    activity_status, relevance_status, identity_evidence_json,
                    reasons_json, confidence, checked_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    id, company_id, prospect_id, self.environment,
                    official_name, official_domain, website_url,
                    identity_status, activity_status, relevance_status,
                    identity_evidence_json, reasons_json, float(confidence),
                    checked_at, expires_at,
                ),
            )
            await db.commit()

    async def save_contact_discovery_history(
        self,
        *,
        id: str,
        company_id: str = "",
        prospect_id: str = "",
        email_original: str,
        email_normalized: str,
        source_url: str = "",
        source_type: str = "unknown",
        relevance_category: str = "unconfirmed",
        relevance_score: int = 0,
        relevance_reasons_json: str = "[]",
        email_verification_state: str = "unknown",
        email_verification_ref: str = "",
        evidence_json: str = "{}",
        discovered_at: str = "",
        expires_at: str = "",
    ):
        """Append one discovered contact with source + relevance + email state."""
        if not id or not email_normalized:
            return
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO contact_discovery_history
                   (id, company_id, prospect_id, environment, email_original,
                    email_normalized, source_url, source_type,
                    relevance_category, relevance_score, relevance_reasons_json,
                    email_verification_state, email_verification_ref,
                    evidence_json, discovered_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    id, company_id, prospect_id, self.environment,
                    email_original, email_normalized, source_url, source_type,
                    relevance_category, int(relevance_score),
                    relevance_reasons_json, email_verification_state,
                    email_verification_ref, evidence_json, discovered_at,
                    expires_at,
                ),
            )
            await db.commit()

    async def save_company_quality_gate_history(
        self,
        *,
        id: str,
        company_id: str = "",
        prospect_id: str = "",
        decision: str = "unknown",
        dimensions_json: str = "{}",
        reasons_json: str = "[]",
        selected_email: str = "",
        checked_at: str = "",
    ):
        """Append one Company Quality Gate decision (audit history)."""
        if not id:
            return
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO company_quality_gate_history
                   (id, company_id, prospect_id, environment, decision,
                    dimensions_json, reasons_json, selected_email, checked_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    id, company_id, prospect_id, self.environment, decision,
                    dimensions_json, reasons_json, selected_email, checked_at,
                ),
            )
            await db.commit()

    async def get_latest_company_verification(
        self, company_id: str = "", prospect_id: str = ""
    ) -> dict | None:
        """Latest company verification for a company (env-scoped), if any."""
        clauses = ["environment = ?"]
        params: list = [self.environment]
        if company_id:
            clauses.append("company_id = ?")
            params.append(company_id)
        if prospect_id:
            clauses.append("prospect_id = ?")
            params.append(prospect_id)
        if len(clauses) == 1:
            return None
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM company_verification_history WHERE "
                + " AND ".join(clauses)
                + " ORDER BY checked_at DESC, created_at DESC LIMIT 1",
                params,
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    async def get_latest_quality_gate(
        self, company_id: str = "", prospect_id: str = ""
    ) -> dict | None:
        """Latest Quality Gate decision for a company/prospect (env-scoped)."""
        clauses = ["environment = ?"]
        params: list = [self.environment]
        if prospect_id:
            clauses.append("prospect_id = ?")
            params.append(prospect_id)
        elif company_id:
            clauses.append("company_id = ?")
            params.append(company_id)
        if len(clauses) == 1:
            return None
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM company_quality_gate_history WHERE "
                + " AND ".join(clauses)
                + " ORDER BY checked_at DESC, created_at DESC LIMIT 1",
                params,
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    async def list_contact_discoveries(
        self, company_id: str = "", email_normalized: str = ""
    ) -> list[dict]:
        """Contact discovery history for a company or email (env-scoped)."""
        clauses = ["environment = ?"]
        params: list = [self.environment]
        if company_id:
            clauses.append("company_id = ?")
            params.append(company_id)
        if email_normalized:
            clauses.append("email_normalized = ?")
            params.append(email_normalized.strip().lower())
        if len(clauses) == 1:
            return []
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM contact_discovery_history WHERE "
                + " AND ".join(clauses)
                + " ORDER BY discovered_at DESC, created_at DESC",
                params,
            ) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def first_touch_state_for(self, email: str) -> str:
        """Current first-touch reservation state for an email ('' if none)."""
        norm = (email or "").strip().lower()
        if not norm:
            return ""
        async with self._connect() as db:
            async with db.execute(
                "SELECT state FROM first_touch_reservations "
                "WHERE environment = ? AND normalized_email = ?",
                (self.environment, norm),
            ) as cursor:
                row = await cursor.fetchone()
                return str(row[0]) if row else ""

    async def contact_bounce_history(self, email: str) -> list[dict]:
        """Historical bounce actions for a recipient (env-scoped, read-only).

        Matches actions.details.prospect (the shape every bounce writer
        uses); returns [{at, bounce_class}] newest first.
        """
        import json as _json

        norm = (email or "").strip().lower()
        if not norm:
            return []
        out: list[dict] = []
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            try:
                cursor = await db.execute(
                    "SELECT created_at, details_json FROM actions "
                    "WHERE action_type = 'bounce' AND environment = ? "
                    "ORDER BY created_at DESC",
                    (self.environment,),
                )
                rows = await cursor.fetchall()
            except Exception:
                return []
        for r in rows:
            try:
                details = _json.loads(r["details_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if str(details.get("prospect") or "").strip().lower() == norm:
                out.append({
                    "at": r["created_at"],
                    "bounce_class": details.get("bounce_class") or "unknown",
                })
        return out

    async def prospects_by_normalized_email(self, email: str) -> list[dict]:
        """All prospect rows (env-scoped) sharing a normalized email."""
        norm = (email or "").strip().lower()
        if not norm:
            return []
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, company_id, email, email_status, status, source, "
                "source_url FROM prospects WHERE environment = ? "
                "AND lower(trim(email)) = ?",
                (self.environment, norm),
            ) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def companies_by_domain(self, domain: str) -> list[dict]:
        """All company rows (env-scoped) sharing a normalized domain."""
        import re as _re

        host = (domain or "").strip().lower()
        host = _re.sub(r"^https?://", "", host).split("/")[0].split(":")[0]
        host = host.removeprefix("www.")
        if not host:
            return []
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, name, domain, website FROM companies "
                "WHERE environment = ? AND (lower(trim(domain)) = ? "
                "OR lower(trim(domain)) = ?)",
                (self.environment, host, "www." + host),
            ) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    # ── Controlled Recovery canary authorization store (v66) ──
    # Append-only events. Creating an authorization is an explicit
    # OPERATOR action (this method is the store API; no agent, scheduler
    # or UI in the sprint calls it). Revocation appends a REVOKED event;
    # AUTHORIZED rows are never edited or deleted.

    async def create_canary_authorization(
        self,
        *,
        authorization_id: str,
        operator: str = "",
        policy_version: str = "recovery-v1",
        approval_reason: str = "",
        max_total_messages: int = 3,
        max_daily_messages: int = 1,
        allowlist_prospect_ids=(),
        created_at: str = "",
        expires_at: str = "",
    ) -> str:
        """Append an AUTHORIZED event (operator action only; never automated)."""
        import json as _json

        event_id = f"canary_{uuid.uuid4().hex[:24]}"
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO canary_authorizations
                   (id, authorization_id, event_type, environment, operator,
                    policy_version, approval_reason, max_total_messages,
                    max_daily_messages, allowlist_json, created_at, expires_at)
                   VALUES (?, ?, 'AUTHORIZED', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    event_id, authorization_id, self.environment, operator,
                    policy_version, approval_reason, int(max_total_messages),
                    int(max_daily_messages),
                    _json.dumps([str(p) for p in allowlist_prospect_ids]),
                    created_at, expires_at,
                ),
            )
            await db.commit()
        return event_id

    async def revoke_canary_authorization(
        self, authorization_id: str, *, reason: str = "", operator: str = "system",
        created_at: str = "",
    ) -> bool:
        """Append a REVOKED event. False when no authorization exists."""
        if not authorization_id:
            return False
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id FROM canary_authorizations WHERE authorization_id = ? "
                "AND environment = ? AND event_type = 'AUTHORIZED' LIMIT 1",
                (authorization_id, self.environment),
            ) as cursor:
                if await cursor.fetchone() is None:
                    return False
            await db.execute(
                """INSERT INTO canary_authorizations
                   (id, authorization_id, event_type, environment, operator,
                    revocation_reason, created_at)
                   VALUES (?, ?, 'REVOKED', ?, ?, ?, ?)""",
                (f"canary_{uuid.uuid4().hex[:24]}", authorization_id,
                 self.environment, operator, reason, created_at),
            )
            await db.commit()
        return True

    async def _canary_events(self, authorization_id: str) -> list[dict]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM canary_authorizations WHERE authorization_id = ? "
                "AND environment = ? ORDER BY created_at ASC, rowid ASC",
                (authorization_id, self.environment),
            ) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def get_active_canary_authorization(self, *, now=None) -> dict | None:
        """Latest unrevoked, unexpired AUTHORIZED event as a dict, else None.

        The returned dict matches recovery_policy's authorization shape
        (id, operator, created_at, expires_at, max_messages,
        max_daily_messages, allowlist_prospect_ids, policy_version).
        """
        import json as _json
        from datetime import UTC as _UTC, datetime as _dt

        moment = now or _dt.now(_UTC)
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT DISTINCT authorization_id FROM canary_authorizations "
                "WHERE environment = ? AND event_type = 'AUTHORIZED' "
                "ORDER BY created_at DESC",
                (self.environment,),
            ) as cursor:
                auth_ids = [r[0] for r in await cursor.fetchall()]
        for auth_id in auth_ids:
            events = await self._canary_events(auth_id)
            authorized = [e for e in events if e["event_type"] == "AUTHORIZED"]
            revoked = [e for e in events if e["event_type"] == "REVOKED"]
            if not authorized:
                continue
            latest = authorized[-1]
            if revoked and revoked[-1]["created_at"] >= latest["created_at"]:
                continue
            exp = latest.get("expires_at") or ""
            try:
                exp_dt = _dt.fromisoformat(str(exp).replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=_UTC)
            except ValueError:
                continue
            if exp_dt <= moment:
                continue
            try:
                allowlist = _json.loads(latest.get("allowlist_json") or "[]")
            except (TypeError, ValueError):
                allowlist = []
            return {
                "id": auth_id,
                "operator": latest.get("operator") or "",
                "policy_version": latest.get("policy_version") or "",
                "approval_reason": latest.get("approval_reason") or "",
                "created_at": latest.get("created_at") or "",
                "expires_at": exp,
                "max_messages": int(latest.get("max_total_messages") or 0),
                "max_daily_messages": int(latest.get("max_daily_messages") or 0),
                "allowlist_prospect_ids": [str(p) for p in allowlist],
                "prerequisites": {
                    # Authorization creation is the operator's attestation
                    # that the recovery prerequisites were evidenced at
                    # approval time (audit trail in SAFETY_PROCEDURE.md).
                    "root_causes_documented": True,
                    "bounced_addresses_suppressed": True,
                    "company_contact_verification_operational": True,
                    "dkim_spf_evidence_available": True,
                    "dmarc_monitoring_established": True,
                    "compliance_requirements_satisfied": True,
                },
            }
        return None

    async def get_latest_canary_status(self) -> dict:
        """Dashboard summary: latest authorization and its effective state."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM canary_authorizations WHERE environment = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (self.environment,),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return {"state": "none", "authorization_id": ""}
        latest = dict(row)
        active = await self.get_active_canary_authorization()
        if active and active["id"] == latest["authorization_id"] \
                and latest["event_type"] == "AUTHORIZED":
            state = "active"
        elif latest["event_type"] == "REVOKED":
            state = "revoked"
        else:
            state = "expired_or_superseded"
        return {
            "state": state,
            "authorization_id": latest.get("authorization_id") or "",
            "operator": latest.get("operator") or "",
            "created_at": latest.get("created_at") or "",
            "expires_at": latest.get("expires_at") or "",
            "revocation_reason": latest.get("revocation_reason") or "",
            "max_total_messages": int(latest.get("max_total_messages") or 0),
            "max_daily_messages": int(latest.get("max_daily_messages") or 0),
        }

    async def latest_verification_for_email(self, email: str) -> dict | None:
        """Latest email_verification_history row for an email (env-scoped)."""
        norm = (email or "").strip().lower()
        if not norm:
            return None
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM email_verification_history "
                "WHERE environment = ? AND email_normalized = ? "
                "ORDER BY checked_at DESC, created_at DESC LIMIT 1",
                (self.environment, norm),
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    async def add_ares_enrichment(self, enrichment_data: dict) -> str:
        """Store an ARES enrichment record.

        Args:
            enrichment_data: Dict with keys:
                - id: Unique enrichment ID
                - company_id: Internal company ID
                - source: Source identifier (e.g., 'ares')
                - source_url: URL of the ARES query
                - source_ref: Reference (e.g., 'IČO: 12345678')
                - retrieved_at: ISO timestamp
                - raw_data_json: Raw ARES response as JSON string
                - legal_name: Legal entity name
                - legal_form: Legal form code
                - registered_address: Registered address
                - statutory_representatives_json: JSON array of representatives
                - registration_status: Registration status string
                - error: Error message if any
                - verified: 1 if enrichment succeeded, 0 otherwise

        Returns:
            The enrichment ID.

        Raises:
            ValueError: If company doesn't exist in this environment.
        """
        # Validate company exists in this environment
        async with self._connect() as db:
            async with db.execute(
                "SELECT 1 FROM companies WHERE id = ? AND environment = ?",
                (enrichment_data.get("company_id", ""), self.environment)
            ) as cursor:
                if not await cursor.fetchone():
                    raise ValueError(f"Company {enrichment_data.get('company_id')} not found in environment {self.environment}")

        import json
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO ares_enrichments
                   (id, company_id, source, source_url, source_ref, retrieved_at,
                    raw_data_json, legal_name, legal_form, registered_address,
                    statutory_representatives_json, registration_status, error,
                    verified, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(company_id, environment) DO UPDATE SET
                    source_url=excluded.source_url,
                    source_ref=excluded.source_ref,
                    retrieved_at=excluded.retrieved_at,
                    raw_data_json=excluded.raw_data_json,
                    legal_name=excluded.legal_name,
                    legal_form=excluded.legal_form,
                    registered_address=excluded.registered_address,
                    statutory_representatives_json=excluded.statutory_representatives_json,
                    registration_status=excluded.registration_status,
                    error=excluded.error,
                    verified=excluded.verified""",
                (
                    enrichment_data.get("id"),
                    enrichment_data.get("company_id"),
                    enrichment_data.get("source", "ares"),
                    enrichment_data.get("source_url", ""),
                    enrichment_data.get("source_ref", ""),
                    enrichment_data.get("retrieved_at", ""),
                    json.dumps(enrichment_data.get("raw_data_json")) if enrichment_data.get("raw_data_json") else "{}",
                    enrichment_data.get("legal_name"),
                    enrichment_data.get("legal_form"),
                    enrichment_data.get("registered_address"),
                    json.dumps(enrichment_data.get("statutory_representatives_json")) if enrichment_data.get("statutory_representatives_json") else "[]",
                    enrichment_data.get("registration_status"),
                    enrichment_data.get("error"),
                    int(enrichment_data.get("verified", 0)),
                    self.environment,
                ),
            )
            await db.commit()
        return enrichment_data.get("id", "")

    # ── Outbox (approval ladder + native sending) ──

    async def add_outbox_item(
        self,
        *,
        prospect_id: str,
        to_email: str,
        subject: str,
        body: str,
        send_at: str,
        status: str = "pending_review",
        campaign_id: str = "",
        conversation_id: str = "",
        step: int = 1,
        kind: str = "sequence",
        provider: str = "",
        thread_ref: str = "",
        in_reply_to: str = "",
        approved_by: str = "",
        mailbox_id: str = "",
        item_id: str | None = None,
    ) -> str | None:
        """Queue one outgoing email. Returns its id, or None when the
        (campaign, prospect, step) slot already exists — the double-send guard.
        ``approved_by="autopilot"`` when it's queued approved on autopilot.
        ``mailbox_id`` is the inbox it leaves from ('' = the main mailbox)."""
        requested_id = item_id
        if requested_id is not None and (not requested_id.strip() or kind != "followup"):
            raise ValueError("An explicit outbox ID is supported only for follow-up drafts")
        item_id = requested_id or _new_id()
        async with self._connect() as db:
            if kind == "reply" and campaign_id.startswith("inbox:"):
                await db.execute("BEGIN IMMEDIATE")
                async with db.execute(
                    """SELECT id FROM outbox
                       WHERE kind='reply' AND campaign_id=? AND environment=?
                       ORDER BY CASE status
                           WHEN 'sent' THEN 0 WHEN 'sending' THEN 0
                           WHEN 'approved' THEN 0 WHEN 'failed' THEN 0
                           WHEN 'pending_review' THEN 1 ELSE 2 END,
                           created_at, id LIMIT 1""",
                    (campaign_id, self.environment),
                ) as cursor:
                    existing = await cursor.fetchone()
                if existing:
                    await db.commit()
                    return existing[0]
            cursor = await db.execute(
                """INSERT OR IGNORE INTO outbox
                   (id, campaign_id, prospect_id, conversation_id, step, kind,
                    to_email, subject, body, status, send_at, provider,
                    thread_ref, in_reply_to, mailbox_id, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    item_id, campaign_id, prospect_id, conversation_id,
                    int(step), kind, _norm(to_email), subject, body,
                    status, (None if storage.manages_schema(self.db_path) and send_at == "" else send_at),
                    provider, thread_ref, in_reply_to, mailbox_id or "", self.environment
                ),
            )
            if cursor.rowcount > 0 and approved_by:
                await db.execute("UPDATE outbox SET approved_by = ? WHERE id = ?", (approved_by, item_id))
                if approved_by == "autopilot":
                    digest = _outbox_content_hash(_norm(to_email), subject, body)
                    await db.execute(
                        """UPDATE outbox SET approved_recipient=?,content_sha256=?,
                           approved_content_sha256=?,delivery_state='approved'
                           WHERE id=? AND status='approved'""",
                        (_norm(to_email), digest, digest, item_id),
                    )
            created = cursor.rowcount > 0
            result_id = item_id if created else None
            if not created and requested_id is not None:
                async with db.execute(
                    """SELECT kind, prospect_id, environment, to_email,
                              subject, body FROM outbox WHERE id=?""",
                    (item_id,),
                ) as existing_cursor:
                    existing = await existing_cursor.fetchone()
                if not existing or tuple(existing) != (
                    kind, prospect_id, self.environment, _norm(to_email), subject, body,
                ):
                    raise RuntimeError("Follow-up draft ID conflicts with an existing outbox item")
                result_id = item_id
            await db.commit()
        if created and result_id and status == "pending_review":
            await _notify_operator("outbox_pending", result_id, state=self)
        return result_id

    async def add_private_draft_once(
        self, campaign: Campaign, prospect: Prospect, *, subject: str, body: str,
        send_at: str, provider: str,
    ) -> dict | None:
        """Persist a private campaign, its review item, and queue state atomically."""
        campaign.id = campaign.id or _new_id()
        outbox_id = _new_id()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            current = await (await db.execute(
                "SELECT status FROM prospects WHERE id=? AND environment=?", (prospect.id, self.environment)
            )).fetchone()
            if not current or current[0] != "new":
                await db.rollback()
                return None
            existing = await (await db.execute(
                """SELECT 1 FROM outbox WHERE prospect_id=? AND kind='sequence'
                   AND step=1 AND status IN
                     ('pending_review','approved','sending','sent') AND environment=?
                   UNION ALL
                   SELECT 1 FROM campaigns c, json_each(c.prospect_ids_json) p
                   WHERE p.value=? AND c.status='draft' AND c.environment=? LIMIT 1""",
                (prospect.id, self.environment, prospect.id, self.environment),
            )).fetchone()
            if existing:
                await db.rollback()
                return None
            await db.execute(
                """INSERT INTO campaigns
                   (id, name, channel, instantly_campaign_id, sequence_json,
                    prospect_ids_json, status, created_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (campaign.id, campaign.name, campaign.channel,
                 campaign.instantly_campaign_id, campaign.sequence_json(),
                 json.dumps(campaign.prospect_ids), campaign.status,
                 campaign.created_at.isoformat(), self.environment),
            )
            cursor = await db.execute(
                """INSERT OR IGNORE INTO outbox
                   (id, campaign_id, prospect_id, conversation_id, step, kind,
                    to_email, subject, body, status, send_at, provider, environment)
                   VALUES (?, ?, ?, '', 1, 'sequence', ?, ?, ?, 'pending_review', ?, ?, ?)""",
                (outbox_id, campaign.id, prospect.id, _norm(prospect.email),
                 subject, body, send_at, provider, self.environment),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return None
            await db.execute(
                "UPDATE prospects SET status='queued', updated_at=? WHERE id=? AND environment=?",
                (_utcnow().isoformat(), prospect.id, self.environment),
            )
            await db.commit()
        return {"campaign_id": campaign.id, "outbox_id": outbox_id}

    async def get_outbox(
        self,
        status: str | None = None,
        due_before: str | None = None,
        limit: int = 200,
        exclude_kind: str | tuple[str, ...] | None = None,
        skip_unready_follow_ups: bool = False,
        kind: str | None = None,
        follow_ups_only: bool = False,
    ) -> list[dict]:
        """skip_unready_follow_ups: leave out sequence follow-ups whose
        previous step hasn't gone out yet, so they can't fill the page.
        kind: only that kind ("sequence" for cold email).
        follow_ups_only: only sequence emails after the first step."""
        where, params = [], []
        if kind:
            where.append("kind = ?")
            params.append(kind)
        if status:
            where.append("status = ?")
            params.append(status)
        if due_before:
            where.append("(send_at IS NULL OR send_at <= ?)")
            params.append(due_before)
        if exclude_kind:
            excluded = (exclude_kind,) if isinstance(exclude_kind, str) else exclude_kind
            placeholders = ",".join("?" for _ in excluded)
            where.append(f"(kind IS NULL OR kind NOT IN ({placeholders}))")
            params.extend(excluded)
        if follow_ups_only:
            where.append("o.kind = 'sequence' AND o.step > 1")
        if skip_unready_follow_ups:
            where.append(
                "NOT (o.kind = 'sequence' AND o.step > 1 AND EXISTS ("
                "SELECT 1 FROM outbox p WHERE p.prospect_id = o.prospect_id "
                "AND p.campaign_id = o.campaign_id AND p.kind = 'sequence' "
                "AND p.step = o.step - 1 "
                "AND p.status IN ('pending_review', 'approved', 'sending')))")
        where.append("o.environment = ?")
        params.append(self.environment)
        sql = "SELECT * FROM outbox o"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY send_at ASC, created_at ASC LIMIT ?"
        params.append(int(limit))
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, params) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def get_texts_for_prospect(self, prospect_id: str, limit: int = 50) -> list[str]:
        """Everything rFlow wrote for this person, which a reply may quote
        back: their Outbox emails (a sent one with its footer, whatever it
        said then) and the templates of campaigns they're in (Instantly and
        hand sends never pass through the Outbox; merge tags unfilled)."""
        texts: list[str] = []
        async with self._connect() as db:
            async with db.execute(
                "SELECT body FROM outbox WHERE prospect_id = ? AND environment = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (prospect_id, self.environment, int(limit)),
            ) as cursor:
                texts += [r[0] or "" for r in await cursor.fetchall()]
            async with db.execute(
                "SELECT sequence_json, prospect_ids_json FROM campaigns "
                "WHERE prospect_ids_json LIKE ? AND environment = ? ORDER BY created_at DESC LIMIT ?",
                ("%" + prospect_id + "%", self.environment, int(limit)),
            ) as cursor:
                rows = await cursor.fetchall()
        for sequence_json, ids_json in rows:
            try:
                if prospect_id not in json.loads(ids_json or "[]"):
                    continue
                texts += [str(step.get("body") or "") for step in json.loads(sequence_json or "[]")
                          if isinstance(step, dict)]
            except (json.JSONDecodeError, TypeError, AttributeError):
                continue
        return texts

    async def count_due_cold_outbox(
        self,
        due_before: str,
        stored_verdicts: tuple[str, str, str] | None = None,
        moved_back_prefix: str = "",
        has_cached_verdict: Callable[[dict], Awaitable[bool]] | None = None,
    ) -> int:
        """Approved cold email due by ``due_before``, leaving out follow-ups
        whose previous step hasn't gone out yet (as get_outbox's
        skip_unready_follow_ups does).

        stored_verdicts: (settings key prefix, inputs, checked after) of the
        compliance check's stored verdicts; email to an address with one
        still usable doesn't wait on the check, so it's left out.
        moved_back_prefix: also count approved cold email whose error starts
        with it (moved back by the check), due or not.
        has_cached_verdict: optional per-recipient cache check, for facts
        such as country that differ between recipients. Never calls an API."""
        due = "(o.send_at IS NULL OR o.send_at <= ?)"
        params: list = [due_before]
        if moved_back_prefix:
            due = f"({due} OR substr(COALESCE(o.error, ''), 1, ?) = ?)"
            params += [len(moved_back_prefix), moved_back_prefix]
        sql = ("SELECT COUNT(*) FROM outbox o WHERE o.status = 'approved' "
               f"AND o.kind IN ('sequence', 'followup') AND {due} "
               "AND o.environment = ? "
               "AND NOT (o.kind = 'sequence' AND o.step > 1 AND EXISTS ("
               "SELECT 1 FROM outbox p WHERE p.prospect_id = o.prospect_id "
               "AND p.campaign_id = o.campaign_id AND p.kind = 'sequence' "
               "AND p.step = o.step - 1 "
               "AND p.status IN ('pending_review', 'approved', 'sending')))")
        params.append(self.environment)
        if stored_verdicts:
            # A verdict is stored as JSON under prefix + the lower-cased
            # address, with the facts it was decided on and when.
            sql += (" AND NOT EXISTS (SELECT 1 FROM settings s "
                    "WHERE s.key = ? || lower(trim(o.to_email)) "
                    "AND CASE WHEN json_valid(s.value) "
                    "THEN json_extract(s.value, '$.inputs') END = ? "
                    "AND CASE WHEN json_valid(s.value) "
                    "THEN json_extract(s.value, '$.verdict') END "
                    "IN ('ok_to_email', 'consent_needed', 'blocked') "
                    "AND CASE WHEN json_valid(s.value) "
                    "THEN julianday(json_extract(s.value, '$.checked_at')) END >= julianday(?))")
            params += list(stored_verdicts)
        async with self._connect() as db:
            if has_cached_verdict is not None:
                db.row_factory = aiosqlite.Row
                sql = sql.replace("SELECT COUNT(*)", "SELECT o.prospect_id, o.to_email", 1)
                async with db.execute(sql, params) as cursor:
                    items = [dict(row) for row in await cursor.fetchall()]
            else:
                async with db.execute(sql, params) as cursor:
                    return (await cursor.fetchone())[0]
        # Close the query connection before the callback reads recipient facts.
        waiting = 0
        for item in items:
            if not await has_cached_verdict(item):
                waiting += 1
        return waiting

    async def get_outbox_item(self, item_id: str) -> dict | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM outbox WHERE id = ? AND environment = ?", (item_id, self.environment)
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    _OUTBOX_COLUMNS = frozenset({
        "status", "error", "message_id", "thread_ref", "sent_at",
        "subject", "body", "send_at", "provider", "mailbox_id", "delivery_state",
        "references_header",
    })

    async def update_outbox_item(
        self, item_id: str, *, expected_status: str | None = None,
        expected_attempt_id: str | None = None, **kwargs,
    ):
        fields = {k: v for k, v in kwargs.items() if k in self._OUTBOX_COLUMNS}
        if not fields:
            return
        if (fields.get("status") == "failed"
                and str(fields.get("error") or "").startswith(MAYBE_SENT_PREFIX)):
            fields["status"] = "unknown_delivery"
            fields["delivery_state"] = "unknown_delivery"
        postgres = storage.manages_schema(self.db_path)
        if expected_attempt_id is not None and (
            not postgres or not isinstance(expected_attempt_id, str) or not expected_attempt_id
            or expected_status != "sending"
            or fields.get("status") not in ("sent", "failed", "unknown_delivery")
        ):
            raise ValueError("A PostgreSQL delivery outcome requires a live attempt and sending status")
        sets = ", ".join(f"{k} = ?" for k in fields)
        notify_unknown_delivery = False
        conversation_transition = None
        async with self._connect() as db:
            if fields.get("status") == "unknown_delivery":
                previous = await (await db.execute(
                    "SELECT status FROM outbox WHERE id=?", (item_id,),
                )).fetchone()
                notify_unknown_delivery = bool(previous and previous[0] != "unknown_delivery")
            cursor = await db.execute(
                f"UPDATE outbox SET {sets}, updated_at = ? WHERE id = ? AND environment = ?"
                + (" AND status = ?" if expected_status is not None else "")
                + (""" AND EXISTS (SELECT 1 FROM outbox_attempts
                      WHERE id=? AND outbox_id=? AND status='claimed')"""
                   if expected_attempt_id is not None else ""),
                (*fields.values(), _utcnow().isoformat(), item_id, self.environment,
                 *((expected_status,) if expected_status is not None else ()),
                 *((expected_attempt_id, item_id) if expected_attempt_id is not None else ())),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                logger.debug("Outbox item %s changed or is unavailable; update not applied", item_id)
                return False
            status = fields.get("status")
            if status in ("sent", "failed", "unknown_delivery"):
                if postgres:
                    attempt = await db.execute(
                        """UPDATE outbox_attempts SET status=?,
                           provider_message_id=?,error_code=?,completed_at=?
                           WHERE outbox_id=? AND status='claimed'"""
                        + (" AND id=?" if expected_attempt_id is not None else ""),
                        (
                            status, str(fields.get("message_id") or ""),
                            str(fields.get("error") or "")[:200],
                            _utcnow().isoformat(), item_id,
                            *((expected_attempt_id,) if expected_attempt_id is not None else ()),
                        ),
                    )
                    if expected_attempt_id is not None and attempt.rowcount != 1:
                        await db.rollback()
                        raise RuntimeError("Outbox attempt changed during outcome recording")
                    await db.execute(
                        "UPDATE outbox SET delivery_state=? WHERE id=?",
                        (status, item_id),
                    )
                    if status in ("sent", "unknown_delivery"):
                        message = await (await db.execute(
                            """SELECT o.id,o.conversation_id,o.prospect_id,o.to_email,o.subject,
                                      o.body,o.message_id,o.in_reply_to,o.references_header,
                                      o.mailbox_id,o.provider,o.sent_at,
                                      NULLIF(p.company_id,'') AS company_id,
                                      NULLIF(p.contact_id,'') AS contact_id
                               FROM outbox o LEFT JOIN prospects p ON p.id=o.prospect_id
                               WHERE o.id=? AND o.environment=?""",
                            (item_id, self.environment),
                        )).fetchone()
                        if message:
                            await db.execute(
                                """INSERT OR IGNORE INTO messages
                                   (id,conversation_id,company_id,contact_id,prospect_id,
                                    direction,mailbox_id,provider_id,message_id,in_reply_to,
                                    references_header,to_email,subject,body,delivery_state,sent_at)
                                   VALUES (?,?,?,?,?,'outbound',?,?,?,?,?,?,?,?,?,?)""",
                                (
                                    "outbox-" + item_id, message[1], message[12], message[13],
                                    message[2], message[9], message[10], message[6],
                                    message[7], message[8], message[3], message[4], message[5],
                                    status, message[11] or _utcnow().isoformat(),
                                ),
                            )
                await db.execute(
                    """UPDATE inbox_reply_reviews SET smtp_result=?,
                       sent_at=CASE WHEN ?='sent' THEN ? ELSE sent_at END
                       WHERE outbox_id=?""",
                    (status, status, fields.get("sent_at") or _utcnow().isoformat(), item_id),
                )
                if status in ("sent", "failed", "unknown_delivery"):
                    item = await (await db.execute(
                        """SELECT conversation_id,campaign_id,kind,approved_by
                           FROM outbox WHERE id=?""", (item_id,),
                    )).fetchone()
                    if (item and item[2] == "reply" and item[3] == "autopilot"
                            and str(item[1] or "").startswith("inbox:")):
                        transition = {
                            "sent": "auto_reply_sent",
                            "failed": "failed",
                            "unknown_delivery": "awaiting_operator",
                        }[status]
                        conversation_transition = (
                            str(item[0] or ""), transition,
                            str(item[1]).removeprefix("inbox:"),
                        )
            await db.commit()
        if conversation_transition and conversation_transition[0]:
            conversation_id, next_state, inbound_id = conversation_transition
            await self.set_conversation_automation_state(
                conversation_id, next_state, message_id=inbound_id,
                actor="sender", reason=f"automatic reply {status}",
                expected_states={"processing", "auto_reply_pending"},
            )
        if notify_unknown_delivery:
            await _notify_operator("unknown_delivery", item_id, state=self)
        return True

    async def reconcile_unknown_outbox_delivery(
        self, item_id: str, *, outcome: str, evidence: str,
        actor: str, provider_message_id: str = "", sent_at: str = "",
    ) -> bool:
        """Resolve an unknown delivery only after an operator checks provider evidence."""
        if outcome not in ("sent", "not_sent"):
            raise ValueError("Outcome must be 'sent' or 'not_sent'")
        evidence = evidence.strip() if isinstance(evidence, str) else ""
        if not 12 <= len(evidence) <= 1000 or any(ord(char) < 32 and char not in "\t\n" for char in evidence):
            raise ValueError("Reconciliation evidence must be 12-1000 printable characters")
        actor = actor.strip() if isinstance(actor, str) else ""
        if not actor or len(actor) > 160:
            raise ValueError("A valid operator identity is required")
        sent_time = None
        if outcome == "sent":
            provider_message_id = provider_message_id.strip() if isinstance(provider_message_id, str) else ""
            if not provider_message_id or len(provider_message_id) > 500 or any(
                ord(char) < 32 for char in provider_message_id
            ):
                raise ValueError("A valid provider message ID is required to confirm a send")
            try:
                parsed = datetime.fromisoformat(sent_at.replace("Z", "+00:00"))
            except (TypeError, ValueError, AttributeError) as exc:
                raise ValueError("A timezone-aware provider send timestamp is required") from exc
            if parsed.tzinfo is None:
                raise ValueError("A timezone-aware provider send timestamp is required")
            sent_time = parsed.astimezone(UTC).replace(tzinfo=None).isoformat()

        postgres = storage.manages_schema(self.db_path)
        conversation_transition = None
        async with self._connect() as db:
            await db.execute("BEGIN")
            try:
                lock = " FOR UPDATE" if postgres else ""
                item_row = await (await db.execute(
                    """SELECT id,kind,prospect_id,conversation_id,campaign_id,approved_by,
                              to_email,subject,body,message_id,in_reply_to,references_header,
                              mailbox_id,provider,sent_at
                       FROM outbox WHERE id=? AND environment=? AND status='unknown_delivery'""" + lock,
                    (item_id, self.environment),
                )).fetchone()
                if not item_row:
                    await db.rollback()
                    return False
                item = dict(zip(
                    ("id", "kind", "prospect_id", "conversation_id", "campaign_id",
                     "approved_by", "to_email", "subject", "body", "message_id",
                     "in_reply_to", "references_header", "mailbox_id", "provider", "sent_at"),
                    item_row,
                ))
                attempt = await (await db.execute(
                    "SELECT id,status FROM outbox_attempts WHERE outbox_id=?" + lock,
                    (item_id,),
                )).fetchone()
                if not attempt or attempt[1] != "unknown_delivery":
                    await db.rollback()
                    return False

                if outcome == "sent":
                    cursor = await db.execute(
                        """UPDATE outbox SET status='sent',delivery_state='sent',error='',
                           message_id=?,sent_at=?,updated_at=?
                           WHERE id=? AND environment=? AND status='unknown_delivery'""",
                        (provider_message_id, sent_time, _utcnow().isoformat(),
                         item_id, self.environment),
                    )
                    if cursor.rowcount != 1:
                        await db.rollback()
                        return False
                    updated_attempt = await db.execute(
                        """UPDATE outbox_attempts SET status='sent',provider_message_id=?,
                           error_code='operator_reconciled_sent',completed_at=?
                           WHERE id=? AND outbox_id=? AND status='unknown_delivery'""",
                        (provider_message_id, _utcnow().isoformat(), attempt[0], item_id),
                    )
                    if updated_attempt.rowcount != 1:
                        raise RuntimeError("Delivery attempt changed during reconciliation")
                    if postgres:
                        prospect = await (await db.execute(
                            """SELECT company_id,contact_id FROM prospects
                               WHERE id=? AND environment=?""",
                            (item["prospect_id"], self.environment),
                        )).fetchone()
                        await db.execute(
                            """INSERT INTO messages
                               (id,conversation_id,company_id,contact_id,prospect_id,
                                direction,mailbox_id,provider_id,message_id,in_reply_to,
                                references_header,to_email,subject,body,delivery_state,sent_at)
                                VALUES (?,?,?,?,?,'outbound',?,?,?,?,?,?,?,?,'sent',?)
                               ON CONFLICT(id) DO NOTHING""",
                            (
                                "outbox-" + item_id, item["conversation_id"],
                                (prospect["company_id"] if prospect else None),
                                (prospect["contact_id"] if prospect else None),
                                item["prospect_id"], item["mailbox_id"], item["provider"],
                                provider_message_id, item["in_reply_to"],
                                item["references_header"], item["to_email"], item["subject"],
                                item["body"], sent_time,
                            ),
                        )
                    await db.execute(
                        """UPDATE inbox_reply_reviews SET smtp_result='sent',sent_at=?
                           WHERE outbox_id=?""", (sent_time, item_id),
                    )
                    if item["kind"] in ("sequence", "followup") and item["prospect_id"]:
                        await db.execute(
                            """UPDATE prospects SET status='contacted',updated_at=?
                               WHERE id=? AND environment=? AND status IN ('new','queued')""",
                            (_utcnow().isoformat(), item["prospect_id"], self.environment),
                        )
                    if (item["kind"] == "reply" and item["approved_by"] == "autopilot"
                            and str(item["campaign_id"] or "").startswith("inbox:")):
                        conversation_transition = (
                            item["conversation_id"], "auto_reply_sent",
                            str(item["campaign_id"]).removeprefix("inbox:"),
                        )
                else:
                    cursor = await db.execute(
                        """UPDATE outbox SET status='pending_review',
                           delivery_state='pending_review',approved_by='',
                           approved_recipient='',content_sha256='',
                           approved_content_sha256='',message_id='',sent_at=NULL,
                           error='Operator confirmed not sent; review and approve to retry.',
                           updated_at=?
                           WHERE id=? AND environment=? AND status='unknown_delivery'""",
                        (_utcnow().isoformat(), item_id, self.environment),
                    )
                    if cursor.rowcount != 1:
                        await db.rollback()
                        return False
                    updated_attempt = await db.execute(
                        """UPDATE outbox_attempts SET status='failed',
                           provider_message_id='',error_code='pre_send_released',completed_at=?
                           WHERE id=? AND outbox_id=? AND status='unknown_delivery'""",
                        (_utcnow().isoformat(), attempt[0], item_id),
                    )
                    if updated_attempt.rowcount != 1:
                        raise RuntimeError("Delivery attempt changed during reconciliation")
                    await db.execute(
                        """UPDATE inbox_reply_reviews SET operator_decision='returned_for_review'
                           WHERE outbox_id=?""", (item_id,),
                    )
                    if (item["kind"] == "reply" and item["approved_by"] == "autopilot"
                            and str(item["campaign_id"] or "").startswith("inbox:")):
                        conversation_transition = (
                            item["conversation_id"], "awaiting_operator",
                            str(item["campaign_id"]).removeprefix("inbox:"),
                        )

                details = {
                    "outbox_id": item_id, "outcome": outcome, "evidence": evidence,
                    "actor": actor,
                    "provider_message_id": provider_message_id if outcome == "sent" else "",
                    "sent_at": sent_time if outcome == "sent" else "",
                }
                await db.execute(
                    "INSERT INTO actions (id,action_type,agent,details_json) "
                    "VALUES (?,'outbox_delivery_reconciled','operator',?)",
                    (_new_id(), json.dumps(details, sort_keys=True)),
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise

        if conversation_transition and conversation_transition[0]:
            conversation_id, next_state, inbound_id = conversation_transition
            await self.set_conversation_automation_state(
                conversation_id, next_state, message_id=inbound_id,
                actor=actor, reason=f"operator reconciled delivery as {outcome}",
                expected_states={"processing", "auto_reply_pending", "awaiting_operator"},
            )
        return True

    async def claim_outbox_item(self, item_id: str) -> bool:
        """Take an approved item for sending: approved → sending, atomically.

        False when it is no longer approved and due (cancelled by a reply,
        bounce or hand send, rejected, rescheduled, or taken by another
        sender), so it must not go out now. Cancels never touch a claimed item: it is already on its way.
        """
        now = _utcnow().isoformat()
        async with self._connect() as db:
            if storage.manages_schema(self.db_path):
                return await self._claim_managed_postgres_outbox(db, item_id, now)
            item = await (await db.execute(
                "SELECT kind FROM outbox WHERE id=? AND environment=? AND status='approved'",
                (item_id, self.environment),
            )).fetchone()
            if item and item[0] == "followup":
                return await self._claim_sqlite_outreach_followup(db, item_id, now)
            cursor = await db.execute(
                "UPDATE outbox SET status = 'sending', updated_at = ? "
                "WHERE id = ? AND environment = ? AND status = 'approved' "
                "AND COALESCE(kind, '') != 'followup' "
                "AND (send_at IS NULL OR send_at <= ?)",
                (now, item_id, self.environment, now),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def claim_postgres_outbox_for_delivery(
        self, item_id: str, *, require_identity_review: bool = True,
        require_authorization: bool = True,
    ) -> str | None:
        """Claim a PostgreSQL item and return its fresh attempt fence."""
        if not storage.manages_schema(self.db_path):
            raise ValueError("Outbox attempt fencing requires PostgreSQL")
        attempt_id = uuid.uuid4().hex
        async with self._connect() as db:
            if await self._claim_managed_postgres_outbox(
                db, item_id, _utcnow().isoformat(), attempt_id,
                require_identity_review=require_identity_review,
                require_authorization=require_authorization,
            ):
                return attempt_id
        return None

    async def _claim_sqlite_outreach_followup(self, db, item_id: str, now: str) -> bool:
        from rflow.database_config import ledger_path

        try:
            configured_ledger = ledger_path(self.db_path)
        except ValueError as exc:
            logger.warning("Cannot claim outreach follow-up: %s", exc)
            return False
        if storage.manages_schema(configured_ledger):
            logger.warning("Cannot claim outreach follow-up: ledger is not SQLite")
            return False
        ledger_file = Path(configured_ledger).resolve()
        main_file = Path(self.db_path).resolve()
        if not ledger_file.is_file():
            logger.warning("Cannot claim outreach follow-up: ledger database is unavailable")
            return False
        same_file = ledger_file == main_file or os.path.samefile(ledger_file, main_file)
        schema = "main"
        if not same_file:
            await db.execute("ATTACH DATABASE ? AS outreach_ledger", (ledger_file.as_uri() + "?mode=rw",))
            schema = "outreach_ledger"
        try:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                f"""SELECT c.current_status FROM outbox o
                    JOIN {schema}.outreach_followups f ON f.draft_id=o.id
                      AND f.status='processed'
                    JOIN {schema}.outreach_contacts c ON c.id=f.contact_id
                      AND c.normalized_email=o.to_email
                    WHERE o.id=? AND o.environment=? AND o.kind='followup' AND o.status='approved'
                      AND (o.send_at IS NULL OR o.send_at<=?)
                      AND EXISTS (SELECT 1 FROM prospects p WHERE p.id=o.prospect_id
                        AND p.email=o.to_email AND p.environment=o.environment)""",
                (item_id, self.environment, now),
            )).fetchone()
            if not row:
                await db.rollback()
                logger.warning("Cannot claim outreach follow-up: matching ledger draft not found")
                return False
            if row[0] == "replied":
                await db.execute(
                    """UPDATE outbox SET status='cancelled', error='stop_on_reply', updated_at=?
                       WHERE id=? AND environment=? AND status='approved' AND kind='followup'""",
                    (now, item_id, self.environment),
                )
                await db.commit()
                return False
            if row[0] != "first_email_sent":
                await db.rollback()
                logger.warning("Cannot claim outreach follow-up: ledger contact is not sendable")
                return False
            if not await self._validate_followup_origin(db, item_id, schema):
                await db.rollback()
                return False
            cursor = await db.execute(
                """UPDATE outbox SET status='sending', updated_at=?
                   WHERE id=? AND environment=? AND status='approved' AND kind='followup'
                     AND (send_at IS NULL OR send_at<=?)""",
                (now, item_id, self.environment, now),
            )
            await db.commit()
            return cursor.rowcount == 1
        except Exception:
            await db.rollback()
            raise

    async def release_unsent_outbox_claim(
        self, item_id: str, attempt_id: str, error: str, *, status: str = "approved",
    ) -> bool:
        """Release a claim before delivery, or after a confirmed pre-transport refusal."""
        if not storage.manages_schema(self.db_path):
            raise ValueError("Outbox attempt fencing requires PostgreSQL")
        if not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError("A nonempty attempt ID is required")
        if status not in ("approved", "pending_review", "cancelled"):
            raise ValueError("Invalid pre-send release status")
        async with self._connect() as db:
            await db.execute("BEGIN")
            try:
                cursor = await db.execute(
                    """UPDATE outbox SET status=?, delivery_state=?,
                       error=?, updated_at=? WHERE id=? AND environment=? AND status='sending'
                       AND EXISTS (SELECT 1 FROM outbox_attempts
                         WHERE id=? AND outbox_id=? AND status='claimed')""",
                    (status, status, error, _utcnow().isoformat(), item_id, self.environment,
                     attempt_id, item_id),
                )
                if cursor.rowcount != 1:
                    await db.rollback()
                    return False
                if not await self._release_postgres_outbox_attempt(db, item_id, attempt_id):
                    raise RuntimeError("Outbox attempt changed during release")
                await db.commit()
                return True
            except Exception:
                await db.rollback()
                raise

    @staticmethod
    async def _release_postgres_outbox_attempt(db, item_id: str, attempt_id: str) -> bool:
        cursor = await db.execute(
            """UPDATE outbox_attempts SET status='failed',
               error_code='pre_send_released', completed_at=?
               WHERE id=? AND outbox_id=? AND status='claimed'""",
            (_utcnow().isoformat(), attempt_id, item_id),
        )
        return cursor.rowcount == 1

    async def _claim_managed_postgres_outbox(
        self, db, item_id: str, now: str, attempt_id: str | None = None,
        *, require_identity_review: bool = True, require_authorization: bool = True,
    ) -> bool:
        await db.execute("BEGIN")
        try:
            policy = await (await db.execute(
                """SELECT sending_enabled,pause_all,manual_approval_required
                   FROM send_policy WHERE id=1"""
            )).fetchone()
            if not policy or not policy[0] or policy[1] or not policy[2]:
                await db.rollback()
                return False
            pause = await (await db.execute(
                "SELECT value FROM settings WHERE key='operator_center.pause_all'"
            )).fetchone()
            sending_paused = await (await db.execute(
                "SELECT value FROM settings WHERE key='sending_paused'"
            )).fetchone()
            if (pause and pause[0] == "1") or (sending_paused and sending_paused[0] not in ("", "0")):
                await db.rollback()
                return False

            item = await (await db.execute(
                """SELECT prospect_id,to_email,subject,body,approved_by,
                          approved_recipient,content_sha256,approved_content_sha256,kind
                   FROM outbox WHERE id=? AND environment=? AND status='approved'
                     AND (send_at IS NULL OR send_at<=?) FOR UPDATE""",
                (item_id, self.environment, now),
            )).fetchone()
            if not item:
                await db.rollback()
                return False
            (prospect_id, to_email, subject, body, approved_by, approved_to,
             digest, approved_digest, kind) = item
            email = _norm(to_email)
            current_digest = _outbox_content_hash(to_email, subject, body)
            if (not approved_by or not email or approved_to != email
                    or digest != current_digest or approved_digest != current_digest):
                await db.rollback()
                return False

            if kind == "followup" and not await self._lock_sendable_outreach_followup(
                db, item_id, email,
            ):
                await db.rollback()
                return False
            if kind == "followup" and not await self._validate_followup_origin(
                db, item_id, "",
            ):
                await db.rollback()
                return False

            recipient = await (await db.execute(
                """SELECT p.company_id,p.contact_id,c.name,c.domain,c.identity_status,
                          c.domain_verified,ct.identity_status,p.email,p.environment
                   FROM prospects p
                   JOIN companies c ON c.id=p.company_id
                   JOIN contacts ct ON ct.id=p.contact_id
                   WHERE p.id=?""",
                (prospect_id,),
            )).fetchone()
            if not recipient:
                await db.rollback()
                return False
            (company_id, contact_id, company_name, domain, company_status,
             domain_verified, contact_status, prospect_email, prospect_environment) = recipient
            if _norm(prospect_email) != email or prospect_environment != self.environment:
                await db.rollback()
                return False
            if (not domain_verified or (require_identity_review and (
                company_status != "verified" or contact_status != "verified"
            ))):
                await db.rollback()
                return False
            evidence = await (await db.execute(
                """SELECT 1 FROM company_profiles cp
                   JOIN company_profile_versions v
                     ON v.company_id=cp.company_id AND v.version=cp.current_version
                   JOIN company_contacts cc ON cc.company_id=cp.company_id
                     AND cc.contact_id=?
                     AND (?=0 OR cc.relationship_status='verified')
                   JOIN contact_addresses ca ON ca.contact_id=cc.contact_id
                     AND ca.normalized_address=? AND ca.address_type='email'
                     AND ca.verification_status='verified'
                   WHERE cp.company_id=? AND (?=0 OR EXISTS (
                     SELECT 1 FROM outreach_authorizations a WHERE lower(a.email)=?
                       AND a.recipient_email=? AND a.company_id=cp.company_id
                       AND a.status='verified' AND a.verified_at!=''
                       AND (a.expires_at='' OR datetime(a.expires_at)>datetime('now'))
                   )) LIMIT 1""",
                (contact_id, int(require_identity_review), email, company_id,
                 int(require_authorization), email, email),
            )).fetchone()
            if not evidence:
                await db.rollback()
                return False
            if not require_authorization:
                latest_auth = await (await db.execute(
                    """SELECT status FROM outreach_authorizations
                       WHERE lower(email)=? AND environment=? ORDER BY id DESC LIMIT 1""",
                    (email, self.environment),
                )).fetchone()
                if latest_auth and latest_auth[0] == "revoked":
                    await db.rollback()
                    return False

            labels = _norm(domain).split(".")
            suppressed_domains = [".".join(labels[index:])
                                  for index in range(len(labels) - 1)]
            suppressions = [("address", email)] + [
                ("domain", value) for value in suppressed_domains
            ]
            for kind, value in suppressions:
                if await (await db.execute(
                    "SELECT 1 FROM suppressions WHERE kind=? AND value=? AND active=1",
                    (kind, value),
                )).fetchone():
                    await db.rollback()
                    return False

            company_domain = _norm(domain)
            previous = await self._prior_outreach_blocker(
                db, email=email, company_id=company_id, contact_id=contact_id,
                company_name=company_name or "", domain=company_domain,
                exclude_outbox_id=item_id,
            )
            if previous:
                await db.rollback()
                return False

            attempt_id = attempt_id if attempt_id is not None else uuid.uuid4().hex
            cursor = await db.execute(
                """INSERT INTO outbox_attempts
                   (id,outbox_id,idempotency_key,status)
                   VALUES (?,?,?,'claimed')
                   ON CONFLICT(outbox_id) DO UPDATE SET
                     id=excluded.id, status='claimed', error_code='', completed_at='',
                     started_at=CURRENT_TIMESTAMP
                   WHERE outbox_attempts.status='failed'
                     AND outbox_attempts.error_code='pre_send_released'
                     AND outbox_attempts.id<>excluded.id
                     AND outbox_attempts.idempotency_key=excluded.idempotency_key""",
                (attempt_id, item_id, f"outbox:{item_id}"),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return False
            cursor = await db.execute(
                """UPDATE outbox SET status='sending',delivery_state='claimed',updated_at=?
                   WHERE id=? AND status='approved' AND approved_content_sha256=?""",
                (now, item_id, current_digest),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return False
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise

    async def _lock_sendable_outreach_followup(
        self, db, draft_id: str, email: str,
    ) -> bool:
        from rflow.database_config import ledger_path

        try:
            configured_ledger = ledger_path(self.db_path)
        except ValueError as exc:
            logger.warning("Cannot claim outreach follow-up: %s", exc)
            return False
        if configured_ledger != self.db_path:
            logger.warning("Cannot claim outreach follow-up: ledger is not the same PostgreSQL locator")
            return False
        row = await (await db.execute(
            """SELECT c.current_status FROM outreach_followups f
               JOIN outreach_contacts c ON c.id=f.contact_id
               WHERE f.draft_id=? AND f.status='processed'
                 AND c.normalized_email=? FOR UPDATE OF c""",
            (draft_id, email),
        )).fetchone()
        if not row:
            logger.warning("Cannot claim outreach follow-up: matching ledger draft not found")
            return False
        if row[0] != "first_email_sent":
            logger.warning("Cannot claim outreach follow-up: ledger contact is not sendable")
            return False
        return True

    async def _validate_followup_origin(self, db, draft_id: str, schema: str) -> bool:
        if schema not in ("", "main", "outreach_ledger"):
            raise ValueError("Invalid outreach ledger schema")
        prefix = f"{schema}." if schema else ""
        lock = " FOR SHARE OF f,m" if not schema else ""
        row = await (await db.execute(
            f"""SELECT o.prospect_id,o.to_email,o.mailbox_id,o.provider,
                       o.thread_ref,o.in_reply_to,m.provider_message_id,m.status
                FROM outbox o
                JOIN {prefix}outreach_followups f ON f.draft_id=o.id
                  AND f.status='processed'
                JOIN {prefix}outreach_messages m ON m.id=f.message_id
                  AND m.contact_id=f.contact_id
                WHERE o.id=? AND o.environment=? AND o.kind='followup'{lock}""",
            (draft_id, self.environment),
        )).fetchone()
        if not row or row[7] != "sent":
            logger.warning("Cannot claim outreach follow-up: sent ledger origin is missing")
            return False
        origin = await self._find_followup_origin(
            db, row[6] or "", row[0], row[1], lock=not schema,
        )
        if (not origin or not origin["provider"]
                or tuple(row[index] or "" for index in range(2, 6)) != (
                    origin["mailbox_id"] or "", origin["provider"],
                    origin["thread_ref"] or "", origin["message_id"],
                )):
            logger.warning("Cannot claim outreach follow-up: origin is missing, ambiguous or changed")
            return False
        return True

    async def fail_stale_sending_outbox(
        self, older_than: timedelta = STALE_SENDING_AFTER
    ) -> int:
        """Items claimed long ago and never finished (rFlow stopped mid-send).

        Whether they went out is unknown, so they are never retried: they
        become failed with a note to check the Sent folder.
        """
        cutoff = (_utcnow() - older_than).isoformat()
        async with self._connect() as db:
            if storage.manages_schema(self.db_path):
                await db.execute("BEGIN")
                try:
                    now = _utcnow().isoformat()
                    result = await (await db.execute(
                        """WITH stale AS (
                             UPDATE outbox SET status='unknown_delivery',
                               delivery_state='unknown_delivery',error=?,updated_at=?
                             WHERE environment=? AND status='sending'
                               AND updated_at<?::timestamp RETURNING id
                           ), attempts AS (
                             UPDATE outbox_attempts a SET status='unknown_delivery',
                               error_code=?,completed_at=?
                             FROM stale WHERE a.outbox_id=stale.id AND a.status='claimed'
                             RETURNING a.id
                           )
                           SELECT COUNT(*) FROM stale""",
                        (STALE_SENDING_ERROR, now, self.environment, cutoff,
                         STALE_SENDING_ERROR[:200], now),
                    )).fetchone()
                    await db.commit()
                    return result[0]
                except Exception:
                    await db.rollback()
                    raise
            cursor = await db.execute(
                "UPDATE outbox SET status = 'failed', error = ?, updated_at = ? "
                "WHERE environment = ? AND status = 'sending' AND datetime(updated_at) < datetime(?)",
                (STALE_SENDING_ERROR, _utcnow().isoformat(), self.environment, cutoff),
            )
            await db.commit()
            return cursor.rowcount

    async def edit_outbox_draft(self, item_id: str, subject: str, body: str,
                                to_email: str = "") -> int:
        """Rewrite a draft's subject and body — only while it awaits review.

        Atomic on status, like approve: an item already approved, sent or
        rejected is never changed. Editing never approves; that stays a
        separate, explicit step. A new recipient (to_email) is written on the
        draft only; the approval it clears is asked for again. Returns the
        number of rows changed (0/1).
        """
        sets = ["subject = ?", "body = ?", "content_sha256 = ''",
                "approved_content_sha256 = ''", "approved_recipient = ''",
                "updated_at = ?"]
        values: list = [subject, body, _utcnow().isoformat()]
        if to_email:
            sets.append("to_email = ?")
            values.append(to_email)
        async with self._connect() as db:
            cursor = await db.execute(
                f"UPDATE outbox SET {', '.join(sets)} "
                "WHERE id = ? AND status = 'pending_review'",
                (*values, item_id),
            )
            await db.commit()
            return cursor.rowcount

    async def restore_hand_cancelled_outbox(self, prospect_id: str, reason: str) -> int:
        """Undo a cancel made with `reason`: those items go back for review.

        Always to pending_review, even if they were approved before: a human
        decides again. They're rescheduled from now with their original gaps,
        so a late undo never releases a whole sequence at once. Items
        cancelled for any other reason stay cancelled.
        """
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, send_at FROM outbox WHERE prospect_id = ? "
                "AND status = 'cancelled' AND error = ? ORDER BY send_at",
                (prospect_id, reason),
            ) as cursor:
                rows = [dict(r) for r in await cursor.fetchall()]
            if not rows:
                return 0
            now = _utcnow()

            def _at(value):
                try:
                    return datetime.fromisoformat(str(value))
                except (TypeError, ValueError):
                    return now
            first = _at(rows[0]["send_at"])
            for r in rows:
                send_at = now + max(timedelta(0), _at(r["send_at"]) - first)
                await db.execute(
                    "UPDATE outbox SET status = 'pending_review', error = '', send_at = ?, "
                    "updated_at = ? WHERE id = ?",
                    (send_at.isoformat(), now.isoformat(), r["id"]),
                )
            await db.commit()
            return len(rows)

    def _outbox_reviewer(self, requested: str | None = None) -> str:
        from rflow.operator_identity import (
            OperatorIdentityError,
            read_primary_operator,
        )

        try:
            configured = read_primary_operator(self.db_path)
        except OperatorIdentityError as exc:
            raise RuntimeError("primary operator configuration is invalid") from exc
        reviewer = configured or requested or "you"
        if configured and requested and requested != configured:
            raise ValueError("only the configured primary operator may review outbound email")
        return reviewer

    async def reject_outbox_item(
        self, item_id: str, *, rejected_by: str | None = None,
    ) -> int:
        """Reject an item still waiting to go out. Mail already on its way
        or sent is never relabelled. Returns rows changed (0/1)."""
        reviewer = self._outbox_reviewer(rejected_by)
        async with self._connect() as db:
            # A note that the check will try it again no longer applies.
            cursor = await db.execute(
                "UPDATE outbox SET status = 'rejected', updated_at = ?, "
                "error = CASE WHEN substr(COALESCE(error, ''), 1, ?) = ? "
                "OR substr(COALESCE(error, ''), 1, ?) = ? THEN '' ELSE error END "
                "WHERE id = ? AND status IN ('pending_review', 'approved')",
                (_utcnow().isoformat(), len(RECHECK_PREFIX), RECHECK_PREFIX,
                 len(UNKNOWN_HOLD_PREFIX), UNKNOWN_HOLD_PREFIX, item_id),
            )
            if cursor.rowcount:
                await db.execute(
                    "UPDATE inbox_reply_reviews SET operator_decision='rejected' "
                    "WHERE outbox_id=?", (item_id,),
                )
                details = {"outbox_id": item_id}
                if reviewer != "you":
                    details["reviewed_by"] = reviewer
                await db.execute(
                    "INSERT INTO actions (id, action_type, agent, details_json) "
                    "VALUES (?, 'outbox_rejected', 'operator', ?)",
                    (_new_id(), json.dumps(details)),
                )
            await db.commit()
            return cursor.rowcount

    async def approve_outbox(
        self, item_id: str | None = None, *, approved_by: str | None = None,
        expected_review: tuple[str, str, str] | None = None,
    ) -> int:
        """Approve one pending item, or ALL pending when item_id is None.

        A human's approval (dashboard or CLI): marked with the reviewer's name, so
        the autopilot review (gate.autopilot_review) doesn't hold it again,
        and any reason it was held is cleared."""
        reviewer = self._outbox_reviewer(approved_by)
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            if item_id:
                rows = await (await db.execute(
                    """SELECT id,to_email,subject,body FROM outbox
                       WHERE id = ? AND status = 'pending_review'""",
                    (item_id,),
                )).fetchall()
                if expected_review is not None:
                    rows = [row for row in rows if tuple(row[1:]) == expected_review]
            else:
                # Not the ones autopilot held for a look (possible planted
                # links or a leak): those are approved one at a time.
                rows = await (await db.execute(
                    """SELECT id,to_email,subject,body FROM outbox
                       WHERE status = 'pending_review' """
                    "AND COALESCE(error, '') NOT LIKE ?",
                    (HELD_FOR_REVIEW + "%",),
                )).fetchall()
            now = _utcnow().isoformat()
            for approved_id, to_email, subject, body in rows:
                digest = _outbox_content_hash(to_email, subject, body)
                await db.execute(
                    """UPDATE outbox SET status = 'approved', approved_by = ?, error = '',
                       approved_recipient=?, content_sha256=?, approved_content_sha256=?,
                       delivery_state='approved',
                       """
                    "updated_at = ? WHERE id = ? AND status = 'pending_review'",
                    (
                        reviewer, _norm(to_email), digest, digest, now, approved_id,
                    ),
                )
                await db.execute(
                    "UPDATE inbox_reply_reviews SET operator_decision='approved' "
                    "WHERE outbox_id=?", (approved_id,),
                )
                await db.execute(
                    "INSERT INTO actions (id, action_type, agent, details_json) "
                    "VALUES (?, 'outbox_approved', 'operator', ?)",
                    (_new_id(), json.dumps(
                        {"outbox_id": approved_id}
                        | ({"reviewed_by": reviewer} if reviewer != "you" else {})
                    )),
                )
            await db.commit()
            return len(rows)

    async def record_outbox_revision(
        self, outbox_id: str, old_subject: str, new_subject: str,
        old_body: str, new_body: str, old_to_email: str, new_to_email: str,
        reason: str, actor: str,
    ) -> str:
        """Record a revision of an outbox draft before it is overwritten.

        Returns the revision id. The revision is immutable once written.
        """
        revision_id = _new_id()
        now = _utcnow().isoformat()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                """INSERT INTO outbox_revisions
                   (id, outbox_id, old_subject, new_subject, old_body, new_body,
                    old_to_email, new_to_email, reason, actor, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    revision_id, outbox_id, old_subject, new_subject,
                    old_body, new_body, old_to_email, new_to_email,
                    reason, actor, now,
                ),
            )
            await db.execute(
                "INSERT INTO actions (id, action_type, agent, details_json) "
                "VALUES (?, 'outbox_edited', 'operator', ?)",
                (_new_id(), json.dumps({
                    "outbox_id": outbox_id,
                    "revision_id": revision_id,
                    "actor": actor,
                    "reason": reason,
                    "old_subject_sha256": hashlib.sha256(
                        old_subject.encode("utf-8")).hexdigest(),
                    "new_subject_sha256": hashlib.sha256(
                        new_subject.encode("utf-8")).hexdigest(),
                    "old_body_sha256": hashlib.sha256(
                        old_body.encode("utf-8")).hexdigest(),
                    "new_body_sha256": hashlib.sha256(
                        new_body.encode("utf-8")).hexdigest(),
                    "old_body_chars": len(old_body),
                    "new_body_chars": len(new_body),
                })),
            )
            await db.commit()
        return revision_id

    async def get_outbox_revisions(self, outbox_id: str) -> list[dict]:
        """Return all revisions for an outbox item, newest first."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT * FROM outbox_revisions
                   WHERE outbox_id = ?
                   ORDER BY created_at DESC""",
                (outbox_id,),
            ) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def clear_approval_on_edit(self, item_id: str) -> bool:
        """Clear approval fields when a draft is edited after approval.

        Approval is bound to the exact draft version: any edit invalidates it.
        Returns True if a row was updated.
        """
        now = _utcnow().isoformat()
        async with self._connect() as db:
            cursor = await db.execute(
                """UPDATE outbox SET status = 'pending_review', approved_by = '',
                   approved_recipient = '', approved_content_sha256 = '',
                   delivery_state = 'pending_review', updated_at = ?
                   WHERE id = ? AND status = 'approved'""",
                (now, item_id),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def record_test_delivery(
        self, outbox_id: str, prospect_id: str, intended_prospect_email: str,
        actual_smtp_recipient: str, test_recipient_source: str,
        idempotency_key: str, subject: str, body: str,
    ) -> str | None:
        """Record a test delivery attempt. Returns the test delivery id, or
        None if the idempotency key already exists (prevents duplicate sends)."""
        test_id = _new_id()
        now = _utcnow().isoformat()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            # Idempotency: reject if this key was already used
            existing = await (await db.execute(
                "SELECT id FROM test_deliveries WHERE idempotency_key = ?",
                (idempotency_key,),
            )).fetchone()
            if existing:
                await db.rollback()
                return None
            await db.execute(
                """INSERT INTO test_deliveries
                   (id, outbox_id, prospect_id, intended_prospect_email,
                    actual_smtp_recipient, test_recipient_source, idempotency_key,
                    subject, body, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'prepared', ?)""",
                (
                    test_id, outbox_id, prospect_id, intended_prospect_email,
                    actual_smtp_recipient, test_recipient_source, idempotency_key,
                    subject, body, now,
                ),
            )
            await db.execute(
                "INSERT INTO actions (id, action_type, agent, details_json) "
                "VALUES (?, 'test_delivery_prepared', 'operator', ?)",
                (_new_id(), json.dumps({
                    "test_delivery_id": test_id,
                    "outbox_id": outbox_id,
                    "intended_prospect_email": intended_prospect_email,
                    "actual_smtp_recipient": actual_smtp_recipient,
                })),
            )
            await db.commit()
        return test_id

    async def update_test_delivery_result(
        self, test_id: str, status: str, smtp_result: str | None = None,
    ) -> bool:
        """Update a test delivery with the send result. Returns True if updated."""
        now = _utcnow().isoformat()
        async with self._connect() as db:
            cursor = await db.execute(
                """UPDATE test_deliveries SET status = ?, smtp_result = ?,
                   sent_at = ?, updated_at = ?
                   WHERE id = ?""",
                (status, smtp_result or "", now, now, test_id),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def get_test_delivery(self, test_id: str) -> dict | None:
        """Get a test delivery record by id."""
        async with self._connect() as db:
            async with db.execute(
                "SELECT * FROM test_deliveries WHERE id = ?", (test_id,),
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    async def get_test_delivery_by_outbox(self, outbox_id: str) -> dict | None:
        """Get the most recent test delivery for an outbox item."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT * FROM test_deliveries
                   WHERE outbox_id = ?
                   ORDER BY created_at DESC LIMIT 1""",
                (outbox_id,),
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    async def return_reply_to_review(
        self, item_id: str, *, approved_by: str, reason: str,
    ) -> int:
        """Undo a reply approval that did not reach the transport."""
        now = _utcnow().isoformat()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                """UPDATE outbox SET status='pending_review', approved_by='',
                   error=?, updated_at=?
                   WHERE id=? AND kind='reply' AND status='approved' AND approved_by=?""",
                (reason[:300], now, item_id, approved_by),
            )
            if cursor.rowcount:
                await db.execute(
                    "INSERT INTO actions (id, action_type, agent, details_json) "
                    "VALUES (?, 'outbox_send_held', 'operator', ?)",
                    (_new_id(), json.dumps({
                        "outbox_id": item_id, "reviewed_by": approved_by,
                        "reason": reason[:200],
                    })),
                )
            await db.commit()
            return cursor.rowcount

    async def note_sends_held(self, reason: str):
        """The heartbeat held sending this cycle. Keeps when it started."""
        now = _utcnow().isoformat()
        # A hold that went stale (rFlow stopped) doesn't date a new one.
        since = ((await self.current_sends_held()) or {}).get("since") or now
        await self.set_setting(SENDS_HELD_KEY, json.dumps(
            {"since": since, "last_seen": now, "reason": str(reason)[:500]}))

    async def clear_sends_held(self):
        if await self.get_setting(SENDS_HELD_KEY):
            await self.delete_setting(SENDS_HELD_KEY)

    async def current_sends_held(self, max_age_hours: float = 12) -> dict | None:
        """The hold, unless rFlow hasn't seen it for ``max_age_hours`` (it
        stopped, or the hold lifted without a cycle saying so)."""
        try:
            hold = json.loads(await self.get_setting(SENDS_HELD_KEY) or "null")
            seen = datetime.fromisoformat(hold["last_seen"])
        except (json.JSONDecodeError, TypeError, KeyError, ValueError):
            return None
        if _utcnow() - seen > timedelta(hours=max_age_hours):
            return None
        return hold

    async def requeue_autopilot_approved(self) -> int:
        """Autopilot was turned off: everything it approved that hasn't gone
        out waits for you instead, and so does what was approved before
        rFlow recorded who approved ('earlier'; it can't tell). Yours stays
        approved. Returns how many."""
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE outbox SET status = 'pending_review', approved_by = '', "
                "error = ?, updated_at = ? WHERE status = 'approved' "
                "AND approved_by IN ('autopilot', 'earlier')",
                (AUTOPILOT_OFF_REASON, _utcnow().isoformat()),
            )
            await db.commit()
            return cursor.rowcount

    async def count_held_for_review(self) -> int:
        """Emails autopilot sent back for a human, still waiting."""
        async with self._connect() as db:
            async with db.execute(
                "SELECT COUNT(*) FROM outbox WHERE status = 'pending_review' AND error LIKE ?",
                (HELD_FOR_REVIEW + "%",),
            ) as cursor:
                return (await cursor.fetchone())[0]

    async def cancel_pending_outbox_for_prospect(
        self, prospect_id: str, reason: str = "stop_on_reply"
    ) -> int:
        """Stop-on-reply: cancel everything queued for a prospect who replied."""
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE outbox SET status = 'cancelled', error = ?, updated_at = ? "
                "WHERE prospect_id = ? AND status IN ('pending_review', 'approved')",
                (reason, _utcnow().isoformat(), prospect_id),
            )
            await db.commit()
            return cursor.rowcount

    async def cancel_replied_followup_drafts(self, draft_ids: list[str]) -> int:
        """Cancel published ledger drafts that have not yet been claimed."""
        if not draft_ids:
            return 0
        cancelled = 0
        async with self._connect() as db:
            for draft_id in draft_ids:
                cursor = await db.execute(
                    """UPDATE outbox SET status='cancelled', error='stop_on_reply',
                       updated_at=? WHERE id=? AND environment=? AND kind='followup'
                       AND status IN ('pending_review', 'approved')""",
                    (_utcnow().isoformat(), draft_id, self.environment),
                )
                cancelled += cursor.rowcount
            await db.commit()
        return cancelled

    async def orphaned_followup_drafts(self) -> list[dict]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                """SELECT o.id,o.prospect_id,o.to_email FROM outbox o
                   WHERE o.kind='followup' AND o.status='pending_review' AND o.environment=?
                     AND NOT EXISTS (SELECT 1 FROM prospects p WHERE p.id=o.prospect_id
                                     AND p.environment=o.environment)""",
                (self.environment,),
            )).fetchall()
            return [dict(row) for row in rows]

    async def link_orphaned_followup_draft(
        self, draft_id: str, old_id: str, prospect_id: str, email: str,
    ) -> bool:
        async with self._connect() as db:
            cursor = await db.execute(
                """UPDATE outbox SET prospect_id=?, updated_at=?
                   WHERE id=? AND prospect_id=? AND to_email=? AND environment=?
                     AND kind='followup' AND status='pending_review'
                     AND NOT EXISTS (SELECT 1 FROM prospects p
                       WHERE p.id=outbox.prospect_id AND p.environment=outbox.environment)
                     AND EXISTS (SELECT 1 FROM prospects p WHERE p.id=?
                       AND p.email=outbox.to_email AND p.environment=outbox.environment)""",
                (prospect_id, _utcnow().isoformat(), draft_id, old_id, _norm(email),
                 self.environment, prospect_id),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def stop_company(self, prospect_id: str) -> int:
        """Someone replied: mark their company as answered and cancel the
        sequence emails queued for everyone else there. Replies rFlow owes
        a colleague who wrote in themselves are not touched."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT first_name, last_name, email FROM prospects "
                "WHERE id = ? AND environment = ?",
                (prospect_id, self.environment),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return 0
            who = " ".join(x for x in (row["first_name"], row["last_name"]) if x) or row["email"]
            await db.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET "
                "value=excluded.value, updated_at=excluded.updated_at",
                (COMPANY_STOP_KEY + prospect_id, who, _utcnow().isoformat()),
            )
            cursor = await db.execute(
                "UPDATE outbox SET status = 'cancelled', error = ?, updated_at = ? "
                "WHERE kind = 'sequence' AND status IN ('pending_review', 'approved') "
                "AND environment = ? "
                "AND prospect_id IN (SELECT c.id FROM prospects c, prospects p "
                f"WHERE p.id = ? AND p.environment = ? AND c.environment = ? "
                f"AND {_colleagues('p', 'c')})",
                (
                    f"{COLLEAGUE_REPLIED} ({who})", _utcnow().isoformat(),
                    self.environment, prospect_id, self.environment, self.environment,
                ),
            )
            await db.commit()
            return cursor.rowcount

    # ── Suppressions: addresses and domains never emailed ──

    SUPPRESSION_KINDS = ("address", "domain")
    SUPPRESSION_REASONS = ("opted_out", "bounced", "complaint", "manual", "imported")

    @staticmethod
    def suppression_key(kind: str, value: str) -> str:
        """The stored value: a lower-cased address, or a bare lower-cased domain."""
        value = _norm(value)
        if kind == "domain":
            # "https://www.Example.org/contact", "pat@example.org" and "example.org." all mean example.org.
            value = value.split("@")[-1]
            for prefix in ("https://", "http://"):
                value = value.removeprefix(prefix)
            value = value.split("/")[0].split("?")[0].split("#")[0].split(":")[0]
            value = value.removeprefix("www.").strip(".")
            if "." not in value or " " in value:
                return ""
        return value

    async def add_suppression(self, kind: str, value: str, reason: str = "manual",
                              source: str = "") -> bool:
        """Suppress an address or a domain. True if it is new; adding twice is harmless."""
        if kind not in self.SUPPRESSION_KINDS:
            raise ValueError("kind must be address or domain")
        if reason not in self.SUPPRESSION_REASONS:
            reason = "manual"
        key = self.suppression_key(kind, value)
        if not key or (kind == "address" and "@" not in key):
            raise ValueError("not an address or domain")  # also a domain that normalises to nothing
        async with self._connect() as db:
            cursor = await db.execute(
                "INSERT OR IGNORE INTO suppressions (id, kind, value, reason, source) VALUES (?, ?, ?, ?, ?)",
                (uuid.uuid4().hex, kind, key, reason, source[:200]))
            await db.commit()
            return cursor.rowcount > 0

    async def suppressed_among(self, emails) -> dict[str, str]:
        """{email: reason} for each address that is suppressed, itself or by its domain. One query."""
        wanted = {_norm(e) for e in emails if _norm(e)}
        if not wanted:
            return {}

        def parents(domain: str) -> list[str]:
            """mail.sales.example.org -> itself, sales.example.org, example.org: a suppressed
            domain covers its subdomains."""
            labels = domain.split(".")
            return [".".join(labels[i:]) for i in range(len(labels) - 1)]
        domains = {d for e in wanted for d in parents(e.split("@")[-1])}
        keys = [("address", e) for e in wanted] + [("domain", d) for d in domains]
        found: dict[tuple[str, str], str] = {}
        async with self._connect() as db:
            for start in range(0, len(keys), 500):
                chunk = keys[start:start + 500]
                where = " OR ".join("(kind = ? AND value = ?)" for _ in chunk)
                params = [x for pair in chunk for x in pair]
                async with db.execute(f"SELECT kind, value, reason FROM suppressions WHERE {where}",
                                      params) as cursor:
                    for kind, value, reason in await cursor.fetchall():
                        found[(kind, value)] = reason
        out = {}
        for e in wanted:
            reason = found.get(("address", e)) or next(
                (found[("domain", d)] for d in parents(e.split("@")[-1]) if ("domain", d) in found), None)
            if reason:
                out[e] = reason
        return out

    async def is_suppressed(self, email: str) -> str | None:
        """The reason an address won't be emailed (itself or its domain), or None."""
        return (await self.suppressed_among([email])).get(_norm(email))

    async def list_suppressions(self, limit: int = 200, offset: int = 0) -> list[dict]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, kind, value, reason, source, created_at FROM suppressions"
                " ORDER BY created_at DESC, id LIMIT ? OFFSET ?", (int(limit), int(offset))) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def remove_suppression(self, suppression_id: str) -> bool:
        raise PermissionError(
            "Suppressions are permanent; record a new explicit review instead of removing one."
        )

    # ── ContactSuppression model (v56) ──

    CONTACT_SUPPRESSION_STATES = frozenset({
        "ACTIVE", "REPLIED", "UNSUBSCRIBED", "BOUNCED",
        "MANUALLY_SUPPRESSED", "COMPLETED", "UNCERTAIN",
    })
    IRREVERSIBLE_STATES = frozenset({"REPLIED", "UNSUBSCRIBED", "BOUNCED"})

    # States that stop every automated follow-up (fail-safe).
    FOLLOWUP_SUPPRESSING_STATES = frozenset({
        "REPLIED", "UNSUBSCRIBED", "BOUNCED", "MANUALLY_SUPPRESSED", "UNCERTAIN",
    })
    _STATE_REPLY_STATUS = {
        "REPLIED": "genuine", "UNSUBSCRIBED": "unsubscribed",
        "BOUNCED": "bounced", "UNCERTAIN": "uncertain",
    }

    async def get_contact_suppression(self, email: str) -> dict | None:
        """Return the ContactSuppression row for a normalized email, or None."""
        norm = _norm(email)
        if not norm:
            return None
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT * FROM contact_suppressions WHERE normalized_email = ?""",
                (norm,),
            ) as cursor:
                row = await cursor.fetchone()
        return dict(row) if row else None

    async def set_contact_suppression(
        self,
        email: str,
        state: str,
        reason: str = "",
        source: str = "",
        message_id: str = "",
        thread_ref: str = "",
        conversation_id: str = "",
    ) -> bool:
        """Upsert a ContactSuppression row. REPLIED is irreversible once set."""
        if state not in self.CONTACT_SUPPRESSION_STATES:
            raise ValueError(f"invalid state: {state}")
        norm = _norm(email)
        if not norm:
            raise ValueError("not an email address")
        existing = await self.get_contact_suppression(norm)
        if existing and existing["state"] == "REPLIED" and state != "REPLIED":
            # REPLIED is irreversible: never downgrade
            return False
        # Communication-state derivation (v60): suppressing states set the
        # follow-up flag permanently; an explicit ACTIVE (operator review)
        # clears it unless the contact already genuinely replied.
        suppressing = state in self.FOLLOWUP_SUPPRESSING_STATES or state == "COMPLETED"
        already_flagged = bool(existing and existing.get("followup_suppressed"))
        new_flag = 1 if (suppressing or (already_flagged and state != "ACTIVE")) else 0
        reply_status = self._STATE_REPLY_STATUS.get(state, "")
        if not reply_status and state != "ACTIVE" and existing:
            reply_status = existing.get("reply_status") or ""
        if state == "REPLIED":
            first_reply = (existing or {}).get("first_reply_received_at") or ""
        else:
            first_reply = (existing or {}).get("first_reply_received_at") or ""
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            if existing:
                await db.execute(
                    """UPDATE contact_suppressions
                       SET state=?, reason=?, source=?, message_id=?, thread_ref=?,
                           conversation_id=?, followup_suppressed=?, reply_status=?,
                           first_reply_received_at=CASE WHEN ? IN ('REPLIED','UNCERTAIN')
                               THEN COALESCE(NULLIF(first_reply_received_at, ''), CURRENT_TIMESTAMP)
                               ELSE first_reply_received_at END,
                           last_reply_received_at=CASE WHEN ?='REPLIED' THEN CURRENT_TIMESTAMP
                                                       ELSE last_reply_received_at END,
                           updated_at=CURRENT_TIMESTAMP
                       WHERE normalized_email=?""",
                    (state, reason, source, message_id, thread_ref, conversation_id,
                     new_flag, reply_status, state, state, norm),
                )
            else:
                await db.execute(
                    """INSERT INTO contact_suppressions
                       (id, normalized_email, state, reason, source, message_id,
                        thread_ref, conversation_id, environment, followup_suppressed,
                        reply_status, first_reply_received_at, last_reply_received_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                               CASE WHEN ?='REPLIED' THEN CURRENT_TIMESTAMP ELSE '' END,
                               CASE WHEN ?='REPLIED' THEN CURRENT_TIMESTAMP ELSE '' END)""",
                    (uuid.uuid4().hex, norm, state, reason, source, message_id,
                     thread_ref, conversation_id, self.environment, new_flag,
                     reply_status, state, state),
                )
            await db.commit()
            return True

    async def record_contact_reply(
        self,
        email: str,
        message_id: str = "",
        thread_ref: str = "",
        conversation_id: str = "",
        *,
        contact_id: str = "",
        received_at: str = "",
    ) -> bool:
        """Record that a contact replied. Sets state to REPLIED (irreversible).

        Cancels all pending/claimed/generated follow-ups for the contact and
        sets the durable followup_suppressed flag (v60), so the stop-on-reply
        guarantee survives any later state handling. Returns True if the reply
        was newly recorded, False if already REPLIED (last-reply timestamp is
        still refreshed).
        """
        norm = _norm(email)
        if not norm:
            return False
        existing = await self.get_contact_suppression(norm)
        if existing and existing["state"] == "REPLIED":
            # Already replied: idempotent; refresh last-reply evidence only.
            async with self._connect() as db:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute(
                    """UPDATE contact_suppressions
                       SET followup_suppressed=1, reply_status='genuine',
                           last_reply_received_at=COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP),
                           updated_at=CURRENT_TIMESTAMP
                       WHERE normalized_email=?""",
                    (received_at, norm),
                )
                await db.commit()
            return False
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            if existing:
                await db.execute(
                    """UPDATE contact_suppressions
                       SET state='REPLIED', message_id=?, thread_ref=?,
                           conversation_id=?, followup_suppressed=1,
                           reply_status='genuine',
                           contact_id=CASE WHEN ? != '' THEN ? ELSE contact_id END,
                           first_reply_received_at=COALESCE(NULLIF(first_reply_received_at, ''), NULLIF(?, ''), CURRENT_TIMESTAMP),
                           last_reply_received_at=COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP),
                           updated_at=CURRENT_TIMESTAMP
                       WHERE normalized_email=? AND state<>'REPLIED'""",
                    (message_id, thread_ref, conversation_id, contact_id, contact_id,
                     received_at, received_at, norm),
                )
            else:
                await db.execute(
                    """INSERT INTO contact_suppressions
                       (id, normalized_email, state, reason, source, message_id,
                        thread_ref, conversation_id, environment, contact_id,
                        followup_suppressed, reply_status,
                        first_reply_received_at, last_reply_received_at)
                       VALUES (?, ?, 'REPLIED', 'reply_received', 'imap_listener',
                               ?, ?, ?, ?, ?, 1, 'genuine',
                               COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP),
                               COALESCE(NULLIF(?, ''), CURRENT_TIMESTAMP))""",
                    (uuid.uuid4().hex, norm, message_id, thread_ref,
                     conversation_id, self.environment, contact_id,
                     received_at, received_at),
                )
            # Cancel all non-terminal follow-ups for this contact
            await self._cancel_pending_followups_locked(db, norm)
            await db.commit()
            return True

    @staticmethod
    async def _cancel_pending_followups_locked(db, norm: str) -> None:
        """Cancel non-terminal ledger follow-ups. Caller holds BEGIN IMMEDIATE."""
        try:
            await db.execute(
                """UPDATE outreach_followups
                   SET status='cancelled', cancelled_at=CURRENT_TIMESTAMP,
                       cancelled_reason='reply_received', claimed_at=NULL,
                       claimed_by='', claim_expires_at=NULL
                   WHERE contact_id IN (SELECT c.id FROM outreach_contacts c
                                        WHERE c.normalized_email = ?)
                     AND status IN ('scheduled', 'claimed', 'generated')""",
                (norm,),
            )
        except Exception:
            # outreach_followups is a ledger-owned table; it may not exist in
            # minimal databases. The send gate still blocks via suppression.
            pass

    async def is_contact_replied(self, email: str) -> bool:
        """True if the contact's suppression state is REPLIED."""
        row = await self.get_contact_suppression(email)
        return bool(row and row["state"] == "REPLIED")

    async def is_contact_suppressed(self, email: str) -> bool:
        """True if the contact is in any non-ACTIVE suppression state.

        Also honours the generic address/domain suppression table (the
        handler's bounce/opt-out path writes there): a hard-bounced
        address suppressed only there must still be blocked at the
        gateway. Fails closed if suppression state cannot be read.
        """
        row = await self.get_contact_suppression(email)
        if row and row.get("state") != "ACTIVE":
            return True
        try:
            return bool(await self.suppressed_among([email]))
        except Exception:
            return True

    async def suppress_contact(
        self,
        email: str,
        state: str,
        reason: str = "",
        source: str = "",
        message_id: str = "",
        thread_ref: str = "",
        conversation_id: str = "",
    ) -> bool:
        """Set a non-REPLIED suppression state. Cannot override REPLIED."""
        if state in self.IRREVERSIBLE_STATES and state != "REPLIED":
            # UNSUBSCRIBED, BOUNCED are also effectively irreversible
            pass
        return await self.set_contact_suppression(
            email, state, reason, source, message_id, thread_ref, conversation_id,
        )

    async def record_outbound_sent(
        self,
        email: str,
        *,
        contact_id: str = "",
        sent_at: str = "",
        kind: str = "",
        step: int = 1,
        thread_ref: str = "",
        conversation_id: str = "",
        message_id: str = "",
    ) -> bool:
        """Record a successful outbound send in the comm-state (v60).

        Upserts an ACTIVE row when none exists (never downgrades REPLIED or
        any suppressing state), stamps first_outreach_sent_at once and
        last_outbound_sent_at on every send.
        """
        norm = _norm(email)
        if not norm:
            return False
        stamp = sent_at or _utcnow().isoformat()
        existing = await self.get_contact_suppression(norm)
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            if existing:
                await db.execute(
                    """UPDATE contact_suppressions
                       SET contact_id=CASE WHEN ? != '' THEN ? ELSE contact_id END,
                           first_outreach_sent_at=CASE
                               WHEN first_outreach_sent_at IS NULL OR first_outreach_sent_at = ''
                               THEN ? ELSE first_outreach_sent_at END,
                           last_outbound_sent_at=?,
                           thread_ref=CASE WHEN ? != '' THEN ? ELSE thread_ref END,
                           conversation_id=CASE WHEN ? != '' THEN ? ELSE conversation_id END,
                           message_id=CASE WHEN ? != '' THEN ? ELSE message_id END,
                           updated_at=CURRENT_TIMESTAMP
                       WHERE normalized_email=?""",
                    (contact_id, contact_id, stamp, stamp,
                     thread_ref, thread_ref, conversation_id, conversation_id,
                     message_id, message_id, norm),
                )
            else:
                await db.execute(
                    """INSERT INTO contact_suppressions
                       (id, normalized_email, state, reason, source, message_id,
                        thread_ref, conversation_id, environment, contact_id,
                        first_outreach_sent_at, last_outbound_sent_at)
                       VALUES (?, ?, 'ACTIVE', '', ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (uuid.uuid4().hex, norm, kind or "outbound_sent", message_id,
                     thread_ref, conversation_id, self.environment, contact_id,
                     stamp, stamp),
                )
            await db.commit()
            return True

    # Classification aliases accepted by record_reply_event.
    _REPLY_EVENT_KINDS = {
        "genuine": "genuine", "reply": "genuine", "human_reply": "genuine",
        "human": "genuine",
        "auto_reply": "auto_reply", "autoreply": "auto_reply", "auto": "auto_reply",
        "automated": "auto_reply", "ooo": "auto_reply",
        "out_of_office": "auto_reply", "out-of-office": "auto_reply",
        "bounce": "bounce", "bounced": "bounce", "hard_bounce": "bounce",
        "soft_bounce": "bounce",
        "unsubscribe": "unsubscribe", "opt_out": "unsubscribe",
        "opted_out": "unsubscribe", "opt-out": "unsubscribe",
        "uncertain": "uncertain", "unknown": "uncertain", "ambiguous": "uncertain",
    }

    async def record_reply_event(
        self,
        email: str,
        classification: str = "",
        *,
        kind: str = "",
        message_id: str = "",
        thread_ref: str = "",
        conversation_id: str = "",
        contact_id: str = "",
        received_at: str = "",
        source: str = "",
    ) -> bool:
        """Record an inbound event's effect on follow-up eligibility (v60).

        genuine      -> REPLIED (irreversible) + followup_suppressed, cancels
                        pending follow-ups.
        auto_reply   -> recorded as reply_status only; contact stays ACTIVE
                        and follow-ups are NOT suppressed (OOO/auto-reply).
        bounce       -> BOUNCED + followup_suppressed, cancels follow-ups.
        unsubscribe  -> UNSUBSCRIBED + followup_suppressed, cancels follow-ups.
        uncertain    -> UNCERTAIN + followup_suppressed (fail-safe until an
                        operator reviews), cancels follow-ups.
        REPLIED is never downgraded by any classification.
        """
        norm = _norm(email)
        if not norm:
            return False
        raw = (classification or kind or "").strip().lower()
        effective = self._REPLY_EVENT_KINDS.get(raw, "")
        if not effective:
            # Unknown inbound classification: fail safe, suppress follow-ups.
            effective = "uncertain"
        if effective == "genuine":
            return await self.record_contact_reply(
                norm, message_id=message_id, thread_ref=thread_ref,
                conversation_id=conversation_id, contact_id=contact_id,
                received_at=received_at)
        existing = await self.get_contact_suppression(norm)
        already_replied = bool(existing and existing["state"] == "REPLIED")
        stamp = received_at or _utcnow().isoformat()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            if effective == "auto_reply":
                if existing:
                    if not already_replied:
                        await db.execute(
                            """UPDATE contact_suppressions
                               SET reply_status='auto_reply',
                                   contact_id=CASE WHEN ? != '' THEN ? ELSE contact_id END,
                                   updated_at=CURRENT_TIMESTAMP
                               WHERE normalized_email=?""",
                            (contact_id, contact_id, norm))
                else:
                    await db.execute(
                        """INSERT INTO contact_suppressions
                           (id, normalized_email, state, reason, source, message_id,
                            thread_ref, conversation_id, environment, contact_id,
                            reply_status)
                           VALUES (?, ?, 'ACTIVE', '', ?, ?, ?, ?, ?, ?, 'auto_reply')""",
                        (uuid.uuid4().hex, norm, source or "auto_reply", message_id,
                         thread_ref, conversation_id, self.environment, contact_id))
                await db.commit()
                return True
            state_map = {
                "bounce": ("BOUNCED", "bounced", "hard_bounce"),
                "unsubscribe": ("UNSUBSCRIBED", "unsubscribed", "opt_out"),
                "uncertain": ("UNCERTAIN", "uncertain", "uncertain_inbound"),
            }
            new_state, reply_status, reason = state_map[effective]
            if already_replied:
                new_state = "REPLIED"
                reply_status = "genuine"
            if existing:
                await db.execute(
                    """UPDATE contact_suppressions
                       SET state=?, reason=?, source=COALESCE(NULLIF(?, ''), source),
                           message_id=CASE WHEN ? != '' THEN ? ELSE message_id END,
                           thread_ref=CASE WHEN ? != '' THEN ? ELSE thread_ref END,
                           conversation_id=CASE WHEN ? != '' THEN ? ELSE conversation_id END,
                           contact_id=CASE WHEN ? != '' THEN ? ELSE contact_id END,
                           followup_suppressed=1, reply_status=?,
                           first_reply_received_at=COALESCE(NULLIF(first_reply_received_at, ''), ?),
                           last_reply_received_at=?,
                           updated_at=CURRENT_TIMESTAMP
                       WHERE normalized_email=?""",
                    (new_state, reason, source, message_id, message_id,
                     thread_ref, thread_ref, conversation_id, conversation_id,
                     contact_id, contact_id, reply_status, stamp, stamp, norm),
                )
            else:
                await db.execute(
                    """INSERT INTO contact_suppressions
                       (id, normalized_email, state, reason, source, message_id,
                        thread_ref, conversation_id, environment, contact_id,
                        followup_suppressed, reply_status,
                        first_reply_received_at, last_reply_received_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)""",
                    (uuid.uuid4().hex, norm, new_state, reason,
                     source or "inbound", message_id, thread_ref, conversation_id,
                     self.environment, contact_id, reply_status, stamp, stamp),
                )
            await self._cancel_pending_followups_locked(db, norm)
            await db.commit()
            return True

    async def is_followup_suppressed(self, email: str) -> bool:
        """True when no automated follow-up may be sent to this contact.

        Covers the durable v60 flag plus every non-ACTIVE suppression state
        (REPLIED/UNSUBSCRIBED/BOUNCED/MANUALLY_SUPPRESSED/UNCERTAIN/COMPLETED).
        """
        row = await self.get_contact_suppression(email)
        if not row:
            return False
        if row.get("followup_suppressed"):
            return True
        return row.get("state") != "ACTIVE"

    async def get_followup_schedule(self, email: str) -> dict | None:
        """Latest pending follow-up schedule for an email (v62), or None."""
        norm = _norm(email)
        if not norm:
            return None
        try:
            async with self._connect() as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    """SELECT * FROM followup_schedules
                       WHERE normalized_email=? AND environment=?
                         AND followup_status IN ('pending','scheduled','eligible','deferred')
                       ORDER BY COALESCE(NULLIF(calculated_followup_eligible_at,''), created_at) DESC
                       LIMIT 1""",
                    (norm, self.environment),
                ) as cursor:
                    row = await cursor.fetchone()
            return dict(row) if row else None
        except Exception:
            return None

    # ── Conversation-level locks (v57) ──

    async def acquire_conversation_lock(
        self,
        conversation_id: str,
        sender_email: str = "",
        ttl_seconds: int = 300,
    ) -> str | None:
        """Acquire an advisory lock for (conversation_id, sender_email).

        Returns a lock_token on success, or None if already locked by another
        worker and the lock hasn't expired.
        """
        norm_email = _norm(sender_email) or ""
        token = uuid.uuid4().hex
        expires_at = (datetime.now(UTC) + timedelta(seconds=ttl_seconds)).isoformat()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            # Try to insert; if the row exists and hasn't expired, fail
            async with db.execute(
                """SELECT lock_token, expires_at FROM conversation_locks
                   WHERE conversation_id = ? AND sender_email = ?""",
                (conversation_id, norm_email),
            ) as cursor:
                row = await cursor.fetchone()
            if row:
                token_db, expires_db = row[0], row[1]
                try:
                    expires_dt = datetime.fromisoformat(expires_db)
                except ValueError:
                    expires_dt = datetime.min.replace(tzinfo=UTC)
                if expires_dt > datetime.now(UTC):
                    await db.rollback()
                    return None  # locked by another worker
                # Lock expired: steal it
            await db.execute(
                """INSERT INTO conversation_locks
                   (id, conversation_id, sender_email, lock_token, expires_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(conversation_id, sender_email) DO UPDATE SET
                     lock_token=excluded.lock_token,
                     acquired_at=CURRENT_TIMESTAMP,
                     expires_at=excluded.expires_at""",
                (uuid.uuid4().hex, conversation_id, norm_email, token, expires_at,
                 self.environment),
            )
            await db.commit()
            return token

    async def release_conversation_lock(
        self,
        conversation_id: str,
        sender_email: str = "",
        lock_token: str = "",
    ) -> bool:
        """Release a conversation lock only if the token matches."""
        norm_email = _norm(sender_email) or ""
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                """DELETE FROM conversation_locks
                   WHERE conversation_id = ? AND sender_email = ? AND lock_token = ?""",
                (conversation_id, norm_email, lock_token),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def is_conversation_locked(self, conversation_id: str, sender_email: str = "") -> bool:
        """True if a non-expired lock exists for (conversation_id, sender_email)."""
        norm_email = _norm(sender_email) or ""
        async with self._connect() as db, db.execute(
            """SELECT 1 FROM conversation_locks
               WHERE conversation_id = ? AND sender_email = ?
                 AND expires_at > ?""",
            (conversation_id, norm_email, datetime.now(UTC).isoformat()),
        ) as cursor:
            return (await cursor.fetchone()) is not None


    async def colleague_who_replied(self, prospect_id: str) -> str | None:
        """The name of someone at this prospect's company who has replied,
        or None. A cold email to them is no longer cold: the company answered."""
        async with self._connect() as db, db.execute(
            "SELECT s.value FROM prospects p, prospects c, settings s "
            f"WHERE p.id = ? AND p.environment = ? AND c.environment = ? "
            f"AND s.key = '{COMPANY_STOP_KEY}' || c.id "
            f"AND {_colleagues('p', 'c')} LIMIT 1",
            (prospect_id, self.environment, self.environment),
        ) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else None

    async def count_outbox_sent(self) -> int:
        async with self._connect() as db, db.execute(
            "SELECT COUNT(*) FROM outbox WHERE status = 'sent' AND environment = ?",
            (self.environment,)
        ) as cursor:
            return (await cursor.fetchone())[0]

    async def recent_delivery_feedback(self, window_days: int = 30) -> dict:
        """Return observed sends and inbound feedback for a bounded UTC window.

        Bounce cohort rule (2026-12-12): the denominator is sends whose
        ``sent_at`` is inside the window. A bounce whose action records
        ``original_message_id`` matching a sent outbox row is anchored to
        that send's timestamp — it counts only while the original send
        is in the window, so numerator and denominator describe the same
        cohort and the rate decays monotonically as sends age out.
        (Previously both sides used unrelated clocks — action
        ``created_at`` vs send ``sent_at`` — which made the rate climb
        absurdly, e.g. 26%, as the denominator emptied faster than
        recently-processed DSNs.) Bounces without a resolvable original
        (legacy rows, sends stored with empty message_id) fall back to
        action-time counting, conservatively. Legacy rows carrying a
        recipient email in ``details.prospect`` anchor to the latest
        send to that recipient at/before the action. The 5% threshold and all
        pause/fail-closed behaviour are unchanged.
        """
        if isinstance(window_days, bool) or not isinstance(window_days, int) or not 1 <= window_days <= 365:
            raise ValueError("window_days must be between 1 and 365")
        since = (_utcnow() - timedelta(days=window_days)).isoformat()
        async with self._connect() as db:
            sent_row = await (await db.execute(
                "SELECT COUNT(*) FROM outbox WHERE status='sent' AND sent_at>=? AND environment=?",
                (since, self.environment),
            )).fetchone()
            # Numerator scoped to the same environment as the denominator
            # (v63). Pre-v63 databases without the column fall back to
            # unscoped counting rather than failing the guard.
            action_cols = {r[1] for r in await (await db.execute(
                "PRAGMA table_info(actions)")).fetchall()}
            if "environment" in action_cols:
                events_sql = (
                    "SELECT action_type,details_json,created_at FROM actions "
                    "WHERE created_at>=? AND environment=? "
                    "AND action_type IN ('bounce','email_complaint')"
                )
                events_params = (since, self.environment)
            else:
                events_sql = (
                    "SELECT action_type,details_json,created_at FROM actions "
                    "WHERE created_at>=? "
                    "AND action_type IN ('bounce','email_complaint')"
                )
                events_params = (since,)
            async with db.execute(events_sql, events_params) as cursor:
                events = await cursor.fetchall()
            # Send-time map for cohort anchoring: original_message_id ->
            # sent_at of the matched sent outbox row (same environment).
            send_times: dict[str, str] = {}
            original_ids: list[str] = []
            legacy_prospects: set[str] = set()
            for _atype, _raw, _created in events:
                if _atype == "email_complaint":
                    continue
                try:
                    _details = (_raw if isinstance(_raw, dict)
                                else json.loads(_raw or "{}"))
                except (TypeError, json.JSONDecodeError):
                    continue
                _oid = str(_details.get("original_message_id") or "")
                if _oid:
                    original_ids.append(_oid)
                else:
                    _prospect = str(_details.get("prospect") or "").strip().lower()
                    if "@" in _prospect:
                        legacy_prospects.add(_prospect)
            if original_ids:
                variants = set()
                for _oid in original_ids:
                    variants.add(_oid)
                    variants.add(_oid.strip().strip("<>"))
                placeholders = ",".join("?" * len(variants))
                rows = await (await db.execute(
                    "SELECT message_id, sent_at FROM outbox "
                    f"WHERE status='sent' AND environment=? "
                    f"AND message_id IN ({placeholders})",
                    (self.environment, *sorted(variants)))).fetchall()
                for _mid, _sat in rows:
                    if _mid and _sat:
                        send_times[str(_mid)] = str(_sat)
                        send_times[str(_mid).strip().strip("<>")] = str(_sat)
            # Legacy attribution: actions without original_message_id but
            # with a recipient email in details.prospect anchor to the
            # latest send to that recipient at/before the action time.
            legacy_send_times: dict[str, list[str]] = {}
            if legacy_prospects:
                _ph = ",".join("?" * len(legacy_prospects))
                rows = await (await db.execute(
                    "SELECT lower(to_email), sent_at FROM outbox "
                    f"WHERE status='sent' AND environment=? "
                    f"AND lower(to_email) IN ({_ph}) AND sent_at != ''",
                    (self.environment, *sorted(legacy_prospects)))).fetchall()
                for _to, _sat in rows:
                    if _to and _sat:
                        legacy_send_times.setdefault(
                            str(_to).strip().lower(), []).append(str(_sat))
        since_dt = (_utcnow() - timedelta(days=window_days)).replace(tzinfo=UTC)

        def _parse_ts(raw) -> datetime | None:
            try:
                parsed = datetime.fromisoformat(
                    str(raw).strip().replace("Z", "+00:00"))
            except (TypeError, ValueError):
                return None
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)

        bounce_types = {"hard": 0, "soft": 0, "unknown": 0}
        complaints = 0
        seen_originals: set[str] = set()
        for action_type, raw, created_at in events:
            try:
                details = raw if isinstance(raw, dict) else json.loads(raw or "{}")
            except (TypeError, json.JSONDecodeError):
                details = {}
            if action_type == "email_complaint":
                complaints += 1
            else:
                # One original message = at most one counted bounce, even
                # if the provider DSN is re-polled or a delay+final pair
                # was recorded. Legacy rows without original_message_id
                # keep counting individually (conservative).
                original_id = str(details.get("original_message_id") or "")
                if original_id:
                    if original_id in seen_originals:
                        continue
                    seen_originals.add(original_id)
                    # Cohort anchoring (see docstring): if the original
                    # send is resolved and has aged out of the window,
                    # this bounce leaves the numerator with its send.
                    sent_at_raw = (send_times.get(original_id)
                                   or send_times.get(
                                       original_id.strip().strip("<>")))
                    if sent_at_raw:
                        parsed_send = _parse_ts(sent_at_raw)
                        if parsed_send is not None and parsed_send < since_dt:
                            continue
                else:
                    # Legacy recipient attribution (see send_times note):
                    # anchor to the latest send to details.prospect at or
                    # before this action; unattributable rows fall back
                    # to action-time counting above (already in window).
                    prospect_key = str(
                        details.get("prospect") or "").strip().lower()
                    candidates = (legacy_send_times.get(prospect_key)
                                  if "@" in prospect_key else None)
                    if candidates:
                        action_dt = _parse_ts(created_at)
                        parsed_candidates = [
                            p for p in (_parse_ts(c) for c in candidates)
                            if p is not None
                            and (action_dt is None or p <= action_dt)]
                        if parsed_candidates and max(parsed_candidates) < since_dt:
                            continue
                bounce_type = details.get("bounce_class")
                bounce_types[bounce_type if bounce_type in ("hard", "soft") else "unknown"] += 1
        sent = int(sent_row[0] or 0)
        bounces = sum(bounce_types.values())
        return {
            "window_days": window_days,
            "sent": sent,
            "hard_bounces": bounce_types["hard"],
            "soft_bounces": bounce_types["soft"],
            "unknown_bounces": bounce_types["unknown"],
            "bounces": bounces,
            "complaints": complaints if complaints else None,
            "complaint_events_observed": complaints,
            "bounce_rate": bounces / sent if sent else None,
            "complaint_rate": None,
            "provider_complaint_feedback_available": False,
        }

    async def operational_usage(self, window_days: int = 30) -> dict:
        """Aggregate measurable research, AI, inbox, and outbox activity."""
        if isinstance(window_days, bool) or not isinstance(window_days, int) or not 1 <= window_days <= 365:
            raise ValueError("window_days must be between 1 and 365")
        since = (_utcnow() - timedelta(days=window_days)).date().isoformat()
        async with self._connect() as db:
            async with db.execute(
                """SELECT stage,status,COUNT(*),COALESCE(SUM(records),0),
                          COALESCE(SUM(cost_usd),0)
                   FROM runs WHERE started_at>=? GROUP BY stage,status""",
                (since,),
            ) as cursor:
                run_rows = await cursor.fetchall()
            async with db.execute(
                "SELECT stage,params_json FROM runs WHERE started_at>=?",
                (since,),
            ) as cursor:
                run_details = await cursor.fetchall()
            async with db.execute(
                """SELECT status,COUNT(*) FROM profile_attempts
                   WHERE started_at>=? GROUP BY status""",
                (since,),
            ) as cursor:
                profile_rows = await cursor.fetchall()
            async with db.execute(
                """SELECT kind,status,COUNT(*) FROM outbox
                   WHERE created_at>=? GROUP BY kind,status""",
                (since,),
            ) as cursor:
                outbox_rows = await cursor.fetchall()
            async with db.execute(
                """SELECT status,COUNT(*),COALESCE(SUM(received_count),0)
                   FROM inbox_sync_runs WHERE started_at>=? GROUP BY status""",
                (since,),
            ) as cursor:
                sync_rows = await cursor.fetchall()
            ai_row = await (await db.execute(
                """SELECT COUNT(*),COALESCE(SUM(input_tokens),0),
                          COALESCE(SUM(output_tokens),0)
                   FROM usage_events WHERE created_at>=?""",
                (since,),
            )).fetchone()

        discovery_runs = [row for row in run_rows if row[0] == "discover"]
        provider_queries = 0
        profile_http_requests = 0
        for stage, raw_params in run_details:
            try:
                params = json.loads(raw_params or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            usage = params.get("usage") if isinstance(params, dict) else {}
            if not isinstance(usage, dict):
                continue
            if stage == "discover":
                provider_queries += int(usage.get("provider_queries") or 0)
            elif stage == "profile":
                profile_http_requests += int(usage.get("http_requests") or 0)
        return {
            "window_days": window_days,
            "since_utc_date": since,
            "research": {
                "discovery_runs": sum(int(row[2] or 0) for row in discovery_runs),
                "discovery_provider_queries": provider_queries,
                "discovery_records": sum(int(row[3] or 0) for row in discovery_runs),
                "profile_http_requests": profile_http_requests,
                "profile_attempts": sum(int(row[1] or 0) for row in profile_rows),
                "profile_attempts_by_status": {
                    str(row[0]): int(row[1] or 0) for row in profile_rows
                },
                "recorded_discovery_cost_usd": round(
                    sum(float(row[4] or 0) for row in discovery_runs), 6,
                ),
            },
            "ai": {
                "calls": int(ai_row[0] or 0),
                "input_tokens": int(ai_row[1] or 0),
                "output_tokens": int(ai_row[2] or 0),
            },
            "email_operations": [
                {"kind": str(row[0] or ""), "status": str(row[1] or ""),
                 "count": int(row[2] or 0)}
                for row in outbox_rows
            ],
            "inbox_sync": {
                "runs": sum(int(row[1] or 0) for row in sync_rows),
                "messages_received": sum(int(row[2] or 0) for row in sync_rows),
                "runs_by_status": {
                    str(row[0]): int(row[1] or 0) for row in sync_rows
                },
            },
            "email_provider_cost_usd": None,
            "email_provider_cost_available": False,
        }

    async def count_outbox_sent_today(self, kind: str | tuple[str, ...] | None = None,
                                      since: str | None = None,
                                      mailbox_id: str | None = None) -> int:
        """Emails sent today (the UTC day, or since `since`, a naive UTC
        ISO time); only the specified kind or kinds if given, and only
        from one inbox if `mailbox_id` is given ('' = the main mailbox)."""
        if since:
            sql = "SELECT COUNT(*) FROM outbox WHERE status = 'sent' AND sent_at >= ?"
            params: tuple = (since,)
        else:
            sql = ("SELECT COUNT(*) FROM outbox WHERE status = 'sent' "
                   "AND date(sent_at) = date('now')")
            params = ()
        if isinstance(kind, tuple):
            if not kind:
                raise ValueError("At least one outbox kind is required")
            sql += " AND kind IN (" + ",".join("?" for _ in kind) + ")"
            params += kind
        elif kind:
            sql += " AND kind = ?"
            params += (kind,)
        if mailbox_id is not None:
            sql += " AND COALESCE(mailbox_id, '') = ?"
            params += (mailbox_id,)
        async with self._connect() as db, db.execute(sql, params) as cursor:
            return (await cursor.fetchone())[0]

    async def outbox_send_rate(
        self, now: datetime | None = None, *, exclude_item_id: str = ""
    ) -> dict:
        """Return persisted sends and in-flight reservations for rate limiting."""
        now = now or datetime.now(UTC).replace(tzinfo=None)
        if now.tzinfo is not None:
            now = now.astimezone(UTC).replace(tzinfo=None)
        since = (now - timedelta(hours=1)).isoformat()
        async with self._connect() as db:
            async with db.execute(
                """SELECT COUNT(*), MAX(stamp) FROM (
                       SELECT sent_at AS stamp FROM outbox
                       WHERE status='sent' AND id != ?
                         AND datetime(sent_at)>=datetime(?) AND datetime(sent_at)<=datetime(?)
                       UNION ALL
                       SELECT updated_at AS stamp FROM outbox
                       WHERE status='sending' AND id != ?
                         AND datetime(updated_at)>=datetime(?) AND datetime(updated_at)<=datetime(?)
                   )""",
                (exclude_item_id, since, now.isoformat(),
                 exclude_item_id, since, now.isoformat()),
            ) as cursor:
                count, _ = await cursor.fetchone()
            async with db.execute(
                """SELECT MAX(stamp) FROM (
                       SELECT sent_at AS stamp FROM outbox WHERE status='sent' AND id != ?
                       UNION ALL
                       SELECT updated_at AS stamp FROM outbox WHERE status='sending' AND id != ?
                   )""",
                (exclude_item_id, exclude_item_id),
            ) as cursor:
                row = await cursor.fetchone()
        return {"hour_count": int(count or 0), "last_sent_at": row[0] if row else None}

    async def get_step_delay_days(self, campaign_id: str, step: int) -> int | None:
        """The campaign's planned wait before `step` (days after the step
        before it), or None when the campaign or step isn't known."""
        async with self._connect() as db, db.execute(
            "SELECT sequence_json FROM campaigns WHERE id = ? AND environment = ?", (campaign_id or "", self.environment)
        ) as cursor:
            row = await cursor.fetchone()
        try:
            for s in json.loads((row[0] if row else None) or "[]"):
                if isinstance(s, dict) and int(s.get("step", 0)) == int(step):
                    return max(0, int(s.get("delay_days") or 0))
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
        return None

    async def get_previous_step(self, item: dict) -> dict | None:
        """The email a sequence follow-up follows (same campaign and person,
        one step earlier), or None."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM outbox WHERE prospect_id = ? AND campaign_id = ? "
                "AND kind = 'sequence' AND step = ? AND environment = ? ORDER BY created_at DESC LIMIT 1",
                (item["prospect_id"], item.get("campaign_id") or "", int(item["step"]) - 1, self.environment),
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    async def find_outbox_by_message_id(self, message_id: str) -> dict | None:
        if not message_id:
            return None
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM outbox WHERE message_id = ?", (message_id,)
            ) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else None

    async def find_followup_origin(
        self, message_id: str, prospect_id: str, recipient: str,
    ) -> dict | None:
        async with self._connect() as db:
            return await self._find_followup_origin(db, message_id, prospect_id, recipient)

    async def _find_followup_origin(
        self, db, message_id: str, prospect_id: str, recipient: str, *, lock: bool = False,
    ) -> dict | None:
        if not _normalize_message_id(message_id):
            return None
        variants = sorted(_message_id_variants(message_id))
        placeholders = ",".join("?" for _ in variants)
        lock_clause = " FOR SHARE" if lock else ""
        rows = await (await db.execute(
            f"""SELECT message_id,thread_ref,mailbox_id,provider FROM outbox
                WHERE environment=? AND status='sent' AND prospect_id=?
                  AND to_email=? AND message_id IN ({placeholders}){lock_clause}""",
            (self.environment, prospect_id, _norm(recipient), *variants),
        )).fetchall()
        if len(rows) != 1:
            return None
        return dict(zip(("message_id", "thread_ref", "mailbox_id", "provider"), rows[0]))

    async def find_outbox_for_inbound(
        self, sender: str, *, mailbox_id: str = "", in_reply_to: str = "",
        references: str = "", thread_ref: str = "",
    ) -> dict | None:
        """Match a reply only to a sent item for that exact sender and mailbox."""
        sender = _norm(sender)
        if not sender:
            return None
        references_ordered = list(reversed(_message_id_tokens(references)))
        message_ids = list(dict.fromkeys(
            _message_id_tokens(in_reply_to) + references_ordered
        ))
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            for message_id in message_ids:
                variants = sorted(_message_id_variants(message_id))
                placeholders = ",".join("?" for _ in variants)
                async with db.execute(
                    f"""SELECT * FROM outbox
                        WHERE status='sent' AND lower(trim(to_email))=? AND mailbox_id=?
                          AND message_id IN ({placeholders})
                        ORDER BY COALESCE(sent_at,created_at) DESC""",
                    (sender, mailbox_id, *variants),
                ) as cursor:
                    rows = [dict(row) for row in await cursor.fetchall()]
                if len(rows) == 1:
                    return rows[0]
                if len(rows) > 1:
                    return None

            if not thread_ref:
                return None
            async with db.execute(
                """SELECT * FROM outbox
                   WHERE status='sent' AND lower(trim(to_email))=?
                     AND mailbox_id=? AND thread_ref=?
                   ORDER BY COALESCE(sent_at,created_at) DESC""",
                (sender, mailbox_id, thread_ref),
            ) as cursor:
                rows = [dict(row) for row in await cursor.fetchall()]
        if not rows:
            return None
        identities = {
            (row["prospect_id"], row["conversation_id"], row["campaign_id"])
            for row in rows
        }
        return rows[0] if len(identities) == 1 else None

    # ── Signal vocabulary (governed; user-confirmed before collection) ──

    async def upsert_signal_code(
        self,
        code: str,
        *,
        label: str = "",
        description: str = "",
        category: str = "",
        value_type: str = "text",
        collector: str = "",
        cost_note: str = "",
        confidence_floor: float = 0.0,
        status: str | None = None,
    ):
        """Register a signal in the vocabulary. Never downgrades a user's
        decision: an existing row's ``status`` is preserved unless explicitly
        passed, so re-seeding can't silently re-enable a rejected signal."""
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO signal_codes
                       (code, label, description, category, value_type,
                        collector, cost_note, confidence_floor, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 'proposed'))
                   ON CONFLICT(code) DO UPDATE SET
                       label = excluded.label,
                       description = excluded.description,
                       category = excluded.category,
                       value_type = excluded.value_type,
                       collector = excluded.collector,
                       cost_note = excluded.cost_note,
                       confidence_floor = excluded.confidence_floor,
                       status = COALESCE(?, signal_codes.status),
                       updated_at = CURRENT_TIMESTAMP""",
                (code, label, description, category, value_type, collector,
                 cost_note, float(confidence_floor), status, status),
            )
            await db.commit()

    async def get_signal_codes(self, status: str | None = None) -> list[dict]:
        sql = "SELECT * FROM signal_codes"
        params: list = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY category, code"
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, params) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def set_signal_status(self, code: str, status: str) -> bool:
        """Confirm / reject a proposed signal. Only confirmed signals are
        collected — rFlow proposes, the user decides."""
        if status not in ("proposed", "confirmed", "rejected"):
            raise ValueError(f"invalid signal status: {status}")
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE signal_codes SET status = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE code = ?",
                (status, code),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def confirmed_signal_codes(self) -> set[str]:
        return {r["code"] for r in await self.get_signal_codes(status="confirmed")}

    # ── Observations (every fact is a row, never a column) ──

    async def add_observation(
        self,
        signal_code: str,
        *,
        company_id: str = "",
        prospect_id: str = "",
        collector: str = "",
        value_num: float | None = None,
        value_text: str = "",
        confidence: float = 1.0,
        evidence_url: str = "",
        run_id: str = "",
        observed_at: str | None = None,
    ) -> str:
        """Record one fact. Raises if signal_code isn't in the vocabulary —
        a typo must fail loudly rather than create a junk signal."""
        obs_id = _new_id()
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO observations
                       (id, company_id, prospect_id, signal_code, collector,
                        value_num, value_text, confidence, evidence_url,
                        observed_at, run_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?,
                           COALESCE(?, CURRENT_TIMESTAMP), ?)""",
                (obs_id, company_id, prospect_id, signal_code, collector,
                 value_num, value_text, float(confidence), evidence_url,
                 observed_at, run_id),
            )
            await db.commit()
        return obs_id

    async def add_observations(self, rows: list[dict], run_id: str = "") -> int:
        """Batch insert. Flushed per batch by callers — a long run that dies
        must not lose everything it observed."""
        if not rows:
            return 0
        payload = [
            (
                _new_id(), r.get("company_id", ""), r.get("prospect_id", ""),
                r["signal_code"], r.get("collector", ""), r.get("value_num"),
                r.get("value_text", ""), float(r.get("confidence", 1.0)),
                r.get("evidence_url", ""), r.get("observed_at"),
                r.get("run_id", run_id),
            )
            for r in rows
        ]
        async with self._connect() as db:
            await db.executemany(
                """INSERT INTO observations
                       (id, company_id, prospect_id, signal_code, collector,
                        value_num, value_text, confidence, evidence_url,
                        observed_at, run_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?,
                           COALESCE(?, CURRENT_TIMESTAMP), ?)""",
                payload,
            )
            await db.commit()
        return len(payload)

    async def yc_batch(self, company_id: str) -> str | None:
        """The YC batch the company says it's in ("" when it doesn't say
        which), or None when it isn't YC-backed or nobody checked. The
        latest reading wins; profiling never writes "no" over a YC-preset
        search hit, but does over its own earlier "yes"."""
        if not company_id:
            return None
        rows = await self.get_observations(company_id=company_id, signal_code="YC_BACKED",
                                           latest_only=True, limit=1)
        if rows and rows[0].get("value_num") == 1:
            return rows[0].get("value_text") or ""
        return None

    async def yc_search_hit(self, company_id: str) -> bool:
        """Did a YC-preset search find this company (its latest YC reading
        is a discovery hit)?"""
        return await self.search_hit(company_id, "YC_BACKED")

    async def search_hit(self, company_id: str, signal_code: str) -> bool:
        """Is the company's latest reading of ``signal_code`` a preset
        search's hit (collector "discover")? Profiling doesn't write "not
        stated" over one."""
        rows = await self.get_observations(company_id=company_id, signal_code=signal_code,
                                           latest_only=True, limit=1)
        return bool(rows and rows[0].get("collector") == "discover" and rows[0].get("value_num") == 1)

    async def _latest_yes(self, company_id: str, signal_code: str) -> dict | None:
        if not company_id:
            return None
        rows = await self.get_observations(company_id=company_id, signal_code=signal_code,
                                           latest_only=True, limit=1)
        return rows[0] if rows and rows[0].get("value_num") == 1 else None

    async def accelerator(self, company_id: str) -> str | None:
        """The accelerator(s) the company says it went through ("Techstars
        2024; Antler", or "" for a search hit that didn't say which), or
        None. YC is yc_batch's."""
        row = await self._latest_yes(company_id, "ACCELERATOR")
        return (row.get("value_text") or "") if row else None

    async def funding_round(self, company_id: str) -> dict | None:
        """The latest raise the company announced on its own site, as
        {"round", "amount", "date"} (any may be ""), or None."""
        row = await self._latest_yes(company_id, "FUNDING_ROUND")
        return parse_funding(row.get("value_text") or "") if row else None

    async def get_observations(
        self,
        company_id: str = "",
        signal_code: str = "",
        latest_only: bool = False,
        limit: int = 500,
    ) -> list[dict]:
        where, params = [], []
        if company_id:
            where.append("o.company_id = ?")
            params.append(company_id)
        if signal_code:
            where.append("o.signal_code = ?")
            params.append(signal_code)
        # Enforce environment isolation by joining with companies
        where.append("c.environment = ?")
        params.append(self.environment)
        base_sql = "SELECT o.* FROM observations o JOIN companies c ON c.id = o.company_id"
        if where:
            base_sql += " WHERE " + " AND ".join(where)
        if latest_only:
            # Newest observation per (company, signal) — the current view of
            # the world, with history still on disk underneath.
            sql = f"""
                SELECT o.* FROM (
                    {base_sql} ORDER BY o.observed_at DESC
                ) o
                GROUP BY o.company_id, o.signal_code
            """
        else:
            sql = base_sql + " ORDER BY o.observed_at DESC"
        sql += " LIMIT ?"
        params.append(int(limit))
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, params) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    # A boolean signal is recorded either way: "checked, not running ads" is a
    # real finding, and a later flip from 0 to 1 is a real event. But a COHORT
    # asks who *has* the signal, so it must read the value, not merely the
    # presence of a row. Without this, "companies running Google Ads" silently
    # means "companies we checked for Google Ads" — which is everyone.
    #
    # `latest` is the current view of the world (newest observation per company
    # and signal, with history still on disk underneath). `positive` is the
    # subset where the finding is actually true — value_num IS NULL covers text
    # signals like INCUMBENT_AGENCY, where the row's existence IS the finding.
    # Rank signals are different: a company has one rank PER SEARCH PHRASE
    # (value_text), so "is it ranked" and "rank 11-30" read the newest row of
    # each phrase — #4 for one search and #18 for another is in range on the
    # second. Ties within one second (two searches in a run) go to the row
    # written last. A search that no longer finds the company writes 0 for
    # that phrase, which reads as absent. Rows from before phrases were
    # stored (empty value_text) stop counting once a phrased row exists.
    _RANK_CODES = "('SERP_RANK', 'IN_LOCAL_PACK', 'MAPS_RANK')"
    _CURRENT_CTE = f"""
    WITH latest AS (
        SELECT o.* FROM observations o
        JOIN (SELECT company_id, signal_code, MAX(observed_at) AS t
              FROM observations GROUP BY company_id, signal_code) newest
          ON newest.company_id = o.company_id
         AND newest.signal_code = o.signal_code
         AND newest.t = o.observed_at
        WHERE o.signal_code NOT IN {_RANK_CODES}
    ),
    ranked AS (
        SELECT o.* FROM observations o
        WHERE o.signal_code IN {_RANK_CODES}
          AND o.rowid = (
              SELECT n.rowid FROM observations n
              WHERE n.company_id = o.company_id
                AND n.signal_code = o.signal_code
                AND COALESCE(n.value_text, '') = COALESCE(o.value_text, '')
              ORDER BY n.observed_at DESC, n.rowid DESC LIMIT 1)
          AND NOT (COALESCE(o.value_text, '') = '' AND EXISTS (
              SELECT 1 FROM observations p
              WHERE p.company_id = o.company_id
                AND p.signal_code = o.signal_code
                AND COALESCE(p.value_text, '') != ''))
    ),
    positive AS (
        SELECT * FROM latest WHERE value_num IS NULL OR value_num != 0
        UNION ALL
        SELECT * FROM ranked WHERE value_num IS NOT NULL AND value_num != 0
    )
    """

    async def signal_counts(self) -> list[dict]:
        """How many entities actually carry each signal — the cohort sizes."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                self._CURRENT_CTE + """
                SELECT p.signal_code,
                       COALESCE(sc.label, p.signal_code) AS label,
                       sc.status AS status,
                       COUNT(DISTINCT p.company_id) AS companies,
                       COUNT(*) AS observations
                FROM positive p
                LEFT JOIN signal_codes sc ON sc.code = p.signal_code
                GROUP BY p.signal_code
                ORDER BY companies DESC"""
            ) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def cohort(
        self,
        require: list[str],
        exclude: list[str] | None = None,
        min_confidence: float = 0.0,
        limit: int = 500,
    ) -> list[str]:
        """Company IDs carrying ALL required signals and none excluded.

        Set intersection happens in SQL — doing it in application code over a
        capped SELECT silently returns the wrong cohort.
        """
        if not require:
            return []
        req_ph = ",".join("?" for _ in require)
        sql = self._CURRENT_CTE + (
            f"SELECT company_id FROM positive "
            f"WHERE signal_code IN ({req_ph}) AND company_id != '' "
            "AND confidence >= ? "
            "GROUP BY company_id HAVING COUNT(DISTINCT signal_code) = ?"
        )
        params: list = [*require, float(min_confidence), len(set(require))]
        if exclude:
            exc_ph = ",".join("?" for _ in exclude)
            sql += (
                " AND company_id NOT IN ("
                f"SELECT company_id FROM positive WHERE signal_code IN ({exc_ph})"
                ")"
            )
            params.extend(exclude)
        sql += " LIMIT ?"
        params.append(int(limit))
        async with self._connect() as db, db.execute(sql, params) as cursor:
            return [row[0] for row in await cursor.fetchall()]

    async def ranked_company_ids(self, code: str, phrase: str) -> set[str]:
        """Companies currently ranked (or in the pack) for this search phrase."""
        async with self._connect() as db, db.execute(
            self._CURRENT_CTE + " SELECT DISTINCT company_id FROM positive "
            "WHERE signal_code = ? AND value_text = ? AND company_id != ''",
            (code, phrase),
        ) as cursor:
            return {row[0] for row in await cursor.fetchall()}

    async def cohort_companies(self, require: list[str], exclude: list[str],
                               offset: int = 0, limit: int | None = None,
                               ranges: list[dict] | None = None) -> tuple[int, list[dict]]:
        """Count all matches and page company details in one read snapshot.

        ``ranges`` are numeric filters, ``[{"code", "min", "max"}]`` with
        either bound optional: organic rank 11-30 is
        ``{"code": "SERP_RANK", "min": 11, "max": 30}``. A range implies the
        signal is present, so a range alone is a cohort.
        """
        ranges = list(ranges or [])
        if not require and not ranges:
            return 0, []
        require = list(dict.fromkeys(require))
        exclude = list(dict.fromkeys(exclude))
        where, params = [], []
        if require:
            where.append(
                "id IN (SELECT company_id FROM positive WHERE company_id != '' AND "
                f"signal_code IN ({','.join('?' for _ in require)}) "
                "AND confidence >= 0 GROUP BY company_id "
                "HAVING COUNT(DISTINCT signal_code) = ?)")
            params += [*require, len(require)]
        if exclude:
            where.append("id NOT IN (SELECT company_id FROM positive "
                         f"WHERE signal_code IN ({','.join('?' for _ in exclude)}))")
            params.extend(exclude)
        for r in ranges:
            # The same current, positive, confidence >= 0 view require uses.
            sub = ("id IN (SELECT company_id FROM positive WHERE signal_code = ? "
                   "AND value_num IS NOT NULL AND confidence >= 0")
            params.append(r["code"])
            if r.get("min") is not None:
                sub += " AND value_num >= ?"
                params.append(float(r["min"]))
            if r.get("max") is not None:
                sub += " AND value_num <= ?"
                params.append(float(r["max"]))
            where.append(sub + ")")
        base = (self._CURRENT_CTE +
                " SELECT {columns} FROM companies WHERE " + " AND ".join(where))
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN")
            async with db.execute(base.format(columns="COUNT(*)"), params) as cursor:
                size = (await cursor.fetchone())[0]
            sql = base.format(columns="id, name, domain, website, industry, location")
            sql += " ORDER BY LOWER(COALESCE(name, '')), id"
            page_params = list(params)
            if limit is not None:
                sql += " LIMIT ? OFFSET ?"
                page_params.extend([limit, offset])
            async with db.execute(sql, page_params) as cursor:
                return size, [dict(row) for row in await cursor.fetchall()]

    async def companies_needing_profile(
        self, limit: int = 100, stale_days: int = 90, discovery_run_id: str = "",
        force: bool = False,
    ) -> list[dict]:
        """Companies a profile run should visit next.

        Never checked, or last checked longer ago than ``stale_days`` —
        ordered nulls-first so it rotates through the whole backlog instead
        of retrying the same top-N-by-created_at companies every cycle.
        ``profile_checked_at`` is set on every attempt regardless of outcome
        (see ProfileCollector.run), so an unreachable site still counts as
        checked and rotates out instead of being retried forever. A profile
        observation written any other way still counts too, whichever is newer.

        Businesses with no domain are excluded — there is no site to read.
        They are not a failure, they are the NO_WEBSITE cohort.
        Force requires a discovery run, preventing accidental backlog refresh.
        """
        if limit < 1 or stale_days < 0:
            raise ValueError("Profile limit must be positive and stale days nonnegative")
        if force and not discovery_run_id:
            raise ValueError("Forced profiling requires a discovery run ID")
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            if discovery_run_id:
                async with db.execute("SELECT stage FROM runs WHERE id = ?", (discovery_run_id,)) as cursor:
                    run = await cursor.fetchone()
                if not run or run["stage"] != "discover":
                    raise ValueError("Profile run ID must identify an existing discovery run")
            async with db.execute(
                f"""SELECT c.id, c.name, c.domain, c.website,
                   CASE WHEN ? != '' THEN COALESCE(ds.query, c.industry)
                        ELSE c.industry END AS industry,
                   c.location, ds.query AS discovery_query, ds.query_location
                   FROM companies c
                   {_LAST_PROFILED_JOIN}
                   LEFT JOIN discovery_sources ds ON ds.rowid = (
                     SELECT source.rowid FROM discovery_sources source
                     WHERE source.company_id = c.id AND (? = '' OR source.run_id = ?)
                     ORDER BY source.observed_at DESC, source.rowid DESC LIMIT 1)
                   WHERE c.domain != ''
                     AND c.environment = ?
                     AND (? = '' OR ds.run_id = ?)
                     AND (? OR {_LAST_PROFILED} IS NULL
                          OR {_LAST_PROFILED} < datetime('now', ?))
                   ORDER BY {_LAST_PROFILED} IS NOT NULL, {_LAST_PROFILED}
                   LIMIT ?""",
(discovery_run_id, discovery_run_id, discovery_run_id,
                  self.environment, discovery_run_id, discovery_run_id, force, f"-{int(stale_days)} days", int(limit)),
            ) as cursor:
                companies = [dict(r) for r in await cursor.fetchall()]
                if discovery_run_id:
                    for company in companies:
                        location = company["query_location"]
                        if location:
                            company["industry"] = company["industry"].removesuffix(" " + location)
                return companies

    async def count_companies_needing_profile(self, stale_days: int = 90) -> int:
        async with self._connect() as db, db.execute(
            f"""SELECT COUNT(*) FROM companies c
                   {_LAST_PROFILED_JOIN}
                   WHERE c.domain != ''
                     AND c.environment = ?
                     AND ({_LAST_PROFILED} IS NULL
                          OR {_LAST_PROFILED} < datetime('now', ?))""",
            (self.environment, f"-{int(stale_days)} days",),
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def mark_company_profiled(self, company_id: str):
        """Record that a profile pass looked at this company, whether or
        not it was reachable — advances the rotation regardless."""
        async with self._connect() as db:
            await db.execute(
                """UPDATE companies SET profile_checked_at = CURRENT_TIMESTAMP,
                       updated_at = CURRENT_TIMESTAMP WHERE id = ? AND environment = ?""",
                (company_id, self.environment),
            )
            await db.commit()

    async def rename_company(self, company_id: str, name: str):
        """Set a company's name, and the copy each of its prospects carries."""
        async with self._connect() as db:
            await db.execute(
                "UPDATE companies SET name = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND environment = ?",
                (name, company_id, self.environment),
            )
            await db.execute(
                "UPDATE prospects SET company = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE company_id = ? AND environment = ?",
                (name, company_id, self.environment),
            )
            await db.commit()

    async def companies_needing_prospects(
        self, limit: int = 10, stale_days: int = 14
    ) -> list[dict]:
        """Companies with a domain, zero prospects, and no recent check.

        `rflow discover` (and other company-only sources) can add companies
        without ever finding a named contact at them. This is what lets a
        prospecting pass go back and fill that in, instead of only ever
        looking at companies it stumbles into fresh in the same cycle.

        Ordered by ``prospects_checked_at`` (nulls first) rather than
        recency, so a backfill pass rotates through the whole backlog
        instead of retrying the same top-N-by-created_at companies every
        cycle — a company a team page didn't exist for last time is worth
        another look after ``stale_days``, not a permanent skip.
        """
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT c.id, c.name, c.domain, c.industry
                   FROM companies c
                   LEFT JOIN prospects p ON p.company_id = c.id AND p.environment = ?
                   WHERE c.domain != ''
                     AND c.environment = ?
                     AND (c.prospects_checked_at IS NULL
                          OR c.prospects_checked_at < datetime('now', ?))
                   GROUP BY c.id
                   HAVING COUNT(p.id) = 0
                   ORDER BY c.prospects_checked_at IS NOT NULL, c.prospects_checked_at
                   LIMIT ?""",
                (self.environment, self.environment, f"-{int(stale_days)} days", int(limit)),
            ) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def mark_prospects_checked(self, company_id: str):
        """Record that a prospect-backfill pass looked at this company,
        whether or not it found anyone — advances the rotation regardless."""
        async with self._connect() as db:
            await db.execute(
                """UPDATE companies SET prospects_checked_at = CURRENT_TIMESTAMP,
                       updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                (company_id,),
            )
            await db.commit()

    async def companies_needing_public_contacts(
        self, limit: int = 20, stale_days: int = 14
    ) -> list[dict]:
        """Return validated, profiled companies due for another contact pass."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT c.id, c.name, c.domain, c.website, c.industry, p.run_id AS profile_run_id
                   FROM companies c
                   JOIN profile_attempts p ON p.rowid = (
                     SELECT MAX(latest.rowid) FROM profile_attempts latest
                     WHERE latest.company_id = c.id)
                   WHERE c.domain != ''
                     AND c.environment = ?
                     AND p.status = 'completed'
                     AND p.identity_status = 'validated'
                     AND (c.prospects_checked_at IS NULL
                          OR c.prospects_checked_at < datetime('now', ?))
                   ORDER BY c.prospects_checked_at IS NOT NULL, c.prospects_checked_at
                   LIMIT ?""",
                (self.environment, f"-{int(stale_days)} days", int(limit)),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def count_companies_needing_public_contacts(self, stale_days: int = 14) -> int:
        async with self._connect() as db, db.execute(
            """SELECT COUNT(*) FROM companies c
                   JOIN profile_attempts p ON p.rowid = (
                     SELECT MAX(latest.rowid) FROM profile_attempts latest
                     WHERE latest.company_id = c.id)
                   WHERE c.domain != ''
                     AND c.environment = ?
                     AND p.status = 'completed'
                     AND p.identity_status = 'validated'
                     AND (c.prospects_checked_at IS NULL
                          OR c.prospects_checked_at < datetime('now', ?))""",
            (self.environment, f"-{int(stale_days)} days",),
        ) as cursor:
            row = await cursor.fetchone()
            return int(row[0] if row else 0)

    # ── Run log (what ran, when, what it produced and cost) ──

    async def start_run(
        self, stage: str, provider: str = "", params: dict | None = None
    ) -> str:
        run_id = _new_id()
        import os
        import socket
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO runs (id, stage, provider, params_json, status, "
                "heartbeat_at, owner_pid, owner_host) "
                "VALUES (?, ?, ?, ?, 'running', CURRENT_TIMESTAMP, ?, ?)",
                (run_id, stage, provider, json.dumps(params or {}), os.getpid(), socket.gethostname()),
            )
            await db.commit()
        return run_id

    async def heartbeat_run(self, run_id: str):
        async with self._connect() as db:
            await db.execute("UPDATE runs SET heartbeat_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'running'",
                             (run_id,))
            await db.commit()

    async def record_run_usage(self, run_id: str, usage: dict) -> None:
        """Store measured provider requests alongside an existing run record."""
        if not run_id or not isinstance(usage, dict) or not usage:
            raise ValueError("run ID and measured usage are required")
        for key, value in usage.items():
            if (not isinstance(key, str) or not key or isinstance(value, bool)
                    or not isinstance(value, int) or value < 0):
                raise ValueError("run usage values must be non-negative integers")
        async with self._connect() as db:
            row = await (await db.execute(
                "SELECT params_json FROM runs WHERE id=?", (run_id,),
            )).fetchone()
            if not row:
                raise ValueError("run does not exist")
            try:
                params = json.loads(row[0] or "{}")
            except (TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError("run parameters are corrupt; refusing to overwrite") from exc
            if not isinstance(params, dict):
                raise RuntimeError("run parameters are invalid; refusing to overwrite")
            current_usage = params.get("usage") or {}
            if not isinstance(current_usage, dict):
                raise RuntimeError("run usage is corrupt; refusing to overwrite")
            params["usage"] = {**current_usage, **usage}
            await db.execute(
                "UPDATE runs SET params_json=? WHERE id=?",
                (json.dumps(params, sort_keys=True), run_id),
            )
            await db.commit()

    async def record_discovery_source(self, company_id: str, run_id: str, query: str,
                                      source_url: str, provider: str, title: str,
                                      snippet: str, relevance: str, query_location: str):
        async with self._connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO discovery_sources "
                "(company_id, run_id, query, source_url, provider, title, snippet, relevance, query_location) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (company_id, run_id, query, source_url, provider, title[:500], snippet[:2000], relevance, query_location),
            )
            await db.commit()

    async def store_company_phone(self, company_id: str, phone: str):
        async with self._connect() as db:
            await db.execute(
                "UPDATE companies SET phone = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND COALESCE(phone, '') = ''", (phone, company_id))
            await db.commit()

    async def start_profile_attempt(self, company_id: str, run_id: str) -> str:
        attempt_id = _new_id()
        async with self._connect() as db:
            await db.execute("INSERT INTO profile_attempts (id, company_id, run_id) VALUES (?, ?, ?)",
                             (attempt_id, company_id, run_id))
            await db.commit()
        return attempt_id

    async def complete_profile_attempt(self, attempt_id: str, *, status: str,
                                       reachable: bool, identity_status: str,
                                       contact_count: int, source_url: str, error: str,
                                       observations: int = 0):
        async with self._connect() as db:
            async with db.execute("SELECT company_id, run_id FROM profile_attempts WHERE id = ? AND status = 'running'",
                                  (attempt_id,)) as cursor:
                row = await cursor.fetchone()
            if row is None:
                raise ValueError("Profile attempt is missing or already finalized")
            company_id, run_id = row
            await db.execute(
                "UPDATE profile_attempts SET status = ?, reachable = ?, identity_status = ?, "
                "contact_count = ?, source_url = ?, error = ?, ended_at = CURRENT_TIMESTAMP WHERE id = ?",
                (status, int(reachable), identity_status, contact_count, source_url, error[:500], attempt_id),
            )
            await db.execute(
                "UPDATE runs SET attempted = attempted + 1, succeeded = succeeded + ?, "
                "failed = failed + ?, review = review + ?, records = records + ?, "
                "heartbeat_at = CURRENT_TIMESTAMP WHERE id = ?",
                (int(status == "completed"), int(status in ("failed", "cancelled")),
                 int(status == "review"), observations, run_id),
            )
            if status != "cancelled":
                await db.execute("UPDATE companies SET profile_checked_at = CURRENT_TIMESTAMP, "
                                 "updated_at = CURRENT_TIMESTAMP WHERE id = ?", (company_id,))
            await db.commit()

    async def get_profile_attempts(self, company_id: str = "", run_id: str = "", limit: int = 100) -> list[dict]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM profile_attempts WHERE (? = '' OR company_id = ?) "
                "AND (? = '' OR run_id = ?) ORDER BY started_at DESC LIMIT ?",
                (company_id, company_id, run_id, run_id, int(limit)),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def finish_run(
        self,
        run_id: str,
        status: str = "completed",
        records: int | None = None,
        cost_usd: float = 0.0,
        error: str = "",
    ):
        async with self._connect() as db:
            await db.execute(
                "UPDATE runs SET status = ?, records = COALESCE(?, records), cost_usd = ?, "
                "error = ?, ended_at = CURRENT_TIMESTAMP WHERE id = ?",
                (status, int(records) if records is not None else None, float(cost_usd), error[:500], run_id),
            )
            await db.commit()

    async def sweep_stale_runs(self, older_than_hours: int = 6) -> int:
        """A killed collector can't close its own run — never trust it to."""
        import os
        import socket
        changed = 0
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, owner_pid, owner_host FROM runs "
                "WHERE status = 'running' "
                "AND COALESCE(heartbeat_at, started_at) < datetime('now', ?)",
                (f"-{int(older_than_hours)} hours",),
            ) as cursor:
                candidates = await cursor.fetchall()
            for row in candidates:
                if row["owner_pid"]:
                    if row["owner_host"] != socket.gethostname():
                        continue  # Another host's process cannot be checked here.
                    try:
                        os.kill(row["owner_pid"], 0)
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        continue
                    else:
                        continue
                await db.execute("UPDATE runs SET status = 'stale', error = 'Owner absent or legacy run expired', "
                                 "ended_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'running'", (row["id"],))
                await db.execute("UPDATE profile_attempts SET status = 'cancelled', error = 'Run owner expired', "
                                 "ended_at = CURRENT_TIMESTAMP WHERE run_id = ? AND status = 'running'", (row["id"],))
                changed += 1
            await db.commit()
            return changed

    async def get_runs(self, limit: int = 25) -> list[dict]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (int(limit),)
            ) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def get_run(self, run_id: str) -> dict:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)) as cursor:
                row = await cursor.fetchone()
                return dict(row) if row else {}

    async def companies_with_validated_profile(self, discovery_run_id: str = "", limit: int = 20) -> list[dict]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT c.*, a.run_id AS profile_run_id FROM companies c
                   JOIN profile_attempts a ON a.company_id = c.id
                   WHERE a.rowid = (SELECT MAX(b.rowid) FROM profile_attempts b WHERE b.company_id = c.id)
                     AND a.identity_status = 'validated' AND a.status = 'completed'
                     AND c.environment = ?
                     AND (? = '' OR EXISTS (SELECT 1 FROM discovery_sources ds
                          WHERE ds.company_id = c.id AND ds.run_id = ?))
                   ORDER BY a.started_at DESC LIMIT ?""",
                (self.environment, discovery_run_id, discovery_run_id, int(limit)),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    # ── Settings (operational flags: kill switch, counters) ──

    FOOTER_HISTORY_KEY = "compliance_footer_history"

    async def remember_footer_lines(self, lines) -> None:
        """Keep every footer line rFlow has sent under a cold email, so a
        reply quoting an old one (since reworded) is still known as ours."""
        lines = [l.strip() for l in lines if l and l.strip()]
        if not lines:
            return
        try:
            known = json.loads(await self.get_setting(self.FOOTER_HISTORY_KEY) or "[]")
        except (json.JSONDecodeError, TypeError):
            known = []
        if not isinstance(known, list):
            known = []
        merged = [l for l in known if isinstance(l, str)]
        merged += [l for l in lines if l not in merged]
        if merged != known:
            await self.set_setting(self.FOOTER_HISTORY_KEY, json.dumps(merged[-50:]))

    async def get_footer_history(self) -> list[str]:
        try:
            known = json.loads(await self.get_setting(self.FOOTER_HISTORY_KEY) or "[]")
        except (json.JSONDecodeError, TypeError):
            return []
        return [l for l in known if isinstance(l, str)] if isinstance(known, list) else []

    async def get_setting(self, key: str, default: str = "") -> str:
        async with self._connect() as db, db.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else default

    async def retry_write_failed(self) -> int:
        """Give every 'write_failed' prospect another try. Returns how many."""
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE prospects SET status = 'new', updated_at = ? "
                "WHERE status = 'write_failed'",
                (_utcnow().isoformat(),),
            )
            await db.commit()
            return cursor.rowcount

    async def retry_no_tip(self) -> int:
        """Put every prospect writer.require_tip skipped ('no_tip') back in
        line. Returns how many."""
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE prospects SET status = 'new', updated_at = ? WHERE status = 'no_tip'",
                (_utcnow().isoformat(),),
            )
            await db.commit()
            return cursor.rowcount

    async def delete_setting(self, key: str):
        async with self._connect() as db:
            await db.execute("DELETE FROM settings WHERE key = ?", (key,))
            await db.commit()

    async def set_setting(self, key: str, value: str):
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO settings (key, value, updated_at)
                   VALUES (?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET
                      value = excluded.value, updated_at = CURRENT_TIMESTAMP""",
                (key, str(value)),
            )
            await db.commit()

    # ── IMAP health (used by the send gateway) ──

    IMAP_HEALTH_KEY = "imap_health_state"

    async def get_imap_health(self) -> str:
        """Return the cached IMAP health state (HEALTHY/DEGRADED/STALE/DISCONNECTED/ERROR)."""
        value = await self.get_setting(self.IMAP_HEALTH_KEY, "HEALTHY")
        return value

    async def set_imap_health(self, health: str) -> None:
        """Cache the IMAP health state so the send gateway can read it."""
        await self.set_setting(self.IMAP_HEALTH_KEY, health)

    async def increment_setting(self, key: str, by: int = 1) -> int:
        current = await self.get_setting(key, "0")
        try:
            value = int(current) + by
        except ValueError:
            value = by
        await self.set_setting(key, str(value))
        return value

    async def prospect_exists(
        self, email: str = "", linkedin_url: str = "",
        first_name: str = "", last_name: str = "", company: str = "",
    ) -> bool:
        async with self._connect() as db:
            if email:
                async with db.execute(
                    "SELECT 1 FROM prospects WHERE email = ? AND environment = ?", (_norm(email), self.environment)
                ) as cursor:
                    if await cursor.fetchone():
                        return True
            if linkedin_url:
                async with db.execute(
                    "SELECT 1 FROM prospects WHERE linkedin_url = ? AND environment = ?",
                    (linkedin_url.strip(), self.environment),
                ) as cursor:
                    if await cursor.fetchone():
                        return True
            # Name + company dedup (case-insensitive, expression-indexed)
            if first_name and last_name and company:
                async with db.execute(
                    """SELECT 1 FROM prospects
                       WHERE LOWER(first_name) = ? AND LOWER(last_name) = ?
                         AND LOWER(company) = ? AND environment = ?""",
                    (first_name.lower(), last_name.lower(), company.lower(), self.environment),
                ) as cursor:
                    if await cursor.fetchone():
                        return True
        return False

    async def count_writable_prospects(self) -> int:
        """New prospects the Writer can draft for (a deliverable email)."""
        marks = ",".join("?" for _ in WRITABLE_EMAIL_STATUSES)
        async with self._connect() as db, db.execute(
            f"""SELECT COUNT(*) FROM prospects p
                    WHERE status = 'new' AND email != ''
                      AND email_status IN ({marks}) AND NOT {_company_answered('p')}""",
            WRITABLE_EMAIL_STATUSES,
        ) as cursor:
            return (await cursor.fetchone())[0]

    async def writable_prospects(self, limit: int = 20) -> list[dict]:
        """New prospects the Writer can draft for, id-first, newest first."""
        if limit < 1:
            raise ValueError("Writable prospect limit must be positive")
        marks = ",".join("?" for _ in WRITABLE_EMAIL_STATUSES)
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"""SELECT p.id, p.company_id, p.email, p.email_status, p.first_name,
                          p.last_name, p.company, p.title, p.source_url, p.status
                    FROM prospects p
                    WHERE p.status = 'new' AND p.email != ''
                      AND p.email_status IN ({marks}) AND NOT {_company_answered('p')}
                    ORDER BY p.created_at DESC
                    LIMIT ?""",
                (*WRITABLE_EMAIL_STATUSES, int(limit)),
            ) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def count_recent_unusable_prospects(self, hours: int = 24) -> int:
        """New prospects found in the last ``hours`` that the Writer can't use."""
        since = (_utcnow() - timedelta(hours=hours)).isoformat()
        marks = ",".join("?" for _ in WRITABLE_EMAIL_STATUSES)
        async with self._connect() as db, db.execute(
            f"""SELECT COUNT(*) FROM prospects
                    WHERE status = 'new'
                      AND NOT (COALESCE(email, '') != ''
                               AND COALESCE(email_status, '') IN ({marks}))
                      AND datetime(created_at) >= datetime(?)""",
            (*WRITABLE_EMAIL_STATUSES, since),
        ) as cursor:
            return (await cursor.fetchone())[0]

    async def count_prospects_by_status(self) -> dict[str, int]:
        async with self._connect() as db, db.execute(
            "SELECT status, COUNT(*) FROM prospects GROUP BY status"
        ) as cursor:
            rows = await cursor.fetchall()
            return {row[0]: row[1] for row in rows}

    # ── Feedback ──

    async def add_feedback(
        self, entity_type: str, entity_id: str, comment: str
    ) -> str:
        feedback_id = _new_id()
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO feedback (id, entity_type, entity_id, comment)
                   VALUES (?, ?, ?, ?)""",
                (feedback_id, entity_type, entity_id, comment),
            )
            await db.commit()
        return feedback_id

    async def get_feedback(
        self, entity_type: str, entity_id: str
    ) -> list[dict]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT * FROM feedback
                   WHERE entity_type = ? AND entity_id = ?
                   ORDER BY created_at DESC""",
                (entity_type, entity_id),
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(r) for r in rows]

    async def get_all_feedback(self) -> list[dict]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM feedback ORDER BY created_at DESC LIMIT 100"
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(r) for r in rows]

    async def get_writing_feedback(
        self, prospect_ids: list[str] | tuple = (), limit: int = 10
    ) -> list[dict]:
        """What the owner said about past campaigns (newest first), plus
        anything said about these contacts: the Writer follows it.

        Each row: {"about": "campaign 'Denver roofers'" | "Dana Ruiz",
        "comment": ...}."""
        out: list[dict] = []
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT f.comment, f.created_at, c.name FROM feedback f
                   LEFT JOIN campaigns c ON c.id = f.entity_id AND c.environment = ?
                   LEFT JOIN json_each(c.prospect_ids_json) pj ON 1=1
                   LEFT JOIN prospects p ON p.id = pj.value
                   WHERE f.entity_type = 'campaign' AND TRIM(f.comment) != ''
                     AND p.environment = ?
                   ORDER BY f.created_at DESC LIMIT ?""",
                (self.environment, self.environment, int(limit)),
            ) as cursor:
                for r in await cursor.fetchall():
                    about = f"campaign '{r['name']}'" if r["name"] else "a past campaign"
                    out.append({"about": about, "comment": r["comment"],
                                "created_at": r["created_at"]})
            ids = [i for i in prospect_ids if i][:50]
            if ids:
                marks = ",".join("?" * len(ids))
                async with db.execute(
                    f"""SELECT f.comment, f.created_at, p.first_name, p.last_name FROM feedback f
                        JOIN prospects p ON p.id = f.entity_id
                        WHERE f.entity_type = 'contact' AND f.entity_id IN ({marks})
                          AND p.environment = ?
                          AND TRIM(f.comment) != ''
                        ORDER BY f.created_at DESC LIMIT ?""",
                    (*ids, self.environment, int(limit)),
                ) as cursor:
                    for r in await cursor.fetchall():
                        name = " ".join(x for x in (r["first_name"], r["last_name"]) if x)
                        out.append({"about": name or "this contact", "comment": r["comment"],
                                    "created_at": r["created_at"]})
        out.sort(key=lambda n: str(n.get("created_at") or ""), reverse=True)  # newest first
        return out

    # ── Reply Deduplication ──

    async def is_reply_processed(self, reply_id: str) -> bool:
        """Check if a reply has already been processed."""
        if not reply_id:
            return False
        async with self._connect() as db, db.execute(
            "SELECT 1 FROM processed_replies WHERE reply_id = ?", (reply_id,)
        ) as cursor:
            return bool(await cursor.fetchone())

    async def mark_reply_processed(self, reply_id: str):
        """Mark a reply as processed to avoid double-handling."""
        if not reply_id:
            return
        async with self._connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO processed_replies (reply_id) VALUES (?)",
                (reply_id,),
            )
            await db.commit()

    # ── Campaigns ──

    async def add_campaign(self, campaign: Campaign) -> str:
        if not campaign.id:
            campaign.id = _new_id()
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO campaigns
                   (id, name, channel, instantly_campaign_id, sequence_json,
                    prospect_ids_json, status, created_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    campaign.id, campaign.name, campaign.channel,
                    campaign.instantly_campaign_id, campaign.sequence_json(),
                    json.dumps(campaign.prospect_ids), campaign.status,
                    campaign.created_at.isoformat(),
                    self.environment,
                ),
            )
            await db.commit()
        return campaign.id

    async def add_outreach_campaign_once(self, prospect, subject: str, body: str) -> str:
        """A Czech first email and prospect queue transition are one transaction."""
        campaign = Campaign(id="czech:" + prospect.id, name="Czech outreach " + prospect.id,
                            prospect_ids=[prospect.id],
                            sequence=[EmailStep(step=1, subject=subject, body=body)])
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            current = await (await db.execute(
                "SELECT status FROM prospects WHERE id=? AND environment=?", (prospect.id, self.environment))).fetchone()
            if not current or current[0] != "new" or await self._outreach_history(db, prospect.company_id):
                await db.rollback()
                return ""
            existing = await (await db.execute(
                "SELECT 1 FROM campaigns WHERE id=? AND environment=? OR EXISTS "
                "(SELECT 1 FROM json_each(prospect_ids_json) WHERE value=? AND environment=?)",
                (campaign.id, self.environment, prospect.id, self.environment))).fetchone()
            if existing:
                await db.rollback()
                return ""
            await db.execute(
                "INSERT INTO campaigns(id,name,channel,sequence_json,prospect_ids_json,status,created_at,environment) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (campaign.id, campaign.name, campaign.channel, campaign.sequence_json(),
                 json.dumps(campaign.prospect_ids), campaign.status, campaign.created_at.isoformat(), self.environment))
            await db.execute("UPDATE prospects SET status='queued',updated_at=? WHERE id=? AND status='new' AND environment=?",
                             (_utcnow().isoformat(), prospect.id, self.environment))
            await db.commit()
            return campaign.id

    async def get_campaigns_by_status(self, status: str) -> list[Campaign]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM campaigns WHERE status = ? AND environment = ?", (status, self.environment)
            ) as cursor:
                rows = await cursor.fetchall()
                campaigns = []
                for r in rows:
                    d = dict(r)
                    d["sequence"] = Campaign.sequence_from_json(d.pop("sequence_json"))
                    d["prospect_ids"] = json.loads(d.pop("prospect_ids_json") or "[]")
                    campaigns.append(Campaign(**d))
                return campaigns

    async def update_campaign(self, campaign_id: str, **kwargs):
        """Update whitelisted campaign columns in a single atomic statement."""
        if not kwargs:
            return
        invalid = set(kwargs) - _CAMPAIGN_COLUMNS
        if invalid:
            raise ValueError(f"Invalid campaign column(s): {sorted(invalid)}")
        set_clause = ", ".join(f"{key} = ?" for key in kwargs)
        async with self._connect() as db:
            await db.execute(
                f"UPDATE campaigns SET {set_clause} WHERE id = ? AND environment = ?",
                (*kwargs.values(), campaign_id, self.environment),
            )
            await db.commit()

    # ── Conversations ──

    async def add_conversation(self, convo: Conversation) -> str:
        if not convo.id:
            convo.id = _new_id()
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO conversations
                   (id, prospect_id, campaign_id, channel, thread_json,
                    intent, stage, status, created_at, updated_at, environment)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    convo.id, convo.prospect_id, convo.campaign_id,
                    convo.channel, convo.thread_json(), convo.intent,
                    convo.stage, convo.status, convo.created_at.isoformat(),
                    convo.updated_at.isoformat(),
                    self.environment,
                ),
            )
            await db.commit()
        return convo.id

    async def get_conversation(self, convo_id: str) -> Conversation | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM conversations WHERE id = ? AND environment = ?", (convo_id, self.environment)
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return None
                d = dict(row)
                d["thread"] = Conversation.thread_from_json(d.pop("thread_json"))
                return Conversation(**d)

    async def get_relevant_conversation_history(self, convo_id: str) -> list[Message]:
        """Combine the stored thread with persisted inbox and outbound history."""
        conversation = await self.get_conversation(convo_id)
        if not conversation:
            raise LookupError("conversation not found")
        async with self._connect() as db:
            identity = await (await db.execute(
                """SELECT p.id,COALESCE(NULLIF(p.company_id,''),'')
                   FROM prospects p WHERE p.id=? AND p.environment=?""",
                (conversation.prospect_id, self.environment),
            )).fetchone()
            prospect_ids = [conversation.prospect_id] if conversation.prospect_id else []
            if not prospect_ids:
                return list(conversation.thread)
            company_id = str(identity[1] or "") if identity else ""
            if company_id:
                rows = await (await db.execute(
                    "SELECT id FROM prospects WHERE company_id=? AND environment=? ORDER BY id",
                    (company_id, self.environment),
                )).fetchall()
                prospect_ids = [str(row[0]) for row in rows] or prospect_ids
            placeholders = ",".join("?" for _ in prospect_ids)
            inbound = await (await db.execute(
                f"""SELECT m.id,m.prospect_id,p.email,p.first_name,p.last_name,
                           m.subject,m.body,m.received_at
                    FROM inbox_messages m LEFT JOIN prospects p
                      ON p.id=m.prospect_id AND p.environment=m.environment
                    WHERE m.environment=? AND
                      (m.conversation_id=? OR m.prospect_id IN ({placeholders}))
                    ORDER BY COALESCE(NULLIF(m.received_at,''),m.created_at),m.id""",
                (self.environment, convo_id, *prospect_ids),
            )).fetchall()
            outbound = await (await db.execute(
                f"""SELECT o.id,p.email,o.subject,o.body,
                           COALESCE(NULLIF(o.sent_at,''),o.updated_at),o.status
                    FROM outbox o JOIN prospects p
                      ON p.id=o.prospect_id AND p.environment=o.environment
                    WHERE o.environment=? AND o.prospect_id IN ({placeholders})
                    AND o.kind IN ('sequence','reply')
                    AND o.status IN ('sent','unknown_delivery')
                    ORDER BY COALESCE(NULLIF(o.sent_at,''),o.updated_at),o.id""",
                (self.environment, *prospect_ids),
            )).fetchall()

        def normalized_sender(sender: str) -> str:
            if sender == "prospect" or sender.startswith("prospect: "):
                return sender
            return "rflow"

        available: dict[tuple[str, str], int] = {}
        messages = list(conversation.thread)
        for item in messages:
            key = (normalized_sender(item.sender), item.content.strip())
            available[key] = available.get(key, 0) + 1

        additions: list[Message] = []
        for _, prospect_id, email, first_name, last_name, subject, body, timestamp in inbound:
            content = str(body or "").strip()
            sender = "prospect"
            if prospect_id and str(prospect_id) != conversation.prospect_id:
                contact_name = " ".join(
                    part for part in (first_name, last_name) if part
                )
                sender = "prospect: " + (contact_name or str(email or "company contact"))
            key = (normalized_sender(sender), content)
            if available.get(key, 0):
                available[key] -= 1
                continue
            additions.append(Message(
                sender=sender,
                content=(f"Subject: {subject}\n{content}" if subject else content),
                timestamp=str(timestamp or ""),
            ))
        for _, email, subject, body, timestamp, status in outbound:
            content = str(body or "").strip()
            key = ("rflow", content)
            if available.get(key, 0):
                available[key] -= 1
                continue
            label = "[Delivery uncertain]\n" if status == "unknown_delivery" else ""
            additions.append(Message(
                sender="rflow",
                content=f"{label}To: {email}\nSubject: {subject}\n{content}",
                timestamp=str(timestamp or ""),
            ))
        combined = messages + additions

        def timestamp_key(item: Message, index: int):
            try:
                value = item.timestamp
                if isinstance(value, str):
                    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if value.tzinfo is None:
                    value = value.replace(tzinfo=UTC)
                return (value.astimezone(UTC), index)
            except (TypeError, ValueError):
                return (datetime.min.replace(tzinfo=UTC), index)

        return [
            item for _, item in sorted(
                enumerate(combined), key=lambda pair: timestamp_key(pair[1], pair[0]),
            )
        ]

    async def get_conversation_automation_state(self, convo_id: str) -> dict:
        if not convo_id:
            raise ValueError("conversation id is required")
        async with self._connect() as db:
            row = await (await db.execute(
                "SELECT value FROM settings WHERE key=?",
                (_CONVERSATION_AUTONOMY_KEY + convo_id,),
            )).fetchone()
            conversation = await (await db.execute(
                "SELECT status FROM conversations WHERE id=? AND environment=?", (convo_id, self.environment),
            )).fetchone()
        if not conversation:
            raise LookupError("conversation not found")
        if row:
            try:
                record = json.loads(row[0])
            except (TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError("conversation autonomy state is corrupt") from exc
            if (not isinstance(record, dict)
                    or record.get("state") not in _CONVERSATION_AUTONOMY_STATES
                    or not isinstance(record.get("message_id", ""), str)):
                raise RuntimeError("conversation autonomy state is invalid")
            return record
        status = str(conversation[0] or "")
        default_state = (
            "awaiting_operator" if status == "needs_human"
            else "resolved" if status == "closed" else "new"
        )
        return {"state": default_state, "message_id": "", "updated_at": ""}

    async def claim_conversation_automation(
        self, convo_id: str, message_id: str,
    ) -> bool:
        """Atomically claim one eligible conversation for an automatic reply."""
        if not convo_id or not message_id:
            return False
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                """SELECT c.status,p.status,p.company_id,p.id
                   FROM conversations c
                   LEFT JOIN prospects p ON p.id=c.prospect_id WHERE c.id=? AND c.environment=?""",
                (convo_id, self.environment),
            )).fetchone()
            if not row:
                await db.rollback()
                return False
            if row[0] in ("needs_human", "closed") or row[1] == "opted_out":
                await db.rollback()
                return False
            for scope, scope_id in (("company", row[2]), ("contact", row[3])):
                if not scope_id:
                    continue
                pause = await (await db.execute(
                    "SELECT value FROM settings WHERE key=?",
                    (f"{SCOPE_PAUSE_PREFIX}{scope}:{scope_id}",),
                )).fetchone()
                if pause and _scope_pause_active(str(pause[0]))[0]:
                    await db.rollback()
                    return False
            key = _CONVERSATION_AUTONOMY_KEY + convo_id
            stored = await (await db.execute(
                "SELECT value FROM settings WHERE key=?", (key,),
            )).fetchone()
            if stored:
                try:
                    current = json.loads(stored[0])
                except (TypeError, json.JSONDecodeError) as exc:
                    await db.rollback()
                    raise RuntimeError("conversation autonomy state is corrupt") from exc
                current_state = current.get("state") if isinstance(current, dict) else ""
            else:
                current = {"state": "new", "message_id": ""}
                current_state = "new"
            if current_state not in ("new", "auto_reply_eligible", "auto_reply_sent"):
                await db.rollback()
                return False
            record = {
                "state": "processing",
                "message_id": message_id,
                "updated_at": _utcnow().isoformat(),
            }
            await db.execute(
                """INSERT INTO settings (key,value,updated_at) VALUES (?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET
                   value=excluded.value,updated_at=CURRENT_TIMESTAMP""",
                (key, json.dumps(record, sort_keys=True)),
            )
            await db.execute(
                """INSERT INTO actions (id,action_type,agent,details_json)
                   VALUES (?,?,?,?)""",
                (_new_id(), "conversation_autonomy_state", "system",
                 json.dumps({"conversation_id": convo_id, "from": current_state,
                             "to": "processing", "message_id": message_id})),
            )
            await db.commit()
        return True

    async def set_conversation_automation_state(
        self, convo_id: str, state: str, *, message_id: str = "",
        actor: str = "system", reason: str = "",
        expected_states: set[str] | None = None, force: bool = False,
    ) -> bool:
        if state not in _CONVERSATION_AUTONOMY_STATES or not convo_id:
            raise ValueError("invalid conversation autonomy state")
        if expected_states is not None and not expected_states.issubset(
            _CONVERSATION_AUTONOMY_STATES
        ):
            raise ValueError("invalid expected conversation autonomy state")
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            conversation = await (await db.execute(
                "SELECT status FROM conversations WHERE id=? AND environment=?", (convo_id, self.environment),
            )).fetchone()
            if not conversation:
                await db.rollback()
                raise LookupError("conversation not found")
            key = _CONVERSATION_AUTONOMY_KEY + convo_id
            row = await (await db.execute(
                "SELECT value FROM settings WHERE key=?", (key,),
            )).fetchone()
            if row:
                try:
                    current = json.loads(row[0])
                except (TypeError, json.JSONDecodeError) as exc:
                    await db.rollback()
                    raise RuntimeError("conversation autonomy state is corrupt") from exc
                if not isinstance(current, dict) or current.get("state") not in _CONVERSATION_AUTONOMY_STATES:
                    await db.rollback()
                    raise RuntimeError("conversation autonomy state is invalid")
                previous = current["state"]
                previous_message = str(current.get("message_id") or "")
            else:
                previous = (
                    "awaiting_operator" if conversation[0] == "needs_human"
                    else "resolved" if conversation[0] == "closed" else "new"
                )
                previous_message = ""
            if expected_states is not None and previous not in expected_states:
                await db.rollback()
                return False
            if not force and previous in (
                "awaiting_operator", "operator_replied", "resolved", "suppressed",
            ) and state not in (
                "awaiting_operator", "operator_replied", "resolved", "suppressed",
            ):
                await db.rollback()
                return False
            if previous == state and previous_message == message_id:
                await db.rollback()
                return True
            record = {
                "state": state,
                "message_id": message_id or previous_message,
                "updated_at": _utcnow().isoformat(),
            }
            await db.execute(
                """INSERT INTO settings (key,value,updated_at) VALUES (?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET
                   value=excluded.value,updated_at=CURRENT_TIMESTAMP""",
                (key, json.dumps(record, sort_keys=True)),
            )
            await db.execute(
                """INSERT INTO actions (id,action_type,agent,details_json)
                   VALUES (?,?,?,?)""",
                (_new_id(), "conversation_autonomy_state", actor,
                 json.dumps({"conversation_id": convo_id, "from": previous,
                             "to": state, "message_id": record["message_id"],
                             "reason": reason[:300]})),
            )
            await db.commit()
        return True

    async def pause_conversation_automatic_replies(
        self, convo_id: str, reason: str = "operator took over",
    ) -> int:
        if not convo_id:
            raise ValueError("conversation id is required")
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                """UPDATE outbox SET status='pending_review',approved_by='',error=?,updated_at=?
                   WHERE conversation_id=? AND kind='reply' AND approved_by='autopilot'
                     AND status IN ('approved','sending')""",
                (("waiting for operator: " + reason)[:300],
                 _utcnow().isoformat(), convo_id),
            )
            await db.commit()
        return int(cursor.rowcount or 0)

    async def count_conversation_automatic_replies(self, convo_id: str) -> int:
        async with self._connect() as db:
            row = await (await db.execute(
                """SELECT COUNT(*) FROM outbox WHERE conversation_id=?
                   AND kind='reply' AND approved_by='autopilot'
                   AND status IN ('approved','sending','sent','unknown_delivery')""",
                (convo_id,),
            )).fetchone()
        return int(row[0] or 0)

    async def get_conversations_by_status(self, status: str) -> list[Conversation]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM conversations WHERE status = ? AND environment = ?", (status, self.environment)
            ) as cursor:
                rows = await cursor.fetchall()
                convos = []
                for r in rows:
                    d = dict(r)
                    d["thread"] = Conversation.thread_from_json(d.pop("thread_json"))
                    convos.append(Conversation(**d))
                return convos

    async def store_inbox_message(self, message: dict) -> tuple[str, bool]:
        """Persist before acknowledging; mailbox-scoped provider ID deduplicates sync."""
        mailbox_id = str(message.get("mailbox_id") or "")
        provider_id = str(message.get("provider_id") or "").strip()
        folder = str(message.get("folder") or "inbox").strip() or "inbox"
        if folder.upper() == "INBOX":
            folder = "inbox"
        uidvalidity = str(message.get("uidvalidity") or "").strip()
        provider_uid = str(message.get("uid") or "").strip()
        message_id = str(message.get("message_id") or "").strip()[:1000]
        normalized_message_id = _normalize_message_id(message_id)
        from_email = _norm(message.get("from_email"))
        if not provider_id or not from_email or "@" not in from_email:
            raise ValueError("inbox message needs a provider id and sender address")
        to_email = str(message.get("to_email") or "")[:1000]
        subject = str(message.get("subject") or "")[:1000]
        received_at = str(message.get("date") or "")[:100]
        in_reply_to = str(message.get("in_reply_to") or "")[:1000]
        thread_ref = str(message.get("thread_ref") or "")[:1000]
        body = str(message.get("body") or "")
        if len(body) > 50_000:
            body = body[:50_000]
        headers = message.get("headers") or {}
        if not isinstance(headers, dict):
            headers = {}
        headers = {
            str(key).lower(): value for key, value in headers.items()
            if isinstance(key, str)
        }
        allowed_headers = {
            key: str(headers[key])[:1000]
            for key in (
                "in-reply-to", "references", "auto-submitted", "x-autoreply",
                "x-autorespond", "x-autoresponse", "precedence",
            )
            if key in headers
        }
        if message.get("has_attachments"):
            allowed_headers["_rflow_attachment_status"] = "detected_not_stored"
        item_id = _new_id()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            has_imap_identity = bool(mailbox_id and folder and uidvalidity and provider_uid)
            if normalized_message_id and not has_imap_identity:
                candidates = await (await db.execute(
                    """SELECT id,message_id,from_email,to_email,subject,body,
                              in_reply_to,thread_ref
                       FROM inbox_messages
                       WHERE mailbox_id=? AND environment=? AND message_id!=''""",
                    (mailbox_id, self.environment),
                )).fetchall()
                for existing in candidates:
                    same_message = (
                        _normalize_message_id(existing[1]) == normalized_message_id
                        and _norm(existing[2]) == from_email
                        and _norm(existing[3]) == _norm(to_email)
                        and existing[4] == subject
                        and existing[5] == body
                        and existing[6] == in_reply_to
                        and existing[7] == thread_ref
                    )
                    if same_message:
                        await db.commit()
                        return str(existing[0]), False
            await db.execute(
                """INSERT OR IGNORE INTO inbox_messages
                   (id, mailbox_id, environment, provider_id, from_email, to_email, subject, body, message_id,
                    in_reply_to, thread_ref, received_at, is_bounce, headers_json, prospect_id,
                    conversation_id,folder,uidvalidity,uid)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    item_id, mailbox_id, self.environment, provider_id, from_email,
                    to_email, subject, body,
                    message_id,
                    in_reply_to, thread_ref, received_at,
                    int(bool(message.get("is_bounce"))),
                    json.dumps(allowed_headers),
                    str(message.get("prospect_id") or ""),
                    str(message.get("conversation_id") or ""),
                    folder, uidvalidity, provider_uid,
                ),
            )
            cursor = await db.execute(
                """SELECT id FROM inbox_messages
                   WHERE ((mailbox_id=? AND provider_id=?)
                      OR (mailbox_id=? AND folder=? AND uidvalidity=? AND uid=? AND uid!=''))
                     AND environment=?
                   ORDER BY CASE WHEN id=? THEN 0 ELSE 1 END LIMIT 1""",
                (
                    mailbox_id, provider_id, mailbox_id, folder, uidvalidity,
                    provider_uid, self.environment, item_id,
                ),
            )
            row = await cursor.fetchone()
            if row and row[0] == item_id:
                await db.execute(
                    """INSERT OR IGNORE INTO messages
                       (id,conversation_id,company_id,contact_id,prospect_id,direction,
                        mailbox_id,folder,provider_id,provider_uid,uidvalidity,message_id,
                        in_reply_to,references_header,from_email,to_email,subject,body,received_at)
                       VALUES (?,?,NULL,NULL,?,'inbound',?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        item_id, str(message.get("conversation_id") or ""),
                        str(message.get("prospect_id") or ""), mailbox_id, folder,
                        provider_id, provider_uid, uidvalidity, message_id,
                        in_reply_to,
                        str(headers.get("references") or "")[:2000],
                        from_email, to_email, subject, body, received_at,
                    ),
                )
            await db.commit()
        if not row:
            raise RuntimeError("inbox message insert could not be read back")
        return str(row[0]), row[0] == item_id

    async def get_imap_sync_state(self, mailbox_id: str, folder: str = "INBOX") -> dict | None:
        folder = "inbox" if folder.upper() == "INBOX" else folder
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                """SELECT mailbox_id,folder,uidvalidity,last_uid,sync_state,updated_at
                   FROM imap_sync_state WHERE mailbox_id=? AND folder=?""",
                (mailbox_id, folder),
            )).fetchone()
            return dict(row) if row else None

    async def advance_imap_sync_state(
        self, mailbox_id: str, folder: str, uidvalidity: str, last_uid: str,
    ) -> dict:
        """Advance an IMAP checkpoint monotonically, resetting on UIDVALIDITY change."""
        if not mailbox_id or not folder or not uidvalidity:
            raise ValueError("mailbox, folder, and UIDVALIDITY are required")
        folder = "inbox" if folder.upper() == "INBOX" else folder
        try:
            incoming_uid = int(last_uid)
        except (TypeError, ValueError) as exc:
            raise ValueError("IMAP UID must be a non-negative integer") from exc
        if incoming_uid < 0:
            raise ValueError("IMAP UID must be a non-negative integer")
        now = _utcnow().isoformat()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            current = await (await db.execute(
                """SELECT uidvalidity,last_uid FROM imap_sync_state
                   WHERE mailbox_id=? AND folder=?""",
                (mailbox_id, folder),
            )).fetchone()
            if current and current[0] == uidvalidity:
                try:
                    accepted_uid = max(int(current[1]), incoming_uid)
                except (TypeError, ValueError):
                    await db.rollback()
                    raise RuntimeError("stored IMAP UID checkpoint is corrupt")
            else:
                accepted_uid = incoming_uid
            await db.execute(
                """INSERT INTO imap_sync_state
                   (mailbox_id,folder,uidvalidity,last_uid,sync_state,updated_at)
                   VALUES (?,?,?,?,'ready',?)
                   ON CONFLICT(mailbox_id,folder) DO UPDATE SET
                     uidvalidity=excluded.uidvalidity,last_uid=excluded.last_uid,
                     sync_state='ready',updated_at=excluded.updated_at""",
                (mailbox_id, folder, uidvalidity, str(accepted_uid), now),
            )
            await db.commit()
        return {
            "mailbox_id": mailbox_id, "folder": folder,
            "uidvalidity": uidvalidity, "last_uid": str(accepted_uid),
        }

    async def record_inbound_conversation(
        self, prospect_id: str, content: str, *, mailbox_id: str = "",
        campaign_id: str = "", conversation_id: str = "",
        force_new: bool = False,
        intent: str = "unknown", needs_human: bool = True,
    ) -> str:
        """Append one persisted inbound message or create its first conversation."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = None
            if not force_new:
                if conversation_id:
                    query = "SELECT * FROM conversations WHERE id=? AND prospect_id=? AND environment=? LIMIT 1"
                    params = (conversation_id, prospect_id, self.environment)
                elif campaign_id:
                    query = """SELECT * FROM conversations WHERE prospect_id=? AND campaign_id=?
                               AND status IN ('open','needs_human') AND environment=?
                               ORDER BY updated_at DESC LIMIT 1"""
                    params = (prospect_id, campaign_id, self.environment)
                else:
                    query = """SELECT * FROM conversations WHERE prospect_id=?
                               AND status IN ('open','needs_human') AND environment=?
                               ORDER BY updated_at DESC LIMIT 1"""
                    params = (prospect_id, self.environment)
                async with db.execute(query, params) as cursor:
                    row = await cursor.fetchone()
        if row:
            data = dict(row)
            thread = Conversation.thread_from_json(data.get("thread_json"))
            thread.append(Message(sender="prospect", content=content[:50_000]))
            convo_id = data["id"]
            status = (
                "needs_human" if data.get("status") == "needs_human"
                else "needs_human" if needs_human else "open"
            )
            await self.update_conversation(
                convo_id, thread_json=json.dumps(
                    [item.model_dump(mode="json") for item in thread]),
                intent=intent, status=status,
                mailbox_id=mailbox_id,
            )
            return convo_id
        convo = Conversation(
            id="", prospect_id=prospect_id, campaign_id=campaign_id,
            channel="email", thread=[Message(sender="prospect", content=content[:50_000])],
            intent=intent, status="needs_human" if needs_human else "open",
        )
        convo_id = await self.add_conversation(convo)
        if mailbox_id:
            await self.update_conversation(convo_id, mailbox_id=mailbox_id)
        if needs_human:
            await _notify_operator("needs_human", convo_id, state=self)
        return convo_id

    async def count_open_conversations(self, prospect_id: str) -> int:
        async with self._connect() as db:
            row = await (await db.execute(
                """SELECT COUNT(*) FROM conversations WHERE prospect_id=?
                   AND status IN ('open','needs_human') AND environment=?""",
                (prospect_id, self.environment),
            )).fetchone()
        return int(row[0] or 0)

    async def get_inbox_message(self, message_id: str) -> dict | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT m.*, p.first_name, p.last_name, p.company, p.email AS prospect_email
                   FROM inbox_messages m LEFT JOIN prospects p
                     ON p.id=m.prospect_id AND p.environment=m.environment
                   WHERE m.id=? AND m.environment=?""",
                (message_id, self.environment),
            ) as cursor:
                row = await cursor.fetchone()
        if not row:
            return None
        item = dict(row)
        try:
            item["headers"] = json.loads(item.pop("headers_json") or "{}")
            item["analysis"] = json.loads(item.pop("analysis_json") or "{}")
        except (json.JSONDecodeError, TypeError):
            item["headers"], item["analysis"] = {}, {}
        item["attachment_status"] = item["headers"].get(
            "_rflow_attachment_status", "none"
        )
        item["attachment_notice"] = (
            "Attachments were detected but are not stored; review them in the original mailbox."
            if item["attachment_status"] == "detected_not_stored" else ""
        )
        return item

    async def latest_inbox_message_id(self, conversation_id: str) -> str:
        if not conversation_id:
            return ""
        async with self._connect() as db:
            row = await (await db.execute(
                """SELECT id FROM inbox_messages
                   WHERE conversation_id=? AND environment=?
                   ORDER BY created_at DESC,id DESC LIMIT 1""",
                (conversation_id, self.environment),
            )).fetchone()
        return str(row[0] or "") if row else ""

    async def list_inbox_messages(
        self, *, folder: str = "inbox", query: str = "", unread: bool = False,
        limit: int = 100, offset: int = 0,
    ) -> list[dict]:
        if folder not in ("inbox", "archived", "needs_attention"):
            raise ValueError("unknown inbox folder")
        conditions = ["lower(m.folder) = lower(?)", "m.environment = ?"]
        args: list = [folder, self.environment]
        if unread:
            conditions.append("m.is_read = 0")
        needle = query.strip()[:200]
        if needle:
            conditions.append(
                "(m.from_email LIKE ? OR m.subject LIKE ? OR m.body LIKE ? OR p.company LIKE ?)")
            like = f"%{needle}%"
            args.extend((like, like, like, like))
        args.extend((max(1, min(int(limit), 200)), max(0, int(offset))))
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT m.id, m.mailbox_id, m.from_email, m.to_email, m.subject, m.body, m.message_id,
                          m.in_reply_to, m.thread_ref, m.received_at, m.is_bounce, m.folder,
                          m.is_read, m.category, m.prospect_id, m.conversation_id,
                          m.processed, m.process_error, m.analysis_attempts, m.analysis_error,
                          m.headers_json,m.created_at, m.updated_at,
                          p.first_name, p.last_name, p.company, p.email AS prospect_email
                   FROM inbox_messages m LEFT JOIN prospects p
                     ON p.id=m.prospect_id AND p.environment=m.environment
                   WHERE """ + " AND ".join(conditions) +
                " ORDER BY COALESCE(NULLIF(m.received_at,''), "
                "CAST(m.created_at AS TEXT)) DESC LIMIT ? OFFSET ?",
                tuple(args),
            ) as cursor:
                rows = [dict(row) for row in await cursor.fetchall()]
        for item in rows:
            try:
                headers = json.loads(item.pop("headers_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                headers = {}
            item["attachment_status"] = headers.get(
                "_rflow_attachment_status", "none"
            )
            item["attachment_notice"] = (
                "Attachments were detected but are not stored; review them in the original mailbox."
                if item["attachment_status"] == "detected_not_stored" else ""
            )
        return rows

    async def list_inbox_analysis_candidates(self, limit: int = 50) -> list[dict]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT m.id, m.from_email
                   FROM inbox_messages m
                   LEFT JOIN prospects p
                     ON p.id=m.prospect_id AND p.environment=m.environment
                   WHERE m.processed=1 AND m.is_bounce=0
                     AND m.analysis_json='{}' AND m.analysis_attempts < 3
                     AND m.folder IN ('inbox','needs_attention')
                     AND m.environment=?
                     AND COALESCE(p.status, '') != 'opted_out'
                   ORDER BY COALESCE(NULLIF(m.received_at,''), m.created_at) ASC
                   LIMIT ?""",
                (self.environment, min(limit, 200)),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def begin_inbox_analysis(self, message_id: str, max_attempts: int = 3) -> int:
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer")
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                """SELECT analysis_attempts FROM inbox_messages
                   WHERE id=? AND environment=? AND processed=1 AND is_bounce=0
                     AND analysis_json='{}' AND analysis_attempts < ?""",
                (message_id, self.environment, max_attempts),
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                await db.rollback()
                return 0
            attempt = int(row[0]) + 1
            await db.execute(
                """UPDATE inbox_messages
                   SET analysis_attempts=?, analysis_error='', updated_at=?
                   WHERE id=? AND environment=?""",
                (attempt, _utcnow().isoformat(), message_id, self.environment),
            )
            await db.commit()
            return attempt

    async def set_inbox_message_processed(
        self, message_id: str, *, error: str = ""
    ) -> bool:
        async with self._connect() as db:
            cursor = await db.execute(
                """UPDATE inbox_messages
                   SET processed=?, process_error=?,
                       process_attempts=process_attempts+1, updated_at=?
                   WHERE id=? AND environment=?""",
                (int(not error), error[:500], _utcnow().isoformat(),
                 message_id, self.environment),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def reset_inbox_message_processing(self, message_id: str) -> bool:
        async with self._connect() as db:
            cursor = await db.execute(
                """UPDATE inbox_messages
                   SET process_attempts=0, process_error='', updated_at=?
                   WHERE id=? AND environment=? AND processed=0""",
                (_utcnow().isoformat(), message_id, self.environment),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def update_inbox_message(self, message_id: str, **fields) -> bool:
        allowed = {
            "folder", "is_read", "category", "analysis_json",
            "conversation_id", "prospect_id", "analysis_error",
        }
        if not fields or set(fields) - allowed:
            raise ValueError("invalid inbox message update")
        if "folder" in fields and fields["folder"] not in ("inbox", "archived", "needs_attention"):
            raise ValueError("unknown inbox folder")
        if "is_read" in fields:
            fields["is_read"] = int(bool(fields["is_read"]))
        if "analysis_error" in fields and (not isinstance(fields["analysis_error"], str) or len(fields["analysis_error"]) > 500):
                raise ValueError("analysis_error must be a string of at most 500 characters")
        fields["updated_at"] = _utcnow().isoformat()
        assignments = ", ".join(f"{key}=?" for key in fields)
        async with self._connect() as db:
            cursor = await db.execute(
                f"UPDATE inbox_messages SET {assignments} WHERE id=? AND environment=?",
                (*fields.values(), message_id, self.environment),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def record_inbox_reply_review(self, record: dict) -> None:
        """Persist one generation/review attempt without storing email content."""
        required = {
            "message_id", "attempt", "conversation_id", "generation_model",
            "review_model", "generation_prompt_version", "review_prompt_version",
            "category", "source_ids", "generation_status", "generation_confidence",
            "generation_summary", "generation_reason", "decision", "confidence",
            "checks", "issues", "required_changes",
            "reasoning_summary", "draft_sha256",
        }
        if not isinstance(record, dict) or set(record) != required:
            raise ValueError("invalid inbox reply review record")
        if (not isinstance(record["message_id"], str) or not record["message_id"]
                or isinstance(record["attempt"], bool)
                or not isinstance(record["attempt"], int) or record["attempt"] < 1
                or record["decision"] not in ("PASS", "REVIEW", "REJECT")):
            raise ValueError("invalid inbox reply review identity or decision")
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO inbox_reply_reviews
                   (message_id, attempt, conversation_id, generation_model, review_model,
                    generation_prompt_version, review_prompt_version, category,
                    source_ids_json, generation_status, generation_confidence,
                    generation_summary, generation_reason, decision, confidence, checks_json,
                    issues_json, required_changes_json, reasoning_summary, draft_sha256)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(message_id, attempt) DO UPDATE SET
                    conversation_id=excluded.conversation_id,
                    generation_model=excluded.generation_model,
                    review_model=excluded.review_model,
                    generation_prompt_version=excluded.generation_prompt_version,
                    review_prompt_version=excluded.review_prompt_version,
                    category=excluded.category,
                    source_ids_json=excluded.source_ids_json,
                    generation_status=excluded.generation_status,
                    generation_confidence=excluded.generation_confidence,
                    generation_summary=excluded.generation_summary,
                    generation_reason=excluded.generation_reason,
                    decision=excluded.decision,
                    confidence=excluded.confidence,
                    checks_json=excluded.checks_json,
                    issues_json=excluded.issues_json,
                    required_changes_json=excluded.required_changes_json,
                    reasoning_summary=excluded.reasoning_summary,
                    draft_sha256=excluded.draft_sha256""",
                (
                    record["message_id"], record["attempt"], record["conversation_id"],
                    record["generation_model"], record["review_model"],
                    record["generation_prompt_version"], record["review_prompt_version"],
                    record["category"], json.dumps(record["source_ids"], ensure_ascii=False),
                    record["generation_status"], record["generation_confidence"],
                    record["generation_summary"][:500], record["generation_reason"][:500],
                    record["decision"], record["confidence"],
                    json.dumps(record["checks"], ensure_ascii=False),
                    json.dumps(record["issues"], ensure_ascii=False),
                    json.dumps(record["required_changes"], ensure_ascii=False),
                    record["reasoning_summary"][:1000], record["draft_sha256"],
                ),
            )
            await db.commit()

    async def next_inbox_reply_review_attempt(self, message_id: str) -> int:
        async with self._connect() as db:
            row = await (await db.execute(
                "SELECT COALESCE(MAX(attempt), 0) + 1 FROM inbox_reply_reviews WHERE message_id=?",
                (message_id,),
            )).fetchone()
        return int(row[0])

    async def link_inbox_reply_review(
        self, message_id: str, outbox_id: str, *, pilot_eligible: bool = False,
        pilot_id: str = "",
    ) -> bool:
        if (not message_id or not outbox_id or not isinstance(pilot_eligible, bool)
                or not isinstance(pilot_id, str)
                or (pilot_eligible and not pilot_id)):
            raise ValueError("invalid inbox reply review link")
        async with self._connect() as db:
            cursor = await db.execute(
                """UPDATE inbox_reply_reviews
                   SET outbox_id=?, pilot_eligible=?, pilot_id=?
                   WHERE message_id=? AND attempt=(
                     SELECT MAX(attempt) FROM inbox_reply_reviews WHERE message_id=?)""",
                (outbox_id, int(pilot_eligible), pilot_id, message_id, message_id),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def list_inbox_reply_reviews(self, limit: int = 20) -> list[dict]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT r.message_id, r.attempt, r.conversation_id, r.generation_model,
                          r.review_model, r.generation_prompt_version, r.review_prompt_version,
                          r.category, r.source_ids_json, r.generation_status, r.decision,
                          r.generation_confidence, r.generation_summary, r.generation_reason,
                          r.confidence, r.checks_json, r.issues_json, r.required_changes_json,
                          r.reasoning_summary, r.draft_sha256, r.outbox_id,
                          r.operator_decision, r.pilot_eligible, r.smtp_result, r.sent_at,
                          r.created_at,
                          m.subject, m.folder
                   FROM inbox_reply_reviews r
                   LEFT JOIN inbox_messages m ON m.id=r.message_id
                   WHERE r.attempt=(
                     SELECT MAX(r2.attempt) FROM inbox_reply_reviews r2
                     WHERE r2.message_id=r.message_id)
                   ORDER BY r.created_at DESC LIMIT ?""",
                (max(1, min(int(limit), 100)),),
            ) as cursor:
                rows = [dict(row) for row in await cursor.fetchall()]
        for row in rows:
            for key, source in (
                ("source_ids", "source_ids_json"),
                ("checks", "checks_json"),
                ("issues", "issues_json"),
                ("required_changes", "required_changes_json"),
            ):
                try:
                    row[key] = json.loads(row.pop(source) or "[]")
                except (TypeError, json.JSONDecodeError):
                    row[key] = [] if key != "checks" else {}
        return rows

    async def inbox_reply_pilot_sent_count(self, pilot_id: str) -> int:
        if not pilot_id:
            return 0
        async with self._connect() as db:
            row = await (await db.execute(
                """SELECT COUNT(DISTINCT r.outbox_id)
                   FROM inbox_reply_reviews r JOIN outbox o ON o.id=r.outbox_id
                   WHERE r.pilot_eligible=1 AND r.pilot_id=?
                     AND o.status='sent' AND r.outbox_id != ''""",
                (pilot_id,),
            )).fetchone()
        return int(row[0] or 0)

    async def requeue_automatic_inbox_replies(self, reason: str) -> int:
        """Return queued guarded replies to manual review when their mode is disabled."""
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            rows = await (await db.execute(
                """SELECT id,conversation_id,campaign_id FROM outbox
                   WHERE kind='reply' AND status='approved'
                   AND approved_by='autopilot' AND campaign_id LIKE 'inbox:%'"""
            )).fetchall()
            now = _utcnow().isoformat()
            for outbox_id, _, _ in rows:
                await db.execute(
                    """UPDATE outbox SET status='pending_review', approved_by='',
                       error=?, updated_at=? WHERE id=? AND status='approved'
                       AND approved_by='autopilot'""",
                    (("waiting for your review: " + reason)[:300], now, outbox_id),
                )
                await db.execute(
                    """UPDATE inbox_reply_reviews SET operator_decision='returned_for_review'
                       WHERE outbox_id=?""", (outbox_id,),
                )
            await db.commit()
        for _, conversation_id, campaign_id in rows:
            if conversation_id:
                await self.set_conversation_automation_state(
                    conversation_id, "awaiting_operator",
                    message_id=str(campaign_id).removeprefix("inbox:"),
                    actor="operator_center", reason=reason,
                    expected_states={"processing", "auto_reply_pending"},
                )
                await self.update_conversation(conversation_id, status="needs_human")
        return len(rows)

    async def hold_automatic_inbox_reply(
        self, outbox_id: str, reason: str, *, attempt_id: str | None = None,
    ) -> bool:
        postgres = storage.manages_schema(self.db_path)
        if postgres and (not isinstance(attempt_id, str) or not attempt_id):
            raise ValueError("A PostgreSQL attempt ID is required")
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await db.execute(
                    "UPDATE outbox SET status='pending_review', approved_by='', "
                    + ("delivery_state='pending_review', " if postgres else "")
                    + """error=?, updated_at=? WHERE id=? AND kind='reply'
                         AND environment=? AND status='sending' AND approved_by='autopilot'"""
                    + (""" AND EXISTS (SELECT 1 FROM outbox_attempts
                           WHERE id=? AND outbox_id=? AND status='claimed')""" if postgres else ""),
                    (("waiting for your review: " + reason)[:300],
                     _utcnow().isoformat(), outbox_id, self.environment,
                     *((attempt_id, outbox_id) if postgres else ())),
                )
                if cursor.rowcount:
                    if postgres and not await self._release_postgres_outbox_attempt(
                        db, outbox_id, attempt_id,
                    ):
                        raise RuntimeError("Outbox attempt changed during release")
                    await db.execute(
                        """UPDATE inbox_reply_reviews SET operator_decision='returned_for_review'
                           WHERE outbox_id=?""", (outbox_id,),
                    )
                await db.commit()
                return cursor.rowcount == 1
            except Exception:
                await db.rollback()
                raise

    async def record_inbox_sync(
        self, mailbox_id: str, *, status: str, received_count: int = 0, error: str = ""
    ) -> str:
        if status not in ("completed", "failed"):
            raise ValueError("sync status must be completed or failed")
        run_id = _new_id()
        now = _utcnow().isoformat()
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO inbox_sync_runs
                   (id, mailbox_id, status, received_count, error, completed_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (run_id, mailbox_id or "", status, max(0, int(received_count)),
                 str(error)[:500], now),
            )
            await db.commit()
        return run_id

    async def latest_inbox_sync_runs(self, limit: int = 20) -> list[dict]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM inbox_sync_runs ORDER BY started_at DESC LIMIT ?",
                (max(1, min(int(limit), 100)),),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def save_knowledge_entry(
        self, entry_id: str, title: str, category: str, content: str,
        *, source_ref: str = "", source_path: str = "",
        source_section: str = "", source_sha256: str = "", ingested_at: str = "",
        change_actor: str = "operator",
        claim_classification: str = "unknown",
    ) -> str:
        title, category, content = title.strip(), category.strip().lower(), content.strip()
        source_ref = source_ref.strip()
        change_actor = str(change_actor).strip()
        claim_classification = claim_classification.strip().lower()
        valid_classifications = {"confirmed", "conditional", "aspiration", "requires_human", "unknown"}
        if claim_classification not in valid_classifications:
            raise ValueError("invalid claim_classification")
        if not title or len(title) > 200 or not category or len(category) > 50:
            raise ValueError("knowledge title or category is invalid")
        if not content or len(content) > 20_000:
            raise ValueError("knowledge content must be between 1 and 20000 characters")
        if not source_ref or len(source_ref) > 1000:
            raise ValueError("knowledge source reference is required")
        if not change_actor or len(change_actor) > 200:
            raise ValueError("knowledge change actor must be between 1 and 200 characters")
        entry_id = entry_id.strip() if entry_id else _new_id()
        now = _utcnow().isoformat()
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT * FROM knowledge_entries WHERE id=?", (entry_id,),
            ) as cursor:
                previous = await cursor.fetchone()
            if previous and (
                previous["title"] != title
                or previous["category"] != category
                or previous["content"] != content
                or previous["source_ref"] != source_ref
                or previous["source_path"] != source_path.strip()
                or previous["source_section"] != source_section.strip()
                or previous["source_sha256"] != source_sha256.strip()
                or previous["claim_classification"] != claim_classification
            ):
                await self._append_knowledge_review_history(
                    db, previous, "edited", change_actor,
                    "Entry edited; prior version retained.",
                )
            await db.execute(
                """INSERT INTO knowledge_entries
                   (id,title,category,content,approved,updated_at,source_ref,source_path,
                    source_section,source_sha256,ingested_at,verification_status,
                    review_status,reviewed_at,reviewed_by,claim_classification)
                   VALUES (?,?,?,?,0,?,?,?,?,?,?,'unverified','pending','','',?)
                   ON CONFLICT(id) DO UPDATE SET title=excluded.title,
                   category=excluded.category, content=excluded.content,
                   approved=0, updated_at=excluded.updated_at,
                   source_ref=excluded.source_ref, source_path=excluded.source_path,
                   source_section=excluded.source_section, source_sha256=excluded.source_sha256,
                   ingested_at=excluded.ingested_at,
                   verification_status='unverified', review_status='pending',
                   reviewed_at='', reviewed_by='', claim_classification=excluded.claim_classification""",
                (
                    entry_id, title, category, content, now, source_ref,
                    source_path.strip(), source_section.strip(), source_sha256.strip(),
                    ingested_at.strip() or now, claim_classification,
                ),
            )
            await db.commit()
        return entry_id

    async def stage_knowledge_entry(
        self, entry_id: str, title: str, category: str, content: str, *,
        source_ref: str, source_path: str, source_section: str,
        source_sha256: str, ingested_at: str,
        claim_classification: str = "unknown",
    ) -> bool:
        title, category, content = title.strip(), category.strip().lower(), content.strip()
        source_ref = source_ref.strip()
        source_path = source_path.strip()
        source_section = source_section.strip()
        source_sha256 = source_sha256.strip()
        claim_classification = claim_classification.strip().lower()
        valid_classifications = {"confirmed", "conditional", "aspiration", "requires_human", "unknown"}
        if claim_classification not in valid_classifications:
            raise ValueError("invalid claim_classification")
        if not title or len(title) > 200 or not category or len(category) > 50:
            raise ValueError("knowledge title or category is invalid")
        if not content or len(content) > 20_000:
            raise ValueError("knowledge content must be between 1 and 20000 characters")
        if (not source_ref or len(source_ref) > 1000 or not source_path
                or not source_sha256 or not re.fullmatch(r"[a-f0-9]{64}", source_sha256)):
            raise ValueError("staged knowledge needs a traceable source")
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                """INSERT OR IGNORE INTO knowledge_entries
                   (id,title,category,content,approved,updated_at,source_ref,source_path,
                    source_section,source_sha256,ingested_at,verification_status,
                    review_status,claim_classification)
                   VALUES (?,?,?,?,0,?,?,?,?,?,?,'unverified','pending',?)""",
                (
                    entry_id, title, category, content, _utcnow().isoformat(),
                    source_ref, source_path, source_section, source_sha256, ingested_at,
                    claim_classification,
                ),
            )
            await db.commit()
            return cursor.rowcount == 1

    @staticmethod
    async def _append_knowledge_review_history(
        db, entry, decision: str, reviewed_by: str, note: str,
        verification_status: str | None = None,
        reviewed_at: str | None = None,
    ) -> None:
        content = str(entry["content"] or "")
        await db.execute(
            """INSERT INTO knowledge_review_history
               (id,entry_id,decision,reviewed_by,reviewed_at,note,title,category,
                content,content_sha256,source_ref,source_path,source_section,
                source_sha256,verification_status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                _new_id(), entry["id"], decision, reviewed_by,
                reviewed_at or _utcnow().isoformat(), note, entry["title"], entry["category"],
                content, hashlib.sha256(content.encode("utf-8")).hexdigest(),
                entry["source_ref"], entry["source_path"], entry["source_section"],
                entry["source_sha256"],
                verification_status or entry["verification_status"],
            ),
        )

    async def review_knowledge_entry(
        self, entry_id: str, decision: str, *,
        verification_status: str = "unverified",
        reviewed_by: str = "operator", note: str = "",
        source_root: str | Path | None = None,
    ) -> bool:
        if decision not in ("approved", "rejected", "needs_revision", "pending"):
            raise ValueError("knowledge review decision is invalid")
        if decision == "approved" and verification_status not in (
            "operator_verified", "external_source_verified",
        ):
            raise ValueError("knowledge must be verified before approval")
        reviewed_by, note = str(reviewed_by).strip(), str(note).strip()
        if not reviewed_by or len(reviewed_by) > 200:
            raise ValueError("reviewer name must be between 1 and 200 characters")
        if len(note) > 2000:
            raise ValueError("review note must be at most 2000 characters")
        approved = int(decision == "approved")
        now = _utcnow().isoformat()
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT * FROM knowledge_entries WHERE id=? AND source_ref != ''",
                (entry_id,),
            ) as cursor:
                entry = await cursor.fetchone()
            if entry is None:
                await db.rollback()
                return False
            if decision == "approved" and source_root is not None and entry["source_path"]:
                from rflow.knowledge_ingest import knowledge_source_is_current

                if not knowledge_source_is_current(dict(entry), Path(source_root)):
                    await db.rollback()
                    return False
            verification = (
                verification_status if decision == "approved"
                else entry["verification_status"]
            )
            await self._append_knowledge_review_history(
                db, entry, decision, reviewed_by, note, verification,
            )
            cursor = await db.execute(
                """UPDATE knowledge_entries
                   SET approved=?, review_status=?, verification_status=?,
                       reviewed_at=?, reviewed_by=?, updated_at=?
                   WHERE id=? AND source_ref != ''""",
                (
                    approved, decision, verification, now, reviewed_by, now, entry_id,
                ),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def list_knowledge_entries(self, *, approved_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM knowledge_entries"
        if approved_only:
            sql += " WHERE approved=1"
        sql += " ORDER BY category, title"
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def list_knowledge_review_history(self) -> list[dict]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM knowledge_review_history "
                "ORDER BY reviewed_at, id",
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def delete_knowledge_entry(self, entry_id: str) -> bool:
        async with self._connect() as db:
            cursor = await db.execute("DELETE FROM knowledge_entries WHERE id=?", (entry_id,))
            await db.commit()
            return cursor.rowcount == 1

    async def update_conversation(self, convo_id: str, **kwargs):
        """Update whitelisted conversation columns atomically (bumps updated_at)."""
        if not kwargs:
            return
        invalid = set(kwargs) - _CONVERSATION_COLUMNS
        if invalid:
            raise ValueError(f"Invalid conversation column(s): {sorted(invalid)}")
        set_clause = ", ".join(f"{key} = ?" for key in kwargs)
        notify_human = False
        async with self._connect() as db:
            if kwargs.get("status") == "needs_human":
                previous = await (await db.execute(
                    "SELECT status FROM conversations WHERE id=? AND environment=?", (convo_id, self.environment),
                )).fetchone()
                notify_human = bool(previous and previous[0] != "needs_human")
            await db.execute(
                f"UPDATE conversations SET {set_clause}, updated_at = ? WHERE id = ? AND environment = ?",
                (*kwargs.values(), _utcnow().isoformat(), convo_id, self.environment),
            )
            await db.commit()
        if notify_human:
            await _notify_operator("needs_human", convo_id, state=self)

    # ── Actions Log ──

    async def log_action(self, action_type: str, agent: str, details: dict | None = None):
        async with self._connect() as db:
            try:
                await db.execute(
                    "INSERT INTO actions (id, action_type, agent, details_json, environment) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (_new_id(), action_type, agent, json.dumps(details or {}),
                     self.environment),
                )
            except Exception:
                # Pre-v63 database (column not migrated yet): legacy insert.
                await db.execute(
                    "INSERT INTO actions (id, action_type, agent, details_json) VALUES (?, ?, ?, ?)",
                    (_new_id(), action_type, agent, json.dumps(details or {})),
                )
            await db.commit()

    async def record_company_fit_score(self, company_id: str, explanation: dict) -> bool:
        """Append a score snapshot only when its evidence-backed content changes."""
        return bool(await self.record_company_fit_scores([(company_id, explanation)]))

    async def record_company_fit_scores(self, scores: list[tuple[str, dict]]) -> int:
        """Batch and deduplicate evidence-based fit snapshots in the audit log."""
        prepared = {}
        for company_id, explanation in scores:
            if not company_id or not isinstance(explanation, dict):
                raise ValueError("each score needs a company ID and explanation")
            payload = json.dumps(
                explanation, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            )
            if len(payload) > 12000:
                raise ValueError("company score explanation exceeds the audit record size limit")
            prepared[company_id] = (
                hashlib.sha256(payload.encode("utf-8")).hexdigest(),
                json.dumps({
                    "company_id": company_id,
                    "explanation": explanation,
                }, ensure_ascii=False, sort_keys=True),
            )
        if not prepared:
            return 0
        async with self._connect() as db:
            await db.execute("BEGIN" if storage.manages_schema(self.db_path) else "BEGIN IMMEDIATE")
            changed = 0
            for company_id, (revision, details) in prepared.items():
                key = "company_fit_revision:" + company_id
                row = await (await db.execute(
                    "SELECT value FROM settings WHERE key=?", (key,),
                )).fetchone()
                if row and row[0] == revision:
                    continue
                record = json.loads(details)
                record["score_revision"] = revision
                await db.execute(
                    "INSERT INTO actions (id,action_type,agent,details_json) VALUES (?,?,?,?)",
                    (_new_id(), "company_fit_scored", "system",
                     json.dumps(record, ensure_ascii=False, sort_keys=True)),
                )
                await db.execute(
                    """INSERT INTO settings (key,value,updated_at) VALUES (?,?,?)
                       ON CONFLICT(key) DO UPDATE SET
                       value=excluded.value,updated_at=excluded.updated_at""",
                    (key, revision, _utcnow().isoformat()),
                )
                changed += 1
            await db.commit()
        return changed

    async def record_sales_handoff(
        self, event_id: str, conversation_id: str, message_id: str,
        agent: str, summary: dict,
    ) -> None:
        """Persist one updatable, idempotent handoff brief in the actions log."""
        if not event_id or not isinstance(summary, dict):
            raise ValueError("sales handoff needs a stable event id and summary")
        details = json.dumps({
            "conversation_id": str(conversation_id or ""),
            "message_id": str(message_id or ""),
            "summary": summary,
        }, ensure_ascii=False)
        if len(details) > 16000:
            raise ValueError("sales handoff summary is too large")
        identity = (
            "conversation:" + str(conversation_id)
            if conversation_id else "event:" + event_id
        )
        action_id = "sales_handoff_" + hashlib.sha256(
            ("sales_handoff\0" + identity).encode("utf-8")
        ).hexdigest()
        async with self._connect() as db:
            if conversation_id:
                async with db.execute(
                    """SELECT id FROM actions
                       WHERE action_type='sales_handoff_requested'
                         AND json_valid(details_json)
                         AND json_extract(details_json, '$.conversation_id')=?
                       ORDER BY created_at DESC LIMIT 1""",
                    (str(conversation_id),),
                ) as cursor:
                    existing = await cursor.fetchone()
                if existing:
                    action_id = str(existing[0])
            await db.execute(
                """INSERT INTO actions (id, action_type, agent, details_json)
                   VALUES (?, 'sales_handoff_requested', ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     action_type=excluded.action_type,
                     agent=excluded.agent,
                     details_json=excluded.details_json""",
                (action_id, agent, details),
            )
            await db.commit()

    async def get_sales_handoff(self, conversation_id: str) -> dict | None:
        """Return the latest persisted handoff for a conversation, if any."""
        if not conversation_id:
            return None
        async with self._connect() as db, db.execute(
            """SELECT details_json FROM actions
                   WHERE action_type='sales_handoff_requested'
                     AND json_valid(details_json)
                     AND json_extract(details_json, '$.conversation_id')=?
                   ORDER BY created_at DESC LIMIT 1""",
            (str(conversation_id),),
        ) as cursor:
            row = await cursor.fetchone()
        if not row:
            return None
        try:
            details = json.loads(row[0] or "{}")
        except (json.JSONDecodeError, TypeError):
            return None
        return details if isinstance(details, dict) else None

    @staticmethod
    def _inbound_reply_action_id(reply_key: str) -> str:
        digest = hashlib.sha256(reply_key.encode("utf-8")).hexdigest()
        return "inbound_reply_" + digest

    async def inbound_reply_logged(self, reply_key: str) -> bool:
        if not reply_key:
            return False
        async with self._connect() as db:
            row = await (await db.execute(
                "SELECT 1 FROM actions WHERE id=?",
                (self._inbound_reply_action_id(reply_key),),
            )).fetchone()
            return row is not None

    async def log_inbound_reply_once(self, reply_key: str, intent: str) -> bool:
        """Record one handled inbound reply, keyed without storing provider IDs."""
        if not reply_key:
            return False
        async with self._connect() as db:
            cursor = await db.execute(
                "INSERT OR IGNORE INTO actions (id, action_type, agent, details_json) "
                "VALUES (?, 'inbound_reply', 'handler', ?)",
                (self._inbound_reply_action_id(reply_key),
                 json.dumps({"intent": intent})),
            )
            await db.commit()
            return cursor.rowcount == 1

    # ── Analytics ──

    async def get_campaign_stats(self) -> list[dict]:
        """Get performance stats for each campaign (one indexed pass over conversations)."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT c.id, c.name, c.status, c.prospect_ids_json,
                          COUNT(v.id) as reply_count,
                          SUM(CASE WHEN v.intent = 'interested' THEN 1 ELSE 0 END) as interested_count,
                          SUM(CASE WHEN v.intent = 'objection' THEN 1 ELSE 0 END) as objection_count,
                          SUM(CASE WHEN v.intent = 'not_interested' THEN 1 ELSE 0 END) as not_interested_count
                   FROM campaigns c
                   LEFT JOIN conversations v ON v.campaign_id = c.id AND v.environment = ?
                   WHERE c.status IN ('active', 'completed') AND c.environment = ?
                   GROUP BY c.id
                   ORDER BY c.created_at DESC""",
                (self.environment, self.environment)
            ) as cursor:
                rows = await cursor.fetchall()
                stats = []
                for r in rows:
                    d = dict(r)
                    for key in ("interested_count", "objection_count", "not_interested_count"):
                        d[key] = d[key] or 0
                    prospect_ids = json.loads(d.get("prospect_ids_json") or "[]")
                    d["leads_count"] = len(prospect_ids)
                    d["reply_rate"] = (
                        round(d["reply_count"] / len(prospect_ids) * 100, 1)
                        if prospect_ids else 0
                    )
                    stats.append(d)
                return stats

    async def get_intent_distribution(self) -> dict[str, int]:
        """Count conversations by intent."""
        async with self._connect() as db:
            async with db.execute(
                "SELECT intent, COUNT(*) FROM conversations WHERE intent != '' AND environment = ? GROUP BY intent", (self.environment,)
            ) as cursor:
                rows = await cursor.fetchall()
                return {row[0]: row[1] for row in rows}

    async def get_stage_distribution(self) -> dict[str, int]:
        """Count conversations by sales stage."""
        async with self._connect() as db, db.execute(
            "SELECT stage, COUNT(*) FROM conversations WHERE stage != '' AND environment = ? GROUP BY stage", (self.environment,)
        ) as cursor:
            rows = await cursor.fetchall()
            return {row[0]: row[1] for row in rows}

    # ── Usage Tracking ──

    async def get_usage_today(self, provider: str = "claude") -> int:
        """Brain calls made today on one provider's subscription."""
        column = _USAGE_LOG_COLUMN[provider]
        today = date.today().isoformat()
        async with self._connect() as db, db.execute(
            f"SELECT {column} FROM usage_log WHERE date = ?", (today,)
        ) as cursor:
            row = await cursor.fetchone()
            return (row[0] or 0) if row else 0

    async def increment_usage(self, provider: str = "claude"):
        column = _USAGE_LOG_COLUMN[provider]
        today = date.today().isoformat()
        async with self._connect() as db:
            await db.execute(
                f"""INSERT INTO usage_log (id, date, {column})
                   VALUES (?, ?, 1)
                   ON CONFLICT(date) DO UPDATE SET {column} = {column} + 1""",
                (_new_id(), today),
            )
            await db.commit()

    # ── Per-call usage accounting (usage_events) ──

    async def record_usage_event(
        self,
        *,
        agent: str = "",
        task: str = "",
        session_id: str = "",
        request_key: str = "",
        model: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        cost_usd: float = 0.0,
        duration_ms: int = 0,
        num_turns: int = 0,
        is_error: bool = False,
        source: str = "result_json",
        created_at: str | None = None,
        provider: str = "claude",
    ) -> bool:
        """Insert one usage row (one model within one brain call).

        Returns False when the row was skipped as a duplicate (request_key
        uniqueness makes transcript reconciliation idempotent).
        """
        if provider not in BRAIN_PROVIDERS:
            raise ValueError(f"unknown brain provider: {provider!r}")
        async with self._connect() as db:
            cursor = await db.execute(
                """INSERT OR IGNORE INTO usage_events
                   (id, created_at, agent, task, session_id, request_key, model,
                    input_tokens, output_tokens, cache_read_tokens,
                    cache_creation_tokens, cost_usd, duration_ms, num_turns,
                    is_error, source, provider)
                   VALUES (?, COALESCE(?, CURRENT_TIMESTAMP), ?, ?, ?, ?, ?,
                           ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    _new_id(), created_at, agent, task, session_id, request_key,
                    model, int(input_tokens or 0), int(output_tokens or 0),
                    int(cache_read_tokens or 0), int(cache_creation_tokens or 0),
                    float(cost_usd or 0.0), int(duration_ms or 0),
                    int(num_turns or 0), 1 if is_error else 0, source, provider,
                ),
            )
            await db.commit()
            return cursor.rowcount > 0

    _USAGE_SUM = (
        "COUNT(DISTINCT CASE WHEN session_id != '' THEN session_id ELSE id END) AS calls, "
        "SUM(input_tokens) AS input_tokens, "
        "SUM(output_tokens) AS output_tokens, "
        "SUM(cache_read_tokens) AS cache_read_tokens, "
        "SUM(cache_creation_tokens) AS cache_creation_tokens, "
        "SUM(cost_usd) AS cost_usd"
    )

    @staticmethod
    def _usage_row_to_dict(row: aiosqlite.Row) -> dict:
        d = dict(row)
        for key, value in d.items():
            if value is None and key != "period":
                d[key] = 0
        if "cost_usd" in d:
            d["cost_usd"] = round(float(d["cost_usd"] or 0.0), 6)
        return d

    async def _usage_grouped(self, group_expr: str, alias: str, days: int) -> list[dict]:
        sql = (
            f"SELECT {group_expr} AS {alias}, {self._USAGE_SUM} "
            f"FROM usage_events "
            f"WHERE created_at >= datetime('now', ?) "
            f"GROUP BY {alias} ORDER BY cost_usd DESC"
        )
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, (f"-{int(days)} days",)) as cursor:
                return [self._usage_row_to_dict(r) for r in await cursor.fetchall()]

    async def usage_by_agent(self, days: int = 30) -> list[dict]:
        return await self._usage_grouped(
            "CASE WHEN agent = '' THEN 'other' ELSE agent END", "agent", days
        )

    async def usage_by_task(self, days: int = 30) -> list[dict]:
        return await self._usage_grouped(
            "CASE WHEN task = '' THEN 'other' ELSE task END", "task", days
        )

    async def usage_by_model(self, days: int = 30) -> list[dict]:
        return await self._usage_grouped(
            "CASE WHEN model = '' THEN 'unknown' ELSE model END", "model", days
        )

    async def usage_by_provider(self, days: int = 30) -> list[dict]:
        return await self._usage_grouped("provider", "provider", days)

    async def usage_by_day(self, days: int = 30) -> list[dict]:
        sql = (
            f"SELECT date(created_at) AS day, {self._USAGE_SUM} "
            f"FROM usage_events "
            f"WHERE created_at >= datetime('now', ?) "
            f"GROUP BY day ORDER BY day ASC"
        )
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, (f"-{int(days)} days",)) as cursor:
                return [self._usage_row_to_dict(r) for r in await cursor.fetchall()]

    async def usage_totals(self) -> dict:
        """Rollups for today / last 7 days / last 30 days (UTC)."""
        totals = {}
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            for label, where in (
                ("today", "date(created_at) = date('now')"),
                ("week", "created_at >= datetime('now', '-7 days')"),
                ("month", "created_at >= datetime('now', '-30 days')"),
            ):
                async with db.execute(
                    f"SELECT {self._USAGE_SUM} FROM usage_events WHERE {where}"
                ) as cursor:
                    row = await cursor.fetchone()
                    totals[label] = self._usage_row_to_dict(row) if row else {}
        return totals

    # ── Summary for Decision Making ──

    async def get_state_summary(self) -> dict:
        prospect_counts = await self.count_prospects_by_status()
        today = date.today().isoformat()
        async with self._connect() as db:
            async with db.execute(
                """SELECT
                     SUM(CASE WHEN status = 'draft' THEN 1 ELSE 0 END),
                     SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END)
                   FROM campaigns WHERE environment = ?""", (self.environment,)
            ) as cursor:
                row = await cursor.fetchone()
                draft_campaigns = row[0] or 0
                active_campaigns = row[1] or 0
            async with db.execute(
                "SELECT COUNT(*) FROM conversations WHERE status = 'open' AND environment = ?", (self.environment,)
            ) as cursor:
                open_conversations = (await cursor.fetchone())[0]
            async with db.execute(
                "SELECT COUNT(*) FROM conversations WHERE status = 'needs_human' AND intent = 'ooo' AND environment = ?", (self.environment,)
            ) as cursor:
                auto_reply_handoffs = (await cursor.fetchone())[0]
            async with db.execute(
                "SELECT claude_calls, codex_calls FROM usage_log WHERE date = ?", (today,)
            ) as cursor:
                usage_row = await cursor.fetchone()
                usage_today = (usage_row[0] or 0) if usage_row else 0
                codex_today = (usage_row[1] or 0) if usage_row else 0

        return {
            "prospects": prospect_counts,
            # The 'new' prospects the Writer can act on. A guessed or invalid
            # address stays 'new' forever, so deciding from the raw count
            # would keep choosing write_campaign with nothing to write.
            "writable_prospects": await self.count_writable_prospects(),
            # Unusable ones found in the last day: the heartbeat pauses
            # prospecting for the day when these alone fill the backlog.
            "recent_unusable_prospects": await self.count_recent_unusable_prospects(),
            "draft_campaigns": draft_campaigns,
            "active_campaigns": active_campaigns,
            # The kill switch: native sending stages nothing while it's set.
            "sending_paused": bool(await self.get_setting("sending_paused")),
            "open_conversations": open_conversations,
            "auto_reply_handoffs": auto_reply_handoffs,
            "usage_today": usage_today,  # Claude calls (kept for compatibility)
            "usage_today_by_provider": {"claude": usage_today, "codex": codex_today},
            # Companies discovered but not yet read. The heartbeat profiles
            # these every cycle — it is free, so it never competes with the
            # Claude budget the rest of the loop is rationing.
            "unprofiled": await self.count_companies_needing_profile(),
        }
