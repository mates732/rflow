"""Generic SMTP + IMAP mailbox provider.

Works with any real mailbox: AgentMail (their IMAP/SMTP relay), Fastmail,
a Google Workspace account with an app password, or self-hosted mail.

.env:
    SMTP_HOST=            IMAP_HOST=
    SMTP_PORT=587         IMAP_PORT=993
    SMTP_USERNAME=        IMAP_USERNAME=   (defaults to SMTP_USERNAME)
    SMTP_PASSWORD=        IMAP_PASSWORD=   (defaults to SMTP_PASSWORD)

Sends as the configured persona (name + email). IMAP polling fetches
UNSEEN inbox messages and marks them seen after retrieval.
"""

import asyncio
import email
import email.policy
import hashlib
import imaplib
import logging
import re
from dataclasses import asdict, dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid, parseaddr
from html.parser import HTMLParser

import aiosmtplib

from rflow.integrations.mail_provider import (
    InboundMessage,
    MailIdentity,
    MailProvider,
    SendResult,
    identity_from_config,
    looks_like_bounce,
)
from rflow.integrations.signature import SignatureError, load_signature, set_body

_PRESERVED_INBOUND_HEADERS = (
    "Auto-Submitted", "X-Autoreply", "X-Autorespond", "X-Autoresponse",
    "Precedence", "References",
)
_MESSAGE_ID_TOKEN = re.compile(r"<[^<>\s]+>")
logger = logging.getLogger("rflow.smtp")


def reply_references(message: dict) -> str:
    """Build a safe RFC References chain from the saved inbound message."""
    headers = message.get("headers") or {}
    raw = str(headers.get("references") or "")
    values = [
        value for value in _MESSAGE_ID_TOKEN.findall(raw)
        if "@" in value and len(value) <= 998
    ]
    message_id = str(message.get("message_id") or "").strip()
    if message_id in _MESSAGE_ID_TOKEN.findall(message_id) and "@" in message_id:
        values.append(message_id)
    return " ".join(dict.fromkeys(values))


class _HTMLTextParser(HTMLParser):
    """Extract visible message text without script or style content."""

    _BLOCK_TAGS = frozenset({"br", "div", "li", "p", "tr"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._hidden_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._hidden_depth += 1
        elif tag in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._hidden_depth:
            self._hidden_depth -= 1
        elif tag in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data):
        if not self._hidden_depth:
            self._parts.append(data)


def _html_to_text(content: str) -> str:
    parser = _HTMLTextParser()
    parser.feed(content)
    parser.close()
    return re.sub(r"\n[ \t]*\n+", "\n", "".join(parser._parts)).strip()


# Refused or never connected: the server definitely has no copy. Anything else
# (a drop or timeout mid-conversation, an unknown error) might have come after
# DATA was accepted, so the outcome is uncertain.
_DEFINITE_SMTP_ERRORS = (
    aiosmtplib.SMTPConnectError, aiosmtplib.SMTPConnectTimeoutError,
    aiosmtplib.SMTPAuthenticationError, aiosmtplib.SMTPHeloError,
    aiosmtplib.SMTPNotSupported, aiosmtplib.SMTPRecipientsRefused,
    aiosmtplib.SMTPSenderRefused, aiosmtplib.SMTPDataError,
)


@dataclass
class SmtpSettings:
    """Another inbox's server settings, for a caller that keeps them itself.
    Store the password somewhere safe; only public() is fit for a database."""

    host: str
    username: str
    password: str = field(repr=False)
    port: int = 587
    imap_host: str = ""
    imap_port: int = 993

    def public(self) -> dict:
        data = asdict(self)
        data.pop("password")
        return data


@dataclass(frozen=True)
class TestEmailPermit:
    """Immutable wire-message binding for the isolated email-test command."""

    recipient: str
    sender: str
    subject: str
    body: str
    message_id: str
    message_sha256: str


class SmtpImapProvider(MailProvider):
    name = "smtp"
    carries_headers = True
    IMAP_MAX_RETRIES = 3
    IMAP_BASE_DELAY = 1.0
    IMAP_MAX_DELAY = 30.0

    def __init__(self, config, env, *, identity: MailIdentity | None = None,
                 smtp: SmtpSettings | None = None):
        self.config = config
        self.main_mailbox = identity is None and smtp is None
        self._pending_acks: dict[str, tuple[bytes, bytes]] = {}
        self._sync_checkpoint: dict | None = None
        self.last_uidvalidity = ""
        self.reply_batch_complete = False
        # Settable: a mailbox transport points it at the inbox it sends from.
        self.identity = identity or identity_from_config(config)
        if smtp is not None:  # another inbox: its own settings, not the .env's
            self.smtp_host, self.smtp_port = smtp.host, int(smtp.port or 587)
            self.smtp_user, self.smtp_pass = smtp.username, smtp.password
            self.imap_host = smtp.imap_host or smtp.host
            self.imap_port = int(smtp.imap_port or 993)
            self.imap_user, self.imap_pass = smtp.username, smtp.password
            return
        self.smtp_host = getattr(env, "smtp_host", "")
        self.smtp_port = int(getattr(env, "smtp_port", 587) or 587)
        self.smtp_user = getattr(env, "smtp_username", "")
        self.smtp_pass = getattr(env, "smtp_password", "")
        self.imap_host = getattr(env, "imap_host", "") or self.smtp_host
        self.imap_port = int(getattr(env, "imap_port", 993) or 993)
        self.imap_user = getattr(env, "imap_username", "") or self.smtp_user
        self.imap_pass = getattr(env, "imap_password", "") or self.smtp_pass

    def is_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_user and self.smtp_pass)

    def prepare_message(
        self, to_email, subject, body, *, item_id="", headers=(),
        in_reply_to="", references="",
    ):
        """Shared wire rendering for private review and the SMTP boundary."""
        sig = load_signature(self.config)
        address = self.identity.address or self.smtp_user
        msg = EmailMessage()
        msg["To"] = to_email
        msg["From"] = formataddr((self.identity.display_name, address))
        msg["Reply-To"] = address
        msg["Subject"] = subject
        for name, value in headers:
            msg[name] = value
        if item_id:
            import hashlib
            identity = hashlib.sha256(item_id.encode()).hexdigest()
            msg["Message-ID"] = f"<rflow.{identity}@{address.split('@')[-1]}>"
        else:
            msg["Message-ID"] = make_msgid(domain=address.split("@")[-1])
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = references or in_reply_to
        set_body(msg, body, sig)
        if item_id:
            for index, part in enumerate(msg.walk()):
                if part.is_multipart():
                    part.set_boundary(f"rflow-{identity}-{index}")
        return msg

    async def _send_smtp_once(self, message):
        """One SMTP transaction; retry policy belongs to the calling workflow."""
        await aiosmtplib.send(
            message, sender=self.identity.address or self.smtp_user,
            hostname=self.smtp_host, port=self.smtp_port,
            username=self.smtp_user, password=self.smtp_pass,
            start_tls=(self.smtp_port != 465),
            use_tls=(self.smtp_port == 465), timeout=30,
        )

    def validate_test_message(self, message, permit: TestEmailPermit) -> None:
        """Fail closed on anything outside the fixed, one-recipient test wire."""
        if not isinstance(permit, TestEmailPermit):
            raise TypeError("isolated test-send permit required")
        if (self.name != "smtp" or not self.main_mailbox
                    or self.smtp_host.lower() != "smtppro.zoho.eu" or self.smtp_port != 465):
            raise ValueError("email test requires the primary Zoho Europe SMTP mailbox")
        if not self.is_configured() or not self.smtp_pass:
            raise ValueError("configured SMTP mailbox is incomplete")
        sender = (self.identity.address or "").strip().lower()
        if (not sender or sender != permit.sender.strip().lower()
                    or self.smtp_user.strip().lower() != sender):
            raise ValueError("test message sender does not match the configured mailbox")
        if message.get_all("Cc") or message.get_all("Bcc") or any(
            message.get_all(header)
            for header in ("Resent-To", "Resent-Cc", "Resent-Bcc")
        ):
            raise ValueError("email test refuses CC/BCC and resent recipients")
        to_values = message.get_all("To", [])
        to_addresses = [address.strip().lower() for _, address in getaddresses(to_values) if address]
        if (len(to_values) != 1 or len(to_addresses) != 1
                    or to_addresses[0] != permit.recipient.strip().lower()):
            raise ValueError("email test recipient does not match its fixed permit")
        if parseaddr(str(message.get("From", "")))[1].strip().lower() != sender:
            raise ValueError("test message From address does not match the configured mailbox")
        if parseaddr(str(message.get("Reply-To", "")))[1].strip().lower() != sender:
            raise ValueError("test message Reply-To does not match the configured mailbox")
        if (str(message.get("Subject", "")) != permit.subject
                    or str(message.get("Message-ID", "")) != permit.message_id
                    or message.is_multipart()
                    or message.get_content_type() != "text/plain"):
            raise ValueError("test message headers or content type changed")
        body = message.get_content()
        if body.rstrip("\r\n") != permit.body:
            raise ValueError("test message body differs from its fixed preview")
        if hashlib.sha256(message.as_bytes()).hexdigest() != permit.message_sha256:
            raise ValueError("test message wire differs from its approved preview")

    async def send_test_message(self, message, permit: TestEmailPermit) -> SendResult:
        """Send one approved test message using the normal SMTP transport once."""
        self.validate_test_message(message, permit)
        code = None
        try:
            await self._send_smtp_once(message)
            code = 250
        except (ValueError, TypeError, OSError) as exc:
            code = getattr(exc, "code", None)
            logger.error("Test SMTP send failed (%s, code=%s)", type(exc).__name__, code)
            return SendResult(
                    ok=False,
                    error=type(exc).__name__ + (f" SMTP {code}" if code else ""),
                    uncertain=not isinstance(exc, _DEFINITE_SMTP_ERRORS),
                    smtp_code=code,
                    smtp_attempts=1,
            )
        return SendResult(
            ok=True,
            message_id=permit.message_id,
            thread_ref=permit.message_id,
            smtp_code=code,
            smtp_attempts=1,
        )

    async def send_email(
        self,
        to_email: str,
        subject: str,
        body: str,
        thread_ref: str = "",
        in_reply_to: str = "",
        headers=(),
        outreach_permit=None,
        references="",
    ) -> SendResult:
        from rflow import outreach
        state = getattr(self, "outreach_state", None)
        if isinstance(outreach_permit, outreach.SendPermit):
            state = outreach_permit.state
        strict = await outreach.transport_required(self.config, state)
        if strict:
            from rflow import reviewed_sending
            reviewed = reviewed_sending.enabled(self.config)
            from datetime import datetime
            from zoneinfo import ZoneInfo

            from rflow.config import compliance_footer_lines, operator_timezone
            from rflow.gate import autopilot_review, pre_send_check
            if not isinstance(outreach_permit, outreach.SendPermit):
                return SendResult(ok=False, error="strict outreach: direct SMTP requires a checked outbox permit")
            state = outreach_permit.state
            prospect = await state.get_prospect(outreach_permit.prospect_id)
            item = await state.get_outbox_item(outreach_permit.item_id)
            human_reply = outreach.human_reviewed_reply(item)
            problems = await outreach.eligibility_problems(state, self.config, prospect, item=item)
            problem = await outreach.mailbox_problem(state, self.config)
            if problem:
                problems.append(problem)
            from rflow.operator_center import automation_allowed
            operator_sending_allowed = await automation_allowed(
                state, "outbound_email_sending")
            if (not self.config.channels.email.enabled
                    or await state.get_setting("sending_paused")
                    or not operator_sending_allowed):
                problems.append("sending disabled or paused")
            problem = outreach.sender_problem(self, self.config)
            if problem:
                problems.append(problem)
            if (not item or item["status"] != "sending" or (
                    not reviewed and not human_reply
                    and (item["kind"] != "sequence" or item["step"] != 1))
                    or item["prospect_id"] != outreach_permit.prospect_id or item["to_email"] != to_email):
                problems.append("invalid claimed outbox item")
            if prospect is not None:
                expected = item["body"] if (reviewed or human_reply) and item else outreach.draft(self.config, prospect)
                footer = "\n".join(compliance_footer_lines(self.config))
                if not expected.rstrip().endswith(footer):
                    expected = expected.rstrip() + "\n\n" + footer
                expected_subject = item["subject"] if (reviewed or human_reply) and item else outreach.SUBJECT
                if subject != expected_subject or body != expected or to_email != prospect.email:
                    problems.append("message/recipient differs from checked Czech rule")
                if reviewed and item:
                    problem = await reviewed_sending.content_problem(state, self.config, item, prospect)
                    if problem:
                        problems.append(problem)
            from_email = str(getattr(self.config.persona, "email", "") or "").strip()
            allowed_unsubscribe = (
                item is not None and item.get("kind") in ("sequence", "followup")
                and len(headers) == 1
                and isinstance(headers[0], (tuple, list)) and len(headers[0]) == 2
                and isinstance(headers[0][0], str)
                and headers[0][0].lower() == "list-unsubscribe"
                and headers[0][1] == f"<mailto:{from_email}?subject=odhlasit>"
            )
            if (headers and not allowed_unsubscribe) or (
                    not reviewed and not human_reply and (thread_ref or in_reply_to)):
                problems.append("extra transport headers/threads not authorized in strict mode")
            if (reviewed or human_reply) and item and (
                    thread_ref != item["thread_ref"] or in_reply_to != item["in_reply_to"]):
                problems.append("transport thread differs from reviewed message")
            if item and item.get("kind") == "reply":
                inbound_id = str(item.get("campaign_id") or "").removeprefix("inbox:")
                inbound = await state.get_inbox_message(inbound_id) if inbound_id else None
                expected_references = reply_references(inbound or {})
                if references != expected_references:
                    problems.append("transport References differ from the saved inbox thread")
            elif references:
                problems.append("References are only authorized for reviewed replies")
            from rflow.config import compliance_of
            compliance = compliance_of(self.config)
            gate = pre_send_check(to_email, subject, body, prospect=prospect, allow_risky=False,
                                  postal_address=compliance.postal_address,
                                  do_not_contact=compliance.do_not_contact)
            problems.extend(gate.reasons)
            problems.extend(autopilot_review(subject, body, self.config, recipient=to_email))
            if problems:
                await outreach.record_block(state, getattr(prospect, "company_id", ""), problems)
                return SendResult(ok=False, error="strict outreach: " + "; ".join(problems)[:250])
            day = datetime.now(ZoneInfo(operator_timezone(self.config))).date().isoformat()
            if reviewed:
                consumed = await reviewed_sending.consume(
                    state, self.config, item, prospect)
            elif human_reply:
                consumed = True
            else:
                consumed = await state.consume_outreach_permit(
                    item["id"], prospect.company_id, day,
                    min(5, self.config.channels.email.max_daily_sends))
            if not consumed:
                return SendResult(ok=False, error="strict outreach: reservation invalid, duplicate or paused")
        try:
            msg = self.prepare_message(to_email, subject, body, headers=headers, in_reply_to=in_reply_to,
                                       references=references,
                                       item_id=item["id"] if strict else "")
        except SignatureError as e:
            return SendResult(ok=False, error=f"signature: {e}"[:300])
        message_id = str(msg["Message-ID"])

        attempts = 0
        response_code = None
        try:
            while True:
                attempts += 1
                if strict:
                    # Recheck after a connection backoff, without reusing the permit.
                    if attempts > 1:
                        reasons = await outreach.eligibility_problems(
                            state, self.config, await state.get_prospect(outreach_permit.prospect_id), item=item)
                        if reviewed:
                            current = await state.get_outbox_item(item["id"])
                            person = await state.get_prospect(outreach_permit.prospect_id)
                            if not current or not person or reviewed_sending.digest(current) != reviewed_sending.digest(item):
                                reasons.append("reviewed message changed during retry")
                            elif await reviewed_sending.content_problem(state, self.config, current, person):
                                reasons.append("reviewed content or context changed during retry")
                        mailbox = await outreach.mailbox_problem(state, self.config)
                        if mailbox:
                            reasons.append(mailbox)
                        from rflow.operator_center import automation_allowed
                        operator_sending_allowed = await automation_allowed(
                            state, "outbound_email_sending")
                        if (not self.config.channels.email.enabled
                                or await state.get_setting("sending_paused")
                                or not operator_sending_allowed):
                            reasons.append("sending disabled or paused")
                        if reasons:
                            await state.finish_outreach_send(item["id"], "failed", "retry blocked")
                            return SendResult(ok=False, error="strict outreach: connection retry blocked",
                                              smtp_attempts=attempts - 1)
                    await state.log_action("smtp_attempt", "sender", {
                        "outbox_id": item["id"], "attempt": attempts, "message_id": message_id})
                try:
                    await self._send_smtp_once(msg)
                    response_code = 250  # send() completed with positive DATA response.
                    break
                except aiosmtplib.SMTPConnectError as exc:
                    code = getattr(exc, "code", None)
                    if attempts >= 3 or (code is not None and not 400 <= code < 500):
                        raise
                    logger.warning("SMTP connection attempt %d failed (%s); bounded backoff",
                                   attempts, type(exc).__name__)
                    await asyncio.sleep(2 ** (attempts - 1))
        except (aiosmtplib.SMTPException, ValueError, TypeError, OSError) as e:
            if strict:
                await state.finish_outreach_send(item["id"], "uncertain" if not isinstance(e, _DEFINITE_SMTP_ERRORS) else "failed",
                                                 type(e).__name__)
            code = getattr(e, "code", None)
            logger.error("SMTP send failed (%s, code=%s)", type(e).__name__, code)
            return SendResult(ok=False, error=f"{type(e).__name__}" + (f" SMTP {code}" if code else ""),
                              uncertain=not isinstance(e, _DEFINITE_SMTP_ERRORS),
                              smtp_code=code, smtp_attempts=attempts)
        if strict:
            await state.finish_outreach_send(item["id"], "sent")
        return SendResult(ok=True, message_id=message_id, thread_ref=message_id,
                          smtp_code=response_code, smtp_attempts=attempts)

    async def get_test_reply(
        self, message_id: str, expected_from: str, expected_subject: str,
    ) -> InboundMessage | None:
        """Read only replies to one test Message-ID; never marks mail as seen."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._fetch_test_reply, message_id, expected_from, expected_subject,
        )

    def _fetch_test_reply(
        self, message_id: str, expected_from: str, expected_subject: str,
    ) -> InboundMessage | None:
        if (not message_id or any(char in message_id for char in "\r\n")
                or not expected_from or any(char in expected_from for char in "\r\n\"")
                or not expected_subject or any(char in expected_subject for char in "\r\n")):
            raise ValueError("invalid test reply search criteria")

        def quote(value: str) -> str:
            return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

        conn = imaplib.IMAP4_SSL(self.imap_host, self.imap_port, timeout=30)
        try:
            conn.login(self.imap_user, self.imap_pass)
            status, _ = conn.select("INBOX", readonly=True)
            if status != "OK":
                raise RuntimeError("IMAP test inbox selection failed")
            subject_key = expected_subject.split("–", 1)[0].strip()
            status, data = conn.uid(
                "search", None, "FROM", quote(expected_from),
                "SUBJECT", quote(subject_key),
            )
            if status != "OK":
                raise RuntimeError("IMAP test reply search failed")
            candidates = data[0].split() if data and data[0] else []
            replies = []
            for uid in sorted(candidates):
                status, parts = conn.uid(
                    "fetch", uid,
                    "(BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT MESSAGE-ID IN-REPLY-TO REFERENCES)])",
                )
                if status != "OK" or not parts or not isinstance(parts[0], tuple):
                    raise RuntimeError("IMAP test reply header fetch failed")
                header = email.message_from_bytes(parts[0][1], policy=email.policy.default)
                sender = parseaddr(str(header.get("From", "")))[1].strip().lower()
                references = str(header.get("References", "")).split()
                if (sender != expected_from.strip().lower()
                        or (str(header.get("In-Reply-To", "")).strip() != message_id
                            and message_id not in references)):
                    continue
                recipients = [
                    address.strip().lower()
                    for _, address in getaddresses(header.get_all("To", [])) if address
                ]
                if recipients != [self.identity.address.strip().lower()]:
                    continue
                replies.append(uid)
            if len(replies) > 1:
                raise RuntimeError("More than one exact test reply was found; refusing ambiguity")
            if not replies:
                return None
            status, parts = conn.uid("fetch", replies[0], "(BODY.PEEK[])")
            if status != "OK" or not parts or not isinstance(parts[0], tuple):
                raise RuntimeError("IMAP test reply fetch failed")
            parsed = self._parse_rfc822(parts[0][1], strict=True)
            if not parsed:
                raise RuntimeError("IMAP test reply could not be parsed")
            if (parsed.from_email != expected_from.strip().lower()
                    or parsed.in_reply_to.strip() != message_id
                    and message_id not in parsed.headers.get("references", "").split()):
                raise RuntimeError("IMAP test reply changed after header verification")
            if [
                address.strip().lower()
                for _, address in getaddresses([parsed.to_email]) if address
            ] != [self.identity.address.strip().lower()]:
                raise RuntimeError("IMAP test reply recipient changed after header verification")
            replies = [parsed]
            return replies[0]
        finally:
            try:
                conn.logout()
            except (ValueError, TypeError, OSError) as exc:
                logger.warning("IMAP test logout failed (%s)", type(exc).__name__)

    async def get_replies(self, limit: int = 50) -> list[InboundMessage]:
        from rflow.outreach import enabled

        self.reply_batch_complete = False
        loop = asyncio.get_event_loop()
        strict = enabled(self.config)
        attempts = self.IMAP_MAX_RETRIES if strict else 1
        for attempt in range(attempts):
            try:
                return await loop.run_in_executor(None, self._fetch_unseen, limit)
            except (imaplib.IMAP4.error, OSError, TimeoutError, RuntimeError) as e:
                if attempt + 1 == attempts:
                    logger.error("IMAP fetch failed (%s)", type(e).__name__)
                    raise
                delay = min(
                    self.IMAP_BASE_DELAY * (2 ** attempt),
                    self.IMAP_MAX_DELAY,
                )
                logger.warning(
                    "IMAP fetch failed (%s); retry %s/%s in %.1f seconds",
                    type(e).__name__, attempt + 1, attempts - 1, delay,
                )
                await asyncio.sleep(delay)
            except Exception as e:
                logger.error("IMAP fetch failed (%s)", type(e).__name__)
                raise
        raise RuntimeError("IMAP fetch ended without a result")

    def set_sync_checkpoint(self, checkpoint: dict | None):
        self._sync_checkpoint = checkpoint

    def _fetch_unseen(self, limit: int) -> list[InboundMessage]:
        from rflow.outreach import enabled
        strict = enabled(self.config)
        out: list[InboundMessage] = []
        conn = imaplib.IMAP4_SSL(self.imap_host, self.imap_port, timeout=30)
        try:
            conn.login(self.imap_user, self.imap_pass)
            status, _ = conn.select("INBOX", readonly=strict)
            if strict and status != "OK":
                raise RuntimeError("IMAP inbox selection failed")
            validity = b""
            if strict:
                _, response = conn.response("UIDVALIDITY")
                if not response or not response[0]:
                    raise RuntimeError("IMAP UID validity missing")
                validity = response[0]
                self.last_uidvalidity = validity.decode("ascii", errors="strict")
                checkpoint = self._sync_checkpoint or {}
                checkpoint_uid = (
                    int(checkpoint.get("last_uid") or 0)
                    if checkpoint.get("uidvalidity") == self.last_uidvalidity
                    else 0
                )
                status, data = conn.uid("search", None, "ALL")
            else:
                status, data = conn.search(None, "UNSEEN")
            if status != "OK":
                if strict:
                    raise RuntimeError("IMAP UID search failed")
                return []
            all_ids = data[0].split()
            if strict:
                all_ids = [
                    uid for uid in all_ids
                    if uid.isdigit() and int(uid) > checkpoint_uid
                ]
                all_ids.sort(key=int)
                ids = all_ids[:limit]
                self.reply_batch_complete = len(all_ids) <= limit
            else:
                ids = all_ids[-limit:]
                self.reply_batch_complete = True
            for msg_id in ids:
                status, parts = (conn.uid("fetch", msg_id, "(BODY.PEEK[])") if strict
                                 else conn.fetch(msg_id, "(RFC822)"))
                if status != "OK" or not parts or not isinstance(parts[0], tuple):
                    if strict:
                        raise RuntimeError("IMAP message fetch failed")
                    continue
                parsed = self._parse_rfc822(parts[0][1], strict=strict)
                if parsed:
                    if strict:
                        uid = msg_id.decode("ascii", errors="strict")
                        parsed.folder = "inbox"
                        parsed.uidvalidity = self.last_uidvalidity
                        parsed.uid = uid
                        parsed.provider_id = (
                            f"imap:INBOX:{self.last_uidvalidity}:{uid}"
                        )
                        self._pending_acks[parsed.provider_id] = (msg_id, validity)
                    out.append(parsed)
                elif strict:
                    raise RuntimeError("IMAP message parsing failed")
        finally:
            try:
                conn.logout()
            except OSError:
                pass
        return out

    async def acknowledge_reply(self, provider_id: str):
        pending = self._pending_acks.get(provider_id)
        if pending is None:
            return
        await asyncio.get_running_loop().run_in_executor(None, self._acknowledge_uid, *pending)
        self._pending_acks.pop(provider_id, None)

    def _acknowledge_uid(self, uid: bytes, validity: bytes):
        conn = imaplib.IMAP4_SSL(self.imap_host, self.imap_port, timeout=30)
        try:
            conn.login(self.imap_user, self.imap_pass)
            status, _ = conn.select("INBOX")
            if status != "OK":
                raise RuntimeError("IMAP acknowledgement selection failed")
            _, response = conn.response("UIDVALIDITY")
            if not response or response[0] != validity:
                raise RuntimeError("IMAP UID validity changed; acknowledgement refused")
            status, _ = conn.uid("store", uid, "+FLAGS", r"(\Seen)")
            if status != "OK":
                raise RuntimeError("IMAP acknowledgement failed")
        finally:
            conn.logout()

    @staticmethod
    def _parse_rfc822(raw: bytes, strict: bool = False) -> InboundMessage | None:
        try:
            msg = email.message_from_bytes(raw, policy=email.policy.default)
        except Exception:
            if strict:
                raise
            return None
        from_email = parseaddr(str(msg.get("From", "")))[1].lower()
        if not from_email:
            return None
        subject = str(msg.get("Subject", ""))

        body = ""
        try:
            part = msg.get_body(preferencelist=("plain", "html"))
            if part is not None:
                body = part.get_content()
                if part.get_content_type() == "text/html":
                    body = _html_to_text(body)
        except Exception:
            if strict:
                raise
            pass

        message_id = str(msg.get("Message-ID", "")).strip()
        recipients = ", ".join(
            address for _, address in getaddresses(msg.get_all("To", [])) if address)
        in_reply_to = str(msg.get("In-Reply-To", "")).strip()
        is_bounce = looks_like_bounce(from_email, subject)
        has_attachments = any(
            part.get_content_disposition() == "attachment" or part.get_filename()
            for part in msg.walk()
        )
        if is_bounce and not in_reply_to:
            in_reply_to = str(msg.get("Original-Message-ID", "")).strip()
            if not in_reply_to:
                for part in msg.walk():
                    if part.get_content_type() in ("message/rfc822", "message/delivery-status"):
                        blocks = part.get_payload()
                        if isinstance(blocks, list):
                            for block in blocks:
                                field = "Message-ID" if part.get_content_type() == "message/rfc822" else "Original-Message-ID"
                                original = str(block.get(field, "")).strip()
                                if original:
                                    in_reply_to = original
                                    break
                    if in_reply_to:
                        break
        return InboundMessage(
            provider_id=hashlib.sha256(raw).hexdigest(),
            from_email=from_email,
            to_email=recipients,
            subject=subject,
            body=(body or "")[:5000],
            message_id=message_id,
            in_reply_to=in_reply_to,
            thread_ref=in_reply_to,
            date=str(msg.get("Date", "")),
            is_bounce=is_bounce,
            has_attachments=has_attachments,
            # Hosted H7: what tells an automatic reply from a person's.
            headers={name.lower(): str(msg.get(name, "")) for name in _PRESERVED_INBOUND_HEADERS
                     if msg.get(name)},
        )

    async def test_connection(self) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "SMTP_HOST / SMTP_USERNAME / SMTP_PASSWORD missing from .env"
        # SMTP handshake
        try:
            smtp = aiosmtplib.SMTP(
                hostname=self.smtp_host, port=self.smtp_port,
                start_tls=(self.smtp_port != 465),
                use_tls=(self.smtp_port == 465), timeout=15,
            )
            await smtp.connect()
            await smtp.login(self.smtp_user, self.smtp_pass)
            await smtp.quit()
        except (ValueError, TypeError, OSError, RuntimeError) as e:
            return False, f"SMTP login failed ({type(e).__name__})"
        # IMAP handshake
        loop = asyncio.get_event_loop()

        def _imap_check():
            conn = imaplib.IMAP4_SSL(self.imap_host, self.imap_port, timeout=15)
            try:
                conn.login(self.imap_user, self.imap_pass)
            finally:
                try:
                    conn.logout()
                except OSError:
                    pass

        try:
            await loop.run_in_executor(None, _imap_check)
        except (ValueError, TypeError, OSError) as e:
            return False, f"SMTP OK but IMAP login failed ({type(e).__name__})"
        return True, "SMTP + IMAP authenticated; no message sent"
