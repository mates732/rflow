"""Idempotent, non-destructive import of legacy Supabase history rows."""

from __future__ import annotations

import hashlib
import json
import uuid

SOURCE_TABLES = {
    "leads": ("legacy_lead_imports", 87),
    "historical_outreach": ("legacy_outreach_events", 330),
    "outreach_messages": ("legacy_messages", 130),
}


class LegacyImportError(RuntimeError):
    """Legacy rows cannot be imported without losing or changing evidence."""


class LegacyImportConflict(LegacyImportError):
    """A previously imported source UUID now has a different payload."""


def _payload(row: dict) -> tuple[str, str]:
    try:
        serialized = json.dumps(
            row, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
        )
    except (TypeError, ValueError) as exc:
        raise LegacyImportError("legacy row is not JSON serializable") from exc
    return serialized, hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _field(row: dict, *names: str) -> str:
    lowered = {str(key).lower(): value for key, value in row.items()}
    for name in names:
        value = lowered.get(name)
        if value is not None:
            return str(value).strip()
    return ""


def _source_id(row: dict) -> str:
    value = _field(row, "id", "uuid", "lead_id", "message_id")
    try:
        uuid.UUID(value)
    except (ValueError, AttributeError) as exc:
        raise LegacyImportError("legacy row must retain its original UUID identifier") from exc
    return value


def _email(row: dict, *names: str) -> str:
    return _field(row, *names).lower()


async def import_legacy_history(
    db,
    *,
    leads,
    historical_outreach,
    outreach_messages,
    expected_counts: dict[str, int] | None = None,
) -> dict:
    """Import supplied source rows into a v31 database in one transaction.

    The caller supplies rows from an isolated fixture or a separately approved
    read-only importer. This function never connects to or reads ``public``.
    """
    rows_by_table = {
        "leads": list(leads),
        "historical_outreach": list(historical_outreach),
        "outreach_messages": list(outreach_messages),
    }
    expected = expected_counts or {name: default for name, (_, default) in SOURCE_TABLES.items()}
    if set(expected) != set(SOURCE_TABLES):
        raise ValueError("expected_counts must specify all three legacy source tables")

    prepared = {}
    for source_table, rows in rows_by_table.items():
        if len(rows) != expected[source_table]:
            raise LegacyImportError(
                f"{source_table} count mismatch: expected {expected[source_table]}, "
                f"received {len(rows)}"
            )
        entries = []
        seen_ids = set()
        for row in rows:
            if not isinstance(row, dict):
                raise LegacyImportError(f"{source_table} rows must be mappings")
            source_id = _source_id(row)
            if source_id in seen_ids:
                raise LegacyImportError(f"{source_table} contains a duplicate source UUID")
            seen_ids.add(source_id)
            payload, digest = _payload(row)
            entries.append((source_id, row, payload, digest))
        prepared[source_table] = entries

    run_id = uuid.uuid4().hex
    row_hashes = [
        digest
        for source_table in SOURCE_TABLES
        for _, _, _, digest in prepared[source_table]
    ]
    source_digest = hashlib.sha256("".join(sorted(row_hashes)).encode()).hexdigest()
    counts = {name: len(prepared[name]) for name in SOURCE_TABLES}
    await db.execute("BEGIN IMMEDIATE")
    try:
        await db.execute(
            """INSERT INTO legacy_import_runs
               (id,status,counts_json,source_sha256)
               VALUES (?, 'started', ?, ?)""",
            (run_id, json.dumps(counts, sort_keys=True), source_digest),
        )
        reconciliation_count = 0
        for source_table, entries in prepared.items():
            for source_id, row, payload, digest in entries:
                if source_table == "leads":
                    email = _email(row, "email", "email_address", "recipient_email")
                    contact_id = "legacy-contact-" + uuid.UUID(source_id).hex
                    await db.execute(
                        """INSERT OR IGNORE INTO contacts
                           (id,company_id,contact_type,identity_status,source)
                           VALUES (?,NULL,'unknown','unresolved','legacy_import')""",
                        (contact_id,),
                    )
                    if email:
                        await db.execute(
                            """INSERT OR IGNORE INTO contact_addresses
                               (id,contact_id,address,normalized_address,address_type,
                                verification_status,is_shared,source)
                               VALUES (?,?,?,?,'email','unknown',0,'legacy_import')""",
                            (uuid.uuid4().hex, contact_id, email, email),
                        )
                    await db.execute(
                        """INSERT OR IGNORE INTO legacy_lead_imports
                           (source_id,source_email,normalized_email,source_status,
                            source_payload,payload_sha256,contact_id)
                           VALUES (?,?,?,?,?,?,?)""",
                        (source_id, email, email, _field(row, "status"), payload, digest, contact_id),
                    )
                    target_table, entity_type, entity_id = (
                        "legacy_lead_imports", "contact", contact_id
                    )
                elif source_table == "historical_outreach":
                    email = _email(row, "email", "email_address", "recipient_email")
                    domain = _field(row, "company_domain", "business_domain").lower()
                    identity = _field(row, "company_name", "business_name").lower()
                    await db.execute(
                        """INSERT OR IGNORE INTO legacy_outreach_events
                           (source_id,normalized_email,company_domain,company_identity,
                            source_payload,payload_sha256)
                           VALUES (?,?,?,?,?,?)""",
                        (source_id, email, domain, identity, payload, digest),
                    )
                    target_table, entity_type, entity_id = (
                        "legacy_outreach_events", "legacy_outreach", source_id
                    )
                else:
                    email = _email(row, "to_email", "recipient_email", "email")
                    status = _field(row, "status").lower()
                    sent_at = _field(row, "sent_at")
                    needs_reconciliation = int(status == "draft" and bool(sent_at))
                    await db.execute(
                        """INSERT OR IGNORE INTO legacy_messages
                           (source_id,normalized_email,source_status,source_sent_at,
                            source_payload,payload_sha256,requires_reconciliation)
                           VALUES (?,?,?,?,?,?,?)""",
                        (source_id, email, status, sent_at, payload, digest, needs_reconciliation),
                    )
                    target_table, entity_type, entity_id = (
                        "legacy_messages", "legacy_message", source_id
                    )
                    if needs_reconciliation:
                        await db.execute(
                            """INSERT OR IGNORE INTO reconciliation_queue
                               (id,source_table,source_id,reason_code,payload_sha256)
                               VALUES (?,?,?,?,?)""",
                            (
                                uuid.uuid4().hex, source_table, source_id,
                                "draft_with_sent_at", digest,
                            ),
                        )
                        reconciliation_count += 1

                async with db.execute(
                    f"SELECT payload_sha256 FROM {target_table} WHERE source_id=?",
                    (source_id,),
                ) as cursor:
                    existing = await cursor.fetchone()
                if not existing or existing[0] != digest:
                    raise LegacyImportConflict(
                        f"{source_table} source UUID payload differs from the imported record"
                    )
                await db.execute(
                    """INSERT OR IGNORE INTO legacy_source_map
                       (source_table,source_id,entity_type,entity_id,payload_sha256)
                       VALUES (?,?,?,?,?)""",
                    (source_table, source_id, entity_type, entity_id, digest),
                )
                async with db.execute(
                    """SELECT payload_sha256 FROM legacy_source_map
                       WHERE source_table=? AND source_id=?""",
                    (source_table, source_id),
                ) as cursor:
                    mapped = await cursor.fetchone()
                if not mapped or mapped[0] != digest:
                    raise LegacyImportConflict(
                        f"{source_table} source UUID mapping conflicts with prior import"
                    )

        if reconciliation_count != 30 and counts["outreach_messages"] == 130:
            raise LegacyImportError(
                f"expected 30 ambiguous drafts, found {reconciliation_count}"
            )
        await db.execute(
            """UPDATE legacy_import_runs
               SET status='validated', completed_at=CURRENT_TIMESTAMP
               WHERE id=? AND status='started'""",
            (run_id,),
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    return {
        "run_id": run_id,
        "counts": counts,
        "reconciliation_count": reconciliation_count,
        "source_sha256": source_digest,
        "status": "validated",
    }
