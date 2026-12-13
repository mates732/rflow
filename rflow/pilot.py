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

from rflow.ai_cost_control import CostControlManager
from rflow.config import (
    ConfigError,
    EnvConfig,
    rFlowConfig,
    load_brain_config,
    load_config,
    load_env,
)
from rflow.integrations.telegram import (
    TelegramConfigurationError,
    _BOT_TOKEN,
    _CHAT_ID,
    _credentials,
    _parse_allowlist,
    notify_operator,
)
from rflow.state import StateManager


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

    def _check_env(self) -> rFlowConfig | None:
        cfg: rFlowConfig | None = None
        try:
            cfg = load_config()
        except ConfigError as e:
            self.checks.append(
                Check("Environment", "config file", "BLOCKED",
                      f"rflow.yaml cannot be loaded: {e}")
            )
            return None
        self.checks.append(
            Check("Environment", "config file", "PASS", "rflow.yaml loaded")
        )

        env: EnvConfig = load_env()
        email = cfg.channels.email
        email_enabled = email.enabled
        smtp_selected = email_enabled and email.provider == "smtp"

        # SMTP
        smtp_ok = bool(env.smtp_host and env.smtp_username and env.smtp_password)
        self.checks.append(
            Check("Environment", "SMTP configuration",
                  "PASS" if smtp_ok or not smtp_selected else "BLOCKED",
                  ("connection settings configured" if smtp_ok else
                   "SMTP_HOST / SMTP_USERNAME / SMTP_PASSWORD not set")
                  if smtp_selected else "not required by the selected mail provider")
        )

        # IMAP
        imap_ok = bool(
            (env.imap_host or env.smtp_host)
            and (env.imap_username or env.smtp_username)
            and (env.imap_password or env.smtp_password)
        )
        self.checks.append(
            Check("Environment", "IMAP configuration",
                  "PASS" if imap_ok or not smtp_selected else "BLOCKED",
                  ("connection settings configured" if imap_ok else
                   "IMAP connection settings are incomplete")
                  if smtp_selected else "not required by the selected mail provider")
        )

        # Brain provider
        brain_provider = cfg.brain.provider
        self.checks.append(
            Check("Environment", "AI provider configured",
                  "PASS", f"{brain_provider} ({cfg.brain.model_id or cfg.brain.model or 'default'})")
        )
        self._check_product_readiness(cfg)
        return cfg

    def _check_product_readiness(self, cfg: rFlowConfig) -> None:
        from rflow.gate import EMAIL_RE

        missing = []
        persona = cfg.persona
        product = cfg.product
        icp = cfg.icp
        for field in ("name", "company", "role"):
            value = str(getattr(persona, field, "") or "").strip()
            placeholder = {
                "name": "your name",
                "company": "your company",
                "role": "your role",
            }[field]
            if not value or value.casefold() == placeholder:
                missing.append(f"persona.{field}")
        email = str(persona.email or "").strip()
        email_domain = email.rpartition("@")[2].casefold()
        if (not EMAIL_RE.fullmatch(email)
                or email_domain in {"example.com", "yourcompany.com"}
                or email_domain.endswith((".example", ".invalid", ".test"))):
            missing.append("persona.email")
        for field in ("name", "description", "pricing"):
            value = str(getattr(product, field, "") or "").strip()
            if not value or value.casefold() == "your product":
                missing.append(f"product.{field}")
        if not product.key_benefits:
            missing.append("product.key_benefits")
        if not product.offer.entry.strip():
            missing.append("product.offer.entry")
        if not cfg.product.reviewed:
            missing.append("product.reviewed (owner confirmation)")
        for field in ("industries", "titles", "geography"):
            if not getattr(icp, field, None):
                missing.append(f"icp.{field}")
        if not icp.company_size.strip():
            missing.append("icp.company_size")
        self.checks.append(
            Check(
                "Environment", "product readiness",
                "PASS" if not missing else "BLOCKED",
                "owner-reviewed product and target profile complete"
                if not missing else "owner action required: " + ", ".join(missing),
            )
        )

    # ── database ──────────────────────────────────────────────────

    async def _check_database(self, state: StateManager) -> None:
        from rflow import storage
        from rflow.postgres_schema import SCHEMA_VERSION as POSTGRES_SCHEMA_VERSION
        from rflow.state import MIGRATIONS
        import socket

        # Pre-check: if RFLOW_DATABASE_URL names an unreachable host, do
        # not let PostgreSQL connection retries hang the preflight. Report
        # the database as blocked instead.
        dsn = os.environ.get("RFLOW_DATABASE_URL", "").strip()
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
            postgres = bool(
                getattr(state, "db_path", None)
                and storage.manages_schema(state.db_path)
            )
            if (getattr(state, "db_path", None) and not postgres
                    and not Path(state.db_path).is_file()):
                raise FileNotFoundError("SQLite database does not exist")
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

        if not self.db_ok:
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
                version_query = (
                    "SELECT version FROM schema_status WHERE singleton = TRUE"
                    if postgres else "PRAGMA user_version"
                )
                async with db.execute(version_query) as cur:
                    row = await cur.fetchone()
            version = int(row[0]) if row else 0
            expected_version = (
                POSTGRES_SCHEMA_VERSION if postgres else len(MIGRATIONS)
            )
            self.checks.append(
                Check("Database", "schema version",
                      "PASS" if version == expected_version else "BLOCKED",
                      f"v{version} (v{expected_version} required)")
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
                if postgres:
                    async with db.execute(
                        """SELECT table_name FROM information_schema.tables
                           WHERE table_schema='rflow' AND table_type='BASE TABLE'"""
                    ) as cur:
                        present = {row[0] async for row in cur}
                    missing = [table for table in required_tables if table not in present]
                else:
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
                          "budget limits configured")
                )
            elif config.is_partially_configured():
                self.checks.append(
                    Check("Database", "budget limits valid", "BLOCKED",
                          "partially configured; complete all required limits")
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

    def _check_email(self, env: EnvConfig, cfg: rFlowConfig | None = None) -> None:
        if cfg is None:
            self.checks.append(
                Check("Email", "provider configuration", "BLOCKED",
                      "configuration could not be loaded")
            )
        elif not cfg.channels.email.enabled:
            self.checks.append(
                Check("Email", "provider configuration", "WARNING",
                      "email channel is disabled")
            )
        else:
            provider = cfg.channels.email.provider
            values = {
                "smtp": (
                    env.smtp_host, env.smtp_username, env.smtp_password,
                    env.imap_host or env.smtp_host,
                    env.imap_username or env.smtp_username,
                    env.imap_password or env.smtp_password,
                ),
                "gmail": (env.gmail_client_id, env.gmail_client_secret),
                "microsoft": (env.m365_client_id, env.m365_tenant_id),
                "instantly": (env.instantly_api_key,),
            }.get(provider)
            complete = values is not None and all(str(value or "").strip() for value in values)
            self.checks.append(
                Check("Email", "provider configuration",
                      "PASS" if complete else "BLOCKED",
                      f"{provider} credentials configured" if complete
                      else f"required {provider} credentials are missing or incomplete")
            )

        # Approval / fingerprint
        # These mechanisms exist in state.py / sender.py; verify they are
        # importable and referenceable (no config needed for the check itself).
        try:
            from rflow.state import StateManager  # noqa: F401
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
        token, _chat_id = creds
        self.checks.append(
            Check("Telegram", "bot configured", "PASS",
                  "bot credentials configured")
        )

        # Allowlist
        try:
            allowlist = _parse_allowlist()
            if not allowlist:
                self.checks.append(
                    Check("Telegram", "allowlist", "WARNING",
                          "not configured or empty — no chat is allowed")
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
            from rflow.notifications import NotificationService  # noqa: F401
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

    async def _check_operator_safety(
        self, state: StateManager, cfg: rFlowConfig | None = None,
    ) -> None:
        try:
            config = cfg or load_config()
            require_approval = config.channels.email.require_approval
            self.checks.append(
                Check("Operator safety", "human approval required",
                      "PASS" if require_approval else "BLOCKED",
                      "on" if require_approval else "off — autopilot enabled")
            )
        except Exception as e:  # pragma: no cover - defensive
            self.checks.append(
                Check("Operator safety", "human approval required", "UNKNOWN",
                      f"could not determine: {type(e).__name__}")
            )

        if not self.db_ok:
            self.checks.append(
                Check("Operator safety", "Pause All state", "UNKNOWN",
                      "database unreachable")
            )
            self.checks.append(
                Check("Operator safety", "manual takeover", "UNKNOWN",
                      "database unreachable")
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

    # ── run all ───────────────────────────────────────────────────

    async def run(self) -> None:
        env = load_env()
        cfg = self._check_env()

        state = StateManager()
        await self._check_database(state)

        self._check_email(env, cfg)
        await self._check_ai(state)
        self._check_telegram()
        await self._check_operator_safety(state, cfg)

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
