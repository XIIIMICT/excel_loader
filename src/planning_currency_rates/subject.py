"""Subject grammar and target-month resolution for planned currency reports."""

import re
from datetime import date, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import tzinfo

SUBJECT_PREFIX = "Плановые курсы валют на"
MAX_YEAR = 9999
DECEMBER = 12

MONTH_NAMES: dict[str, int] = {}
for _number, (_nominative, _genitive) in enumerate(
    (
        ("январь", "января"),
        ("февраль", "февраля"),
        ("март", "марта"),
        ("апрель", "апреля"),
        ("май", "мая"),
        ("июнь", "июня"),
        ("июль", "июля"),
        ("август", "августа"),
        ("сентябрь", "сентября"),
        ("октябрь", "октября"),
        ("ноябрь", "ноября"),
        ("декабрь", "декабря"),
    ),
    start=1,
):
    MONTH_NAMES[_nominative] = _number
    MONTH_NAMES[_genitive] = _number

_SUBJECT_PATTERN = re.compile(
    r"^\s*Плановые\s+курсы\s+валют\s+на\s+([^\s\d]+)\s+(\d{4})\s*$",
    re.IGNORECASE,
)


def has_subject_prefix(subject: str) -> bool:
    """Check whether the subject starts with the configured report phrase."""
    normalized = re.sub(r"\s+", " ", subject).strip().casefold()
    return normalized.startswith(SUBJECT_PREFIX.casefold())


def parse_subject_month(subject: str) -> date | None:
    """Return the first day of the month from a valid subject, else ``None``."""
    normalized = re.sub(r"\s+", " ", subject).strip()
    match = _SUBJECT_PATTERN.fullmatch(normalized)
    if match is None:
        return None
    month_number = MONTH_NAMES.get(match.group(1).casefold())
    if month_number is None:
        return None
    year = int(match.group(2))
    if not 1 <= year <= MAX_YEAR:
        return None
    return date(year, month_number, 1)


def resolve_target_month(
    subject: str,
    email_date: datetime | None,
    *,
    timezone: tzinfo,
    now: datetime | None = None,
) -> tuple[date, str]:
    """
    Resolve the target month and log-safe name of the fallback source.

    Subject wins; otherwise use the first day after the sender-supplied RFC
    ``Date`` header; if that is absent/invalid use current time in the app
    timezone. IMAP ``INTERNALDATE`` is never consulted.
    """
    from_subject = parse_subject_month(subject)
    if from_subject is not None:
        return from_subject, "subject"

    reference = email_date or now or datetime.now(tz=timezone)
    source_name = "date_header" if email_date is not None else "current_time"
    reference = reference.replace(tzinfo=timezone) if reference.tzinfo is None else reference.astimezone(timezone)
    return _first_day_of_next_month(reference.date()), source_name


def _first_day_of_next_month(day: date) -> date:
    if day.month == DECEMBER:
        return date(day.year + 1, 1, 1)
    return date(day.year, day.month + 1, 1)
