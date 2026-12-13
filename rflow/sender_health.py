"""Sender Registry, Warmup Scheduler, and Deliverability Guardian for Phase 3."""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from typing import Any, Optional

from rflow.config import rFlowConfig, EnvConfig
from rflow.state import StateManager
from rflow.integrations.mail_provider import MailProvider, get_mail_provider, NATIVE_PROVIDERS
from rflow.warmup_service import WarmupService, WarmupMember, WarmupReport
from rflow.deliverability import (
    check_mx, check_spf, check_dmarc, check_dkim, check_domain_age,
    check_domain_blocklists, check_ip_blocklists, check_warmup,
    Check, OK, WARN, FAIL, INFO
)

logger = logging.getLogger("rflow.sender_health")


class SenderStatus(Enum):
    ACTIVE = "active"
    WARMING = "warming"
    DEGRADED = "degraded"
    BLOCKED = "blocked"
    PAUSED = "paused"


@dataclass
class SenderIdentity:
    """A sending identity (email address + provider + credentials)."""
    address: str
    provider: str  # gmail, smtp, microsoft, instantly
    display_name: str = ""
    status: SenderStatus = SenderStatus.ACTIVE
    daily_limit: int = 100
    warmup_day: int = 0
    reputation_score: float = 100.0
    last_check: str = ""
    metadata: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "address": self.address,
            "provider": self.provider,
            "display_name": self.display_name,
            "status": self.status.value,
            "daily_limit": self.daily_limit,
            "warmup_day": self.warmup_day,
            "reputation_score": self.reputation_score,
            "last_check": self.last_check,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SenderIdentity":
        return cls(
            address=data["address"],
            provider=data["provider"],
            display_name=data.get("display_name", ""),
            status=SenderStatus(data.get("status", "active")),
            daily_limit=data.get("daily_limit", 100),
            warmup_day=data.get("warmup_day", 0),
            reputation_score=data.get("reputation_score", 100.0),
            last_check=data.get("last_check", ""),
            metadata=data.get("metadata", {}),
        )


class SenderRegistry:
    """Registry of sending identities with health tracking."""

    def __init__(self, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.state = state
        self.config = config
        self.env = env
        self._identities: dict[str, SenderIdentity] = {}
        self._initialized = False

    async def initialize(self) -> None:
        """Load sender identities from database."""
        if self._initialized:
            return
        await self._init_db()
        await self._load_identities()
        self._initialized = True

    async def _init_db(self) -> None:
        """Create sender registry tables."""
        async with self.state._connect() as db:
            await db.execute(
                """CREATE TABLE IF NOT EXISTS sender_identities (
                    address TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    display_name TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    daily_limit INTEGER NOT NULL DEFAULT 100,
                    warmup_day INTEGER NOT NULL DEFAULT 0,
                    reputation_score REAL NOT NULL DEFAULT 100.0,
                    last_check TEXT DEFAULT '',
                    metadata_json TEXT DEFAULT '{}',
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )"""
            )
            await db.execute(
                """CREATE TABLE IF NOT EXISTS sender_health_log (
                    id TEXT PRIMARY KEY,
                    sender_address TEXT NOT NULL,
                    check_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    detail TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )"""
            )
            await db.commit()

    async def _load_identities(self) -> None:
        """Load sender identities from database."""
        async with self.state._connect() as db:
            db.row_factory = self.state._connect().__aenter__().__class__.row_factory  # type: ignore
            async with db.execute("SELECT * FROM sender_identities") as cursor:
                rows = await cursor.fetchall()
                for row in rows:
                    identity = SenderIdentity(
                        address=row["address"],
                        provider=row["provider"],
                        display_name=row["display_name"],
                        status=SenderStatus(row["status"]),
                        daily_limit=row["daily_limit"],
                        warmup_day=row["warmup_day"],
                        reputation_score=row["reputation_score"],
                        last_check=row["last_check"],
                        metadata=__import__("json").loads(row["metadata_json"]),
                    )
                    self._identities[identity.address] = identity

    async def register(self, identity: SenderIdentity) -> None:
        """Register a new sender identity."""
        async with self.state._connect() as db:
            await db.execute(
                """INSERT INTO sender_identities
                   (address, provider, display_name, status, daily_limit, warmup_day,
                    reputation_score, last_check, metadata_json, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                   ON CONFLICT(address) DO UPDATE SET
                     provider = excluded.provider,
                     display_name = excluded.display_name,
                     status = excluded.status,
                     daily_limit = excluded.daily_limit,
                     warmup_day = excluded.warmup_day,
                     reputation_score = excluded.reputation_score,
                     last_check = excluded.last_check,
                     metadata_json = excluded.metadata_json,
                     updated_at = datetime('now')""",
                (
                    identity.address, identity.provider, identity.display_name,
                    identity.status.value, identity.daily_limit, identity.warmup_day,
                    identity.reputation_score, identity.last_check,
                    __import__("json").dumps(identity.metadata),
                ),
            )
            await db.commit()
        self._identities[identity.address] = identity
        logger.info(f"Registered sender: {identity.address} ({identity.provider})")

    async def unregister(self, address: str) -> None:
        """Remove a sender identity."""
        async with self.state._connect() as db:
            await db.execute("DELETE FROM sender_identities WHERE address = ?", (address,))
            await db.commit()
        self._identities.pop(address, None)
        logger.info(f"Unregistered sender: {address}")

    async def get(self, address: str) -> Optional[SenderIdentity]:
        """Get a sender identity by address."""
        return self._identities.get(address)

    async def list_active(self) -> list[SenderIdentity]:
        """List all active sender identities."""
        return [i for i in self._identities.values() if i.status != SenderStatus.BLOCKED]

    async def update_status(self, address: str, status: SenderStatus) -> None:
        """Update sender status."""
        if address in self._identities:
            self._identities[address].status = status
            await self._persist_identity(self._identities[address])

    async def update_reputation(self, address: str, score: float) -> None:
        """Update sender reputation score (0-100)."""
        if address in self._identities:
            self._identities[address].reputation_score = max(0.0, min(100.0, score))
            await self._persist_identity(self._identities[address])

    async def update_warmup_day(self, address: str, day: int) -> None:
        """Update warmup day."""
        if address in self._identities:
            self._identities[address].warmup_day = day
            await self._persist_identity(self._identities[address])

    async def _persist_identity(self, identity: SenderIdentity) -> None:
        """Persist identity to database."""
        async with self.state._connect() as db:
            await db.execute(
                """UPDATE sender_identities SET
                   status = ?, daily_limit = ?, warmup_day = ?,
                   reputation_score = ?, last_check = ?, metadata_json = ?,
                   updated_at = datetime('now')
                   WHERE address = ?""",
                (
                    identity.status.value, identity.daily_limit, identity.warmup_day,
                    identity.reputation_score, identity.last_check,
                    __import__("json").dumps(identity.metadata),
                    identity.address,
                ),
            )
            await db.commit()

    async def log_health_check(self, sender_address: str, check_type: str, check: Check) -> None:
        """Log a health check result."""
        async with self.state._connect() as db:
            await db.execute(
                """INSERT INTO sender_health_log
                   (id, sender_address, check_type, status, detail, created_at)
                   VALUES (?, ?, ?, ?, ?, datetime('now'))""",
                (
                    f"health_{__import__('uuid').uuid4().hex[:24]}",
                    sender_address, check_type, check.status, check.detail,
                ),
            )
            await db.commit()


class WarmupScheduler:
    """Schedules and runs warmup cycles for sender identities."""

    def __init__(self, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.state = state
        self.config = config
        self.env = env
        self.warmup_service = WarmupService(state, config, env)
        self._running = False
        self._task: Optional[asyncio.Task] = None

    async def initialize(self) -> None:
        """Initialize the warmup scheduler."""
        await self.warmup_service.init_db()

    async def start(self, interval_minutes: int = 60) -> None:
        """Start the warmup scheduler."""
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop(interval_minutes))
        logger.info(f"Warmup scheduler started (interval: {interval_minutes} min)")

    async def stop(self) -> None:
        """Stop the warmup scheduler."""
        if not self._running:
            return
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self.warmup_service.close()
        logger.info("Warmup scheduler stopped")

    async def _run_loop(self, interval_minutes: int) -> None:
        """Main warmup loop."""
        while self._running:
            try:
                if not self.warmup_service.enabled():
                    logger.debug("Warmup not enabled (no native provider)")
                    await asyncio.sleep(interval_minutes * 60)
                    continue

                logger.info("Running warmup cycle")
                report = await self.warmup_service.run_cycle()
                if report.sent or report.received:
                    logger.info(f"Warmup: {report.detail}")

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Warmup cycle error: {e}")

            try:
                await asyncio.sleep(interval_minutes * 60)
            except asyncio.CancelledError:
                break

    async def run_once(self) -> WarmupReport:
        """Run a single warmup cycle."""
        return await self.warmup_service.run_cycle()


class DeliverabilityGuardian:
    """Monitors and protects sender deliverability."""

    def __init__(self, state: StateManager, config: rFlowConfig, env: EnvConfig):
        self.state = state
        self.config = config
        self.env = env
        self.registry = SenderRegistry(state, config, env)
        self._running = False
        self._task: Optional[asyncio.Task] = None

    async def initialize(self) -> None:
        """Initialize the deliverability guardian."""
        await self.registry.initialize()

    async def start(self, check_interval_hours: int = 6) -> None:
        """Start the deliverability monitoring."""
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._monitor_loop(check_interval_hours))
        logger.info(f"Deliverability guardian started (check interval: {check_interval_hours}h)")

    async def stop(self) -> None:
        """Stop the deliverability guardian."""
        if not self._running:
            return
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Deliverability guardian stopped")

    async def _monitor_loop(self, check_interval_hours: int) -> None:
        """Main monitoring loop."""
        while self._running:
            try:
                await self.check_all_senders()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Deliverability check error: {e}")

            try:
                await asyncio.sleep(check_interval_hours * 3600)
            except asyncio.CancelledError:
                break

    async def check_all_senders(self) -> dict[str, list[Check]]:
        """Run deliverability checks for all active senders."""
        results = {}
        senders = await self.registry.list_active()

        for sender in senders:
            try:
                checks = await self.check_sender(sender)
                results[sender.address] = checks
                await self._evaluate_sender_health(sender, checks)
            except Exception as e:
                logger.error(f"Failed to check sender {sender.address}: {e}")
                results[sender.address] = [Check("Error", FAIL, str(e))]

        return results

    async def check_sender(self, sender: SenderIdentity) -> list[Check]:
        """Run all deliverability checks for a single sender."""
        checks = []
        domain = sender.address.split("@")[-1]

        # DNS checks
        checks.append(check_mx(domain))
        checks.append(check_spf(domain))
        checks.append(check_dmarc(domain))
        checks.append(check_dkim(domain, self.config.channels.email.warmup.dkim_selector))
        checks.append(check_domain_age(domain))

        # Blocklist checks
        checks.extend(check_domain_blocklists(domain))

        # SMTP IP blocklist
        email_config = self.config.channels.email
        if email_config.smtp_host:
            checks.extend(check_ip_blocklists(email_config.smtp_host))

        # Warmup check
        warmup_config = email_config.warmup
        checks.append(check_warmup(warmup_config, email_config.max_daily_sends, provider=email_config.provider))

        # Log all checks
        for check in checks:
            await self.registry.log_health_check(sender.address, check.name, check)

        sender.last_check = datetime.now(UTC).isoformat()
        await self.registry._persist_identity(sender)

        return checks

    async def _evaluate_sender_health(self, sender: SenderIdentity, checks: list[Check]) -> None:
        """Evaluate sender health based on checks and update status."""
        fail_count = sum(1 for c in checks if c.status == FAIL)
        warn_count = sum(1 for c in checks if c.status == WARN)

        # Determine new status
        if fail_count > 0:
            new_status = SenderStatus.BLOCKED
            sender.reputation_score = max(0.0, sender.reputation_score - 20.0)
        elif warn_count > 2:
            new_status = SenderStatus.DEGRADED
            sender.reputation_score = max(0.0, sender.reputation_score - 5.0)
        elif sender.warmup_day < self.config.channels.email.warmup.min_days:
            new_status = SenderStatus.WARMING
        else:
            new_status = SenderStatus.ACTIVE
            sender.reputation_score = min(100.0, sender.reputation_score + 1.0)

        if new_status != sender.status:
            logger.warning(f"Sender {sender.address} status changed: {sender.status.value} -> {new_status.value}")
            await self.registry.update_status(sender.address, new_status)

        await self.registry.update_reputation(sender.address, sender.reputation_score)

    async def get_sender_health(self, address: str) -> dict:
        """Get health summary for a sender."""
        sender = await self.registry.get(address)
        if not sender:
            return {"error": "Sender not found"}

        recent_checks = await self._get_recent_checks(address)
        return {
            "address": sender.address,
            "provider": sender.provider,
            "status": sender.status.value,
            "reputation_score": sender.reputation_score,
            "warmup_day": sender.warmup_day,
            "daily_limit": sender.daily_limit,
            "last_check": sender.last_check,
            "recent_checks": recent_checks,
        }

    async def _get_recent_checks(self, address: str, limit: int = 50) -> list[dict]:
        """Get recent health checks for a sender."""
        async with self.state._connect() as db:
            db.row_factory = self.state._connect().__aenter__().__class__.row_factory  # type: ignore
            async with db.execute(
                """SELECT * FROM sender_health_log
                   WHERE sender_address = ?
                   ORDER BY created_at DESC LIMIT ?""",
                (address, limit),
            ) as cursor:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]


def create_sender_health_suite(
    state: StateManager,
    config: rFlowConfig,
    env: EnvConfig,
) -> tuple[SenderRegistry, WarmupScheduler, DeliverabilityGuardian]:
    """Create the complete sender health suite."""
    registry = SenderRegistry(state, config, env)
    warmup = WarmupScheduler(state, config, env)
    guardian = DeliverabilityGuardian(state, config, env)

    # Initialize all components
    asyncio.create_task(registry.initialize())
    asyncio.create_task(warmup.initialize())
    asyncio.create_task(guardian.initialize())

    return registry, warmup, guardian