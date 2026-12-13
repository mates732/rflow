"""Opt-in, evidence-only Czech outreach. A public address is not consent."""

import hashlib
import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, StrictBool, field_validator, model_validator

from rflow.collectors.business_contacts import folded
from rflow.config import compliance_of, live_do_not_contact
from rflow.gate import EMAIL_RE, do_not_contact_match
from rflow.integrations import email_finder
from rflow.operator_identity import OperatorIdentityError, read_primary_operator

logger = logging.getLogger("rflow.outreach")
SUBJECT = "Obchodní sdělení: telefonní recepce"


@dataclass(frozen=True)
class SendPermit:
    state: Any
    item_id: str
    prospect_id: str


@dataclass(frozen=True)
class AcquisitionState:
    contact_found: bool
    email_verification: str
    contact_authorization: str
    content_review: str
    dispatch: str


def fresh_timestamp(ts: str | None) -> bool:
    """True if timestamp is within 7 days."""
    if not ts:
        return False
    try:
        dt = _as_utc(ts)
    except (TypeError, ValueError):
        return False
    age = datetime.now(UTC) - dt
    return timedelta(0) <= age < timedelta(days=7)


def _as_utc(value: datetime | str) -> datetime:
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(parsed, datetime):
        raise TypeError("timestamp must be a datetime or ISO-formatted string")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def verifier_evidence_key(company_id: str, email: str) -> str:
    """Settings key for storing verifier evidence."""
    h = hashlib.sha256(f"{company_id}:{email}".encode()).hexdigest()[:16]
    return f"evidence:{company_id}:{email}:{h}"


def config_digest(config) -> str:
    """Digest of acquisition-relevant config for change detection."""
    h = hashlib.sha256()
    for key in [
        "compliance.czech_outreach.verifier",
        "compliance.czech_outreach.processor_reviewed",
        "compliance.czech_outreach.processor_evidence_ref",
        "compliance.czech_outreach.legal_name",
        "compliance.czech_outreach.value_proposition",
        "compliance.czech_outreach.registration_id",
        "compliance.czech_outreach.identification_reviewed",
        "compliance.czech_outreach.privacy_url",
        "compliance.czech_outreach.reviewed_sending.enabled",
        "persona.email",
        "channels.email.enabled",
        "channels.email.provider",
        "channels.email.require_approval",
        "channels.email.max_daily_sends",
        "compliance.postal_address",
        "compliance.opt_out_line",
        "icp.industries",
        "icp.geography",
        "icp.country_code",
        "icp.language_code",
    ]:
        try:
            val = config
            for part in key.split("."):
                val = getattr(val, part)
            h.update(str(val).encode())
        except AttributeError:
            h.update(b"missing")
    if compliance_of(config).czech_outreach.allow_missing_postal_address:
        h.update(b"czech_outreach.allow_missing_postal_address=True")
    if not compliance_of(config).czech_outreach.require_processor_review:
        h.update(b"czech_outreach.require_processor_review=False")
    if not compliance_of(config).czech_outreach.require_recipient_authorization:
        h.update(b"czech_outreach.require_recipient_authorization=False")
    if not compliance_of(config).czech_outreach.require_recipient_identity_review:
        h.update(b"czech_outreach.require_recipient_identity_review=False")
    return h.hexdigest()


def single_operator_mode(state) -> bool:
    """Whether this local installation is pinned to one human reviewer."""
    try:
        return bool(read_primary_operator(state.db_path))
    except OperatorIdentityError:
        return True


def fresh_activation(evidence) -> bool:
    """True if activation is still within its validity window."""
    if not evidence:
        return False
    now = datetime.now(UTC)
    try:
        granted = _as_utc(evidence.granted_at)
        expires = _as_utc(evidence.expires_at)
    except (AttributeError, ValueError, TypeError):
        return False
    return granted <= now <= expires


def _czech_targeting(config) -> bool:
    icp = getattr(config, "icp", None)
    if not icp:
        return False
    if str(getattr(icp, "country_code", "") or "").strip().upper() == "CZ":
        return True
    if str(getattr(icp, "language_code", "") or "").strip().lower() == "cs":
        return True
    locations = getattr(icp, "geography", None) or []
    return any(
        re.search(r"\b(?:czech republic|ceska republika|cesko|praha|prague)\b",
                  folded(str(location)))
        for location in locations
    )


def enabled(config) -> bool:
    """Whether strict Czech-outreach safeguards apply to this installation."""
    strict = compliance_of(config).czech_outreach
    if strict.bypass:
        return False
    return bool(
        strict.enabled
        or getattr(config, "_czech_policy_required", False)
        or _czech_targeting(config)
    )


def configuration_problems(config, *, for_draft: bool = False) -> list[str]:
    """Return actionable configuration blockers for strict Czech outreach."""
    problems = []
    strict = compliance_of(config).czech_outreach
    if not enabled(config):
        return problems
    if not strict.enabled and not getattr(config, "_czech_policy_required", False):
        problems.append("Czech outreach policy is mandatory for the configured targeting.")
    compliance = compliance_of(config)
    if not compliance.opt_out_line.strip():
        problems.append("A clear opt-out line is required before Czech outreach.")
    email = getattr(getattr(config, "channels", None), "email", None)
    if email is None or (not for_draft and not getattr(email, "enabled", False)):
        problems.append("The email channel must be enabled for Czech outreach.")
    elif getattr(email, "provider", "") != "smtp":
        problems.append("Czech outreach requires the single-use SMTP/IMAP send permit.")
    elif (getattr(email, "max_daily_sends", 0) > 5
          and not strict.reviewed_sending.enabled):
        problems.append("Unreviewed Czech outreach is limited to five messages per day.")
    if (strict.reviewed_sending.enabled and not getattr(email, "require_approval", False)
            and not for_draft):
        problems.append("reviewed sending requires human outbox approval")
    return problems


def sender_problem(provider, config) -> str | None:
    """Ensure strict outreach uses the configured primary mailbox identity."""
    email = getattr(getattr(config, "channels", None), "email", None)
    if email is None:
        return "email channel is not configured"
    if getattr(provider, "name", "") != getattr(email, "provider", ""):
        return "sending provider does not match the configured email provider"
    if getattr(provider, "main_mailbox", True) is False:
        return "strict outreach cannot use an alternate mailbox identity"
    identity = getattr(provider, "identity", None)
    configured_address = str(getattr(getattr(config, "persona", None), "email", "") or "").strip().lower()
    actual_address = str(getattr(identity, "address", "") or "").strip().lower()
    if not configured_address or actual_address != configured_address:
        return "sending identity does not match the configured sender"
    is_configured = getattr(provider, "is_configured", None)
    if callable(is_configured) and not is_configured():
        return "the configured sending mailbox is incomplete"
    smtp_user = str(getattr(provider, "smtp_user", "") or "").strip().lower()
    if smtp_user and smtp_user != configured_address:
        return "mailbox credentials do not match the configured sender identity"
    return None


def human_reviewed_reply(item: dict | None) -> bool:
    """A primary operator's explicit approval authorizes a reply, not automation."""
    return bool(
        item and item.get("kind") == "reply"
        and item.get("approved_by")
        and item.get("approved_by") not in ("autopilot", "earlier")
    )


def valid_source(url: str) -> bool:
    """Check if a URL is a valid public source."""
    if not isinstance(url, str):
        return False
    parsed = urlparse(url)
    return bool(parsed.scheme in ("https", "http") and parsed.hostname
                and not parsed.username and not parsed.password)


class Activation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config_digest: str
    evidence_ref: str
    reviewed_by: str
    remote_campaigns_stopped: StrictBool
    granted_at: datetime
    expires_at: datetime

    @model_validator(mode="after")
    def _reviewed_and_time_bounded(self):
        if not self.evidence_ref.strip() or not self.reviewed_by.strip():
            raise ValueError("activation requires a review reference and reviewer")
        if self.remote_campaigns_stopped is not True:
            raise ValueError("remote campaigns must be stopped before activation")
        if _as_utc(self.expires_at) <= _as_utc(self.granted_at):
            raise ValueError("activation expiry must follow its grant time")
        return self


class Authorization(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company_id: str
    email: str
    contact_source: str
    sender_legal_name: str
    purpose: str
    basis: str
    basis_reason: str
    contact_type: str
    evidence_ref: str
    reviewed_by: str
    verified_at: datetime
    granted_at: datetime
    expires_at: datetime
    prior_informed_consent: StrictBool
    gdpr_basis_documented: StrictBool
    transparency_documented: StrictBool
    obtained_during_sale: StrictBool = False
    own_similar_service: StrictBool = False
    opt_out_at_collection: StrictBool = False
    revoked: StrictBool = False

    @field_validator("email", mode="before")
    @classmethod
    def _normalize_email(cls, value):
        email = str(value or "").strip().lower()
        if not EMAIL_RE.fullmatch(email):
            raise ValueError("authorization requires a valid recipient email")
        return email

    @field_validator("verified_at", "granted_at", "expires_at")
    @classmethod
    def _timezone_aware_dates(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("authorization dates must include a timezone")
        return value

    @model_validator(mode="after")
    def _documented_basis(self):
        if self.basis not in ("prior_consent", "existing_customer"):
            raise ValueError("contact authorization requires an explicitly documented basis")
        if self.contact_type not in ("business", "personal"):
            raise ValueError("contact type must be business or personal")
        if not self.gdpr_basis_documented:
            raise ValueError("GDPR basis must be documented")
        if not self.transparency_documented:
            raise ValueError("transparency information must be documented")
        if self.basis == "prior_consent" and not self.prior_informed_consent:
            raise ValueError("prior consent must be informed and documented")
        if self.basis == "existing_customer" and not all((
            self.obtained_during_sale, self.own_similar_service,
            self.opt_out_at_collection,
        )):
            raise ValueError("customer exception conditions must all be documented")
        if not all((self.company_id.strip(), self.email, self.contact_source.strip(),
                    self.sender_legal_name.strip(), self.purpose.strip(),
                    self.basis_reason.strip(), self.evidence_ref.strip(),
                    self.reviewed_by.strip())):
            raise ValueError("authorization evidence is incomplete")
        if _as_utc(self.expires_at) <= _as_utc(self.granted_at):
            raise ValueError("authorization expiry must follow its grant time")
        return self


def outreach_activation_model_validate(value):
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, (dict, Activation)):
        raise TypeError("Activation evidence must be an object")
    return Activation.model_validate(value)


def outreach_authorization_model_validate(value):
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, (dict, Authorization)):
        raise TypeError("Authorization evidence must be an object")
    return Authorization.model_validate(value)


async def _discovery_budget(state, config, env, queries, now):
    """Choose one configured discovery source and impose a small daily cap."""
    strict = compliance_of(config).czech_outreach
    if not strict.auto_discover or not queries:
        return "osm", 0.0
    daily = getattr(config, "daily_workflow", None)
    allowed = getattr(daily, "allowed_sources", ("osm", "serper"))
    if "serper" in allowed and getattr(env, "serper_api_key", ""):
        timezone_name = getattr(daily, "timezone", "Europe/Prague")
        zone = ZoneInfo(timezone_name)
        local_day = _as_utc(now).astimezone(zone).date()
        start = datetime.combine(local_day, datetime.min.time(), tzinfo=zone).astimezone(UTC)
        end = datetime.combine(local_day + timedelta(days=1), datetime.min.time(),
                               tzinfo=zone).astimezone(UTC)
        async with state._connect() as db:
            row = await (await db.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM runs "
                "WHERE stage='discover' AND datetime(started_at)>=datetime(?) "
                "AND datetime(started_at)<datetime(?)",
                (start.replace(tzinfo=None).isoformat(sep=" "),
                 end.replace(tzinfo=None).isoformat(sep=" ")),
            )).fetchone()
        remaining = max(0.0, float(daily.max_spend) - float(row[0] or 0.0))
        if remaining > 0:
            return "serper", remaining
    return "osm", 0.0


async def transport_required(config, state=None) -> bool:
    """Keep the direct-mail transport behind the durable strict-policy latch."""
    if compliance_of(config).czech_outreach.bypass:
        return False
    if enabled(config):
        return True
    if state is None and not hasattr(config, "compliance"):
        return False
    try:
        if state is not None:
            connection = state._connect()
        else:
            from rflow.state import StateManager
            connection = StateManager()._connect()
        async with connection as db:
            row = await (await db.execute(
                "SELECT czech_required FROM outreach_policy WHERE id=1"
            )).fetchone()
        required = bool(row and row[0])
        if required:
            config._czech_policy_required = True
        return required
    except sqlite3.Error:
        config._czech_policy_required = True
        return True


async def mailbox_problem(state, config) -> str | None:
    """Require a recent successful inbox read under the configured sender."""
    try:
        raw = await state.get_setting("outreach_mailbox_read")
        status = json.loads(raw) if raw else {}
        checked_at = _as_utc(status.get("at"))
    except (sqlite3.Error, TypeError, ValueError, json.JSONDecodeError):
        return "a recent successful mailbox check is required"
    expected = str(getattr(getattr(config, "persona", None), "email", "") or "").strip().lower()
    actual = str(status.get("sender", "") or "").strip().lower()
    age = datetime.now(UTC) - checked_at
    if not expected or actual != expected:
        return "mailbox identity does not match the configured sender"
    if not timedelta(0) <= age < timedelta(hours=24):
        return "mailbox check is missing, stale or from the future"
    return None


def draft(config, prospect) -> str:
    """Render a deterministic first-contact draft from configured facts only."""
    strict = compliance_of(config).czech_outreach
    company = (getattr(prospect, "company", "") or "").strip()
    proposition = strict.value_proposition.strip()
    persona = getattr(config, "persona", None)
    sender_name = (getattr(persona, "name", "") or "").strip()
    sender_company = (getattr(persona, "company", "") or "").strip()
    greeting = f"Dobrý den, {company}." if company else "Dobrý den,"
    lines = [greeting]
    if sender_name and sender_company:
        lines.append(f"Jmenuji se {sender_name} a jsem ze společnosti {sender_company}.")
    elif sender_company:
        lines.append(f"Píšu za společnost {sender_company}.")
    if proposition:
        lines.append(proposition)
    lines.append("Pokud je to pro vás relevantní, mohu poslat krátký návrh dalšího postupu.")
    if sender_name:
        lines.append(f"S pozdravem,\n{sender_name}")
    return "\n\n".join(lines)


async def draft_problems(state, config, prospect) -> list[str]:
    """Check that an evidence-based draft can be prepared; not that it can send."""
    problems = list(configuration_problems(config, for_draft=True)) if enabled(config) else []
    if prospect is None:
        return [*problems, "prospect record is missing"]
    if not prospect.company_id or not prospect.company.strip():
        problems.append("company identity is missing")
    email = str(getattr(prospect, "email", "") or "").strip().lower()
    if not EMAIL_RE.fullmatch(email):
        problems.append("a published email address with valid syntax is required")
    if not getattr(prospect, "source_url", ""):
        problems.append("published contact source evidence is missing")
    if enabled(config) and prospect.company_id and email and prospect.source_url and not await public_evidence(state, config, prospect.company_id, email):
            problems.append("current, in-scope public contact evidence is missing")
    return list(dict.fromkeys(problems))


async def email_check_status(state, config, company_id: str, email: str) -> dict:
    """Separate publication, syntax, mail-domain and deliverability evidence."""
    source = await public_evidence(state, config, company_id, email)
    check = await state.get_outreach_email_check(company_id, email)
    checked = bool(check and fresh_timestamp(check.get("checked_at")))
    syntax = bool(checked and check.get("syntax_valid") and EMAIL_RE.fullmatch(email or ""))
    domain = bool(syntax and check.get("domain_valid"))
    verified = bool(
        domain and check.get("verdict") == "verified"
        and check.get("source_url") == source
    )
    return {
        "public_email_found": bool(source),
        "email_syntax_valid": syntax,
        "email_domain_valid": domain,
        "email_deliverability_verified": verified,
        "email_unverified": not verified,
        "source_url": source or "",
        "checked_at": check.get("checked_at", "") if check else "",
    }


async def eligibility_problems(
    state, config, prospect, *, item=None, require_activation: bool = True,
) -> list[str]:
    """Fail closed unless public, verified and specifically authorized to send."""
    problems = await draft_problems(state, config, prospect)
    try:
        operator_name = read_primary_operator(state.db_path)
    except OperatorIdentityError:
        operator_name = ""
        problems.append("primary operator configuration is invalid")
    strict_required = await transport_required(config, state)
    if operator_name and not config.channels.email.require_approval:
        problems.append("single-operator mode requires manual email approval")
    if (item is not None and item.get("status") in ("approved", "sending")
            and operator_name
            and item.get("approved_by") != operator_name):
        problems.append("email was not approved by the configured primary operator")
    if not strict_required:
        return problems
    if prospect is None:
        return problems
    strict = compliance_of(config).czech_outreach
    if (strict.reviewed_sending.enabled
            and not config.channels.email.require_approval):
        problems.append("reviewed sending requires human outbox approval")
    email = (prospect.email or "").strip().lower()
    if email and (await state.is_suppressed(email)
                  or do_not_contact_match(email, live_do_not_contact(config))):
        problems.append("recipient is suppressed or on the do-not-contact list")
    initial_send = (
        item is None
        or (item.get("kind") == "sequence" and int(item.get("step", 1)) == 1)
    )
    if initial_send and prospect.status not in ("new", "queued"):
        problems.append("prospect is not in a send-eligible status")
    stopped_statuses = {"replied", "opted_out", "lost", "meeting", "closed", "bounced"}
    if item is not None and item.get("kind") == "reply":
        stopped_statuses.discard("replied")
    if not initial_send and prospect.status in stopped_statuses:
        problems.append("prospect has a stopped conversation")
    if require_activation:
        activation = await activation_problem(state, config)
        if activation:
            problems.append(activation)
    check = await email_check_status(state, config, prospect.company_id, email)
    if (not check["email_deliverability_verified"] or not prospect.email_verified
            or prospect.email_status != "verified"):
        problems.append("email deliverability is not verified")
    if not check["email_domain_valid"]:
        problems.append("email domain verification is missing or invalid")
    if check["checked_at"] and not fresh_timestamp(check["checked_at"]):
        problems.append("email verification is older than seven days")
    elif not check["checked_at"]:
        problems.append("email verification is missing")
    auth_problem = await authorization_problem(state, config, prospect.company_id, email)
    if auth_problem:
        problems.append("contact authorization: " + auth_problem)
    try:
        if initial_send and await state.outreach_history_exists(prospect.company_id):
            problems.append("company already has an outreach attempt or reply")
    except sqlite3.Error:
        raise
    if item is not None and (
        item.get("prospect_id") != prospect.id
        or item.get("to_email", "").strip().lower() != email
    ):
        problems.append("outbox recipient identity does not match the prospect")
    return list(dict.fromkeys(problems))


def eligibility_status(problems: list[str]) -> str:
    """Map hard recipient/company stops to cancellation; other blockers need review."""
    stopped = ("suppressed", "do-not-contact", "already contacted",
               "already has an outreach attempt or reply",
               "email_status 'invalid'", "prospect status 'bounced'")
    if any(any(marker in reason.lower() for marker in stopped) for reason in problems):
        return "cancelled"
    return "pending_review"


async def acquisition_state(state, config, prospect, *, item=None) -> AcquisitionState:
    """Summarize the independent evidence gates without implying send consent."""
    source = await public_evidence(
        state, config, prospect.company_id, prospect.email) if prospect else ""
    email = (prospect.email or "").strip().lower() if prospect else ""
    check = await email_check_status(
        state, config, prospect.company_id, email) if prospect else {}
    if not prospect:
        verification = "missing"
    elif check.get("email_deliverability_verified") and prospect.email_verified:
        verification = "verified"
    else:
        verification = "unverified"

    authorization = "missing"
    if prospect:
        problem = await authorization_problem(
            state, config, prospect.company_id, email)
        if not problem:
            authorization = "valid"
        elif problem != "no documented contact authorization":
            authorization = "invalid"

    content_review = "not_staged"
    if item:
        content_review = "pending"
        if item.get("approved_by") not in ("", "autopilot"):
            from rflow import reviewed_sending
            if not await reviewed_sending.content_problem(state, config, item, prospect):
                content_review = "approved"

    problems = await eligibility_problems(state, config, prospect, item=item)
    mailbox = await mailbox_problem(state, config) if enabled(config) else None
    if not item or item.get("status") != "approved" or problems or mailbox:
        dispatch = "not_ready"
    else:
        dispatch = "ready"
    return AcquisitionState(
        contact_found=bool(source),
        email_verification=verification,
        contact_authorization=authorization,
        content_review=content_review,
        dispatch=dispatch,
    )


async def write_campaigns(state, config) -> int:
    """Create one first-message campaign per draft-eligible prospect."""
    if enabled(config):
        problems = configuration_problems(config, for_draft=True)
        if problems:
            await record_block(state, "", problems)
            return 0
    limit = max(0, int(getattr(getattr(config, "daily_workflow", None), "draft_target", 10)))
    created = 0
    for prospect_row in await state.writable_prospects(limit=limit):
        prospect = await state.get_prospect(prospect_row["id"])
        if prospect is None:
            continue
        problems = await draft_problems(state, config, prospect)
        if problems:
            await record_block(state, prospect.company_id, problems)
            continue
        campaign_id = await state.add_outreach_campaign_once(prospect, SUBJECT, draft(config, prospect))
        if campaign_id:
            created += 1
            await state.log_action(
                "write_campaign", "writer",
                {"campaign_id": campaign_id, "prospect_count": 1},
            )
    return created


async def prospect_cycle(state, config, env, now=None):
    """Run only an explicitly opted-in, once-daily local-business prospecting cycle."""
    strict = compliance_of(config).czech_outreach
    if not strict.enabled or not strict.auto_discover:
        return None
    now = now or datetime.now(UTC)
    today = now.astimezone(UTC).date().isoformat()
    last = await state.get_setting("outreach_discovery_last_started")
    try:
        if last and _as_utc(last).date().isoformat() == today:
            return None
    except (TypeError, ValueError):
        pass
    from rflow.collectors.discover import build_queries, run_discovery
    from rflow.pipeline import run_profile_stage

    queries = build_queries(config, depth=10, limit=10)
    if not queries:
        return None
    provider, budget = await _discovery_budget(state, config, env, queries, now)
    await state.set_setting("outreach_discovery_last_started", now.isoformat())
    report = await run_discovery(state, config, provider, queries, max_spend=budget)
    run_id = getattr(report, "run_id", "")
    if not run_id or not report.queries_succeeded:
        return report
    run = await state.get_run(run_id)
    if not run or run.get("status") != "completed":
        return report
    _, _, profile_run_id = await run_profile_stage(
        state, limit=config.daily_workflow.profile_limit, config=config,
        discovery_run_id=run_id,
    )
    await collect_public_contacts(
        state, config, env, discovery_run_id=run_id or "",
        limit=config.daily_workflow.profile_limit,
    )
    return {"discovery": report, "profile_run_id": profile_run_id}


async def record_block(state, company_id: str, reasons: list[str]):
    """Persist policy blocks without copying contact or message contents."""
    safe_reasons = [str(reason)[:200] for reason in reasons if reason]
    if safe_reasons:
        await state.log_action(
            "outreach_blocked", "policy",
            {"company_id": company_id or "", "reasons": safe_reasons},
        )


async def public_evidence(state, config, company_id: str, email: str) -> str | None:
    """Return the public evidence URL for a prospect's email, or empty string."""
    attempts = await state.get_profile_attempts(company_id=company_id, limit=1)
    if not attempts or attempts[0]["status"] != "completed" or attempts[0]["identity_status"] != "validated":
        return ""
    if not fresh_timestamp(attempts[0]["ended_at"]):
        return ""
    profile_run = await state.get_run(attempts[0]["run_id"])
    if profile_run.get("stage") != "profile":
        return ""
    try:
        params = json.loads(profile_run.get("params_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        return ""
    if not isinstance(params, dict):
        return ""
    discovery_run_id = params.get("discovery_run_id")
    if not isinstance(discovery_run_id, str) or not discovery_run_id:
        return ""
    company = await state.get_company(company_id)
    if company is None:
        return ""
    scope = _configured_scope(config)
    async with state._connect() as db:
        scoped = await (await db.execute(
            "SELECT query, query_location FROM discovery_sources WHERE company_id=? AND run_id=?",
            (company_id, discovery_run_id))).fetchall()
    if not any(
        folded(row[1]) == location and folded(row[0]).startswith(industry + " ")
        for row in scoped
        for industry, location in scope
    ):
        return ""
    for observation in await state.get_observations(company_id=company_id, signal_code="BUSINESS_CONTACT"):
        if observation["run_id"] != attempts[0]["run_id"]:
            continue
        if not fresh_timestamp(observation.get("observed_at")):
            continue
        try:
            finding = json.loads(observation["value_text"])
        except (ValueError, TypeError):
            continue
        if finding.get("kind") == "email" and finding.get("value") == email:
            return observation["evidence_url"]
    return ""


def _configured_scope(config) -> list[tuple]:
    """Return the configured ICP scope as a list of (query, location) tuples."""
    icp = getattr(config, "icp", None)
    if icp is None:
        return []
    industries = getattr(icp, "industries", None) or []
    geography = getattr(icp, "geography", None) or []
    scope = []
    for industry in industries:
        for geo in geography:
            scope.append((folded(industry), folded(geo)))
    return scope


async def activation_problem(state, config) -> str | None:
    """Check if acquisition activation is in place."""
    evidence = await state.get_outreach_activation()
    if evidence is None:
        return "Czech outreach is not activated"
    try:
        ev = outreach_activation_model_validate(evidence)
    except (TypeError, ValueError):
        return "Activation evidence is invalid"
    if ev.config_digest != config_digest(config):
        return "Activation evidence does not cover the current configuration"
    if not fresh_activation(ev):
        return "Czech outreach activation has expired"
    return None


def _authorization_record_problem(auth, config, company_id: str, email: str):
    if auth is None:
        return "no documented contact authorization", None
    try:
        auth_obj = outreach_authorization_model_validate(auth)
    except (TypeError, ValueError):
        return "Authorization record is invalid", None
    if auth_obj.company_id != company_id or auth_obj.email != email.strip().lower():
        return "Authorization does not cover this company and contact", auth_obj
    if auth_obj.revoked:
        return "Authorization has been revoked", auth_obj
    strict = compliance_of(config).czech_outreach
    if auth_obj.purpose != strict.value_proposition:
        return "Authorization purpose does not match the configured offer", auth_obj
    if auth_obj.sender_legal_name != strict.legal_name:
        return "Authorization does not cover the configured sender", auth_obj
    now = datetime.now(UTC)
    try:
        granted = _as_utc(auth_obj.granted_at)
        expires = _as_utc(auth_obj.expires_at)
        verified = _as_utc(auth_obj.verified_at)
    except (ValueError, TypeError):
        return "Authorization dates are invalid", auth_obj
    if verified > now:
        return "Authorization verification date is in the future", auth_obj
    if granted > now or expires < now:
        return "Authorization is not currently valid", auth_obj
    return None, auth_obj


async def authorization_problem(state, config, company_id: str, email: str) -> str | None:
    """Check if operator authorization is in place for a contact."""
    auth = await state.get_outreach_authorization(email.strip().lower())
    if not compliance_of(config).czech_outreach.require_recipient_authorization:
        if auth is None:
            return None
        try:
            record = outreach_authorization_model_validate(auth)
        except (TypeError, ValueError):
            return "Authorization record is invalid"
        return "Authorization has been revoked" if record.revoked else None
    return _authorization_record_problem(auth, config, company_id, email)[0]


async def authorization_review(state, config, company_id: str, email: str,
                               discovery_source: str = "") -> dict:
    """Return the evidence and independent stop reasons shown during review."""
    normalized_email = (email or "").strip().lower()
    auth = await state.get_outreach_authorization(normalized_email) if normalized_email else None
    problem, auth_obj = _authorization_record_problem(auth, config, company_id, normalized_email)
    required = compliance_of(config).czech_outreach.require_recipient_authorization
    if not required:
        problem = ("Authorization record is invalid" if auth is not None and auth_obj is None
                   else "Authorization has been revoked" if auth_obj and auth_obj.revoked
                   else None)
    problems = [problem] if problem else []

    objection = await state.is_suppressed(normalized_email) if normalized_email else None
    if objection:
        problems.append(f"recipient is suppressed: {objection}")
    do_not_contact = do_not_contact_match(
        normalized_email, live_do_not_contact(config)) if normalized_email else ""
    if do_not_contact:
        problems.append(f"recipient is on the do-not-contact list: {do_not_contact}")

    missing_authorization = auth is None and not objection and not do_not_contact
    return {
        "status": (("verified" if required else "not_required") if not problems else
                   "missing" if missing_authorization else "blocked"),
        "email": normalized_email,
        "contact_source": auth_obj.contact_source if auth_obj else "",
        "sender_legal_name": auth_obj.sender_legal_name if auth_obj else "",
        "discovery_source": discovery_source,
        "basis": auth_obj.basis if auth_obj else "",
        "basis_reason": auth_obj.basis_reason if auth_obj else "",
        "contact_type": auth_obj.contact_type if auth_obj else "",
        "purpose": auth_obj.purpose if auth_obj else "",
        "evidence_ref": auth_obj.evidence_ref if auth_obj else "",
        "reviewed_by": auth_obj.reviewed_by if auth_obj else "",
        "verified_at": auth_obj.verified_at.isoformat() if auth_obj else "",
        "granted_at": auth_obj.granted_at.isoformat() if auth_obj else "",
        "expires_at": auth_obj.expires_at.isoformat() if auth_obj else "",
        "prior_informed_consent": bool(auth_obj and auth_obj.prior_informed_consent),
        "gdpr_basis_documented": bool(auth_obj and auth_obj.gdpr_basis_documented),
        "transparency_documented": bool(auth_obj and auth_obj.transparency_documented),
        "obtained_during_sale": bool(auth_obj and auth_obj.obtained_during_sale),
        "own_similar_service": bool(auth_obj and auth_obj.own_similar_service),
        "opt_out_at_collection": bool(auth_obj and auth_obj.opt_out_at_collection),
        "revoked": bool(auth_obj and auth_obj.revoked),
        "objection": objection or "",
        "problems": problems,
    }


async def outbox_approval_problem(state, config, item: dict,
                                  authorization: dict | None = None) -> str | None:
    """Keep strict-outreach recipients out of the approved queue without evidence."""
    strict_required = await transport_required(config, state)
    try:
        operator_name = read_primary_operator(state.db_path)
    except OperatorIdentityError:
        return "Primary operator configuration is invalid."
    if operator_name and not config.channels.email.require_approval:
        return "Single-operator mode requires manual email approval."
    if not strict_required:
        return None
    prospect = await state.get_prospect(item.get("prospect_id", ""))
    if prospect is None:
        return "Prospect record is missing."
    recipient = str(item.get("to_email", "") or "").strip().lower()
    if (not recipient or recipient != str(prospect.email or "").strip().lower()
            or not prospect.company_id):
        return "Outbox recipient does not match a complete prospect record."
    review = authorization or await authorization_review(
        state, config, prospect.company_id, recipient, prospect.source_url or "")
    if (review["status"] != "verified" and not (
        not compliance_of(config).czech_outreach.require_recipient_authorization
        and review["status"] == "not_required"
    )):
        reasons = "; ".join(review.get("problems") or [])
        return "Documented contact authorization is required." + (
            f" {reasons}" if reasons else "")
    check = await email_check_status(state, config, prospect.company_id, recipient)
    if not check["email_deliverability_verified"]:
        return "Recipient email deliverability is not verified."
    return None


async def collect_public_contacts(state, config, env, *, discovery_run_id: str = "",
                                   limit: int = 20, company_ids: set[str] | None = None,
                                   email_address: str | None = None, verify: bool = False):
    """Persist published contacts from profile observations.

    Reads BUSINESS_CONTACT observations written by the profile collector and
    persists them as prospects. Deterministic only — no AI providers are
    invoked, no website crawling is performed here (profile collector handles
    website crawling separately).
    """
    from rflow.models.prospect import COMPANY_INBOX_SOURCE, Prospect

    if "BUSINESS_CONTACT" not in await state.confirmed_signal_codes():
        await record_block(state, "", ["Confirm BUSINESS_CONTACT"])
        return 0

    strict = compliance_of(config).czech_outreach
    verifier_allowed = verify and (
        not strict.require_processor_review
        or (strict.processor_reviewed and bool(strict.processor_evidence_ref.strip()))
    )
    if verify and not verifier_allowed:
        await record_block(state, "", ["email verification processor is not reviewed"])

    # Get companies to process
    if company_ids is not None:
        companies = []
        for cid in company_ids:
            company = await state.get_company(cid)
            if company:
                companies.append(company)
    else:
        companies = await state.companies_with_validated_profile(
            discovery_run_id=discovery_run_id, limit=max(0, min(int(limit), 50))
        )

    created = 0
    for company in companies:
        cid = company.id if hasattr(company, "id") else company["id"]
        name = company.name if hasattr(company, "name") else company.get("name", "Unknown")
        domain = company.domain if hasattr(company, "domain") else company.get("domain", "")
        industry = company.industry if hasattr(company, "industry") else company.get("industry", "")

        candidates = {}
        for observation in await state.get_observations(company_id=cid, signal_code="BUSINESS_CONTACT"):
            try:
                finding = json.loads(observation["value_text"])
            except (ValueError, TypeError):
                continue
            if finding.get("kind") == "email" and isinstance(finding.get("value"), str):
                email = finding["value"].strip().lower()
                source = observation.get("evidence_url") or ""
                if email and source:
                    candidates[email] = source

        if not candidates:
            await record_block(state, cid, ["no public email found"])
            await state.mark_prospects_checked(cid)
            continue

        existing = await state.get_contacts_for_company(cid)
        for address, source in candidates.items():
            if email_address is not None and address != email_address:
                continue
            if not EMAIL_RE.fullmatch(address):
                continue
            if await state.is_suppressed(address) or do_not_contact_match(address, live_do_not_contact(config)):
                await record_block(state, cid, ["suppressed or do-not-contact"])
                continue
            source_host = (urlparse(source).hostname or "").lower().removeprefix("www.")
            company_host = (domain or "").lower().removeprefix("www.")
            if (not valid_source(source) or not company_host
                    or source_host != company_host):
                await record_block(state, cid, ["email syntax/source evidence invalid"])
                continue
            has_current_public_evidence = await public_evidence(state, config, cid, address) == source
            known_contact = any(p.email == address for p in existing)
            if not has_current_public_evidence and not (verify and known_contact):
                await record_block(state, cid, ["public contact evidence is stale or outside the configured scope"])
                continue
            verdict = "guess"
            verifier_used = ""
            domain_valid = False
            if verify and verifier_allowed:
                domain_valid = bool(await email_finder.get_mx_host(address.partition("@")[2]))
                if domain_valid:
                    verifiers = {
                        "zerobounce": (email_finder.verify_zerobounce, env.zerobounce_api_key),
                        "reoon": (email_finder.verify_reoon, env.reoon_api_key),
                        "hunter": (email_finder.verify_hunter, env.hunter_api_key),
                    }
                    if strict.verifier and strict.verifier not in verifiers:
                        raise ValueError(f"Unsupported email verifier: {strict.verifier!r}")
                    if strict.verifier:
                        verifier, key = verifiers[strict.verifier]
                        if key:
                            verifier_used = strict.verifier
                            response = await verifier(address, key)
                            if response:
                                verdict = "risky" if response.get("catch_all") else (
                                    email_finder._status_from_verdict(response) or "guess")

            known = next((p for p in existing if p.email == address), None)
            if known is not None:
                if verify and verifier_allowed:
                    await state.store_outreach_email_check(
                        cid, address, source, True, domain_valid, verdict,
                        verifier=verifier_used)
                    await state.update_prospect_email(known.id, address, verdict)
                continue
            elsewhere = await state.get_prospect_by_email(address)
            if elsewhere is not None and elsewhere.company_id != cid:
                await record_block(state, cid, ["published email is already linked to another company"])
                continue

            prospect = Prospect(
                email=address, email_status=verdict,
                email_verified=(verdict == "verified"),
                company_id=cid, company=name,
                industry=industry,
                title="Public mailbox", source=COMPANY_INBOX_SOURCE,
                source_url=source,
                personalization_notes=json.dumps({
                    "discovery_run_id": discovery_run_id,
                    "public_email_evidence": source,
                }),
            )
            prospect_id = await state.add_prospect(prospect)
            created += int(bool(prospect_id))
            if verify and verifier_allowed:
                await state.store_outreach_email_check(
                    cid, address, source, True, domain_valid, verdict,
                    verifier=verifier_used)
            await state.mark_prospects_checked(cid)

    logger.info("Public contact discovery stored %d email(s) across %d company record(s)",
                created, len(companies))
    return created
