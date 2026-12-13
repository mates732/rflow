"""Follow-up engine for outreach lifecycle.

Implements:
- 4 working days after initial email (Europe/Prague timezone)
- Weekend exclusion
- Czech public holiday calendar (central: rflow/czech_calendar.py)
- Persistent scheduling (survives restarts)
- Claude-based generation with Phase 6.3 style
- In-Reply-To and References headers
- Maximum one automated follow-up by default
- Cancellation on reply, unsubscribe, bounce, suppression
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from rflow.czech_calendar import (
    HolidayCalendarUnavailable,
    add_business_days,
    calculate_eligibility,
    czech_public_holidays,
    easter_sunday,
    is_business_day,
)

PRAGUE_TZ = ZoneInfo("Europe/Prague")


def to_prague(dt: datetime) -> datetime:
    """Convert UTC datetime to Prague local time (ZoneInfo, DST-correct)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(PRAGUE_TZ)


def from_prague(dt: datetime) -> datetime:
    """Convert Prague local datetime to UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PRAGUE_TZ)
    return dt.astimezone(timezone.utc)


# Czech public holidays (fixed dates + movable Easter-based), via the
# central calendar in rflow/czech_calendar.py.
CZECH_HOLIDAYS = {
    (1, 1): "New Year's Day",
    (5, 1): "Labour Day",
    (5, 8): "Victory Day",
    (7, 5): "Saints Cyril and Methodius Day",
    (7, 6): "Jan Hus Day",
    (9, 28): "Czech Statehood Day",
    (10, 28): "Independence Day",
    (11, 17): "Struggle for Freedom and Democracy Day",
    (12, 24): "Christmas Eve",
    (12, 25): "Christmas Day",
    (12, 26): "St. Stephen's Day",
}


def _easter_sunday(year: int) -> date:
    """Calculate Easter Sunday using the Anonymous Gregorian algorithm."""
    return easter_sunday(year)


def czech_holidays(year: int) -> set[date]:
    """Return set of Czech public holidays for a given year."""
    return set(czech_public_holidays(year))


def is_working_day(d: date) -> bool:
    """Check if a date is a working day (not weekend, not holiday)."""
    return is_business_day(d)


def calculate_followup_due(sent_at: datetime, working_days: int = 4) -> datetime:
    """Calculate follow-up due date: N working days after sent_at.

    Uses Europe/Prague timezone. Excludes weekends and Czech holidays.
    The due moment keeps the send's Prague time-of-day on the Nth
    business day after the send date.
    """
    if sent_at.tzinfo is None:
        sent_at = sent_at.replace(tzinfo=timezone.utc)
    prague_dt = sent_at.astimezone(PRAGUE_TZ)
    eligible_date = add_business_days(prague_dt.date(), working_days)
    result_prague = datetime(
        eligible_date.year, eligible_date.month, eligible_date.day,
        prague_dt.hour, prague_dt.minute, prague_dt.second,
        tzinfo=PRAGUE_TZ,
    )
    return result_prague.astimezone(timezone.utc)


def generate_followup_subject(original_subject: str) -> str:
    """Generate follow-up subject line (Re: original)."""
    if original_subject.lower().startswith("re:"):
        return original_subject
    return f"Re: {original_subject}"


def should_cancel_followup(status: str) -> bool:
    """Check if follow-up should be cancelled based on contact status."""
    cancel_statuses = {"replied", "unsubscribed", "bounced", "suppressed", "opted_out"}
    return status.lower() in cancel_statuses
