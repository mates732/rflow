"""Experimental warmup-message exchange between configured mailboxes.

Delivery to a mailbox does not establish inbox placement or sender reputation.
Strict Czech SMTP requires an outbox permit and does not currently authorize
these warmup sends.

The service is separate from cold email: warmup sends never touch the
cold-email cap (channels.email.warmup), and each warmup mailbox has its own
daily warmup budget (sends_per_day). Run it every heartbeat alongside the
outbox drain.

Warmup members live in the warmup table plus the main mailbox;
enroll extra inboxes with ``rflow warmup-service enroll <address>``.
"""

from __future__ import annotations

import logging
import random
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from rflow.integrations.mail_provider import (
    MailProvider,
    get_mail_provider,
    NATIVE_PROVIDERS,
)
from rflow.mailboxes import build_provider
from rflow.send_gateway import SendGateway
from rflow.secrets import SecretStore
from rflow.state import StateManager, _new_id, _norm

logger = logging.getLogger("rflow.warmup")

WARMUP_HEADER = "x-rflow-warmup"
WARMUP_SENDS_PER_DAY = 5
WARMUP_MIN_MEMBERS = 2

# Short, human-looking warmup emails in Czech. Nothing sells, nothing links,
# nothing looks like marketing: just two people catching up. A mailbox that
# only ever sends campaign mail looks like a bot; one that also has real
# conversations doesn't.
WARMUP_TEMPLATES: list[tuple[str, str]] = [
    ("Dobry den",
     "Dobry den,\ndekuji za zpravu. Ozvu se az budu vedet vic. Hezky zbytek dne."),
    ("Diky",
     "Diky moc. To je presne to, co jsem potreboval vedet. Mej se."),
    ("Schuzka",
     "Ahoj, schuzka v utery v deset ti vyhovuje? Dej vedet, jestli se ti to hodi."),
    ("Dokumenty",
     "Dobry den, posilam vam dokumenty k nahloubeni. Dejte vedet, jestli neco chybi."),
    ("Dnes vecer",
     "Ahoj, stihnes dnes vecer posedet? Muj program je volny od osmi."),
    ("Faktura",
     "Dobry den, faktura je v priloze. Diky za spolupraci."),
    ("Vikend",
     "Ahoj, jaky mas plan na vikend? Nechces se stavit na kafe?"),
    ("Potvrzeni",
     "Dobry den, potvrzuji prijeti. Ozvu se, az budu mit aktualizaci."),
    ("Podklady",
     "Ahoj, podklady jsou pripraveny. Kdy na ne chces kouknout?"),
    ("Zavolam",
     "Dobry den, zavolam vam zitra rano. Mejte se hezky."),
]


@dataclass
class WarmupMember:
    """One mailbox taking part in the warmup pool."""
    address: str
    provider: str          # gmail | smtp | microsoft
    is_main: bool
    enabled: bool
    started_at: str
    sends_per_day: int
    sent_today: int
    received_today: int
    spam_hits: int
    inbox_placements: int
    last_sent_at: str | None
    day: str               # local date the counters belong to


@dataclass
class WarmupReport:
    """Result of one warmup cycle."""
    sent: int
    received: int
    members: list[WarmupMember]
    detail: str


class WarmupService:
    """Sends and receives warmup mail between enrolled mailboxes."""

    def __init__(self, state: StateManager, config, env):
        self.state = state
        self.config = config
        self.env = env
        self.secrets = SecretStore()
        self._providers: dict[str, MailProvider | None] = {}
        self._sent_ids: set[str] = set()
        self._today = date.today().isoformat()
        # Centralized outbound gateway for warmup sends too.
        self.send_gateway = SendGateway(state, config, provider=None)

    # ── setup / teardown ──────────────────────────────────────────────

    async def init_db(self) -> None:
        """Make sure the warmup tables exist."""
        async with self.state._connect() as db:
            await db.execute(
                "CREATE TABLE IF NOT EXISTS warmup_members ("
                "address TEXT PRIMARY KEY,"
                "provider TEXT NOT NULL DEFAULT '',"
                "enabled INTEGER NOT NULL DEFAULT 1,"
                "started_at TEXT NOT NULL DEFAULT '',"
                "sends_per_day INTEGER NOT NULL DEFAULT 5,"
                "sent_today INTEGER NOT NULL DEFAULT 0,"
                "received_today INTEGER NOT NULL DEFAULT 0,"
                "spam_hits INTEGER NOT NULL DEFAULT 0,"
                "inbox_placements INTEGER NOT NULL DEFAULT 0,"
                "last_sent_at TEXT DEFAULT '',"
                "last_checked_at TEXT DEFAULT '',"
                "day TEXT NOT NULL DEFAULT '')")
            await db.execute(
                "CREATE TABLE IF NOT EXISTS warmup_messages ("
                "id TEXT PRIMARY KEY,"
                "from_address TEXT NOT NULL,"
                "to_address TEXT NOT NULL,"
                "subject TEXT NOT NULL DEFAULT '',"
                "message_id TEXT DEFAULT '',"
                "status TEXT NOT NULL DEFAULT 'sent',"
                "sent_at TEXT NOT NULL DEFAULT '',"
                "replied_at TEXT DEFAULT '',"
                "in_reply_to TEXT DEFAULT '')")
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_warmup_messages_from "
                "ON warmup_messages(from_address)")
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_warmup_messages_to "
                "ON warmup_messages(to_address)")
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_warmup_messages_status "
                "ON warmup_messages(status)")
            await db.commit()

    # ── configuration ─────────────────────────────────────────────────

    def enabled(self) -> bool:
        """Warmup runs when a native mail provider is configured."""
        email = getattr(self.config, "channels", None)
        email = getattr(email, "email", None)
        provider = (getattr(email, "provider", "") or "").strip().lower()
        return provider in NATIVE_PROVIDERS

    async def main_member(self) -> WarmupMember | None:
        """The main mailbox as a warmup member, when it's configured."""
        email = getattr(self.config, "channels", None)
        email = getattr(email, "email", None)
        provider = (getattr(email, "provider", "") or "").strip().lower()
        if provider not in NATIVE_PROVIDERS:
            return None
        persona = getattr(self.config, "persona", None)
        addr = _norm(getattr(persona, "email", "") or "")
        if not addr or "@" not in addr:
            return None
        stored = await self._member_row(addr)
        if stored:
            return self._row_to_member(stored, is_main=True, provider=provider)
        return WarmupMember(
            address=addr, provider=provider, is_main=True, enabled=True,
            started_at="", sends_per_day=WARMUP_SENDS_PER_DAY,
            sent_today=0, received_today=0, spam_hits=0,
            inbox_placements=0, last_sent_at=None, day=self._today)

    async def members(self) -> list[WarmupMember]:
        """Every warmup member: the main mailbox plus enrolled inboxes."""
        found: list[WarmupMember] = []
        main = await self.main_member()
        if main is not None:
            found.append(main)
        rows = await self._member_rows()
        persona_email = _norm(
            getattr(getattr(self.config, "persona", None), "email", "") or "")
        for row in rows:
            addr = _norm(row.get("address", ""))
            if not addr or addr == persona_email:
                continue
            provider = (row.get("provider") or "").strip().lower()
            if provider not in NATIVE_PROVIDERS:
                continue
            found.append(self._row_to_member(row, is_main=False, provider=provider))
        return found

    async def enroll(self, address: str, provider: str | None = None,
                     sends_per_day: int = WARMUP_SENDS_PER_DAY) -> str:
        """Add a mailbox to the warmup pool."""
        addr = _norm(address)
        if not addr or "@" not in addr:
            raise ValueError("address must be an email address")
        provider = (provider or "").strip().lower() or "smtp"
        if provider not in NATIVE_PROVIDERS:
            raise ValueError(f"unknown warmup provider {provider!r}")
        started = date.today().isoformat()
        async with self.state._connect() as db:
            await db.execute(
                "INSERT INTO warmup_members (address, provider, enabled,"
                " started_at, sends_per_day, day)"
                " VALUES (?, ?, 1, ?, ?, ?)"
                " ON CONFLICT(address) DO UPDATE SET"
                " enabled = 1, provider = excluded.provider,"
                " sends_per_day = excluded.sends_per_day,"
                " started_at = COALESCE(warmup_members.started_at,"
                " excluded.started_at)",
                (addr, provider, started, int(sends_per_day), self._today))
            await db.commit()
        logger.info("Warmup: enrolled %s (%s, %d warmup sends/day).",
                    addr, provider, int(sends_per_day))
        return addr

    async def unenroll(self, address: str) -> bool:
        addr = _norm(address)
        async with self.state._connect() as db:
            cur = await db.execute(
                "DELETE FROM warmup_members WHERE address = ?", (addr,))
            await db.commit()
            return cur.rowcount > 0

    async def set_enabled(self, address: str, enabled: bool) -> bool:
        addr = _norm(address)
        async with self.state._connect() as db:
            cur = await db.execute(
                "UPDATE warmup_members SET enabled = ? WHERE address = ?",
                (1 if enabled else 0, addr))
            await db.commit()
            return cur.rowcount > 0

    # ── provider access ───────────────────────────────────────────────

    async def provider_for(self, address: str) -> MailProvider | None:
        addr = _norm(address)
        cached = self._providers.get(addr)
        if cached is not None:
            return cached
        provider: MailProvider | None = None
        persona_email = _norm(
            getattr(getattr(self.config, "persona", None), "email", "") or "")
        if addr == persona_email:
            provider = get_mail_provider(self.config, self.env)
        else:
            row = await self._mailbox_row(addr)
            if row is not None:
                try:
                    provider = build_provider(
                        row, config=self.config, env=self.env,
                        secrets=self.secrets)
                except (ValueError, TypeError, OSError) as e:
                    logger.warning(
                        "Warmup: can't build provider for %s (%s)",
                        addr, type(e).__name__)
        self._providers[addr] = provider
        return provider

    async def close(self) -> None:
        """Drop cached providers so tokens aren't held past the cycle."""
        self._providers = {}

    async def record_bounce(self, address: str) -> None:
        """Mark a bounce against a warmup member so its reputation is visible."""
        addr = _norm(address)
        async with self.state._connect() as db:
            await db.execute(
                "UPDATE warmup_members SET spam_hits = spam_hits + 1 WHERE address = ?",
                (addr,))
            await db.commit()

    # ── one warmup cycle ──────────────────────────────────────────────

    async def run_cycle(self) -> WarmupReport:
        """Send due warmup mail, then read and answer warmup replies."""
        await self.init_db()
        main = await self.main_member()
        if main is not None:
            async with self.state._connect() as db:
                await db.execute(
                    "INSERT INTO warmup_members (address, provider, started_at, day) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(address) DO NOTHING",
                    (main.address, main.provider, self._today, self._today))
                await db.commit()
        await self._reset_day()
        members = await self.members()
        if len([m for m in members if m.enabled]) < WARMUP_MIN_MEMBERS:
            logger.debug("Warmup: fewer than %d enabled mailboxes; nothing to send.",
                         WARMUP_MIN_MEMBERS)
        sent = 0
        # Send: each enabled member with budget left sends to another member.
        senders = [m for m in members if m.enabled
                   and m.sent_today < m.sends_per_day]
        random.shuffle(senders)
        for sender in senders:
            targets = [m.address for m in members
                       if m.address != sender.address and m.enabled]
            if not targets:
                continue
            target = random.choice(targets)
            provider = await self.provider_for(sender.address)
            if provider is None or not provider.is_configured():
                logger.debug("Warmup: %s can't send (provider not configured).",
                             sender.address)
                continue
            ok = await self._send_warmup(sender, target, provider)
            if ok:
                sent += 1
        # Receive: read each member's inbox and count warmup replies.
        received = 0
        for member in members:
            if not member.enabled:
                continue
            provider = await self.provider_for(member.address)
            if provider is None or not provider.is_configured():
                continue
            received += await self._process_replies(member, provider)
        await self._bump_checks(members)
        report = WarmupReport(
            sent=sent, received=received, members=members,
            detail=(
                f"{sent} warmup mail(s) sent, {received} received across "
                f"{len(members)} mailbox(es)."))
        logger.info("Warmup: %s", report.detail)
        return report

    # ── sending ───────────────────────────────────────────────────────

    async def _send_warmup(self, member: WarmupMember, target: str,
                           provider: MailProvider) -> bool:
        subject, body = self._template(member.address, target)
        message_id = f"<{uuid.uuid4()}@{member.address.split('@')[1]}>"
        headers = [(WARMUP_HEADER, message_id)]
        # Route through the centralized send gateway.
        self.send_gateway.set_provider(provider)
        try:
            envelope = await self.send_gateway.send(
                target, subject, body,
                conversation_id="",
                sender_email=member.address,
                idempotency_key=f"warmup:{member.address}:{target}:{message_id}",
                thread_ref="",
                in_reply_to="",
                outbox_id="",
                kind="warmup",
                step=1,
                headers=headers,
            )
        except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError) as e:
            logger.warning("Warmup: send %s -> %s raised: %s",
                           member.address, target, e)
            await self._record_message(member.address, target, subject, "",
                                       "bounced", str(e)[:80])
            return False
        if not envelope.ok:
            logger.warning("Warmup: gateway blocked %s -> %s: %s",
                           member.address, target, envelope.error)
            await self._record_message(member.address, target, subject, "",
                                       "bounced", envelope.error[:80])
            return False
        mid = str(envelope.message_id or message_id)
        self._sent_ids.add(mid)
        await self._record_message(member.address, target, subject, mid,
                                   "sent", "")
        await self._mark_sent(member.address)
        return True

    async def _process_replies(self, member: WarmupMember,
                               provider: MailProvider) -> int:
        received = 0
        try:
            messages = await provider.get_replies(limit=25)
        except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError) as e:
            logger.warning("Warmup: can't read %s (%s)", member.address, e)
            return 0
        known = await self._known_message_ids()
        now = datetime.now(UTC).replace(tzinfo=None).isoformat()
        for msg in messages:
            in_reply_to = str(msg.in_reply_to or "").strip()
            is_warmup = bool(in_reply_to and in_reply_to in known)
            if not is_warmup:
                header = str((msg.headers or {}).get(WARMUP_HEADER, "") or "")
                if header in self._sent_ids:
                    is_warmup = True
            if not is_warmup:
                continue
            received += 1
            await self._record_received(member.address, in_reply_to or header,
                                        str(msg.message_id or ""), now)
            await self._bump_inbox_placement(member.address)
            await self._mark_checked(member.address)
        return received

    # ── records ───────────────────────────────────────────────────────

    async def _known_message_ids(self) -> set[str]:
        """Warmup message ids still worth matching replies against (14 days)."""
        since = (date.today() - timedelta(days=14)).isoformat()
        rows = await self._fetchall(
            "SELECT message_id FROM warmup_messages WHERE sent_at >= ?"
            " AND message_id != ''", (since,))
        return {r["message_id"] for r in rows if r["message_id"]}

    async def _record_message(self, from_address: str, to_address: str,
                              subject: str, message_id: str, status: str,
                              error: str) -> None:
        msg_id = _new_id()
        now = datetime.now(UTC).replace(tzinfo=None).isoformat()
        await self._execute(
            "INSERT INTO warmup_messages (id, from_address, to_address,"
            " subject, message_id, status, sent_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (msg_id, from_address, to_address, subject, message_id, status,
             now))

    async def _record_received(self, to_address: str, in_reply_to: str,
                               message_id: str, now: str) -> None:
        await self._execute(
            "UPDATE warmup_messages SET status = 'replied', replied_at = ?"
            " WHERE in_reply_to = ? OR message_id = ?",
            (now, in_reply_to, message_id))

    async def _bump_inbox_placement(self, address: str) -> None:
        await self._execute(
            "UPDATE warmup_members SET inbox_placements = inbox_placements + 1,"
            " received_today = received_today + 1 WHERE address = ?",
            (address,))

    async def _mark_sent(self, address: str) -> None:
        now = datetime.now(UTC).replace(tzinfo=None).isoformat()
        await self._execute(
            "UPDATE warmup_members SET sent_today = sent_today + 1,"
            " last_sent_at = ? WHERE address = ?", (now, address))

    async def _mark_checked(self, address: str) -> None:
        now = datetime.now(UTC).replace(tzinfo=None).isoformat()
        await self._execute(
            "UPDATE warmup_members SET last_checked_at = ? WHERE address = ?",
            (now, address))

    async def _bump_checks(self, members: list[WarmupMember]) -> None:
        for m in members:
            await self._mark_checked(m.address)

    # ── day rollover / maintenance ────────────────────────────────────

    async def _reset_day(self) -> None:
        """Counters belong to the local day: reset any member on a new day."""
        async with self.state._connect() as db:
            await db.execute(
                "UPDATE warmup_members SET sent_today = 0, received_today = 0,"
                " spam_hits = 0, inbox_placements = 0, day = ? WHERE day != ?",
                (self._today, self._today))
            await db.commit()

    # ── content ───────────────────────────────────────────────────────

    def _template(self, from_address: str, to_address: str) -> tuple[str, str]:
        rng = random.Random(
            f"{from_address}:{to_address}:{self._today}")
        subject, body = rng.choice(WARMUP_TEMPLATES)
        return subject, body

    def _subject_for(self, address: str) -> str:
        return random.choice([t[0] for t in WARMUP_TEMPLATES])

    # ── storage ───────────────────────────────────────────────────────

    async def _member_rows(self) -> list[dict]:
        rows = await self._fetchall("SELECT * FROM warmup_members ORDER BY address")
        return rows

    async def _member_row(self, address: str) -> dict | None:
        rows = await self._fetchall(
            "SELECT * FROM warmup_members WHERE address = ?", (address,))
        return rows[0] if rows else None

    async def _mailbox_row(self, address: str) -> dict | None:
        rows = await self._fetchall(
            "SELECT * FROM mailboxes WHERE address = ? AND state != 'retired'",
            (address,))
        return rows[0] if rows else None

    def _row_to_member(self, row: dict, *, is_main: bool,
                       provider: str) -> WarmupMember:
        return WarmupMember(
            address=_norm(row.get("address", "")),
            provider=provider,
            is_main=is_main,
            enabled=bool(int(row.get("enabled", 1))),
            started_at=str(row.get("started_at") or ""),
            sends_per_day=int(row.get("sends_per_day", WARMUP_SENDS_PER_DAY)),
            sent_today=int(row.get("sent_today") or 0),
            received_today=int(row.get("received_today") or 0),
            spam_hits=int(row.get("spam_hits") or 0),
            inbox_placements=int(row.get("inbox_placements") or 0),
            last_sent_at=str(row.get("last_sent_at") or "") or None,
            day=str(row.get("day") or self._today))

    async def _fetchall(self, query: str, args: tuple = ()) -> list[dict]:
        async with self.state._connect() as db:
            db.row_factory = sqlite3.Row
            async with db.execute(query, args) as cur:
                return [dict(r) for r in await cur.fetchall()]

    async def _execute(self, query: str, args: tuple = ()) -> None:
        async with self.state._connect() as db:
            await db.execute(query, args)
            await db.commit()
