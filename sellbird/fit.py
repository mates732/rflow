"""Company fit: one 0-100 number per company, with the reasons behind it.

Worked out on read from what Sellbird already holds (the company's industry,
its contacts and their email status, and its observations), weighed against
the ICP in the config. Nothing is stored, so the score follows the config
the moment it changes.

    sector match      20  the company's industry is one of icp.industries
    decision maker    30  a contact whose title matches icp.titles
                          (15 for another named person, 5 for a general inbox)
    reachable         25  best email: verified 25, risky 12, guess 5;
                          a contact form alone is 5
    buying signal     25  an open role matching icp.hiring_signals
                          (5 for a careers page with no matching role)

A company on the do-not-contact list scores 0.
"""

from __future__ import annotations

import re

from sellbird.collectors.people import title_matches
from sellbird.gate import do_not_contact_match

SECTOR, DECISION_MAKER, REACHABLE, BUYING = 20, 30, 25, 25
EMAIL_POINTS = {"verified": 25, "risky": 12, "guess": 5}
DEAD_STATUSES = {"lost", "opted_out"}


def _hiring_terms(icp) -> list[str]:
    return [t.strip().lower() for t in (getattr(icp, "hiring_signals", None) or []) if t.strip()]


def _role_matches(text: str, terms: list[str]) -> str:
    """The first hiring term found in ``text`` as whole words, or ""."""
    low = (text or "").lower()
    for term in terms:
        if re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", low):
            return term
    return ""


def current_roles(observations: list[dict]) -> list[dict]:
    """HIRING_ROLE rows still current: those after the latest "board lists
    nothing relevant" row (num 0, no text), which closes earlier roles."""
    roles = sorted((o for o in observations if o.get("signal_code") == "HIRING_ROLE"),
                   key=lambda o: o.get("observed_at") or "")
    closed = [i for i, o in enumerate(roles)
              if o.get("value_num") == 0 and not (o.get("value_text") or "").strip()]
    return roles[closed[-1]:] if closed else roles


def company_fit(company: dict, prospects: list[dict], observations: list[dict],
                config, dnc: list[str] | None = None) -> tuple[int, list[str]]:
    """(score, reasons) for one company. ``prospects`` and ``observations``
    are that company's rows, as dicts. ``dnc`` is the do-not-contact list
    (default: the config's)."""
    icp = config.icp
    if dnc is None:
        dnc = getattr(getattr(config, "compliance", None), "do_not_contact", None) or []
    domain = (company.get("domain") or "").lower()
    if domain and dnc and do_not_contact_match(f"x@{domain}", dnc):
        return 0, ["on the do-not-contact list"]

    score, reasons = 0, []

    industries = {i.strip().lower() for i in (icp.industries or [])}
    if (company.get("industry") or "").strip().lower() in industries:
        score += SECTOR
        reasons.append(f"sector: {company['industry']}")

    # Someone who opted out or is on the list won't be written to: they
    # don't make the company reachable.
    live = [p for p in prospects if (p.get("status") or "") not in DEAD_STATUSES
            and not (dnc and p.get("email") and do_not_contact_match(p["email"], dnc))]
    named = [p for p in live if (p.get("first_name") or "").strip()]
    makers = [p for p in named if icp.titles and title_matches(p.get("title") or "", icp.titles)]
    if not makers:
        # Names the site lists that Sellbird didn't turn into contacts.
        for o in observations:
            if o.get("signal_code") == "DECISION_MAKER_TITLE":
                title = (o.get("value_text") or "").split("—", 1)[-1].strip(" ~()")
                if icp.titles and title_matches(title, icp.titles):
                    makers.append({"title": title, "first_name": ""})
                    break
    if makers:
        score += DECISION_MAKER
        reasons.append(f"decision maker: {makers[0].get('title')}")
    elif named:
        score += DECISION_MAKER // 2
        reasons.append("named contact (not a target title)")
    elif live:
        score += 5
        reasons.append("general inbox only")

    best = max((EMAIL_POINTS.get((p.get("email_status") or "").lower(), 0) for p in live), default=0)
    if best:
        score += best
        label = {25: "verified email", 12: "risky email", 5: "guessed email"}[best]
        reasons.append(label)
    elif any(o.get("signal_code") == "CONTACT_FORM_URL" for o in observations):
        score += 5
        reasons.append("contact form only")
    else:
        reasons.append("no way to reach yet")

    terms = _hiring_terms(icp)
    roles = current_roles(observations)
    hit = next((t for o in roles if (t := _role_matches(o.get("value_text"), terms))), "")
    if hit:
        score += BUYING
        reasons.append(f"hiring: {hit}")
    elif roles:
        score += 5
        reasons.append("careers page, no matching role")

    return min(score, 100), reasons


def company_fit_explanation(
    company: dict, prospects: list[dict], observations: list[dict], outbox: list[dict],
    config, *, verified_facts: list[dict] | None = None,
    dnc: list[str] | None = None,
) -> dict:
    """Return the legacy fit plus evidence-aware, separately assessed dimensions."""
    fit, reasons = company_fit(company, prospects, observations, config, dnc)
    if dnc is None:
        dnc = getattr(getattr(config, "compliance", None), "do_not_contact", None) or []
    domain = (company.get("domain") or "").lower()
    excluded = bool(domain and dnc and do_not_contact_match(f"x@{domain}", dnc))

    facts = verified_facts or []
    industry_facts = [
        fact for fact in facts
        if fact.get("fact_type") == "industry" and fact.get("verification_status") == "verified"
    ]
    target_industries = {item.strip().lower() for item in config.icp.industries or []}
    matching_industry = next((
        fact for fact in industry_facts
        if str(fact.get("fact_value") or "").strip().lower() in target_industries
    ), None)
    suitability = {
        "score": (20 if matching_industry else 0) if industry_facts else None,
        "maximum": 20,
        "status": "verified_match" if matching_industry else (
            "verified_non_match" if industry_facts else "unknown"
        ),
        "reasons": ([f"verified industry: {matching_industry['fact_value']}"]
                    if matching_industry else
                    ["verified industry is outside the configured ICP"]
                    if industry_facts else ["no current verified industry fact"]),
        "evidence_ids": [str(fact.get("evidence_id") or "") for fact in industry_facts
                         if fact.get("evidence_id")],
        "source_urls": list(dict.fromkeys(
            str(fact.get("source_url") or "") for fact in industry_facts
            if fact.get("source_url")
        )),
    }

    live = [
        prospect for prospect in prospects
        if (prospect.get("status") or "") not in DEAD_STATUSES
        and not (dnc and prospect.get("email")
                 and do_not_contact_match(prospect["email"], dnc))
    ]
    excluded = excluded or bool(prospects and not live)
    reachable = [prospect for prospect in live
                 if (prospect.get("email_status") or "").lower() == "verified"]
    contact_quality = {
        "score": 25 if reachable else None,
        "maximum": 25,
        "status": "verified_reachable" if reachable else (
            "unverified_contact_data" if live else "unknown"
        ),
        "reasons": (["at least one eligible contact has a verified email"]
                    if reachable else
                    ["contact records exist, but no verified email is available"]
                    if live else ["no eligible contact evidence"]),
        "prospect_ids": [str(prospect.get("id") or "") for prospect in reachable
                         if prospect.get("id")],
    }

    roles = current_roles(observations)
    terms = _hiring_terms(config.icp)
    matching_roles = [
        observation for observation in roles
        if _role_matches(observation.get("value_text") or "", terms)
    ]
    role_evidence = [
        observation for observation in matching_roles
        if observation.get("evidence_url")
    ]
    opportunity_known = bool(roles)
    opportunity = {
        "score": 25 if role_evidence else 0 if opportunity_known else None,
        "maximum": 25,
        "status": "matching_role_observed" if role_evidence else (
            "no_matching_role_observed" if opportunity_known else "unknown"
        ),
        "reasons": (["an ICP-matching open role has a source URL"]
                    if role_evidence else
                    ["current hiring observations contain no source-backed ICP match"]
                    if opportunity_known else ["no current hiring observation"]),
        "observation_ids": [str(row.get("id") or "") for row in role_evidence if row.get("id")],
        "source_urls": list(dict.fromkeys(
            str(row.get("evidence_url") or "") for row in role_evidence
            if row.get("evidence_url")
        )),
    }

    outbox_by_status = {}
    for item in outbox:
        outbox_by_status.setdefault(str(item.get("status") or ""), []).append(item)
    prospect_statuses = {str(item.get("status") or "") for item in prospects}
    if "meeting" in prospect_statuses or "replied" in prospect_statuses:
        engagement_status = "responded"
    elif outbox_by_status.get("sent") or "contacted" in prospect_statuses:
        engagement_status = "contacted"
    elif prospects or outbox:
        engagement_status = "not_yet_contacted"
    else:
        engagement_status = "unknown"
    engagement = {
        "status": engagement_status,
        "source_record_ids": [
            str(item.get("id") or "") for item in outbox_by_status.get("sent", [])
            if item.get("id")
        ] + [
            str(item.get("id") or "") for item in prospects
            if item.get("id") and item.get("status") in {"replied", "meeting", "contacted"}
        ],
    }

    known_dimensions = (suitability, contact_quality, opportunity)
    points = sum(item["score"] for item in known_dimensions if item["score"] is not None)
    assessed_maximum = sum(
        item["maximum"] for item in known_dimensions if item["score"] is not None
    )
    if excluded:
        priority = "excluded"
    elif engagement_status == "responded":
        priority = "engaged"
    elif suitability["status"] == "verified_match" and contact_quality["status"] == "verified_reachable":
        priority = "qualified"
    elif points:
        priority = "evidence_available"
    else:
        priority = "insufficient_evidence"

    return {
        "legacy_fit": fit,
        "legacy_reasons": reasons,
        "priority": priority,
        "verified_points": points,
        "assessed_maximum": assessed_maximum,
        "unassessed_dimensions": [
            name for name, value in (
                ("company_suitability", suitability),
                ("contact_quality", contact_quality),
                ("business_opportunity", opportunity),
            ) if value["score"] is None
        ],
        "dimensions": {
            "company_suitability": suitability,
            "contact_quality": contact_quality,
            "business_opportunity": opportunity,
            "engagement": engagement,
        },
    }

