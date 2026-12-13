"""Central Czech business-day calendar (Europe/Prague).

Single source of truth for Czech public holidays and business-day
arithmetic used by follow-up scheduling. Holidays follow Act No. 245/2000
Coll.: fixed statutory dates plus Easter-based Good Friday and Easter
Monday (computed, never hard-coded per year).

Verified range: 2000–2100. Outside that range the calendar raises
``HolidayCalendarUnavailable`` so callers must defer scheduling instead of
assuming an ordinary business day (fail-safe).

Business-day rule for follow-ups: the first business day *after* the
initial send's Prague calendar date is business day 1; the follow-up
becomes eligible on business day 4 (subject to the sending window).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

PRAGUE_TZ = ZoneInfo("Europe/Prague")
TIMEZONE_NAME = "Europe/Prague"

VERIFIED_YEAR_MIN = 2000
VERIFIED_YEAR_MAX = 2100

_FIXED_HOLIDAYS: dict[tuple[int, int], str] = {
    (1, 1): "Nový rok (New Year's Day)",
    (5, 1): "Svátek práce (Labour Day)",
    (5, 8): "Den vítězství (Victory Day)",
    (7, 5): "Den věrozvěstů Cyrila a Metoděje (Saints Cyril and Methodius Day)",
    (7, 6): "Den upálení mistra Jana Husa (Jan Hus Day)",
    (9, 28): "Den české státnosti (Czech Statehood Day)",
    (10, 28): "Den vzniku samostatného československého státu",
    (11, 17): "Den boje za svobodu a demokracii",
    (12, 24): "Štědrý den (Christmas Eve)",
    (12, 25): "1. svátek vánoční (Christmas Day)",
    (12, 26): "2. svátek vánoční (St. Stephen's Day)",
}


class HolidayCalendarUnavailable(RuntimeError):
    """Raised when no verified holiday calendar covers the requested period."""


def _require_verified_year(year: int) -> None:
    if not (VERIFIED_YEAR_MIN <= year <= VERIFIED_YEAR_MAX):
        raise HolidayCalendarUnavailable(
            f"No verified Czech holiday calendar for year {year} "
            f"(verified {VERIFIED_YEAR_MIN}-{VERIFIED_YEAR_MAX}); defer scheduling")


def easter_sunday(year: int) -> date:
    """Gregorian Easter Sunday (Anonymous Gregorian algorithm)."""
    _require_verified_year(year)
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def czech_public_holidays(year: int) -> dict[date, str]:
    """All Czech public holidays in ``year`` as {date: name}."""
    _require_verified_year(year)
    holidays = {date(year, month, day): name
                for (month, day), name in _FIXED_HOLIDAYS.items()}
    easter = easter_sunday(year)
    holidays[easter - timedelta(days=2)] = "Velký pátek (Good Friday)"
    holidays[easter + timedelta(days=1)] = "Velikonoční pondělí (Easter Monday)"
    return holidays


def holidays_between(start: date, end: date) -> dict[date, str]:
    """Holidays in the inclusive [start, end] range (may span years)."""
    out: dict[date, str] = {}
    for year in range(start.year, end.year + 1):
        for day, name in czech_public_holidays(year).items():
            if start <= day <= end:
                out[day] = name
    return out


def is_business_day(day: date) -> bool:
    """True for Mon–Fri dates that are not Czech public holidays."""
    if day.weekday() >= 5:
        return False
    _require_verified_year(day.year)
    return day not in czech_public_holidays(day.year)


def add_business_days(start: date, count: int) -> date:
    """The ``count``-th business day after ``start`` (start not counted).

    ``count <= 0`` returns ``start`` unchanged.
    """
    if count <= 0:
        return start
    current = start
    added = 0
    while added < count:
        current += timedelta(days=1)
        if is_business_day(current):
            added += 1
    return current


def business_days_elapsed(start: date, as_of: date) -> int:
    """Business days in (start, as_of] — day 1 is the first business day after start."""
    if as_of <= start:
        return 0
    count = 0
    current = start
    while current < as_of:
        current += timedelta(days=1)
        if is_business_day(current):
            count += 1
    return count


def prague_date_of(moment: datetime) -> date:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(PRAGUE_TZ).date()


def _parse_clock(value: str, default: time) -> time:
    try:
        parts = str(value or "").strip().split(":")
        return time(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)
    except (TypeError, ValueError, IndexError):
        return default


@dataclass(frozen=True)
class FollowupEligibility:
    first_sent_at_utc: datetime
    first_sent_at_local: datetime
    first_sending_date: date
    business_days_required: int
    eligible_date: date
    eligible_at_utc: datetime
    excluded_weekends: tuple[date, ...]
    excluded_holidays: tuple[tuple[date, str], ...]
    window_adjustment: str = ""

    def as_dict(self) -> dict:
        return {
            "first_outreach_sent_at": self.first_sent_at_utc.isoformat(),
            "first_outreach_sent_at_local": self.first_sent_at_local.isoformat(),
            "first_outreach_sending_date": self.first_sending_date.isoformat(),
            "business_days_required": self.business_days_required,
            "calculated_followup_eligible_at": self.eligible_at_utc.isoformat(),
            "calculated_followup_eligible_date": self.eligible_date.isoformat(),
            "excluded_weekends": [d.isoformat() for d in self.excluded_weekends],
            "excluded_holidays": [
                {"date": d.isoformat(), "name": name}
                for d, name in self.excluded_holidays],
            "window_adjustment": self.window_adjustment,
            "timezone": TIMEZONE_NAME,
        }


def calculate_eligibility(
    first_sent_at: datetime,
    *,
    business_days_required: int = 4,
    window_start: str = "09:00",
    window_end: str = "20:00",
) -> FollowupEligibility:
    """Four-business-day eligibility after an actual first send.

    Eligible at ``window_start`` (Prague) on the 4th business day after
    the send date. If that time is at/after ``window_end``, eligibility
    moves to ``window_start`` on the next business day. Raises
    ``HolidayCalendarUnavailable`` for unverifiable years.
    """
    if first_sent_at.tzinfo is None:
        first_sent_at = first_sent_at.replace(tzinfo=UTC)
    first_utc = first_sent_at.astimezone(UTC)
    first_local = first_utc.astimezone(PRAGUE_TZ)
    start_date = first_local.date()
    eligible_date = add_business_days(start_date, business_days_required)

    start_clock = _parse_clock(window_start, time(9, 0))
    end_clock = _parse_clock(window_end, time(20, 0))
    adjustment = ""
    if start_clock >= end_clock:  # degenerate window: next-day start
        eligible_date = add_business_days(eligible_date, 1)
        adjustment = (f"send window {window_start}-{window_end} has no room on "
                      f"{eligible_date.isoformat()}; moved to next business day")
    eligible_local = datetime.combine(eligible_date, start_clock, tzinfo=PRAGUE_TZ)

    excluded_weekends: list[date] = []
    excluded_holidays: list[tuple[date, str]] = []
    cursor = start_date
    while cursor < eligible_date:
        cursor += timedelta(days=1)
        if cursor.weekday() >= 5:
            excluded_weekends.append(cursor)
        elif cursor in czech_public_holidays(cursor.year):
            excluded_holidays.append((cursor, czech_public_holidays(cursor.year)[cursor]))

    return FollowupEligibility(
        first_sent_at_utc=first_utc,
        first_sent_at_local=first_local,
        first_sending_date=start_date,
        business_days_required=business_days_required,
        eligible_date=eligible_date,
        eligible_at_utc=eligible_local.astimezone(UTC),
        excluded_weekends=tuple(excluded_weekends),
        excluded_holidays=tuple(excluded_holidays),
        window_adjustment=adjustment,
    )
