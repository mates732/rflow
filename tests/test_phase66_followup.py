"""Tests for follow-up engine and Czech holiday handling."""

import pytest
from datetime import datetime, timezone, timedelta, date

from rflow.followup_engine import (
    calculate_followup_due,
    is_working_day,
    czech_holidays,
    to_prague,
    from_prague,
    should_cancel_followup,
    generate_followup_subject,
    _easter_sunday,
)


def test_easter_sunday():
    assert _easter_sunday(2026) == date(2026, 4, 5)
    assert _easter_sunday(2025) == date(2025, 4, 20)


def test_czech_holidays_2026():
    holidays = czech_holidays(2026)
    assert date(2026, 1, 1) in holidays
    assert date(2026, 12, 24) in holidays
    assert date(2026, 12, 25) in holidays
    assert date(2026, 12, 26) in holidays
    # Good Friday 2026 = April 3
    assert date(2026, 4, 3) in holidays
    # Easter Monday 2026 = April 6
    assert date(2026, 4, 6) in holidays


def test_is_working_day_weekend():
    # Saturday
    assert not is_working_day(date(2026, 1, 3))
    # Sunday
    assert not is_working_day(date(2026, 1, 4))


def test_is_working_day_holiday():
    assert not is_working_day(date(2026, 1, 1))  # New Year's
    assert not is_working_day(date(2026, 12, 25))  # Christmas


def test_is_working_day_normal():
    assert is_working_day(date(2026, 1, 5))  # Monday
    assert is_working_day(date(2026, 1, 6))  # Tuesday


def test_calculate_followup_due_4_working_days():
    # Sent Monday Jan 5, 2026 at 10:00 UTC
    sent = datetime(2026, 1, 5, 10, 0, 0, tzinfo=timezone.utc)
    due = calculate_followup_due(sent, 4)
    # 4 working days: Tue 6, Wed 7, Thu 8, Fri 9
    prague_due = to_prague(due)
    assert prague_due.date() == date(2026, 1, 9)


def test_calculate_followup_due_weekend_skip():
    # Sent Thursday Jan 8, 2026
    sent = datetime(2026, 1, 8, 10, 0, 0, tzinfo=timezone.utc)
    due = calculate_followup_due(sent, 4)
    # Fri 9, Mon 12, Tue 13, Wed 14
    prague_due = to_prague(due)
    assert prague_due.date() == date(2026, 1, 14)


def test_calculate_followup_due_holiday_skip():
    # Sent before Easter 2026 (Good Friday April 3, Easter Monday April 6)
    sent = datetime(2026, 4, 1, 10, 0, 0, tzinfo=timezone.utc)
    due = calculate_followup_due(sent, 2)
    prague_due = to_prague(due)
    # Thu Apr 2, (Fri Apr 3 holiday), (Sat 4, Sun 5 weekend), (Mon Apr 6 holiday), Tue Apr 7
    assert prague_due.date() == date(2026, 4, 7)


def test_should_cancel_followup():
    assert should_cancel_followup("replied")
    assert should_cancel_followup("unsubscribed")
    assert should_cancel_followup("bounced")
    assert should_cancel_followup("suppressed")
    assert not should_cancel_followup("sent")
    assert not should_cancel_followup("pending")


def test_generate_followup_subject():
    assert generate_followup_subject("Hello") == "Re: Hello"
    assert generate_followup_subject("Re: Hello") == "Re: Hello"


def test_prague_timezone_conversion():
    utc = datetime(2026, 1, 5, 10, 0, 0, tzinfo=timezone.utc)
    prague = to_prague(utc)
    # Prague is UTC+1 in January
    assert prague.hour == 11
    back = from_prague(prague)
    assert back == utc


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
