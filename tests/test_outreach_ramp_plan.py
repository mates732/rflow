"""Volume plan validation never activates sending."""

import pytest

from sellbird.personalized import OutreachRampPlan, read_ramp_plan
from tests.test_personalized import config  # noqa: F401


def test_ramp_is_success_day_indexed_and_plateaus_at_thirty():
    plan = OutreachRampPlan()
    assert [plan.initial_limit(day) for day in range(8)] == [5, 10, 15, 20, 25, 30, 30, 30]
    assert plan.initial_limit(1000) == 30
    assert plan.followup_daily_limit == 30
    assert plan.reply_daily_limit is None
    assert not plan.enabled
    assert plan.success_requires_target_and_no_errors


@pytest.mark.parametrize("limits", [[], [5, 31], [10, 5], [5, 5], [0, 5], [-5, 5]])
def test_invalid_or_unbounded_initial_ramp_is_rejected(limits):
    with pytest.raises(ValueError):
        OutreachRampPlan(initial_daily_limits=limits)


def test_negative_success_count_is_rejected():
    with pytest.raises(ValueError):
        OutreachRampPlan().initial_limit(-1)


def test_private_plan_load_does_not_change_shared_cap(config, tmp_path):
    before = config.model_dump()
    path = tmp_path / "rules.md"
    path.write_text("---\nsignature: Example\noutreach_ramp_plan:\n"
                    "  initial_daily_limits: [5, 10, 15, 20, 25, 30]\n"
                    "  followup_daily_limit: 30\n  reply_daily_limit: null\n"
                    "  enabled: false\n---\nPrivate rules")
    plan = read_ramp_plan(config, str(path))
    assert plan.initial_limit(0) == 5 and not plan.enabled
    assert config.model_dump() == before
