"""The prospecting pipeline: DISCOVER → PROFILE → (people, verification).

Each stage is independently runnable and independently re-runnable. That is
the point of the design, not an accident of it: profiling can re-run without
re-buying discovery, and discovery can widen without re-profiling everyone.

What chains them is a *query*, not a hand-off. PROFILE asks the database
"which companies have I not looked at, or not looked at lately?" rather than
being handed a list by DISCOVER. So a profile run started for any reason
picks up whatever discovery left behind, a crashed run resumes by itself, and
re-observing on a schedule turns the same signal into a time series.

Segment before you enrich: enrichment cost scales with list size and
conversion does not, so profile the businesses you would actually contact,
not every row you hold.
"""

import logging
from dataclasses import dataclass, field

logger = logging.getLogger("sellbird.pipeline")

# How long a profile observation stays fresh. Re-reading a site every quarter
# is what makes "they dropped their agency" a visible event.
PROFILE_STALE_DAYS = 90


@dataclass
class PipelineReport:
    """What a full pass did, stage by stage."""

    discover: dict | None = None
    profiled_companies: int = 0
    profile_observations: int = 0
    profile_run_id: str = ""
    skipped: str = ""
    errors: list[str] = field(default_factory=list)
    profile_outcomes: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "discover": self.discover,
            "profiled_companies": self.profiled_companies,
            "profile_observations": self.profile_observations,
            "profile_run_id": self.profile_run_id,
            "skipped": self.skipped,
            "errors": self.errors,
            "profile_outcomes": self.profile_outcomes,
        }

    def summary_line(self) -> str:
        parts = []
        if self.discover:
            parts.append(f"{self.discover.get('new_companies', 0)} new companies")
        if self.profiled_companies:
            parts.append(f"{self.profiled_companies} profiled "
                         f"({self.profile_observations} observations)")
        return ", ".join(parts) or "nothing to do"


async def run_profile_stage(
    state,
    limit: int = 100,
    stale_days: int = PROFILE_STALE_DAYS,
    config=None,
    discovery_run_id: str = "",
    force: bool = False,
    progress_callback=None,
    continue_callback=None,
) -> tuple[int, int, str]:
    """Profile whatever currently needs it.

    Returns (companies attempted, observations, run_id). Free, bounded website
    reads with no browser or model call — so it is safe to run on every
    heartbeat without touching the Claude budget. ``config`` says which open
    roles count as hiring intent (``icp.hiring_signals``, else ``icp.titles``).
    """
    from sellbird.collectors.profile import profile_companies

    pending = await state.companies_needing_profile(limit=limit,
                                                    stale_days=stale_days,
                                                    discovery_run_id=discovery_run_id,
                                                    force=force)
    if not pending:
        return 0, 0, ""

    logger.info("profile: %d companies need a look", len(pending))
    if discovery_run_id:
        observations, run_id = await profile_companies(
            state, pending, config=config, discovery_run_id=discovery_run_id,
            progress_callback=progress_callback, continue_callback=continue_callback)
    else:
        observations, run_id = await profile_companies(
            state, pending, config=config, progress_callback=progress_callback,
            continue_callback=continue_callback)
    return len(pending) if run_id else 0, observations, run_id


async def run_prospecting(
    state,
    config,
    provider: str | None = None,
    queries=None,
    max_spend: float = 1.0,
    profile: bool = True,
    profile_limit: int = 200,
    dry_run: bool = False,
    max_results: int | None = None,
) -> PipelineReport:
    """Discover businesses, then read what their websites say about them.

    The two stages are deliberately not coupled through a list: profiling
    queries the database for what needs attention, so it also sweeps up
    anything an earlier run left unfinished.
    """
    from sellbird.collectors.discover import DEFAULT_PROVIDER, run_discovery

    report = PipelineReport()

    result_limit = {"max_results": max_results} if max_results is not None else {}
    discovery = await run_discovery(
        state, config, provider or DEFAULT_PROVIDER, queries,
        max_spend=max_spend, dry_run=dry_run, **result_limit,
    )
    report.discover = discovery.as_dict()
    report.errors.extend(discovery.errors)

    if dry_run:
        report.skipped = "dry run"
        return report
    if not profile:
        report.skipped = "profiling skipped"
        return report

    # Profile runs even when discovery found nothing new: a previous run may
    # have been interrupted, and observations go stale on a schedule.
    try:
        companies, observations, run_id = await run_profile_stage(
            state, limit=profile_limit, config=config)
        report.profiled_companies = companies
        report.profile_observations = observations
        report.profile_run_id = run_id
        if run_id:
            report.profile_outcomes = await state.get_run(run_id)
            if report.profile_outcomes.get("status") in ("failed", "partial"):
                report.errors.append(report.profile_outcomes.get("error") or "Profiling incomplete")
    except Exception as e:
        logger.exception("profile stage failed")
        report.errors.append(f"profile: {e}")

    return report


async def create_profile_contacts(state, config, limit: int = 20, discovery_run_id: str = "") -> int:
    """Create contacts from validated profiles, without any network/model call."""
    import json

    from sellbird.agents.scout import INBOX_PREFERRED
    from sellbird.collectors.people import split_person_name, title_matches
    from sellbird.config import live_do_not_contact
    from sellbird.gate import do_not_contact_domain_match
    from sellbird.models.prospect import COMPANY_INBOX_SOURCE, Prospect

    if limit < 1:
        raise ValueError("Contact limit must be positive")
    confirmed = await state.confirmed_signal_codes()
    if "BUSINESS_CONTACT" not in confirmed:
        raise ValueError("Confirm BUSINESS_CONTACT before creating profile contacts")
    excluded = live_do_not_contact(config)
    count = 0
    for company in await state.companies_with_validated_profile(discovery_run_id, limit):
        if do_not_contact_domain_match(company["domain"], excluded):
            continue
        observations = [o for o in await state.get_observations(company_id=company["id"], limit=500)
                        if o["run_id"] == company["profile_run_id"]]
        candidates = []
        for o in observations:
            if o["signal_code"] == "CONTACT_FOUND":
                name, _, title = o["value_text"].partition(" — ")
                split = split_person_name(name)
                if split and title_matches(title, config.icp.titles):
                    candidates.append(Prospect(
                        first_name=split[0], last_name=split[1], title=title,
                        company_id=company["id"], company=company["name"],
                        industry=company["industry"], source="profile_contact",
                        source_url=o["evidence_url"], email_status="guess"))
        for o in observations:
            if o["signal_code"] != "BUSINESS_CONTACT":
                continue
            try:
                finding = json.loads(o["value_text"])
            except (TypeError, ValueError):
                logger.warning("Malformed BUSINESS_CONTACT observation")
                continue
            if not isinstance(finding, dict) or finding.get("kind") != "email":
                continue
            address = finding.get("value", "")
            if not isinstance(address, str):
                logger.warning("Malformed public email finding")
                continue
            local, _, domain = address.partition("@")
            if domain != company["domain"] or local not in INBOX_PREFERRED:
                continue
            candidates.append(Prospect(
                email=address, email_status="guess", company_id=company["id"],
                company=company["name"], industry=company["industry"],
                title="General inbox", source=COMPANY_INBOX_SOURCE,
                source_url=o["evidence_url"],
                personalization_notes=json.dumps({
                    "discovery_run_id": discovery_run_id,
                }),
            ))
        for prospect in candidates:
            if not prospect.is_valid() or await state.prospect_exists(
                email=prospect.email, first_name=prospect.first_name,
                last_name=prospect.last_name, company=prospect.company):
                continue
            await state.add_prospect(prospect)
            count += 1
            if count >= limit:
                return count
    return count
