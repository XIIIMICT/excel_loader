"""Currency domain parser: body-first precedence, Decimal validation and error classes."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from planning_currency_rates.models import CurrencyRatesDataError, CurrencyRatesSourceError
from planning_currency_rates.parser import parse_currency_report
from source_resolver import EmailMessageSource, SourceFile

BODY = """
<html><body><table>
<tr><td colspan="2">Прогнозные&nbsp;курсы</td></tr>
<tr><td>Валюта</td><td>Курс</td></tr>
<tr><td>EUR</td><td>100,5000</td></tr>
<tr><td>CNY</td><td>12.3456</td></tr>
</table></body></html>
"""


def _message(*, body: str | None = BODY, subject: str = "Плановые курсы валют на декабрь 2025") -> EmailMessageSource:
    return EmailMessageSource(
        subject=subject,
        sender="sender@example.com",
        message_id="<id@example.com>",
        date_header="Mon, 30 Nov 2026 12:00:00 +0300",
        date_value=datetime(2026, 11, 30, 12, tzinfo=UTC),
        html_body=body,
        attachments=(),
        source_reference="imap/test",
    )


def _attachments(*sources: str) -> tuple[SourceFile, ...]:
    return tuple(SourceFile(path=__import__("pathlib").Path(p), display_name=p, original_name=p) for p in sources)


def test_parses_body_and_quantizes_rates() -> None:
    report = parse_currency_report(_message(), timezone=UTC)

    assert report.month == date(2025, 12, 1)
    assert [rate.code for rate in report.rows] == ["EUR", "CNY"]
    assert [rate.rate for rate in report.rows] == [Decimal("100.5000"), Decimal("12.3456")]
    assert report.month_source == "subject"


def test_blank_trailing_rows_are_ignored() -> None:
    body = BODY.replace("</table>", "<tr><td></td><td></td></tr></table>")

    report = parse_currency_report(_message(body=body), timezone=UTC)

    assert len(report.rows) == 2


def test_partially_populated_row_is_an_error() -> None:
    body = BODY.replace("<tr><td>CNY</td><td>12.3456</td></tr>", "<tr><td>CNY</td><td></td></tr>")

    with pytest.raises(CurrencyRatesDataError, match="незаполненный"):
        parse_currency_report(_message(body=body), timezone=UTC)


@pytest.mark.parametrize(
    "rate",
    ["0", "-1", "1.23456", "12,34.56", "abc", "1e5", "1,2,3"],
)
def test_invalid_rates_are_rejected(rate: str) -> None:
    body = BODY.replace("<tr><td>CNY</td><td>12.3456</td></tr>", f"<tr><td>CNY</td><td>{rate}</td></tr>")

    with pytest.raises(CurrencyRatesDataError):
        parse_currency_report(_message(body=body), timezone=UTC)


def test_grouping_whitespace_and_comma_are_normalized() -> None:
    body = BODY.replace("<td>100,5000</td>", "<td>1&nbsp;234,5000</td>")

    report = parse_currency_report(_message(body=body), timezone=UTC)

    assert report.rows[0].rate == Decimal("1234.5000")


def test_duplicate_codes_are_reported_together() -> None:
    body = BODY.replace("<tr><td>CNY</td><td>12.3456</td></tr>", "<tr><td>EUR</td><td>99.0000</td></tr>")

    with pytest.raises(CurrencyRatesDataError, match="повторяющиеся коды валют"):
        parse_currency_report(_message(body=body), timezone=UTC)


def test_invalid_currency_code_is_rejected() -> None:
    body = BODY.replace("<td>EUR</td>", "<td>EURO</td>")

    with pytest.raises(CurrencyRatesDataError, match="код валюты"):
        parse_currency_report(_message(body=body), timezone=UTC)


def test_subject_fallback_to_email_date() -> None:
    report = parse_currency_report(_message(subject="Плановые курсы валют на"), timezone=UTC)

    assert report.month == date(2026, 12, 1)
    assert report.month_source == "date_header"


def test_malformed_body_table_is_not_hidden_by_an_attachment(tmp_path: object) -> None:
    body = BODY.replace("<tr><td>CNY</td><td>12.3456</td></tr>", "<tr><td>CNY</td><td>bad</td></tr>")
    message = _message(body=body)
    path = Path(str(tmp_path)) / "rates.html"
    path.write_text(BODY, encoding="utf-8")
    message = replace(message, attachments=_attachments(str(path)))

    with pytest.raises(CurrencyRatesDataError):
        parse_currency_report(message, timezone=UTC)


def test_no_table_in_body_or_attachments_fails() -> None:
    with pytest.raises(CurrencyRatesSourceError, match="не найдена таблица"):
        parse_currency_report(_message(body="<div>nothing</div>"), timezone=UTC)


def test_ambiguous_body_tables_fail() -> None:
    # Two sibling tables inside one document (concatenating two full <html>
    # documents parses differently across libxml2 versions).
    body = BODY.replace(
        "</table></body></html>",
        "</table><table><tr><td colspan=\"2\">Прогнозные курсы</td></tr>"
        "<tr><td>Валюта</td><td>Курс</td></tr><tr><td>USD</td><td>1.0000</td></tr></table></body></html>",
    )

    with pytest.raises(CurrencyRatesSourceError, match="несколько таблиц"):
        parse_currency_report(_message(body=body), timezone=UTC)
