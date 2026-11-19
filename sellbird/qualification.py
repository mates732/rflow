"""Read-only technical qualification; never creates contacts or permission."""

import json
import sqlite3

from sellbird import storage
from sellbird.gate import EMAIL_RE
from sellbird.outreach import fresh_timestamp, verifier_evidence_key


def qualify_discovery(db_path: str, discovery_run_id: str) -> list[dict]:
    if not discovery_run_id:
        raise ValueError("Qualification requires a discovery run ID")
    locator = db_path
    with storage.connect_sync(locator) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        if not storage.manages_schema(locator):
            db.execute("BEGIN")
            authorization_table = db.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='outreach_authorizations'"
            ).fetchone() is not None
        else:
            authorization_table = True
        run = db.execute("SELECT stage FROM runs WHERE id = ?", (discovery_run_id,)).fetchone()
        if not run or run["stage"] != "discover":
            raise ValueError("Qualification run ID must identify an existing discovery run")
        companies = db.execute("""
            SELECT c.*, ds.query AS discovery_industry, ds.query_location,
                   ds.source_url AS discovery_url, ds.observed_at AS discovered_at
            FROM companies c JOIN discovery_sources ds ON ds.rowid = (
                SELECT d.rowid FROM discovery_sources d
                WHERE d.company_id=c.id AND d.run_id=?
                ORDER BY d.observed_at DESC, d.rowid DESC LIMIT 1)
            ORDER BY c.name, c.id
        """, (discovery_run_id,)).fetchall()
        results = []
        for company in companies:
            attempt = db.execute("""
                SELECT a.* FROM profile_attempts a JOIN runs r ON r.id=a.run_id
                WHERE a.company_id=? AND r.stage='profile'
                  AND json_extract(r.params_json, '$.discovery_run_id')=?
                ORDER BY a.started_at DESC, a.rowid DESC LIMIT 1
            """, (company["id"], discovery_run_id)).fetchone()
            contacts = []
            if attempt:
                rows = db.execute("""
                    SELECT value_text, evidence_url, observed_at FROM observations
                    WHERE company_id=? AND run_id=? AND signal_code='BUSINESS_CONTACT'
                    ORDER BY observed_at, rowid
                """, (company["id"], attempt["run_id"])).fetchall()
                for row in rows:
                    finding = json.loads(row["value_text"])
                    if not isinstance(finding, dict) or not all(
                        isinstance(finding.get(k), str) for k in ("kind", "value", "evidence_url")
                    ):
                        raise ValueError("Malformed BUSINESS_CONTACT evidence")
                    if not row["evidence_url"] or finding["evidence_url"] != row["evidence_url"]:
                        raise ValueError("BUSINESS_CONTACT source mismatch")
                    contact = {
                        "kind": finding["kind"], "value": finding["value"],
                        "source_url": row["evidence_url"], "acquired_at": row["observed_at"],
                    }
                    if finding["kind"] == "email":
                        check = db.execute("""
                            SELECT * FROM outreach_email_checks WHERE company_id=? AND email=?
                        """, (company["id"], finding["value"])).fetchone()
                        current = bool(
                            check and check["source_url"] == row["evidence_url"]
                            and fresh_timestamp(check["checked_at"])
                            and fresh_timestamp(row["observed_at"]))
                        verified = bool(current and check["syntax_valid"] and check["domain_valid"]
                                        and check["verdict"] == "verified")
                        provider = None
                        if current:
                            metadata = db.execute("SELECT value FROM settings WHERE key=?", (
                                verifier_evidence_key(company["id"], finding["value"]),)).fetchone()
                            if metadata:
                                details = json.loads(metadata["value"])
                                if details.get("checked_at") == check["checked_at"]:
                                    provider = details.get("provider")
                        contact.update(
                            public_email_found=True,
                            email_syntax_valid=bool(EMAIL_RE.fullmatch(finding["value"])),
                            email_domain_valid=bool(check["domain_valid"]) if current else None,
                            email_deliverability_verified=verified,
                            email_unverified=not verified,
                            verification_verdict=check["verdict"] if current else None,
                            verification_checked_at=check["checked_at"] if current else None,
                            verification_provider=provider,
                        )
                    contacts.append(contact)
            identity = attempt["identity_status"] if attempt else "unknown"
            relevant = bool(attempt and attempt["status"] == "completed" and identity == "validated")
            emails = [c for c in contacts if c["kind"] == "email"]
            if identity == "rejected":
                category, reason = 4, "Website evidence rejects the requested business identity"
                next_step = "Exclude from this target list; retain historical evidence"
            elif relevant and emails:
                category, reason = 1, "Service/location validated; published email evidence found"
                next_step = "Review evidence manually; sending still requires separate legal permission"
            elif relevant:
                category, reason = 2, "Service/location validated; no published email found"
                next_step = "Review published contact pages manually; do not infer an email"
            else:
                category, reason = 3, "Missing, incomplete or ambiguous scoped profile evidence"
                next_step = "Review identity, location and profile outcome manually"
            results.append({
                "company_id": company["id"], "name": company["name"],
                "industry": company["discovery_industry"].removesuffix(
                    " " + company["query_location"]) if company["query_location"]
                    else company["discovery_industry"],
                "location": company["location"], "target_location": company["query_location"],
                "website": company["website"], "discovery_source_url": company["discovery_url"],
                "discovered_at": company["discovered_at"],
                "profile_run_id": attempt["run_id"] if attempt else "",
                "profile_status": attempt["status"] if attempt else "not_profiled",
                "profile_source_url": attempt["source_url"] if attempt else "",
                "profile_acquired_at": attempt["ended_at"] if attempt else None,
                "identity_status": identity, "contacts": contacts,
                "category": category, "reason": reason, "next_step": next_step,
                "relevance_score": 100 if category == 1 else 80 if category == 2 else 0 if category == 4 else 20,
                "marketing_permission": "not_assessed",
                "authorization_state": "evidence_recorded_requires_send_gate" if authorization_table and any(
                    db.execute("SELECT 1 FROM outreach_authorizations WHERE email=? LIMIT 1",
                               (contact["value"],)).fetchone() for contact in emails
                ) else "no_documented_authorization",
            })
        return results
