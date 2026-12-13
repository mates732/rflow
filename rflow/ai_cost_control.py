"""AI cost control — centralized budgeting, reservation and accounting for all
paid model calls (Claude via Brain, Codex, and any future provider).

Design principles:

* **Fail-closed by default**: paid AI calls are blocked unless the operator has
  explicitly configured AND activated a budget. Missing configuration, missing
  pricing, database errors, or an inactive budget all block spending.
* **Single source of truth**: every paid model call reports usage through this
  layer. No provider-specific accounting lives outside it.
* **Atomic reservation**: before each call, the maximum possible cost is
  reserved against daily/monthly/job/company budgets. Concurrent jobs cannot
  spend the same remaining budget.
* **Reconcile and release**: after the call, actual provider-reported usage
  reconciles against the reservation; unused reserved budget is released.
* **No fabricated zero cost**: when usage information is unavailable, cost is
  recorded as unknown and the strict-cost policy blocks further spending.
* **No prompts, keys or credentials** are stored in cost tables.
* **Explicit cost modes**: api_metered (API billing), subscription_quota
  (subscription-backed CLI), unknown_cost (fail-closed).
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

from rflow.state import StateManager

logger = logging.getLogger("rflow.ai_cost_control")

BRAIN_PROVIDERS = ("claude", "codex")

# Cost certainty levels used throughout the UI and accounting.
COST_ACTUAL = "actual"      # provider-reported usage + pricing
COST_ESTIMATED = "estimated"  # reservation estimate (pre-call bound)
COST_UNKNOWN = "unknown"    # usage or pricing unavailable

# Budget activation states.
STATE_DISABLED = "disabled"      # operator has not enabled paid AI
STATE_AWAITING = "awaiting"      # budget configured but not yet activated
STATE_ACTIVE = "active"          # paid AI calls permitted
STATE_EXHAUSTED = "exhausted"    # a hard budget limit reached
STATE_BLOCKED = "blocked"        # blocked due to an error

# Cost modes - determines how cost is tracked and enforced.
class CostMode(Enum):
    API_METERED = "api_metered"          # Actual API billing with token usage + pricing
    SUBSCRIPTION_QUOTA = "subscription_quota"  # Subscription-backed CLI with quota tracking
    UNKNOWN_COST = "unknown_cost"        # Cost cannot be established; fail-closed

REQUIRED_BUDGET_KEYS = (
    "daily_budget_usd",
    "monthly_budget_usd",
    "max_cost_per_job_usd",
    "max_output_tokens",
)


@dataclass
class ModelPricing:
    provider: str
    model: str
    input_per_1m_usd: float
    output_per_1m_usd: float
    cached_input_per_1m_usd: float
    currency: str = "USD"
    source: str = ""

    def is_valid(self) -> bool:
        """Pricing is valid only when all rates are non-negative and at least
        one of input/output is positive."""
        return (
            self.input_per_1m_usd >= 0
            and self.output_per_1m_usd >= 0
            and self.cached_input_per_1m_usd >= 0
            and (self.input_per_1m_usd > 0 or self.output_per_1m_usd > 0)
        )

    def input_cost_usd(self, tokens: int) -> float:
        return round(tokens * self.input_per_1m_usd / 1_000_000, 6)

    def output_cost_usd(self, tokens: int) -> float:
        return round(tokens * self.output_per_1m_usd / 1_000_000, 6)

    def cached_input_cost_usd(self, tokens: int) -> float:
        return round(tokens * self.cached_input_per_1m_usd / 1_000_000, 6)


@dataclass
class BudgetConfig:
    # Cost mode determines how costs are tracked and enforced.
    cost_mode: CostMode = CostMode.UNKNOWN_COST
    
    # API metered mode settings (monetary budget)
    daily_budget_usd: float | None = None
    monthly_budget_usd: float | None = None
    weekly_budget_usd: float | None = None
    max_cost_per_job_usd: float | None = None
    max_cost_per_company_usd: float | None = None
    
    # Subscription quota mode settings (usage-based limits)
    daily_request_limit: int | None = None
    monthly_request_limit: int | None = None
    weekly_request_limit: int | None = None
    daily_token_limit: int | None = None
    monthly_token_limit: int | None = None
    max_tokens_per_request: int | None = None
    
    # Shared settings
    max_calls_per_job: int | None = None
    max_calls_per_company: int | None = None
    max_calls_per_week: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    max_total_tokens_per_job: int | None = None
    max_concurrent_paid_operations: int | None = None
    cooldown_between_jobs_seconds: int | None = None
    strict_cost_policy: bool = False
    kill_switch: bool = False

    def is_configured(self) -> bool:
        """True when all REQUIRED budget keys for the current cost mode are present and valid."""
        if self.cost_mode == CostMode.API_METERED:
            return all(
                v is not None and v > 0
                for v in (
                    self.daily_budget_usd,
                    self.monthly_budget_usd,
                    self.max_cost_per_job_usd,
                    self.max_output_tokens,
                )
            )
        elif self.cost_mode == CostMode.SUBSCRIPTION_QUOTA:
            # For subscription quota, at least one limit must be configured
            return any(
                v is not None and v > 0
                for v in (
                    self.daily_request_limit,
                    self.monthly_request_limit,
                    self.weekly_request_limit,
                    self.daily_token_limit,
                    self.monthly_token_limit,
                    self.max_tokens_per_request,
                    self.max_output_tokens,
                )
            )
        else:
            # UNKNOWN_COST mode is never fully configured for paid calls
            return False

    def is_partially_configured(self) -> bool:
        """True when at least one budget key is present."""
        return any(
            v is not None
            for v in (
                self.daily_budget_usd,
                self.monthly_budget_usd,
                self.max_cost_per_job_usd,
                self.max_cost_per_company_usd,
                self.max_calls_per_job,
                self.max_calls_per_company,
                self.max_output_tokens,
                self.daily_request_limit,
                self.monthly_request_limit,
                self.weekly_request_limit,
                self.daily_token_limit,
                self.monthly_token_limit,
                self.max_tokens_per_request,
            )
        )


@dataclass
class Reservation:
    id: str
    job_id: str
    company_id: str
    provider: str
    model: str
    reserved_usd: float
    used_usd: float
    released_usd: float
    created_at: str
    reconciled_at: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.reserved_usd - self.used_usd - self.released_usd)


@dataclass
class ActivationState:
    state: str
    reason: str | None = None
    active: bool = False


class CostControlError(Exception):
    """Raised when a cost-control operation cannot proceed."""


class BudgetExhausted(CostControlError):
    """A hard budget limit was reached; no further paid calls may start."""


class CostControlManager:
    """Centralized AI usage accounting and budget enforcement.

    Paid AI calls are BLOCKED by default. The operator must explicitly
    configure a budget and activate paid AI operations before any paid
    provider call can proceed.
    """

    def __init__(self, state: StateManager):
        self.state = state

    # ── Activation ─────────────────────────────────────────────────────────

    async def get_activation_state(self) -> ActivationState:
        """Return the current budget activation state.

        States:
          - disabled:    no budget configured at all
          - awaiting:    budget configured but not yet activated
          - active:      paid AI calls permitted
          - exhausted:   a hard budget limit reached
          - blocked:     database or configuration error
        """
        return await self._get_activation_state_inner()

    async def _get_activation_state_inner(self) -> ActivationState:
        try:
            config = await self.get_budget_config()
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:  # pragma: no cover - defensive
            logger.warning("Failed to read budget config: %s", exc)
            return ActivationState(STATE_BLOCKED, str(exc), False)

        # Explicit terminal states persist independently of budget
        # configuration. Read them before configuration fallback so an
        # exhausted or blocked budget cannot silently revert to awaiting.
        try:
            async with self.state._connect() as db, db.execute(
                "SELECT value_json FROM ai_cost_control_state WHERE key = 'activation'",
            ) as cursor:
                stored_row = await cursor.fetchone()
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            logger.warning("Failed to read activation state: %s", exc)
            return ActivationState(STATE_BLOCKED, str(exc), False)
        stored_state = STATE_AWAITING
        stored_reason = None
        if stored_row is not None:
            try:
                stored = json.loads(stored_row[0] or "{}")
            except (ValueError, TypeError):
                stored = {}
            stored_state = stored.get("state", STATE_AWAITING)
            stored_reason = stored.get("reason")
        if stored_state in (STATE_EXHAUSTED, STATE_BLOCKED, STATE_DISABLED):
            return ActivationState(stored_state, stored_reason, False)

        if not config.is_partially_configured():
            return ActivationState(STATE_DISABLED, "No budget configured", False)

        if not config.is_configured():
            return ActivationState(
                STATE_AWAITING, "Budget partially configured", False
            )

        # Check if explicitly activated.
        try:
            async with self.state._connect() as db, db.execute(
                "SELECT value_json FROM ai_cost_control_state WHERE key = 'activation'",
            ) as cursor:
                row = await cursor.fetchone()
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:  # pragma: no cover - defensive
            logger.warning("Failed to read activation state: %s", exc)
            return ActivationState(STATE_BLOCKED, str(exc), False)

        if row is None:
            return ActivationState(STATE_AWAITING, "Not yet activated", False)

        try:
            data = json.loads(row[0] or "{}")
        except (ValueError, TypeError):
            data = {}
        stored_state = data.get("state", STATE_AWAITING)
        stored_reason = data.get("reason")

        if stored_state == STATE_ACTIVE:
            if await self._hard_budget_limit_reached(config):
                return ActivationState(STATE_EXHAUSTED, "Budget exhausted", False)
            return ActivationState(STATE_ACTIVE, None, True)

        return ActivationState(stored_state, stored_reason, False)

    async def activate_budget(self) -> tuple[bool, str | None]:
        """Explicitly activate paid AI operations.

        Returns (success, reason). Activation fails when any required
        condition is unmet: missing provider/model, invalid pricing,
        incomplete budget configuration, or database error.

        The operator must call this explicitly; activation never happens
        automatically on migration or restart.
        """
        try:
            config = await self.get_budget_config()
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            logger.warning("Activation failed: cannot read budget config: %s", exc)
            await self._set_activation_state(STATE_BLOCKED, str(exc))
            return False, f"Cannot read budget config: {exc}"

        if not config.is_configured():
            if config.cost_mode == CostMode.API_METERED:
                missing = [
                    k for k in REQUIRED_BUDGET_KEYS
                    if getattr(config, k) is None or getattr(config, k) <= 0
                ]
            else:
                # SUBSCRIPTION_QUOTA: is_configured() already checks for at least one limit
                missing = ["At least one quota limit (requests/tokens) required"]
            await self._set_activation_state(
                STATE_AWAITING, f"Missing required keys: {', '.join(missing)}"
            )
            return False, f"Missing required budget keys: {', '.join(missing)}"

        if not config.strict_cost_policy:
            await self._set_activation_state(
                STATE_AWAITING, "Strict cost policy not enabled"
            )
            return False, "Strict cost policy must be enabled"

        # For API_METERED: validate that at least one pricing row exists for some provider.
        # For SUBSCRIPTION_QUOTA: pricing is not required (subscription-backed CLI has no per-token cost)
        if config.cost_mode == CostMode.API_METERED:
            try:
                async with self.state._connect() as db:
                    async with db.execute(
                        """SELECT COUNT(*) FROM ai_model_pricing""",
                    ) as cursor:
                        row = await cursor.fetchone()
                    total_pricing = int(row[0] or 0) if row else 0
            except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
                logger.warning("Activation failed: cannot read pricing: %s", exc)
                await self._set_activation_state(STATE_BLOCKED, str(exc))
                return False, f"Cannot read pricing: {exc}"
            if total_pricing == 0:
                await self._set_activation_state(
                    STATE_AWAITING, "No pricing configured for any provider"
                )
                return False, "No pricing configured for any provider"

        try:
            await self._set_activation_state(STATE_ACTIVE, None)
        except (sqlite3.Error, OSError) as exc:
            logger.warning("Activation failed: cannot persist state: %s", exc)
            await self._set_activation_state(STATE_BLOCKED, str(exc))
            return False, f"Cannot persist activation state: {exc}"

        return True, None

    async def deactivate_budget(self, reason: str = "Deactivated by operator") -> None:
        """Deactivate paid AI operations. Blocks all paid calls."""
        await self._set_activation_state(STATE_DISABLED, reason)

    async def _set_activation_state(self, state: str, reason: str | None) -> None:
        async with self.state._connect() as db:
            await db.execute(
                """INSERT INTO ai_cost_control_state (key, value_json, updated_at)
                   VALUES ('activation', ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET
                     value_json = excluded.value_json,
                     updated_at = CURRENT_TIMESTAMP""",
                (json.dumps({"state": state, "reason": reason}),),
            )
            await db.commit()

    # ── Pricing ──────────────────────────────────────────────────────────

    async def get_pricing(self, provider: str, model: str, require_exact: bool = False) -> ModelPricing | None:
        """Return configured pricing for a provider/model, or None.

        Prices are per-1M tokens. First tries an exact (provider, model) match.
        When ``require_exact`` is True (used for explicit model IDs), does not
        fall back to provider-level pricing, preventing alias-based pricing
        from accidentally authorizing an unknown model.
        When ``require_exact`` is False, falls back to (provider, "") which
        means "any model for this provider".
        When no row exists, pricing is unknown and cost cannot be
        calculated reliably.
        """
        async with self.state._connect() as db:
            # Try exact match first
            async with db.execute(
                """SELECT provider, model, input_per_1m_usd, output_per_1m_usd,
                          cached_input_per_1m_usd, currency, source
                     FROM ai_model_pricing
                    WHERE provider = ? AND model = ?""",
                (provider, model),
            ) as cursor:
                row = await cursor.fetchone()
            if not row and not require_exact:
                # Fall back to any pricing row for this provider
                async with db.execute(
                    """SELECT provider, model, input_per_1m_usd, output_per_1m_usd,
                              cached_input_per_1m_usd, currency, source
                         FROM ai_model_pricing
                        WHERE provider = ?
                        ORDER BY model = '' DESC, model
                        LIMIT 1""",
                    (provider,),
                ) as cursor:
                    row = await cursor.fetchone()
        if not row:
            return None
        pricing = ModelPricing(
            provider=row[0],
            model=row[1],
            input_per_1m_usd=float(row[2] or 0),
            output_per_1m_usd=float(row[3] or 0),
            cached_input_per_1m_usd=float(row[4] or 0),
            currency=row[5] or "USD",
            source=row[6] or "",
        )
        if not pricing.is_valid():
            return None
        return pricing

    async def set_pricing(
        self,
        provider: str,
        model: str,
        input_per_1m_usd: float,
        output_per_1m_usd: float,
        cached_input_per_1m_usd: float = 0.0,
        currency: str = "USD",
        source: str = "",
    ) -> None:
        """Upsert pricing for a provider/model.

        Raises ValueError if any rate is negative.
        """
        input_per_1m_usd = float(input_per_1m_usd)
        output_per_1m_usd = float(output_per_1m_usd)
        cached_input_per_1m_usd = float(cached_input_per_1m_usd)
        if input_per_1m_usd < 0 or output_per_1m_usd < 0 or cached_input_per_1m_usd < 0:
            raise ValueError("Pricing rates must be non-negative")

        async with self.state._connect() as db:
            await db.execute(
                """INSERT INTO ai_model_pricing
                   (id, provider, model, input_per_1m_usd, output_per_1m_usd,
                    cached_input_per_1m_usd, currency, source, effective_from)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(provider, model) DO UPDATE SET
                     input_per_1m_usd = excluded.input_per_1m_usd,
                     output_per_1m_usd = excluded.output_per_1m_usd,
                     cached_input_per_1m_usd = excluded.cached_input_per_1m_usd,
                     currency = excluded.currency,
                     source = excluded.source,
                     effective_from = CURRENT_TIMESTAMP""",
                (
                    str(uuid.uuid4()), provider, model,
                    input_per_1m_usd, output_per_1m_usd,
                    cached_input_per_1m_usd, currency, source,
                ),
            )
            await db.commit()

    # ── Budget config ────────────────────────────────────────────────────

    async def get_budget_config(self) -> BudgetConfig:
        """Load persisted budget configuration."""
        async with self.state._connect() as db, db.execute(
            "SELECT key, value_json FROM ai_budget_config"
        ) as cursor:
            rows = await cursor.fetchall()
        values: dict[str, Any] = {}
        for key, value_json in rows:
            try:
                values[key] = json.loads(value_json) if value_json else {}
            except (ValueError, TypeError):
                values[key] = {}
        merged: dict[str, Any] = {}
        for v in values.values():
            if isinstance(v, dict):
                merged.update(v)
        return BudgetConfig(
            cost_mode=CostMode(merged.get("cost_mode", "unknown_cost")),
            daily_budget_usd=_opt_float(merged.get("daily_budget_usd")),
            monthly_budget_usd=_opt_float(merged.get("monthly_budget_usd")),
            weekly_budget_usd=_opt_float(merged.get("weekly_budget_usd")),
            max_cost_per_job_usd=_opt_float(merged.get("max_cost_per_job_usd")),
            max_cost_per_company_usd=_opt_float(
                merged.get("max_cost_per_company_usd")
            ),
            daily_request_limit=_opt_int(merged.get("daily_request_limit")),
            monthly_request_limit=_opt_int(merged.get("monthly_request_limit")),
            weekly_request_limit=_opt_int(merged.get("weekly_request_limit")),
            daily_token_limit=_opt_int(merged.get("daily_token_limit")),
            monthly_token_limit=_opt_int(merged.get("monthly_token_limit")),
            max_tokens_per_request=_opt_int(merged.get("max_tokens_per_request")),
            max_calls_per_job=_opt_int(merged.get("max_calls_per_job")),
            max_calls_per_company=_opt_int(merged.get("max_calls_per_company")),
            max_calls_per_week=_opt_int(merged.get("max_calls_per_week")),
            max_input_tokens=_opt_int(merged.get("max_input_tokens")),
            max_output_tokens=_opt_int(merged.get("max_output_tokens")),
            max_total_tokens_per_job=_opt_int(merged.get("max_total_tokens_per_job")),
            max_concurrent_paid_operations=_opt_int(merged.get("max_concurrent_paid_operations")),
            cooldown_between_jobs_seconds=_opt_int(merged.get("cooldown_between_jobs_seconds")),
            strict_cost_policy=bool(merged.get("strict_cost_policy", False)),
            kill_switch=bool(merged.get("kill_switch", False)),
        )

    async def set_budget_config(self, config: BudgetConfig) -> None:
        """Persist budget configuration as a single JSON document.

        Does NOT activate paid AI operations. The operator must call
        :meth:`activate_budget` separately.
        """
        payload: dict[str, Any] = {}
        payload["cost_mode"] = config.cost_mode.value
        if config.daily_budget_usd is not None:
            payload["daily_budget_usd"] = config.daily_budget_usd
        if config.monthly_budget_usd is not None:
            payload["monthly_budget_usd"] = config.monthly_budget_usd
        if config.weekly_budget_usd is not None:
            payload["weekly_budget_usd"] = config.weekly_budget_usd
        if config.max_cost_per_job_usd is not None:
            payload["max_cost_per_job_usd"] = config.max_cost_per_job_usd
        if config.max_cost_per_company_usd is not None:
            payload["max_cost_per_company_usd"] = config.max_cost_per_company_usd
        if config.daily_request_limit is not None:
            payload["daily_request_limit"] = config.daily_request_limit
        if config.monthly_request_limit is not None:
            payload["monthly_request_limit"] = config.monthly_request_limit
        if config.weekly_request_limit is not None:
            payload["weekly_request_limit"] = config.weekly_request_limit
        if config.daily_token_limit is not None:
            payload["daily_token_limit"] = config.daily_token_limit
        if config.monthly_token_limit is not None:
            payload["monthly_token_limit"] = config.monthly_token_limit
        if config.max_tokens_per_request is not None:
            payload["max_tokens_per_request"] = config.max_tokens_per_request
        if config.max_calls_per_job is not None:
            payload["max_calls_per_job"] = config.max_calls_per_job
        if config.max_calls_per_company is not None:
            payload["max_calls_per_company"] = config.max_calls_per_company
        if config.max_calls_per_week is not None:
            payload["max_calls_per_week"] = config.max_calls_per_week
        if config.max_input_tokens is not None:
            payload["max_input_tokens"] = config.max_input_tokens
        if config.max_output_tokens is not None:
            payload["max_output_tokens"] = config.max_output_tokens
        if config.max_total_tokens_per_job is not None:
            payload["max_total_tokens_per_job"] = config.max_total_tokens_per_job
        if config.max_concurrent_paid_operations is not None:
            payload["max_concurrent_paid_operations"] = config.max_concurrent_paid_operations
        if config.cooldown_between_jobs_seconds is not None:
            payload["cooldown_between_jobs_seconds"] = config.cooldown_between_jobs_seconds
        payload["strict_cost_policy"] = config.strict_cost_policy
        payload["kill_switch"] = config.kill_switch
        async with self.state._connect() as db:
            await db.execute(
                """INSERT INTO ai_budget_config (key, value_json, updated_at)
                   VALUES ('config', ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET
                     value_json = excluded.value_json,
                     updated_at = CURRENT_TIMESTAMP""",
                (json.dumps(payload),),
            )
            await db.commit()

    # ── Usage estimation ─────────────────────────────────────────────────

    def estimate_cost(
        self,
        pricing: ModelPricing | None,
        input_tokens: int,
        output_tokens: int,
        cached_input_tokens: int = 0,
    ) -> tuple[float | None, str]:
        """Estimate the cost of a call before it is made.

        Returns ``(cost_usd, certainty)`` where certainty is one of
        COST_ACTUAL/COST_ESTIMATED/COST_UNKNOWN.

        When pricing is unavailable, returns ``(None, COST_UNKNOWN)`` — never
        a fabricated ``$0.00``.
        """
        if pricing is None:
            return None, COST_UNKNOWN
        cost = (
            pricing.input_cost_usd(input_tokens)
            + pricing.output_cost_usd(output_tokens)
            + pricing.cached_input_cost_usd(cached_input_tokens)
        )
        return cost, COST_ESTIMATED

    # ── Preflight reservation ────────────────────────────────────────────

    async def reserve(
        self,
        *,
        job_id: str,
        company_id: str,
        provider: str,
        model: str,
        estimated_cost_usd: float | None,
        max_output_tokens: int | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> str | None:
        """Atomically check limits and reserve the maximum estimated cost."""
        try:
            async with self.state._connect() as db:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    reservation_id = await self._reserve_under_write_lock(
                        db,
                        job_id=job_id,
                        company_id=company_id,
                        provider=provider,
                        model=model,
                        estimated_cost_usd=estimated_cost_usd,
                        max_output_tokens=max_output_tokens,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                    )
                    if reservation_id is None:
                        await db.rollback()
                    else:
                        await db.commit()
                    return reservation_id
                except BaseException:
                    await db.rollback()
                    raise
        except sqlite3.Error as exc:
            logger.warning("Database error during budget reservation: %s", exc)
            return None

    async def _reserve_under_write_lock(
        self,
        db,
        *,
        job_id: str,
        company_id: str,
        provider: str,
        model: str,
        estimated_cost_usd: float | None,
        max_output_tokens: int | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> str | None:
        """Atomically reserve budget/quota before a paid model call.

        FAIL-CLOSED: returns None (call blocked) when:

        * Paid AI operations are not activated.
        * Kill switch is engaged.
        * Cost mode is UNKNOWN_COST.
        * For API_METERED: pricing missing, estimated cost unknown, budget limits exceeded.
        * For SUBSCRIPTION_QUOTA: quota limits exceeded (requests/tokens).
        * Any call-count or token limit would be exceeded.
        * Concurrent operation limit would be exceeded.
        * Cooldown period has not elapsed.
        * Rate limit is currently active.
        * A database error occurs.

        Returns a reservation id on success. Callers must treat None as
        "do not call the model".

        For API_METERED: reservation is pessimistic (full estimated cost reserved).
        For SUBSCRIPTION_QUOTA: reservation tracks request/token usage against quotas.
        After the call, :meth:`reconcile` adjusts for actual usage.
        """
        # 1. Check activation state — fail-closed when not active.
        activation = await self.get_activation_state()
        if not activation.active:
            logger.warning(
                "Budget reservation denied: paid AI operations are %s (%s)",
                activation.state, activation.reason or "not configured",
            )
            return None

        # 2. Kill switch — manual global block, takes precedence over everything.
        config = await self.get_budget_config()
        if config.kill_switch:
            logger.warning(
                "Budget reservation denied: kill switch is engaged — call blocked",
            )
            return None

        # 3. Cost mode check — UNKNOWN_COST always blocks paid calls.
        if config.cost_mode == CostMode.UNKNOWN_COST:
            logger.warning(
                "Budget reservation denied: cost mode is unknown_cost — call blocked",
            )
            return None

        # 4. Rate-limit check — if we recently hit a provider rate limit,
        #    block new calls until the lockout expires.
        if await self.is_rate_limited():
            logger.warning(
                "Budget reservation denied: rate limit active — call blocked",
            )
            return None

        # 5. Mode-specific validation
        if config.cost_mode == CostMode.API_METERED:
            # API metered: require pricing and estimated cost
            try:
                pricing = await self.get_pricing(provider, model, require_exact=True)
            except (ValueError, TypeError, OSError) as exc:
                logger.warning("Cannot read pricing for %s/%s: %s", provider, model, exc)
                return None
            if pricing is None:
                logger.warning(
                    "No valid pricing for %s/%s — call blocked", provider, model
                )
                return None

            # Estimated cost must be known under fail-closed policy.
            if estimated_cost_usd is None:
                logger.warning(
                    "Unknown estimated cost for %s/%s — call blocked", provider, model
                )
                return None
            try:
                estimated_cost_usd = float(estimated_cost_usd)
            except (TypeError, ValueError):
                logger.warning("Invalid estimated cost for %s/%s — call blocked", provider, model)
                return None
            if not math.isfinite(estimated_cost_usd) or estimated_cost_usd < 0:
                logger.warning("Invalid estimated cost for %s/%s — call blocked", provider, model)
                return None

        elif config.cost_mode == CostMode.SUBSCRIPTION_QUOTA:
            # Subscription quota: no pricing required, but estimated_cost_usd is ignored
            # We track request/token usage against quotas instead
            estimated_cost_usd = 0.0  # No monetary cost for subscription mode
            pricing = None

        # Validate token counts
        token_counts = (input_tokens, output_tokens)
        if any(not isinstance(value, int) or isinstance(value, bool) or value < 0
               for value in token_counts):
            logger.warning("Invalid token reservation for %s/%s — call blocked", provider, model)
            return None
        if (max_output_tokens is not None
                and (not isinstance(max_output_tokens, int)
                     or isinstance(max_output_tokens, bool)
                     or max_output_tokens < 0)):
            logger.warning("Invalid output token limit for %s/%s — call blocked", provider, model)
            return None

        # 6. Max input tokens — never permit an unbounded input request.
        if config.max_input_tokens is not None and input_tokens > config.max_input_tokens:
            logger.warning(
                "Requested input tokens %d exceed max %d — call blocked",
                input_tokens, config.max_input_tokens,
            )
            return None

        # 7. Max output tokens — never permit an unbounded output request.
        if config.max_output_tokens is not None and max_output_tokens is not None and max_output_tokens > config.max_output_tokens:
                logger.warning(
                    "Requested output tokens %d exceed max %d — call blocked",
                    max_output_tokens, config.max_output_tokens,
                )
                return None

        # 8. Check all limits while the caller holds SQLite's write lock.
        try:
            if config.cost_mode == CostMode.API_METERED:
                # Monetary budget checks
                if config.daily_budget_usd is not None:
                    daily_spent = await self._spent_today()
                    if daily_spent + estimated_cost_usd > config.daily_budget_usd:
                        logger.warning("Daily budget exhausted — call blocked")
                        return None

                if config.monthly_budget_usd is not None:
                    monthly_spent = await self._spent_this_month()
                    if monthly_spent + estimated_cost_usd > config.monthly_budget_usd:
                        logger.warning("Monthly budget exhausted — call blocked")
                        return None

                if config.weekly_budget_usd is not None:
                    weekly_spent = await self._spent_this_week()
                    if weekly_spent + estimated_cost_usd > config.weekly_budget_usd:
                        logger.warning("Weekly budget exhausted — call blocked")
                        return None

                if config.max_cost_per_job_usd is not None and job_id:
                    job_spent = await self._spent_for_job(job_id)
                    if job_spent + estimated_cost_usd > config.max_cost_per_job_usd:
                        logger.warning("Per-job budget exhausted — call blocked")
                        return None

                if config.max_cost_per_company_usd is not None and company_id:
                    company_spent = await self._spent_for_company(company_id)
                    if company_spent + estimated_cost_usd > config.max_cost_per_company_usd:
                        logger.warning("Per-company budget exhausted — call blocked")
                        return None

            elif config.cost_mode == CostMode.SUBSCRIPTION_QUOTA:
                # Quota-based checks (requests and tokens)
                if config.daily_request_limit is not None:
                    daily_calls = await self._calls_today()
                    if daily_calls >= config.daily_request_limit:
                        logger.warning("Daily request limit reached — call blocked")
                        return None

                if config.monthly_request_limit is not None:
                    monthly_calls = await self._calls_this_month()
                    if monthly_calls >= config.monthly_request_limit:
                        logger.warning("Monthly request limit reached — call blocked")
                        return None

                if config.weekly_request_limit is not None:
                    weekly_calls = await self._calls_this_week()
                    if weekly_calls >= config.weekly_request_limit:
                        logger.warning("Weekly request limit reached — call blocked")
                        return None

                if config.daily_token_limit is not None:
                    daily_tokens = await self._tokens_today()
                    if daily_tokens + input_tokens + output_tokens > config.daily_token_limit:
                        logger.warning("Daily token limit reached — call blocked")
                        return None

                if config.monthly_token_limit is not None:
                    monthly_tokens = await self._tokens_this_month()
                    if monthly_tokens + input_tokens + output_tokens > config.monthly_token_limit:
                        logger.warning("Monthly token limit reached — call blocked")
                        return None

                if config.max_tokens_per_request is not None:
                    if input_tokens + output_tokens > config.max_tokens_per_request:
                        logger.warning("Per-request token limit exceeded — call blocked")
                        return None

            # Shared call-count limits (apply to both modes)
            if config.max_calls_per_job is not None and job_id:
                job_calls = await self._calls_for_job(job_id)
                if job_calls >= config.max_calls_per_job:
                    logger.warning("Per-job call count limit reached — call blocked")
                    return None

            if config.max_calls_per_company is not None and company_id:
                company_calls = await self._calls_for_company(company_id)
                if company_calls >= config.max_calls_per_company:
                    logger.warning("Per-company call count limit reached — call blocked")
                    return None

            if config.max_calls_per_week is not None:
                weekly_calls = await self._calls_this_week()
                if weekly_calls >= config.max_calls_per_week:
                    logger.warning("Per-week call count limit reached — call blocked")
                    return None

            if config.max_concurrent_paid_operations is not None:
                concurrent = await self._concurrent_active()
                if concurrent >= config.max_concurrent_paid_operations:
                    logger.warning(
                        "Concurrent paid operation limit reached — call blocked",
                    )
                    return None

            if config.cooldown_between_jobs_seconds is not None and company_id:
                last_call = await self._last_call_time(company_id)
                if last_call is not None:
                    elapsed = (
                        datetime.now(UTC) - last_call
                    ).total_seconds()
                    if elapsed < config.cooldown_between_jobs_seconds:
                        logger.warning(
                            "Cooldown period not elapsed — call blocked",
                        )
                        return None

            if config.max_total_tokens_per_job is not None and job_id:
                job_tokens = await self._tokens_for_job(job_id)
                if job_tokens + input_tokens + output_tokens > config.max_total_tokens_per_job:
                    logger.warning("Per-job token limit reached — call blocked")
                    return None
        except sqlite3.Error as exc:
            logger.warning("Database error during budget check: %s", exc)
            return None

        # All checks passed: create the reservation in the locked transaction.
        try:
            reservation_id = str(uuid.uuid4())
            now = _now_iso()
            await db.execute(
                """INSERT INTO ai_budget_reservations
                   (id, job_id, company_id, provider, model, reserved_usd,
                    used_usd, released_usd, input_tokens, output_tokens, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)""",
                (
                    reservation_id,
                    job_id,
                    company_id,
                    provider,
                    model,
                    float(estimated_cost_usd),
                    input_tokens,
                    output_tokens,
                    now,
                ),
            )
        except sqlite3.Error as exc:
            logger.warning("Database error creating reservation: %s", exc)
            return None

        return reservation_id

    async def reconcile(
        self,
        reservation_id: str,
        actual_cost_usd: float | None,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        """Reconcile a reservation with actual provider-reported usage.

        For API_METERED: updates ``used_usd`` to the actual cost (or the reserved
        amount when actual is unknown, staying conservative), sets
        ``reconciled_at``, and releases any unused reserved amount.

        For SUBSCRIPTION_QUOTA: marks the reservation as reconciled and records
        actual token usage. No monetary cost tracking.

        If the reservation does not exist, this is a no-op.
        """
        try:
            async with self.state._connect() as db, db.execute(
                """SELECT reserved_usd, used_usd, released_usd, reconciled_at
                       FROM ai_budget_reservations WHERE id = ?""",
                (reservation_id,),
            ) as cursor:
                row = await cursor.fetchone()
        except sqlite3.Error as exc:
            logger.warning("Database error reading reservation %s: %s", reservation_id, exc)
            return
        if not row:
            return
        if row[3]:
            return

        # Get the cost mode to determine reconciliation behavior
        config = await self.get_budget_config()

        if config.cost_mode == CostMode.API_METERED:
            # Monetary cost reconciliation
            reserved = float(row[0] or 0)
            released = float(row[2] or 0)

            if actual_cost_usd is None:
                # Usage unavailable: stay conservative, count the full reservation
                # as used so we never under-report spend.
                used = reserved
            else:
                try:
                    actual_cost = float(actual_cost_usd)
                except (TypeError, ValueError):
                    actual_cost = float("nan")
                used = actual_cost if math.isfinite(actual_cost) and actual_cost >= 0 else reserved

            unused = max(0.0, reserved - used - released)
            new_released = released + unused

            try:
                async with self.state._connect() as db:
                    await db.execute(
                        """UPDATE ai_budget_reservations
                           SET used_usd = ?, released_usd = ?, reconciled_at = CURRENT_TIMESTAMP,
                               input_tokens = ?, output_tokens = ?
                           WHERE id = ? AND (reconciled_at IS NULL OR reconciled_at = '')""",
                        (used, new_released, input_tokens, output_tokens, reservation_id),
                    )
                    await db.commit()
            except sqlite3.Error as exc:
                logger.warning("Database error reconciling reservation %s: %s", reservation_id, exc)

        elif config.cost_mode == CostMode.SUBSCRIPTION_QUOTA:
            # Subscription quota: no monetary cost, just mark as reconciled and record tokens
            try:
                async with self.state._connect() as db:
                    await db.execute(
                        """UPDATE ai_budget_reservations
                           SET used_usd = 0, released_usd = 0, reconciled_at = CURRENT_TIMESTAMP,
                               input_tokens = ?, output_tokens = ?
                           WHERE id = ? AND (reconciled_at IS NULL OR reconciled_at = '')""",
                        (input_tokens, output_tokens, reservation_id),
                    )
                    await db.commit()
            except sqlite3.Error as exc:
                logger.warning("Database error reconciling reservation %s: %s", reservation_id, exc)

        else:
            # UNKNOWN_COST: should not have reservations, but mark as reconciled if somehow exists
            try:
                async with self.state._connect() as db:
                    await db.execute(
                        """UPDATE ai_budget_reservations
                           SET reconciled_at = CURRENT_TIMESTAMP,
                               input_tokens = ?, output_tokens = ?
                           WHERE id = ? AND (reconciled_at IS NULL OR reconciled_at = '')""",
                        (input_tokens, output_tokens, reservation_id),
                    )
                    await db.commit()
            except sqlite3.Error as exc:
                logger.warning("Database error reconciling reservation %s: %s", reservation_id, exc)

    # ── Budget status ────────────────────────────────────────────────────

    async def is_hard_stopped(self) -> bool:
        """True when any hard budget limit has been reached."""
        activation = await self.get_activation_state()
        if activation.state == STATE_EXHAUSTED:
            return True
        config = await self.get_budget_config()
        return await self._hard_budget_limit_reached(config)

    async def _hard_budget_limit_reached(self, config: BudgetConfig) -> bool:
        if not config.is_configured():
            return False
        if config.cost_mode == CostMode.API_METERED:
            if config.daily_budget_usd is not None and await self._spent_today() >= config.daily_budget_usd:
                return True
            if config.monthly_budget_usd is not None and await self._spent_this_month() >= config.monthly_budget_usd:
                return True
            if config.weekly_budget_usd is not None and await self._spent_this_week() >= config.weekly_budget_usd:
                return True
        elif config.cost_mode == CostMode.SUBSCRIPTION_QUOTA:
            if config.daily_request_limit is not None and await self._calls_today() >= config.daily_request_limit:
                return True
            if config.monthly_request_limit is not None and await self._calls_this_month() >= config.monthly_request_limit:
                return True
            if config.weekly_request_limit is not None and await self._calls_this_week() >= config.weekly_request_limit:
                return True
            if config.daily_token_limit is not None and await self._tokens_today() >= config.daily_token_limit:
                return True
            if config.monthly_token_limit is not None and await self._tokens_this_month() >= config.monthly_token_limit:
                return True
        return False

    async def get_remaining(self, *, job_id: str = "", company_id: str = "") -> dict:
        """Return remaining budget/quota across all dimensions."""
        config = await self.get_budget_config()
        result: dict[str, Any] = {
            "cost_mode": config.cost_mode.value,
            "daily_remaining_usd": None,
            "monthly_remaining_usd": None,
            "weekly_remaining_usd": None,
            "job_remaining_usd": None,
            "company_remaining_usd": None,
            "daily_requests_remaining": None,
            "monthly_requests_remaining": None,
            "weekly_requests_remaining": None,
            "daily_tokens_remaining": None,
            "monthly_tokens_remaining": None,
            "job_calls_remaining": None,
            "company_calls_remaining": None,
            "weekly_calls_remaining": None,
            "hard_stopped": await self.is_hard_stopped(),
            "activation_state": (await self.get_activation_state()).state,
        }
        if config.cost_mode == CostMode.API_METERED:
            if config.daily_budget_usd is not None:
                spent = await self._spent_today()
                result["daily_remaining_usd"] = max(0.0, config.daily_budget_usd - spent)
            if config.monthly_budget_usd is not None:
                spent = await self._spent_this_month()
                result["monthly_remaining_usd"] = max(0.0, config.monthly_budget_usd - spent)
            if config.weekly_budget_usd is not None:
                spent = await self._spent_this_week()
                result["weekly_remaining_usd"] = max(0.0, config.weekly_budget_usd - spent)
            if config.max_cost_per_job_usd is not None and job_id:
                spent = await self._spent_for_job(job_id)
                result["job_remaining_usd"] = max(0.0, config.max_cost_per_job_usd - spent)
            if config.max_cost_per_company_usd is not None and company_id:
                spent = await self._spent_for_company(company_id)
                result["company_remaining_usd"] = max(
                    0.0, config.max_cost_per_company_usd - spent
                )
        elif config.cost_mode == CostMode.SUBSCRIPTION_QUOTA:
            if config.daily_request_limit is not None:
                calls = await self._calls_today()
                result["daily_requests_remaining"] = max(0, config.daily_request_limit - calls)
            if config.monthly_request_limit is not None:
                calls = await self._calls_this_month()
                result["monthly_requests_remaining"] = max(0, config.monthly_request_limit - calls)
            if config.weekly_request_limit is not None:
                calls = await self._calls_this_week()
                result["weekly_requests_remaining"] = max(0, config.weekly_request_limit - calls)
            if config.daily_token_limit is not None:
                tokens = await self._tokens_today()
                result["daily_tokens_remaining"] = max(0, config.daily_token_limit - tokens)
            if config.monthly_token_limit is not None:
                tokens = await self._tokens_this_month()
                result["monthly_tokens_remaining"] = max(0, config.monthly_token_limit - tokens)
        # Shared call-count limits
        if config.max_calls_per_job is not None and job_id:
            calls = await self._calls_for_job(job_id)
            result["job_calls_remaining"] = max(0, config.max_calls_per_job - calls)
        if config.max_calls_per_company is not None and company_id:
            calls = await self._calls_for_company(company_id)
            result["company_calls_remaining"] = max(
                0, config.max_calls_per_company - calls
            )
        if config.max_calls_per_week is not None:
            calls = await self._calls_this_week()
            result["weekly_calls_remaining"] = max(0, config.max_calls_per_week - calls)
        return result

    # ── Internal helpers ─────────────────────────────────────────────────

    async def _spent_today(self) -> float:
        today = datetime.now(UTC).date().isoformat()
        async with self.state._connect() as db, db.execute(
            """SELECT COALESCE(SUM(
                       CASE WHEN COALESCE(reconciled_at, '') = ''
                            THEN MAX(0, reserved_usd - released_usd)
                            ELSE used_usd END
                   ), 0)
                   FROM ai_budget_reservations
                   WHERE date(created_at) = ?""",
            (today,),
        ) as cursor:
            row = await cursor.fetchone()
        return float(row[0] or 0)

    async def _spent_this_month(self) -> float:
        async with self.state._connect() as db, db.execute(
            """SELECT COALESCE(SUM(
                       CASE WHEN COALESCE(reconciled_at, '') = ''
                            THEN MAX(0, reserved_usd - released_usd)
                            ELSE used_usd END
                   ), 0)
                   FROM ai_budget_reservations
                   WHERE created_at >= datetime('now', 'start of month')"""
        ) as cursor:
            row = await cursor.fetchone()
        return float(row[0] or 0)

    async def _spent_for_job(self, job_id: str) -> float:
        async with self.state._connect() as db, db.execute(
            """SELECT COALESCE(SUM(
                       CASE WHEN COALESCE(reconciled_at, '') = ''
                            THEN MAX(0, reserved_usd - released_usd)
                            ELSE used_usd END
                   ), 0)
                   FROM ai_budget_reservations
                   WHERE job_id = ?""",
            (job_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return float(row[0] or 0)

    async def _spent_for_company(self, company_id: str) -> float:
        async with self.state._connect() as db, db.execute(
            """SELECT COALESCE(SUM(
                       CASE WHEN COALESCE(reconciled_at, '') = ''
                            THEN MAX(0, reserved_usd - released_usd)
                            ELSE used_usd END
                   ), 0)
                   FROM ai_budget_reservations
                   WHERE company_id = ?""",
            (company_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return float(row[0] or 0)

    async def _calls_for_job(self, job_id: str) -> int:
        async with self.state._connect() as db, db.execute(
            """SELECT COUNT(*) FROM ai_budget_reservations
                   WHERE job_id = ?""",
            (job_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    async def _calls_for_company(self, company_id: str) -> int:
        async with self.state._connect() as db, db.execute(
            """SELECT COUNT(*) FROM ai_budget_reservations
                   WHERE company_id = ?""",
            (company_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    # ── Weekly budget and call tracking ──────────────────────────────────

    async def _spent_this_week(self) -> float:
        """Used cost plus outstanding reservations in the current week."""
        today = datetime.now(UTC).date()
        monday = today - timedelta(days=today.weekday())
        async with self.state._connect() as db, db.execute(
            """SELECT COALESCE(SUM(
                       CASE WHEN COALESCE(reconciled_at, '') = ''
                            THEN MAX(0, reserved_usd - released_usd)
                            ELSE used_usd END
                   ), 0)
                   FROM ai_budget_reservations
                   WHERE date(created_at) >= ? AND date(created_at) <= ?""",
            (monday.isoformat(), today.isoformat()),
        ) as cursor:
            row = await cursor.fetchone()
        return float(row[0] or 0)

    async def _calls_this_week(self) -> int:
        """Total calls and outstanding reservations in the current week."""
        today = datetime.now(UTC).date()
        monday = today - timedelta(days=today.weekday())
        async with self.state._connect() as db, db.execute(
            """SELECT COUNT(*) FROM ai_budget_reservations
                   WHERE date(created_at) >= ? AND date(created_at) <= ?""",
            (monday.isoformat(), today.isoformat()),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    async def _tokens_for_job(self, job_id: str) -> int:
        """Total input + output tokens for a job."""
        async with self.state._connect() as db, db.execute(
            """SELECT COALESCE(SUM(input_tokens + output_tokens), 0)
                   FROM ai_budget_reservations
                   WHERE job_id = ?""",
            (job_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    # ── Subscription quota helpers ──────────────────────────────────────────

    async def _calls_today(self) -> int:
        """Total calls in the current day."""
        today = datetime.now(UTC).date().isoformat()
        async with self.state._connect() as db, db.execute(
            """SELECT COUNT(*) FROM ai_budget_reservations
                   WHERE date(created_at) = ?""",
            (today,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    async def _calls_this_month(self) -> int:
        """Total calls in the current month."""
        async with self.state._connect() as db, db.execute(
            """SELECT COUNT(*) FROM ai_budget_reservations
                   WHERE created_at >= datetime('now', 'start of month')"""
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    async def _tokens_today(self) -> int:
        """Total tokens (input + output) in the current day."""
        today = datetime.now(UTC).date().isoformat()
        async with self.state._connect() as db, db.execute(
            """SELECT COALESCE(SUM(input_tokens + output_tokens), 0)
                   FROM ai_budget_reservations
                   WHERE date(created_at) = ?""",
            (today,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    async def _tokens_this_month(self) -> int:
        """Total tokens (input + output) in the current month."""
        async with self.state._connect() as db, db.execute(
            """SELECT COALESCE(SUM(input_tokens + output_tokens), 0)
                   FROM ai_budget_reservations
                   WHERE created_at >= datetime('now', 'start of month')"""
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    # ── Concurrency and cooldown tracking ────────────────────────────────

    async def _concurrent_active(self) -> int:
        """Count reservations that have not been reconciled yet (active calls)."""
        async with self.state._connect() as db, db.execute(
            """SELECT COUNT(*) FROM ai_budget_reservations
                   WHERE COALESCE(reconciled_at, '') = ''""",
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0] or 0)

    async def _last_call_time(self, company_id: str) -> datetime | None:
        """Most recent call reservation time for a company."""
        async with self.state._connect() as db, db.execute(
            """SELECT MAX(created_at) FROM ai_budget_reservations
                   WHERE company_id = ?""",
            (company_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row and row[0]:
            return datetime.fromisoformat(row[0])
        return None

    # ── Rate-limit handling ──────────────────────────────────────────────

    async def record_rate_limit(self, lockout_seconds: int) -> None:
        """Record that a provider rate limit was hit, locking out paid calls
        for the given number of seconds."""
        locked_until = datetime.now(UTC) + timedelta(seconds=lockout_seconds)
        async with self.state._connect() as db:
            await db.execute(
                """INSERT INTO ai_cost_control_state (key, value_json, updated_at)
                   VALUES ('rate_limit', ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET
                     value_json = excluded.value_json,
                     updated_at = CURRENT_TIMESTAMP""",
                (json.dumps({"locked_until": locked_until.isoformat()}),),
            )
            await db.commit()

    async def is_rate_limited(self) -> bool:
        """True if a rate-limit lockout is currently active."""
        try:
            async with self.state._connect() as db, db.execute(
                "SELECT value_json FROM ai_cost_control_state WHERE key = 'rate_limit'",
            ) as cursor:
                row = await cursor.fetchone()
        except sqlite3.Error:
            return False
        if not row:
            return False
        try:
            data = json.loads(row[0] or "{}")
        except (ValueError, TypeError):
            return False
        locked_until_str = data.get("locked_until")
        if not locked_until_str:
            return False
        try:
            locked_until = datetime.fromisoformat(locked_until_str)
        except (ValueError, TypeError):
            return False
        return datetime.now(UTC) < locked_until



# ── Module-level helpers ───────────────────────────────────────────────


def _opt_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _opt_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()
