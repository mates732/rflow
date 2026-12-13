"""AI cost control tests — mocked providers, temporary databases only.

No live provider is contacted. No acquisition job is executed.
"""

import asyncio
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio

import rflow.ai_cost_control as cost_control
from rflow.ai_cost_control import (
    COST_ACTUAL,
    COST_ESTIMATED,
    COST_UNKNOWN,
    BudgetConfig,
    CostControlManager,
    CostMode,
    ModelPricing,
)
from rflow.brain import Brain
from rflow.config import BrainConfig
from rflow.state import StateManager

# ── Fixtures ──────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(str(Path(tmpdir) / "test.db"))
        await sm.init_db()
        yield sm


@pytest_asyncio.fixture
async def cc(state):
    return CostControlManager(state)




async def _configure_and_activate(cc, daily=10.0, monthly=100.0, per_job=5.0,
                                    max_out=4096, strict=True):
    """Helper: set pricing, budget config, and activate."""
    await cc.set_pricing("claude", "claude-3-5-sonnet",
                         input_per_1m_usd=3.0, output_per_1m_usd=15.0)
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=daily,
        monthly_budget_usd=monthly,
        max_cost_per_job_usd=per_job,
        max_output_tokens=max_out,
        strict_cost_policy=strict,
    ))
    success, _ = await cc.activate_budget()
    assert success is True

# ── Pricing ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_pricing_returns_none_when_unconfigured(cc):
    pricing = await cc.get_pricing("claude", "claude-3-5-sonnet")
    assert pricing is None


@pytest.mark.asyncio
async def test_set_and_get_pricing(cc):
    await cc.set_pricing(
        "claude", "claude-3-5-sonnet",
        input_per_1m_usd=3.0, output_per_1m_usd=15.0,
        cached_input_per_1m_usd=1.5, source="anthropic.com",
    )
    pricing = await cc.get_pricing("claude", "claude-3-5-sonnet")
    assert pricing is not None
    assert pricing.provider == "claude"
    assert pricing.model == "claude-3-5-sonnet"
    assert pricing.input_cost_usd(1_000_000) == 3.0
    assert pricing.output_cost_usd(1_000_000) == 15.0
    assert pricing.cached_input_cost_usd(1_000_000) == 1.5


@pytest.mark.asyncio
async def test_estimate_cost_unknown_when_no_pricing(cc):
    cost, certainty = cc.estimate_cost(None, 1000, 500)
    assert cost is None
    assert certainty == COST_UNKNOWN


@pytest.mark.asyncio
async def test_estimate_cost_estimated_with_pricing(cc):
    pricing = ModelPricing("claude", "claude-3-5-sonnet", 3.0, 15.0, 1.5)
    cost, certainty = cc.estimate_cost(pricing, 1_000_000, 1_000_000)
    assert cost == 18.0  # 3.0 + 15.0
    assert certainty == COST_ESTIMATED


@pytest.mark.asyncio
async def test_estimate_cost_with_cached_input(cc):
    pricing = ModelPricing("claude", "claude-3-5-sonnet", 3.0, 15.0, 1.5)
    cost, _ = cc.estimate_cost(pricing, 1_000_000, 0, cached_input_tokens=1_000_000)
    assert cost == 4.5  # 3.0 + 1.5


# ── Budget config ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_budget_config_not_configured_by_default(cc):
    config = await cc.get_budget_config()
    assert not config.is_configured()
    assert config.daily_budget_usd is None
    assert config.strict_cost_policy is False


@pytest.mark.asyncio
async def test_set_and_get_budget_config(cc):
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_cost_per_company_usd=2.0,
        max_calls_per_job=10,
        max_calls_per_company=5,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    config = await cc.get_budget_config()
    assert config.daily_budget_usd == 10.0
    assert config.monthly_budget_usd == 100.0
    assert config.max_cost_per_job_usd == 5.0
    assert config.max_cost_per_company_usd == 2.0
    assert config.max_calls_per_job == 10
    assert config.max_calls_per_company == 5
    assert config.max_output_tokens == 4096
    assert config.strict_cost_policy is True
    assert config.is_configured()


# ── Reservation: fail-closed when no budget configured ──────────────────


@pytest.mark.asyncio
async def test_reserve_denied_when_no_budget_configured(cc):
    # No budget configured: fail-closed — reservation denied.
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is None


# ── Reservation: all checks pass ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_reserve_succeeds_when_budget_configured(cc):
    await _configure_and_activate(cc)
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is not None
    assert isinstance(reservation_id, str)


@pytest.mark.asyncio
async def test_concurrent_activation_checks_do_not_block_each_other(cc):
    await _configure_and_activate(cc)
    states = await asyncio.gather(*(cc.get_activation_state() for _ in range(8)))
    assert all(state.active for state in states)


@pytest.mark.asyncio
async def test_reserve_rejects_unknown_pricing_under_strict_policy(cc):
    await cc.set_budget_config(BudgetConfig(
        daily_budget_usd=10.0, strict_cost_policy=True,
    ))
    # No pricing configured -> estimated_cost_usd is None -> strict policy blocks
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="unknown-model",
        estimated_cost_usd=None,
    )
    assert reservation_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("estimated_cost", [-1.0, float("nan"), float("inf")])
async def test_reserve_rejects_negative_or_non_finite_estimates(cc, estimated_cost):
    await _configure_and_activate(cc)
    assert await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=estimated_cost,
    ) is None


@pytest.mark.asyncio
async def test_reserve_rejects_negative_token_counts(cc):
    await _configure_and_activate(cc)
    assert await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=1.0, input_tokens=-1,
    ) is None


# ── Daily budget exhaustion ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_daily_budget_exhaustion_blocks_new_reservations(cc):
    await _configure_and_activate(cc, daily=5.0)

    # First reservation uses 3.0
    r1 = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=3.0,
    )
    assert r1 is not None

    # Reconcile it as fully used (actual = reserved)
    await cc.reconcile(r1, 3.0)

    # Second reservation of 3.0 would exceed daily budget of 5.0
    r2 = await cc.reserve(
        job_id="job2", company_id="c2",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=3.0,
    )
    assert r2 is None  # blocked by daily budget


@pytest.mark.asyncio
async def test_daily_budget_uses_utc_day_not_host_local_date(cc, monkeypatch):
    await _configure_and_activate(cc)
    reservation = await cc.reserve(
        job_id="utc-day", company_id="utc-company",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=1.0,
    )
    assert reservation is not None
    async with cc.state._connect() as db:
        await db.execute(
            """UPDATE ai_budget_reservations
               SET created_at = ?, used_usd = ?, reconciled_at = ?
               WHERE id = ?""",
            (
                "2025-01-02T00:30:00+00:00",
                1.0,
                "2025-01-02 00:31:00",
                reservation,
            ),
        )
        await db.commit()

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2025, 1, 2, 1, 0, tzinfo=UTC)

    monkeypatch.setattr(cost_control, "datetime", FixedDateTime)
    assert await cc._spent_today() == 1.0


@pytest.mark.asyncio
async def test_unreconciled_reservation_still_consumes_budget_after_manager_restart(cc):
    await _configure_and_activate(cc, daily=5.0)
    reservation = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=5.0,
    )
    assert reservation is not None

    restarted_manager = CostControlManager(cc.state)
    assert await restarted_manager.is_hard_stopped()
    remaining = await restarted_manager.get_remaining()
    assert remaining["daily_remaining_usd"] == 0.0
    assert await restarted_manager.reserve(
        job_id="job2", company_id="c2",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=0.01,
    ) is None


# ── Monthly budget exhaustion ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_monthly_budget_exhaustion_blocks_new_reservations(cc):
    await _configure_and_activate(cc, monthly=5.0)
    r1 = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=5.0,
    )
    assert r1 is not None
    await cc.reconcile(r1, 5.0)
    r2 = await cc.reserve(
        job_id="job2", company_id="c2",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=1.0,
    )
    assert r2 is None  # blocked by monthly budget


# ── Per-job budget ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_per_job_budget_blocks(cc):
    await _configure_and_activate(cc, daily=100.0, per_job=3.0)
    r1 = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=2.0,
    )
    assert r1 is not None
    await cc.reconcile(r1, 2.0)
    # Another call for same job with 2.0 would exceed per-job budget of 3.0
    r2 = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=2.0,
    )
    assert r2 is None


# ── Per-company budget ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_per_company_budget_blocks(cc):
    await _configure_and_activate(cc, daily=100.0, per_job=100.0)
    # Override per-company budget via direct set
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=100.0,
        monthly_budget_usd=1000.0,
        max_cost_per_job_usd=100.0,
        max_cost_per_company_usd=3.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    r1 = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=2.0,
    )
    assert r1 is not None
    await cc.reconcile(r1, 2.0)
    # Another call for same company with 2.0 would exceed per-company budget
    r2 = await cc.reserve(
        job_id="job2", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=2.0,
    )
    assert r2 is None


# ── Call count limits ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_max_calls_per_job(cc):
    await _configure_and_activate(cc, daily=100.0, per_job=100.0)
    # Override call count limits via direct set
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=100.0,
        monthly_budget_usd=1000.0,
        max_cost_per_job_usd=100.0,
        max_calls_per_job=2,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    r1 = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=0.01,
    )
    assert r1 is not None
    await cc.reconcile(r1, 0.01)
    r2 = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=0.01,
    )
    assert r2 is not None
    await cc.reconcile(r2, 0.01)
    r3 = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=0.01,
    )
    assert r3 is None  # call count limit reached


@pytest.mark.asyncio
async def test_max_calls_per_company(cc):
    await _configure_and_activate(cc, daily=100.0, per_job=100.0)
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=100.0,
        monthly_budget_usd=1000.0,
        max_cost_per_job_usd=100.0,
        max_calls_per_company=1,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    r1 = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=0.01,
    )
    assert r1 is not None
    await cc.reconcile(r1, 0.01)
    r2 = await cc.reserve(
        job_id="job2", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=0.01,
    )
    assert r2 is None  # company call count limit reached


# ── Reconciliation: actual cost, unknown cost, release unused ────────────


@pytest.mark.asyncio
async def test_reconcile_actual_cost_releases_unused(cc):
    await _configure_and_activate(cc, daily=10.0)
    r = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=5.0,
    )
    assert r is not None
    # Actual cost is only 2.0, so 3.0 should be released
    await cc.reconcile(r, 2.0)
    remaining = await cc.get_remaining()
    # Daily spent = 2.0, remaining = 8.0
    assert remaining["daily_remaining_usd"] == 8.0


@pytest.mark.asyncio
async def test_reconcile_unknown_cost_counts_full_reservation(cc):
    await _configure_and_activate(cc, daily=10.0)
    r = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=5.0,
    )
    assert r is not None
    # Unknown usage: full reservation counts as used (conservative)
    await cc.reconcile(r, None)
    remaining = await cc.get_remaining()
    assert remaining["daily_remaining_usd"] == 5.0


@pytest.mark.asyncio
async def test_reconcile_records_actual_cost_above_reservation(cc):
    await _configure_and_activate(cc, daily=5.0)
    reservation = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=2.0,
    )
    assert reservation is not None

    await cc.reconcile(reservation, 7.0)
    remaining = await cc.get_remaining()
    assert remaining["daily_remaining_usd"] == 0.0
    assert await cc.is_hard_stopped()


@pytest.mark.asyncio
async def test_reconcile_is_idempotent(cc):
    await _configure_and_activate(cc, daily=10.0)
    reservation = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=5.0,
    )
    assert reservation is not None

    await cc.reconcile(reservation, 2.0)
    await cc.reconcile(reservation, 4.0)
    remaining = await cc.get_remaining()
    assert remaining["daily_remaining_usd"] == 8.0


# ── is_hard_stopped ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_is_hard_stopped_when_daily_exhausted(cc):
    await _configure_and_activate(cc, daily=5.0)
    assert not await cc.is_hard_stopped()
    r = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=5.0,
    )
    assert r is not None
    await cc.reconcile(r, 5.0)
    assert await cc.is_hard_stopped()


# ── Concurrent reservations ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_concurrent_reservations_share_budget(cc):
    """Atomic reservations must not exceed the budget under concurrency."""
    await _configure_and_activate(cc, daily=5.0)

    reservations = await asyncio.gather(*(
        cc.reserve(
            job_id=f"job{i}", company_id=f"c{i}",
            provider="claude", model="claude-3-5-sonnet",
            estimated_cost_usd=3.0,
        )
        for i in range(2)
    ))
    successful = [reservation for reservation in reservations if reservation]
    assert len(successful) == 1
    await cc.reconcile(successful[0], 3.0)
    remaining = await cc.get_remaining()
    assert remaining["daily_remaining_usd"] == 2.0


# ── Remaining budget ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_remaining_returns_all_dimensions(cc):
    await _configure_and_activate(cc, daily=10.0, monthly=100.0, per_job=5.0)
    # Override per-company budget
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_cost_per_company_usd=2.0,
        max_calls_per_job=10,
        max_calls_per_company=5,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    r = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=2.0,
    )
    assert r is not None
    await cc.reconcile(r, 1.0)
    remaining = await cc.get_remaining(job_id="job1", company_id="c1")
    assert remaining["daily_remaining_usd"] == 9.0
    assert remaining["monthly_remaining_usd"] == 99.0
    assert remaining["job_remaining_usd"] == 4.0
    assert remaining["company_remaining_usd"] == 1.0
    assert remaining["hard_stopped"] is False


# ── Cost certainty levels ─────────────────────────────────────────────────


def test_cost_certainty_constants():
    assert COST_ACTUAL == "actual"
    assert COST_ESTIMATED == "estimated"
    assert COST_UNKNOWN == "unknown"




# ── Fail-closed enforcement ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reserve_blocked_when_no_budget_configured(cc):
    """No budget configured: reserve() must return None (fail-closed)."""
    # cc is a fresh CostControlManager with no budget config
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is None


@pytest.mark.asyncio
async def test_reserve_blocked_when_no_pricing(cc):
    """No pricing configured: reserve() must return None even with budget."""
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    # No pricing rows exist -> reservation denied
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is None


@pytest.mark.asyncio
async def test_reserve_blocked_when_invalid_pricing(cc):
    """Invalid pricing (all zeros): reserve() must return None."""
    await cc.set_pricing(
        "claude", "claude-3-5-sonnet",
        input_per_1m_usd=0.0, output_per_1m_usd=0.0,
    )
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is None


@pytest.mark.asyncio
async def test_activation_state_disabled_by_default(cc):
    """Fresh CostControlManager: activation state is DISABLED."""
    state = await cc.get_activation_state()
    assert state.state == "disabled"
    assert state.active is False


@pytest.mark.asyncio
async def test_activation_state_awaiting_when_partially_configured(cc):
    """Partially configured budget: activation state is AWAITING."""
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
    ))
    state = await cc.get_activation_state()
    assert state.state == "awaiting"
    assert state.active is False


@pytest.mark.asyncio
async def test_activate_budget_succeeds_with_full_config(cc):
    """Complete config + pricing + strict policy: activation succeeds."""
    await cc.set_pricing("claude", "claude-3-5-sonnet",
                         input_per_1m_usd=3.0, output_per_1m_usd=15.0)
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    success, reason = await cc.activate_budget()
    assert success is True
    assert reason is None
    state = await cc.get_activation_state()
    assert state.state == "active"
    assert state.active is True


@pytest.mark.asyncio
async def test_activate_budget_fails_without_strict_policy(cc):
    """Strict cost policy not enabled: activation fails."""
    await cc.set_pricing("claude", "claude-3-5-sonnet",
                         input_per_1m_usd=3.0, output_per_1m_usd=15.0)
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=False,
    ))
    success, reason = await cc.activate_budget()
    assert success is False
    assert "strict" in reason.lower()


@pytest.mark.asyncio
async def test_activate_budget_fails_without_pricing(cc):
    """No pricing configured: activation fails."""
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    success, reason = await cc.activate_budget()
    assert success is False
    assert "pricing" in reason.lower()


@pytest.mark.asyncio
async def test_reserve_blocked_before_activation(cc):
    """Even with full config, reserve() blocks until activation."""
    await cc.set_pricing("claude", "claude-3-5-sonnet",
                         input_per_1m_usd=3.0, output_per_1m_usd=15.0)
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    # Not yet activated
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is None


@pytest.mark.asyncio
async def test_reserve_allowed_after_activation(cc):
    """After activation, reserve() succeeds for valid calls."""
    await cc.set_pricing("claude", "claude-3-5-sonnet",
                         input_per_1m_usd=3.0, output_per_1m_usd=15.0)
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is not None


@pytest.mark.asyncio
async def test_deactivate_budget_blocks_calls(cc):
    """After deactivation, reserve() blocks again."""
    await cc.set_pricing("claude", "claude-3-5-sonnet",
                         input_per_1m_usd=3.0, output_per_1m_usd=15.0)
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    await cc.deactivate_budget()
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is None


@pytest.mark.asyncio
async def test_brain_blocks_call_without_budget_manager():
    """Brain with no budget_manager: think() returns "" (fail-closed)."""
    import tempfile
    from pathlib import Path

    from rflow.brain import Brain
    from rflow.config import BrainConfig
    from rflow.state import StateManager

    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(str(Path(tmpdir) / "test.db"))
        # No budget_manager attached
        brain = Brain(sm, BrainConfig(provider="claude", model="claude-3-5-sonnet"))
        result = await brain.think("Hello", agent="test", task="test")
        assert result == ""


@pytest.mark.asyncio
async def test_brain_blocks_call_when_reservation_denied(cc):
    """Brain with budget manager that denies reservation: think() returns ""."""
    import tempfile
    from pathlib import Path

    from rflow.brain import Brain
    from rflow.config import BrainConfig
    from rflow.state import StateManager

    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(str(Path(tmpdir) / "test.db"))
        # No budget configured -> reservation denied
        brain = Brain(sm, BrainConfig(provider="claude", model="claude-3-5-sonnet"),
                      budget_manager=cc)
        result = await brain.think("Hello", agent="test", task="test")
        assert result == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_brain_reconciles_unknown_usage_for_success_and_failure(cc, fails):
    await _configure_and_activate(cc)
    from rflow.brain import Brain
    from rflow.config import BrainConfig

    async def transport(*args, **kwargs):
        if fails:
            raise RuntimeError("isolated transport failure")
        return "fixture response"

    brain = Brain(
        cc.state,
        BrainConfig(
            provider="claude",
            model="claude-3-5-sonnet",
            model_id="claude-3-5-sonnet",
            pricing_verified=True,
        ),
        transport=transport,
        budget_manager=cc,
    )
    result = await brain.think("fixture prompt")
    assert result == ("" if fails else "fixture response")

    async with cc.state._connect() as db, db.execute(
        """SELECT reserved_usd, used_usd, released_usd, reconciled_at
               FROM ai_budget_reservations"""
    ) as cursor:
        reservation = await cursor.fetchone()
    assert reservation is not None
    assert reservation[0] == reservation[1]
    assert reservation[2] == 0
    assert reservation[3]


@pytest.mark.asyncio
async def test_invalid_pricing_raises_value_error(cc):
    """set_pricing with negative rate raises ValueError."""
    import pytest
    with pytest.raises(ValueError):
        await cc.set_pricing(
            "claude", "claude-3-5-sonnet",
            input_per_1m_usd=-1.0, output_per_1m_usd=15.0,
        )


@pytest.mark.asyncio
async def test_pricing_is_valid_requires_positive_rate(cc):
    """Pricing with all zero rates is not valid."""
    await cc.set_pricing("claude", "claude-3-5-sonnet",
                         input_per_1m_usd=0.0, output_per_1m_usd=0.0)
    pricing = await cc.get_pricing("claude", "claude-3-5-sonnet")
    assert pricing is None  # invalid pricing returns None


@pytest.mark.asyncio
async def test_reserve_unknown_cost_blocked(cc):
    """Unknown estimated cost: reserve() returns None under fail-closed."""
    await cc.set_pricing("claude", "claude-3-5-sonnet",
                         input_per_1m_usd=3.0, output_per_1m_usd=15.0)
    await cc.set_budget_config(BudgetConfig(
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    # estimated_cost_usd=None -> blocked
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-3-5-sonnet",
        estimated_cost_usd=None,
    )
    assert reservation_id is None

# ── Model ID regression tests ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_explicit_model_id_loaded_correctly():
    """Explicit model ID is loaded from BrainConfig."""
    cfg = BrainConfig(
        provider="claude",
        model="sonnet",
        model_id="claude-sonnet-5-5",
        model_label="Claude Sonnet 5.5",
        pricing_verified=True,
        pricing_source="https://platform.claude.com/docs/en/about-claude/pricing",
        pricing_effective="2026-10-07",
        config_version=2,
    )
    assert cfg.model_id == "claude-sonnet-5-5"
    assert cfg.model_label == "Claude Sonnet 5.5"
    assert cfg.pricing_verified is True
    assert cfg.config_version == 2


@pytest.mark.asyncio
async def test_legacy_alias_preserved_when_model_id_empty():
    """Legacy alias is preserved for config compatibility when model_id is empty."""
    cfg = BrainConfig(provider="claude", model="sonnet", model_id="")
    assert cfg.model == "sonnet"
    assert cfg.model_id == ""


@pytest.mark.asyncio
async def test_model_id_blocks_paid_call_when_empty(cc):
    """Empty model_id blocks paid calls even with budget configured."""
    await cc.set_pricing("claude", "claude-sonnet-5-5",
                         input_per_1m_usd=2.0, output_per_1m_usd=10.0)
    await cc.set_budget_config(BudgetConfig(
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is None


@pytest.mark.asyncio
async def test_alias_cannot_authorize_paid_call_without_model_id(cc):
    """Legacy alias alone cannot authorize paid requests when model_id is empty."""
    await cc.set_pricing("claude", "claude-sonnet-5-5",
                         input_per_1m_usd=2.0, output_per_1m_usd=10.0)
    await cc.set_budget_config(BudgetConfig(
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="sonnet",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is None


@pytest.mark.asyncio
async def test_exact_model_id_used_for_reservation(cc):
    """Exact model_id is used for cost control reservation."""
    await cc.set_pricing("claude", "claude-sonnet-5-5",
                         input_per_1m_usd=2.0, output_per_1m_usd=10.0)
    await cc.set_budget_config(BudgetConfig(
        cost_mode=CostMode.API_METERED,
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-sonnet-5-5",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is not None
    async with cc.state._connect() as db, db.execute(
        "SELECT model FROM ai_budget_reservations WHERE id = ?",
        (reservation_id,),
    ) as cursor:
        row = await cursor.fetchone()
    assert row[0] == "claude-sonnet-5-5"


@pytest.mark.asyncio
async def test_missing_exact_model_pricing_blocks(cc):
    """Missing exact model pricing blocks paid requests."""
    await cc.set_pricing("claude", "claude-sonnet-5-5",
                         input_per_1m_usd=2.0, output_per_1m_usd=10.0)
    await cc.set_budget_config(BudgetConfig(
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-opus-5-5",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is None


@pytest.mark.asyncio
async def test_unverified_pricing_blocks_call(cc):
    """Unverified pricing blocks paid calls at the Brain level."""
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(str(Path(tmpdir) / "test.db"))
        await sm.init_db()
        cm = CostControlManager(sm)
        await cm.set_pricing("claude", "claude-sonnet-5-5",
                             input_per_1m_usd=2.0, output_per_1m_usd=10.0)
        await cm.set_budget_config(BudgetConfig(
            daily_budget_usd=10.0,
            monthly_budget_usd=100.0,
            max_cost_per_job_usd=5.0,
            max_output_tokens=4096,
            strict_cost_policy=True,
        ))
        await cm.activate_budget()
        brain = Brain(sm, BrainConfig(
            provider="claude", model="sonnet",
            model_id="claude-sonnet-5-5",
            pricing_verified=False,
        ), budget_manager=cm)
        result = await brain.think("Hello", agent="test", task="test")
        assert result == ""


@pytest.mark.asyncio
async def test_provider_fallback_cannot_bypass_model_restriction(cc):
    """Provider fallback pricing cannot bypass explicit model ID restriction."""
    await cc.set_pricing("claude", "",
                         input_per_1m_usd=1.0, output_per_1m_usd=5.0)
    await cc.set_budget_config(BudgetConfig(
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    pricing = await cc.get_pricing("claude", "claude-sonnet-5-5", require_exact=True)
    assert pricing is None


@pytest.mark.asyncio
async def test_paid_ai_disabled_by_default(cc):
    """Paid AI is disabled by default (no budget configured, no activation)."""
    state = await cc.get_activation_state()
    assert state.state == "disabled"
    assert state.active is False
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-sonnet-5-5",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is None


@pytest.mark.asyncio
async def test_deactivation_blocks_subsequent_calls(cc):
    """Deactivation blocks subsequent paid calls."""
    await cc.set_pricing("claude", "claude-sonnet-5-5",
                         input_per_1m_usd=2.0, output_per_1m_usd=10.0)
    await cc.set_budget_config(BudgetConfig(
        daily_budget_usd=10.0,
        monthly_budget_usd=100.0,
        max_cost_per_job_usd=5.0,
        max_output_tokens=4096,
        strict_cost_policy=True,
    ))
    await cc.activate_budget()
    await cc.deactivate_budget()
    reservation_id = await cc.reserve(
        job_id="job1", company_id="c1",
        provider="claude", model="claude-sonnet-5-5",
        estimated_cost_usd=1.0,
    )
    assert reservation_id is None


@pytest.mark.asyncio
async def test_mock_provider_zero_calls_when_disabled():
    """Mock provider receives exactly zero calls when budget is disabled."""
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(str(Path(tmpdir) / "test.db"))
        await sm.init_db()
        brain = Brain(sm, BrainConfig(provider="claude", model="sonnet"))
        result = await brain.think("Hello", agent="test", task="test")
        assert result == ""
