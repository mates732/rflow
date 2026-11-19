"""Private Czech research queue; it is not the sending outbox."""

import json
import os
from pathlib import Path

from sellbird import outreach, storage
from sellbird.config import live_do_not_contact
from sellbird.gate import do_not_contact_match
from sellbird.qualification import qualify_discovery


def _discovery_summary(db_path, run_id):
    with storage.connect_sync(db_path) as db:
        db.execute("PRAGMA query_only=ON")
        row = db.execute(
            "SELECT details_json FROM actions WHERE action_type=? "
            "AND json_extract(details_json, '$.run_id')=? ORDER BY rowid DESC LIMIT 1",
            ("prospecting_discovery_summary", run_id),
        ).fetchone()
    return json.loads(row[0]) if row else {}


async def build_queue(state, config, run_id):
    """Rebuild from scoped evidence, never trusting a previous queue as authority."""
    rows = qualify_discovery(state.db_path, run_id)
    summary = _discovery_summary(state.db_path, run_id)
    activation = await state.get_outreach_activation()
    activation_issue = "Czech sending has not been activated"
    if activation:
        evidence = outreach.Activation.model_validate_json(activation)
        if evidence.config_digest == outreach.config_digest(config) and outreach.fresh_activation(evidence):
            activation_issue = ""
        else:
            activation_issue = "Czech activation expired or configuration changed"
    queue = []
    for row in rows:
        contacts = [c for c in row["contacts"] if c["kind"] == "email"]
        candidates = []
        for contact in contacts:
            suppressed = await state.is_suppressed(contact["value"])
            excluded = do_not_contact_match(contact["value"], live_do_not_contact(config))
            candidates.append((bool(suppressed or excluded), contact, suppressed, excluded))
        selected = min(candidates, key=lambda candidate: candidate[0]) if candidates else None
        contact = selected[1] if selected else None
        blocks = list(outreach.configuration_problems(config))
        if activation_issue:
            blocks.append(activation_issue)
        if not config.channels.email.enabled:
            blocks.append("email sending disabled")
        if contact:
            problem = await outreach.authorization_problem(state, config, row["company_id"], contact["value"])
            if problem:
                blocks.append(problem)
            if selected[2]:
                blocks.append("address suppressed")
            if selected[3]:
                blocks.append("address or domain on do-not-contact list")
            if not contact["email_deliverability_verified"]:
                blocks.append("current deliverability verification missing")
        else:
            blocks.append("no published email found")
        if await state.outreach_history_exists(row["company_id"]):
            blocks.append("company has previous outreach or stopped contacts")
        queue.append({
            "company_id": row["company_id"], "company": row["name"],
            "website": row["website"], "industry": row["industry"],
            "location": row["location"], "contact_email": contact["value"] if contact else "",
            "contact_source": contact["source_url"] if contact else "",
            "public_contacts": [{
                "email": candidate["value"], "source": candidate["source_url"],
                "suppressed": bool(suppressed), "do_not_contact": bool(excluded),
                "verification_result": candidate["verification_verdict"],
                "verification_provider": candidate["verification_provider"] or "not_recorded",
                "verification_checked_at": candidate["verification_checked_at"],
            } for _, candidate, suppressed, excluded in candidates],
            "verification_result": contact["verification_verdict"] if contact else None,
            "verification_provider": (contact["verification_provider"] or "not_recorded") if contact else "not_recorded",
            "verification_checked_at": contact["verification_checked_at"] if contact else None,
            "lead_score": row["relevance_score"], "qualification_reason": row["reason"],
            "preparation_status": "research_review" if row["category"] != 1 else "research_ready",
            "approved_for_sending": False, "draft": None,
            "outstanding_requirements": blocks,
            "human_review_required": True,
        })
    return {
        "mode": "prospecting_prelaunch", "discovery_run_id": run_id,
        "sending_enabled_by_queue": False,
        "report": {
            "discovery_results": summary.get("found"),
            "new_companies": summary.get("new_companies"),
            "already_known_companies": summary.get("known_companies"),
            "companies_profiled": sum(row["profile_status"] == "completed" for row in rows),
            "qualified_prospects": sum(row["category"] == 1 for row in rows),
            "public_emails_found": sum(sum(c["kind"] == "email" for c in row["contacts"]) for row in rows),
            "verified_addresses": sum(
                sum(c["kind"] == "email" and c.get("email_deliverability_verified", False)
                    for c in row["contacts"]) for row in rows),
            "reoon_verified_addresses": sum(
                sum(c["kind"] == "email" and c.get("email_deliverability_verified", False)
                    and c.get("verification_provider") == "reoon" for c in row["contacts"])
                for row in rows),
            "drafts_prepared": 0,
            "failed_research_tasks": sum(row["profile_status"] in ("failed", "cancelled") for row in rows),
            "human_review_required": len(rows),
        },
        "items": queue,
    }


async def add_drafts(state, config, brain, run_id, queue, rules_path, limit, research_path=None):
    from sellbird.personalized import generate_company_previews

    if not 1 <= limit <= 5:
        raise ValueError("Draft limit must be between one and five")
    rows = qualify_discovery(state.db_path, run_id)
    eligible = []
    for row in rows:
        if row["category"] != 1 or await state.outreach_history_exists(row["company_id"]):
            continue
        item = next(i for i in queue["items"] if i["company_id"] == row["company_id"])
        if not ({"address suppressed", "address or domain on do-not-contact list"}
                & set(item["outstanding_requirements"])):
            eligible.append(row)
        if len(eligible) == limit:
            break
    if not eligible:
        raise ValueError("No qualified, unsuppressed company available for review drafts")
    drafts = await generate_company_previews(state, config, brain, eligible, rules_path, research_path)
    by_company = {draft["company_id"]: draft for draft in drafts}
    for item in queue["items"]:
        draft = by_company.get(item["company_id"])
        if draft:
            item["draft"] = {"subject": draft["subject"], "body": draft["body"],
                             "evidence": draft["evidence"], "analysis": draft["analysis"]}
            item["preparation_status"] = "draft_ready"
    queue["report"]["drafts_prepared"] = len(drafts)
    return queue


def write_private_queue(path, queue):
    """Create a new private file without replacing an earlier review."""
    path = Path(path)
    content = json.dumps(queue, ensure_ascii=False, indent=2) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(content)
