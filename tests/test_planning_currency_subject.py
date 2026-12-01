"""Russian subject grammar and RFC Date fallback tests."""

from datetime import UTC, date, datetime, tzinfo
from zoneinfo import ZoneInfo

import pytest

from planning_currency_rates.subject import (
    MONTH_NAMES,
    has_subject_prefix,
    parse_subject_month,
    resolve_target_month,
)

MOSCOW: tzinfo = ZoneInfo("Europe/Moscow")


@pytest.mark.parametrize(
    ("month", "year", "expected"),
    [
        ("январь", 2026, date(2026, 1, 1)),
        ("февраля", 2026, date(2026, 2, 1)),
        ("декабрь", 2025, date(2025, 12, 1)),
    ],
)
def test_parses_subject_month(month: str, year: int, expected: date) -> None:
    assert parse_subject_month(f"Плановые курсы валют на {month} {year}") == expected


def test_all_twelve_months_have_both_forms() -> None:
    assert len(MONTH_NAMES) == 24


def test_subject_parsing_is_case_insensitive_and_collapses_spaces() -> None:
    assert parse_subject_month("  плановые   курсы   валют   на   ДЕКАБРЯ   2025  ") == date(2025, 12, 1)


def test_invalid_suffix_returns_none() -> None:
    assert parse_subject_month("Плановые курсы валют на март 20хх") is None
    assert parse_subject_month("Плановые курсы валют на не renamed 2026") is None
    assert parse_subject_month("Плановые курсы валют на январь 2026 extra") is None


def test_subject_prefix_is_detected_without_a_valid_suffix() -> None:
    assert has_subject_prefix("Плановые курсы валют на") is True
    assert has_subject_prefix("Плановые курсы валют на декабрь 2025") is True
    assert has_subject_prefix("Другое письмо") is False


def test_subject_wins_over_email_date() -> None:
    month, source = resolve_target_month(
        "Плановые курсы валют на декабрь 2025",
        datetime(2026, 7, 15, tzinfo=UTC),
        timezone=UTC,
    )

    assert (month, source) == (date(2025, 12, 1), "subject")


def test_invalid_subject_uses_next_month_after_email_date() -> None:
    month, source = resolve_target_month(
        "Плановые курсы валют на",
        datetime(2026, 11, 30, 12, tzinfo=UTC),
        timezone=UTC,
    )

    assert (month, source) == (date(2026, 12, 1), "date_header")


def test_december_date_rolls_over_to_january() -> None:
    month, _source = resolve_target_month(
        "Плановые курсы валют на",
        datetime(2026, 12, 31, tzinfo=UTC),
        timezone=UTC,
    )

    assert month == date(2027, 1, 1)


def test_email_date_is_normalized_to_the_configured_timezone() -> None:
    # 2026-11-30 23:30 UTC is 2026-12-01 in Moscow; the next month is January.
    month, source = resolve_target_month(
        "Плановые курсы валют на",
        datetime(2026, 11, 30, 23, 30, tzinfo=UTC),
        timezone=MOSCOW,
    )

    assert (month, source) == (date(2027, 1, 1), "date_header")


def test_missing_date_uses_current_time_and_same_next_month_rule() -> None:
    now = datetime(2026, 1, 31, 10, tzinfo=UTC)

    month, source = resolve_target_month("Плановые курсы валют на", None, timezone=UTC, now=now)

    assert (month, source) == (date(2026, 2, 1), "current_time")
