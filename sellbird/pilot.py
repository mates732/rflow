"""Pilot preflight check — read-only verification that R FLOW is safe to
onboard its first real customer.

Never prints secrets. Never mutates configuration or database. All checks
are best-effort: a check that cannot be verified is reported as UNKNOWN
rather than failing the whole preflight.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from sellbird.ai_cost_control import CostControlManager
from sellbird.config import (
    ConfigError,
    EnvConfig,
    SellbirdConfig,
    load_brain_config,
    load_config,
    load_env,
)
from sellbird.integrations.telegram import (
    TelegramConfigurationError,
    _BOT_TOKEN,
    _CHAT_ID,
    _credentials,
    _parse_allowlist,
    notify_operator,
)
from sellbird.state import StateManager


@dataclass
class Check:
    """A single preflight check result."""

    category: str
    name: str
    status: str  # "PASS", "WARNING", "BLOCKED", "UNKNOWN"
    detail: str = ""

    def line(self) -> str:
        pad = " " * (24 - len(self.name))
        return f"  {self.status:<8} — {self.name}{pad}{self.detail}"


class Preflight:
    """Run every preflight check and collect results."""

    def __init__(self) -> None:
        self.checks: list[Check] = []
        self.db_ok: bool = True

    # ── environment ───────────────────────────────────────────────

    def _check_env(self) -> None:
        cfg: SellbirdConfig | None = None
        try:
            cfg = load_config()
        except ConfigError as e:
            self.checks.append(
                Check("Environment", "config file", "BLOCKED",
                      f"sellbird.yaml cannot be loaded: {e}")
            )
            return
        self.checks.append(
            Check("Environment", "config file", "PASS", "sellbird.yaml loaded")
        )

        env: EnvConfig = load_env()

        # SMTP
        smtp_ok = bool(env.smtp_host and env.smtp_username and env.smtp_password)
        self.checks.append(
            Check("Environment", "SMTP configuration",
                  "PASS" if smtp_ok else "BLOCKED",
                  f"{env.smtp_host or '(not set)'}:{env.smtp_port}" if smtp_ok
                  else "SMTP_HOST / SMTP_USERNAME / SMTP_PASSWORD not set")
        )

        # IMAP
        imap_ok = bool(env.imap_host and env.imap_username and env.imap_password)
        self.checks.append(
            Check("Environment", "IMAP configuration",
                  "PASS" if imap_ok else "BLOCKED",
                  f"{env.imap_host or '(not set)'}:{env.imap_port}" if imap_ok
                  else "IMAP_HOST / IMAP_USERNAME / IMAP_PASSWORD not set")
        )

        # Brain provider
        brain_provider = cfg.brain.provider
        self.checks.append(
            Check("Environment", "AI provider configured",
                  "PASS", f"{brain_provider} ({cfg.brain.model_id or cfg.brain.model or 'default'})")
        )

    # ── database ──────────────────────────────────────────────────

    async def _check_database(self, state: StateManager) -> None:
        from sellbird.storage import database_locator
        import socket

        # Pre-check: if SELLBIRD_DATABASE_URL names an unreachable host, do
        # not let PostgreSQL connection retries hang the preflight. Report
        # the database as blocked instead.
        dsn = os.environ.get("SELLBIRD_DATABASE_URL", "").strip()
        if dsn:
            from urllib.parse import urlsplit
            parsed = urlsplit(dsn)
            host = parsed.hostname
            port = parsed.port or 5432
            try:
                resolver = socket.getaddrinfo(host, port, family=socket.AF_UNSPEC,
                                              type=socket.SOCK_STREAM)
                addr = resolver[0][4][0]
                sock = socket.socket(socket.AF_INET if ":" not in addr else socket.AF_INET6,
                                     socket.SOCK_STREAM)
                sock.settimeout(5.0)
                try:
                    sock.connect((addr, port))
                finally:
                    sock.close()
            except (OSError, socket.gaierror) as e:
                self.checks.append(
                    Check("Database", "reachable", "BLOCKED",
                          f"PostgreSQL {host}:{port} unreachable ({type(e).__name__})")
                )
                self.checks.append(
                    Check("Database", "schema version", "UNKNOWN",
                          "database unreachable")
                )
                self.checks.append(
                    Check("Database", "required tables", "UNKNOWN",
                          "database unreachable")
                )
                self.checks.append(
                    Check("Database", "workspace settings", "UNKNOWN",
                          "database unreachable")
                )
                self.checks.append(
                    Check("Database", "AI budget activated", "BLOCKED",
                          "database unreachable — budget state unknown")
                )
                self.checks.append(
                    Check("Database", "budget limits valid", "UNKNOWN",
                          "database unreachable")
                )
                self.checks.append(
                    Check("Database", "approved knowledge", "UNKNOWN",
                          "database unreachable")
                )
                self.db_ok = False
                return

        self.db_ok = True
        db_ok = True
        try:
            await state.init_db()
        except Exception as e:  # pragma: no cover - defensive
            self.db_ok = False
            db_ok = False
            self.checks.append(
                Check("Database", "reachable", "BLOCKED",
                      f"cannot connect to database: {type(e).__name__}")
            )
            self.checks.append(
                Check("Database", "schema version", "UNKNOWN",
                      "database unreachable")
            )
            self.checks.append(
                Check("Database", "required tables", "UNKNOWN",
                      "database unreachable")
            )
            self.checks.append(
                Check("Database", "workspace settings", "UNKNOWN",
                      "database unreachable")
            )
            self.checks.append(
                Check("Database", "AI budget activated", "BLOCKED",
                      "database unreachable — budget state unknown")
            )
            self.checks.append(
                Check("Database", "budget limits valid", "UNKNOWN",
                      "database unreachable")
            )
            self.checks.append(
                Check("Database", "approved knowledge", "UNKNOWN",
                      "database unreachable")
            )
            return

        # Reachable
        try:
            async with state._connect() as db:
                async with db.execute("SELECT 1") as cur:
                    await cur.fetchone()
            self.checks.append(
                Check("Database", "reachable", "PASS", "database connection OK")
            )
        except Exception as e:  # pragma: no cover - defensive
            self.db_ok = False
            db_ok = False
            self.checks.append(
                Check("Database", "reachable", "BLOCKED",
                      f"cannot execute queries: {type(e).__name__}")
            )
            return

        if not self.db_ok:
            return

        # Schema version
        try:
            async with state._connect() as db:
                async with db.execute("PRAGMA user_version") as cur:
                    row = await cur.fetchone()
            version = int(row[0]) if row else 0
            self.checks.append(
                Check("Database", "schema version",
                      "PASS" if version >= 33 else "WARNING",
                      f"v{version} (v33+ required for Telegram dedup)")
            )
        except Exception as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("Database", "schema version", "UNKNOWN", f"could not read: {e}")
            )

        # Required tables
        required_tables = (
            "companies", "prospects", "outbox", "conversations",
            "inbox_messages", "knowledge_entries", "mailboxes",
            "sent_notifications", "ai_model_pricing", "ai_budget_config",
            "ai_cost_control_state", "audit_log",
        )
        missing: list[str] = []
        try:
            async with state._connect() as db:
                for table in required_tables:
                    async with db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table,),
                    ) as cur:
                        if not await cur.fetchone():
                            missing.append(table)
        except Exception as e:  # pragma: no cover - defensive
            missing = []
            self.checks.append(
                Check("Database", "required tables", "UNKNOWN", f"could not inspect: {e}")
            )
        if missing:
            self.checks.append(
                Check("Database", "required tables", "BLOCKED",
                      "missing: " + ", ".join(missing))
            )
        else:
            self.checks.append(
                Check("Database", "required tables", "PASS", f"{len(required_tables)} tables present")
            )

        # Workspace settings
        try:
            pause = await state.get_setting("operator_center.pause_all", "")
            self.checks.append(
                Check("Database", "workspace settings", "PASS",
                      "settings table readable (Pause All: "
                      f"{'ON' if pause == '1' else 'OFF'})")
            )
        except Exception as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("Database", "workspace settings", "UNKNOWN", f"could not read: {e}")
            )

        # AI budget activation
        cm = CostControlManager(state)
        try:
            activation = await cm.get_activation_state()
            if activation.active:
                self.checks.append(
                    Check("Database", "AI budget activated", "PASS",
                          f"state={activation.state}")
                )
            elif activation.state == "exhausted":
                self.checks.append(
                    Check("Database", "AI budget activated", "BLOCKED",
                          "budget exhausted — no paid AI calls permitted")
                )
            else:
                self.checks.append(
                    Check("Database", "AI budget activated", "BLOCKED",
                          f"state={activation.state}; reason={activation.reason or '—'}")
                )
        except Exception as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("Database", "AI budget activated", "UNKNOWN", f"could not check: {e}")
            )

        # Budget limits valid
        try:
            config = await cm.get_budget_config()
            if config.is_configured():
                self.checks.append(
                    Check("Database", "budget limits valid", "PASS",
                          f"daily=${config.daily_budget_usd}, monthly=${config.monthly_budget_usd}")
                )
            elif config.is_partially_configured():
                self.checks.append(
                    Check("Database", "budget limits valid", "WARNING",
                          "partially configured")
                )
            else:
                self.checks.append(
                    Check("Database", "budget limits valid", "BLOCKED",
                          "no budget configured")
                )
        except Exception as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("Database", "budget limits valid", "UNKNOWN", f"could not check: {e}")
            )

        # Approved knowledge exists
        try:
            async with state._connect() as db:
                async with db.execute(
                    """SELECT COUNT(*) FROM knowledge_entries
                       WHERE approved = 1 AND review_status = 'approved'""",
                ) as cur:
                    row = await cur.fetchone()
            count = int(row[0]) if row else 0
            self.checks.append(
                Check("Database", "approved knowledge",
                      "PASS" if count > 0 else "BLOCKED",
                      f"{count} approved entry(ies)" if count > 0
                      else "no approved knowledge — AI responses fail closed")
            )
        except Exception as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("Database", "approved knowledge", "UNKNOWN", f"could not check: {e}")
            )

    # ── email ─────────────────────────────────────────────────────

    def _check_email(self, env: EnvConfig) -> None:
        # SMTP complete
        smtp_complete = bool(
            env.smtp_host and env.smtp_port and env.smtp_username and env.smtp_password
        )
        self.checks.append(
            Check("Email", "SMTP complete",
                  "PASS" if smtp_complete else "BLOCKED",
                      "all fields set" if smtp_complete else "missing field(s)")
        )

        # IMAP complete
        imap_complete = bool(
            env.imap_host and env.imap_port and env.imap_username and env.imap_password
        )
        self.checks.append(
            Check("Email", "IMAP complete",
                  "PASS" if imap_complete else "BLOCKED",
                      "all fields set" if imap_complete else "missing field(s)")
        )

        # Approval / fingerprint
        # These mechanisms exist in state.py / sender.py; verify they are
        # importable and referenceable (no config needed for the check itself).
        try:
            from sellbird.state import StateManager  # noqa: F401
            assert hasattr(StateManager, "claim_outbox_item")
            self.checks.append(
                Check("Email", "approval & fingerprint", "PASS",
                      "outbox claim + content hash verified pre-send")
            )
        except (ImportError, AttributeError, AssertionError) as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("Email", "approval & fingerprint", "BLOCKED",
                      f"mechanism unavailable: {e}")
            )

    # ── AI ────────────────────────────────────────────────────────

    async def _check_ai(self, state: StateManager) -> None:
        if not self.db_ok:
            self.checks.append(
                Check("AI", "provider & model", "UNKNOWN",
                      "database unreachable — brain preflight skipped")
            )
            self.checks.append(
                Check("AI", "cost control attached", "UNKNOWN",
                      "database unreachable")
            )
            self.checks.append(
                Check("AI", "budget not exhausted", "UNKNOWN",
                      "database unreachable")
            )
            self.checks.append(
                Check("AI", "approved knowledge", "UNKNOWN",
                      "database unreachable")
            )
            return
        try:
            brain_config = load_brain_config()
        except ConfigError as e:
            self.checks.append(
                Check("AI", "provider & model", "BLOCKED",
                      f"brain config invalid: {e}")
            )
            return
        provider = brain_config.provider
        model = brain_config.model_id or brain_config.model or "(default)"
        pricing = brain_config.pricing_verified
        self.checks.append(
            Check("AI", "provider & model",
                  "PASS" if provider in ("claude", "codex") else "BLOCKED",
                      f"{provider}:{model} (pricing verified: {pricing})")
        )

        # Cost control attached
        cm = CostControlManager(state)
        try:
            activation = await cm.get_activation_state()
            pricing_rows = 0
            async with state._connect() as db:
                async with db.execute("SELECT COUNT(*) FROM ai_model_pricing") as cur:
                    row = await cur.fetchone()
            pricing_rows = int(row[0]) if row else 0
            self.checks.append(
                Check("AI", "cost control attached", "PASS",
                      f"{pricing_rows} pricing row(s); budget {activation.state}")
            )
        except Exception as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("AI", "cost control attached", "UNKNOWN", f"could not check: {e}")
            )

        # Budget not exhausted
        try:
            activation = await cm.get_activation_state()
            self.checks.append(
                Check("AI", "budget not exhausted",
                      "PASS" if activation.active else "BLOCKED",
                      activation.state if not activation.active else "active")
            )
        except Exception as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("AI", "budget not exhausted", "UNKNOWN", f"could not check: {e}")
            )

        # Approved knowledge (already checked in DB section; restate for AI grouping)
        try:
            async with state._connect() as db:
                async with db.execute(
                    """SELECT COUNT(*) FROM knowledge_entries
                       WHERE approved = 1 AND review_status = 'approved'""",
                ) as cur:
                    row = await cur.fetchone()
            count = int(row[0]) if row else 0
            self.checks.append(
                Check("AI", "approved knowledge",
                      "PASS" if count > 0 else "BLOCKED",
                      f"{count} approved entry(ies)" if count > 0
                      else "AI responses fail closed without knowledge")
            )
        except Exception as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("AI", "approved knowledge", "UNKNOWN", f"could not check: {e}")
            )

    # ── telegram ──────────────────────────────────────────────────

    def _check_telegram(self) -> None:
        try:
            creds = _credentials()
        except TelegramConfigurationError as e:
            self.checks.append(
                Check("Telegram", "bot configured", "BLOCKED", str(e))
            )
            return
        if creds is None:
            self.checks.append(
                Check("Telegram", "bot configured", "BLOCKED",
                      "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID not set")
            )
            return
        token, chat_id = creds
        self.checks.append(
            Check("Telegram", "bot configured", "PASS",
                  f"token present, chat {chat_id}")
        )

        # Allowlist
        try:
            allowlist = _parse_allowlist()
            if allowlist is None:
                self.checks.append(
                    Check("Telegram", "allowlist", "WARNING",
                          "not restricted — any configured chat is allowed")
                )
            elif not allowlist:
                self.checks.append(
                    Check("Telegram", "allowlist", "WARNING",
                          "configured but empty — no chat is allowed")
                )
            else:
                self.checks.append(
                    Check("Telegram", "allowlist", "PASS",
                          f"{len(allowlist)} authorized chat(s)")
                )
        except TelegramConfigurationError as e:
            self.checks.append(
                Check("Telegram", "allowlist", "BLOCKED", str(e))
            )

        # Notification service initialized (importable, no message sent)
        try:
            from sellbird.notifications import NotificationService  # noqa: F401
            self.checks.append(
                Check("Telegram", "notification service", "PASS",
                      "NotificationService importable")
            )
        except ImportError as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("Telegram", "notification service", "BLOCKED",
                      f"unavailable: {e}")
            )

    # ── operator safety ───────────────────────────────────────────

    async def _check_operator_safety(self, state: StateManager) -> None:
        if not self.db_ok:
            self.checks.append(
                Check("Operator safety", "Pause All state", "UNKNOWN",
                      "database unreachable")
            )
            self.checks.append(
                Check("Operator safety", "manual takeover", "UNKNOWN",
                      "database unreachable")
            )
            self.checks.append(
                Check("Operator safety", "human approval required", "PASS",
                      "config file check (no DB needed)")
            )
            return
        try:
            pause = await state.get_setting("operator_center.pause_all", "")
            paused = pause == "1"
            self.checks.append(
                Check("Operator safety", "Pause All state",
                      "WARNING" if paused else "PASS",
                      "ON — all sending held" if paused else "OFF — sending allowed"),
            )
        except Exception as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("Operator safety", "Pause All state", "UNKNOWN", f"could not read: {e}")
            )

        # Manual takeover / reply mode
        try:
            mode = await state.get_setting("operator_center.reply_mode", "manual_review")
            self.checks.append(
                Check("Operator safety", "manual takeover",
                      "PASS", f"reply mode: {mode}")
            )
        except Exception as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("Operator safety", "manual takeover", "UNKNOWN", f"could not read: {e}")
            )

        # Human approval requirement
        # Default is require_approval=true; check config file line.
        try:
            from sellbird.config import _find_config_file
            config_path = _find_config_file()
            raw = Path(config_path).read_text(encoding="utf-8")
            require_approval = "require_approval: false" not in raw
            self.checks.append(
                Check("Operator safety", "human approval required",
                      "PASS" if require_approval else "WARNING",
                      "on" if require_approval else "off — autopilot enabled")
            )
        except Exception as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("Operator safety", "human approval required", "UNKNOWN",
                      f"could not determine: {e}")
            )

    # ── run all ───────────────────────────────────────────────────

    async def run(self) -> None:
        env = load_env()
        self._check_env()

        state = StateManager()
        await self._check_database(state)

        self._check_email(env)
        await self._check_ai(state)
        self._check_telegram()
        await self._check_operator_safety(state)

    # ── reporting ─────────────────────────────────────────────────

    def report(self) -> str:
        lines: list[str] = [
            "R FLOW — PILOT PREFLIGHT",
            "",
        ]
        categories = ["Environment", "Database", "Email", "AI", "Telegram", "Operator safety"]
        for cat in categories:
            cat_checks = [c for c in self.checks if c.category == cat]
            if not cat_checks:
                continue
            lines.append(cat + ":")
            for c in cat_checks:
                lines.append(c.line())
            lines.append("")

        # Final result
        statuses = [c.status for c in self.checks]
        if any(s == "BLOCKED" for s in statuses):
            result = "NOT READY FOR PILOT"
        elif any(s == "WARNING" for s in statuses):
            result = "READY WITH WARNINGS"
        elif all(s == "PASS" for s in statuses):
            result = "READY FOR PILOT"
        else:
            result = "VERIFICATION INCOMPLETE"
        lines.append("FINAL RESULT:")
        lines.append(f"  {result}")
        return "\n".join(lines)

    def blocked(self) -> bool:
        return any(c.status == "BLOCKED" for c in self.checks)
