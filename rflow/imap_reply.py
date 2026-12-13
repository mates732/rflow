"""IMAP reply detection and outreach ledger integration.

Connects incoming email synchronization to the outreach ledger.
Processes replies idempotently using In-Reply-To, References, and sender address.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("rflow.imap_reply")

_MSG_ID_RE = re.compile(r'<([^>]+)>')
_EMAIL_RE = re.compile(r'\S+@\S+\.\S+')


def normalize_email_address(email: str) -> str:
    """Normalize an email address for matching."""
    return email.strip().lower()


def extract_email_from_header(header: str) -> str:
    """Extract email address from a From header."""
    match = re.search(r'<([^>]+)>', header)
    if match:
        return normalize_email_address(match.group(1))
    # Try plain email
    match = re.search(r'\S+@\S+\.\S+', header)
    if match:
        return normalize_email_address(match.group(0))
    return normalize_email_address(header)


def normalize_message_id(value: str) -> str:
    """Normalize a Message-ID for comparison: strip angle brackets, whitespace, lowercase."""
    if not value:
        return ""
    m = _MSG_ID_RE.search(value.strip())
    if m:
        return m.group(1).strip().lower()
    return value.strip().strip('<>').strip().lower()


def extract_message_ids(text: str) -> list[str]:
    """Extract all Message-ID-like tokens from a header value (e.g. References)."""
    if not text:
        return []
    ids = []
    for m in _MSG_ID_RE.finditer(text):
        ids.append(m.group(1).strip().lower())
    # Also try space-separated bare tokens
    for token in text.split():
        token = token.strip().strip('<>').strip()
        if token and '@' in token and token not in ids:
            ids.append(token.lower())
    return ids


def strip_re_prefix(subject: str) -> str:
    """Strip leading 'Re:' / 'Fwd:' / 'FW:' prefixes (case-insensitive) for subject matching."""
    if not subject:
        return ""
    s = subject.strip()
    while True:
        m = re.match(r'^(re|fw|fwd)\s*:\s*', s, re.IGNORECASE)
        if not m:
            break
        s = s[m.end():].strip()
    return s


def match_reply_to_contact(
    in_reply_to: str,
    references: str,
    sender_email: str,
    known_message_ids: dict[str, str],
    known_contact_emails: dict[str, str],
    subject: str = "",
    known_subjects: dict[str, str] | None = None,
) -> Optional[str]:
    """Match an incoming reply to a contact.

    Priority:
    1. In-Reply-To header matches a known sent message ID
    2. References header contains a known sent message ID
    3. Sender email matches a known contact email
    4. Subject (Re: stripped) matches a known sent message subject (last resort)

    Returns contact_id if matched, None otherwise.
    """
    # 1. Check In-Reply-To
    if in_reply_to:
        msg_id = normalize_message_id(in_reply_to)
        if msg_id and msg_id in known_message_ids:
            return known_message_ids[msg_id]

    # 2. Check References
    if references:
        for ref in extract_message_ids(references):
            if ref in known_message_ids:
                return known_message_ids[ref]

    # 3. Fallback: sender email match
    norm_sender = extract_email_from_header(sender_email)
    if norm_sender in known_contact_emails:
        return known_contact_emails[norm_sender]

    # 4. Last resort: subject match (handles modified/missing headers)
    if subject and known_subjects:
        subj_key = strip_re_prefix(subject)
        if subj_key:
            for known_msg_id, known_subj in known_subjects.items():
                if strip_re_prefix(known_subj) == subj_key:
                    if known_msg_id in known_message_ids:
                        return known_message_ids[known_msg_id]

    return None


class ReplyProcessor:
    """Processes incoming IMAP messages for reply detection."""

    def __init__(self, ledger=None, db_path: str = ""):
        self.ledger = ledger
        self.db_path = db_path
        self._processed_message_ids: set[str] = set()

    def is_duplicate(self, message_id: str) -> bool:
        """Check if a message has already been processed."""
        return message_id in self._processed_message_ids

    def mark_processed(self, message_id: str):
        """Mark a message as processed."""
        self._processed_message_ids.add(message_id)

    @staticmethod
    def _looks_automated(headers: dict, sender_email: str, body: str) -> bool:
        """Headers/body/sender signals of an auto-reply, OOO or list mail."""
        lowered = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
        if lowered.get("auto-submitted", "") not in ("", "no"):
            return True
        if any(k.startswith("x-auto-response") or k.startswith("x-autoresponder")
               or k == "x-bounce-reason" for k in lowered):
            return True
        if "list-id" in lowered or "list-unsubscribe" in lowered:
            return True
        sender = (sender_email or "").lower()
        local = sender.split("@", 1)[0]
        if local in ("mailer-daemon", "postmaster", "no-reply", "noreply",
                     "do-not-reply", "donotreply", "notifications"):
            return True
        text = (body or "").lower()
        ooo_markers = (
            "out of office", "out-of-office", "away from the office",
            "automatic reply", "auto-reply", "auto reply",
            "automatically generated", "this is an automated response",
            "returning on", "return on",
        )
        return any(marker in text for marker in ooo_markers)

    def process_reply(
        self,
        imap_message_id: str,
        in_reply_to: str,
        references: str,
        sender_header: str,
        subject: str,
        body: str,
        known_message_ids: dict[str, str] | None = None,
        known_contact_emails: dict[str, str] | None = None,
        known_subjects: dict[str, str] | None = None,
        headers: dict | None = None,
    ) -> Optional[dict]:
        """Process an incoming message as a potential reply.

        Returns dict with contact_id and reply details if matched, None otherwise.
        ``classification`` is "genuine" or "auto_reply": automated/OOO
        messages are matched for visibility but do not record a ledger
        reply (which would cancel follow-ups).
        """
        # Idempotency: skip already-processed messages
        if self.is_duplicate(imap_message_id):
            logger.info(f"Skipping duplicate IMAP message: {imap_message_id}")
            return None

        sender_email = extract_email_from_header(sender_header)
        classification = "auto_reply" if self._looks_automated(
            headers or {}, sender_email, body or "") else "genuine"
        if known_message_ids is None:
            known_message_ids = (
                self.ledger.find_contacts_by_message_ids(
                    extract_message_ids(in_reply_to) + extract_message_ids(references)
                ) if self.ledger else {}
            )
        if known_contact_emails is None:
            contact = self.ledger.find_contact_by_email(sender_email) if self.ledger else None
            known_contact_emails = {sender_email: contact.id} if contact else {}
        contact_id = match_reply_to_contact(
            in_reply_to, references, sender_email,
            known_message_ids, known_contact_emails,
            subject=subject, known_subjects=known_subjects,
        )

        if contact_id is None:
            logger.info(f"No matching contact for message from {sender_email}")
            self.mark_processed(imap_message_id)
            return None

        # Record reply in OutreachLedger (genuine human replies only)
        if self.ledger and classification == "genuine":
            if not self.ledger.record_reply(contact_id=contact_id, message_id=imap_message_id):
                raise RuntimeError("Could not record reply in outreach ledger")
            logger.info("Reply recorded for contact %s, follow-ups cancelled", contact_id)

        result = {
            "contact_id": contact_id,
            "classification": classification,
            "imap_message_id": imap_message_id,
            "sender_email": sender_email,
            "subject": subject,
            "body": body,
            "in_reply_to": in_reply_to,
            "references": references,
            "received_at": datetime.now(timezone.utc).isoformat(),
        }

        self.mark_processed(imap_message_id)
        return result
