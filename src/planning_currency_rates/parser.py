"""Currency-specific parsing: table recognition, Decimal validation and source precedence."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path  # noqa: TC003  # runtime attachment paths
from typing import TYPE_CHECKING

from excel_parser import load_openpyxl_workbook
from html_tables import extract_html_tables
from planning_currency_rates.models import (
    CURRENCY_CODE_LENGTH,
    CurrencyRate,
    CurrencyRatesDataError,
    CurrencyRatesReport,
    CurrencyRatesSourceError,
)
from planning_currency_rates.subject import resolve_target_month

if TYPE_CHECKING:
    from datetime import datetime, tzinfo

    from html_tables import HtmlTable
    from source_resolver import EmailMessageSource

HEADING = "прогнозные курсы"
HEADER_CODE = "валюта"
HEADER_RATE = "курс"
HTML_SUFFIXES = (".html", ".htm")
EXCEL_SUFFIXES = (".xlsx", ".xlsm")
MAX_RATE = Decimal("1e14")  # NUMERIC(18,4): 14 integral digits at most.
RATE_QUANTUM = Decimal("0.0001")
MAX_RATE_SCALE = 4
GRADE_COLUMNS = 2


@dataclass(frozen=True, slots=True)
class _GridTable:
    """A rectangular text grid, independent of the source (HTML or Excel)."""

    rows: tuple[tuple[str, ...], ...]


def parse_currency_report(
    message: EmailMessageSource,
    *,
    timezone: tzinfo,
    now: datetime | None = None,
) -> CurrencyRatesReport:
    """Resolve the month, find the target table and validate every rate."""
    month, month_source = resolve_target_month(
        message.subject,
        message.date_value,
        timezone=timezone,
        now=now,
    )
    grid = _select_target_table(message)
    rows = _validate_rows(grid)
    return CurrencyRatesReport(
        month=month,
        rows=tuple(rows),
        month_source=month_source,
        source_reference=message.source_reference,
        sender=message.sender,
    )


def _select_target_table(message: EmailMessageSource) -> _GridTable:
    if message.html_body and message.html_body.strip():
        candidates = extract_html_tables(message.html_body)
        matching = tuple(table for table in candidates.tables if _is_target_table(_grid_from_html(table)))
        if len(matching) > 1:
            msg = "в теле письма несколько таблиц с курсами — источник неоднозначен"
            raise CurrencyRatesSourceError(msg)
        if matching:
            # A structurally recognized body table is authoritative: malformed
            # values fail here instead of silently falling back to attachments.
            return _grid_from_html(matching[0])

    matches: list[tuple[str, _GridTable]] = []
    for attachment in message.attachments:
        matches.extend(
            (attachment.original_name or attachment.path.name, grid)
            for grid in _grids_from_attachment(attachment.path)
            if _is_target_table(grid)
        )
    if len(matches) > 1:
        names = ", ".join(name for name, _grid in matches)
        msg = f"несколько вложений с таблицей курсов: {names}"
        raise CurrencyRatesSourceError(msg)
    if not matches:
        msg = "в письме не найдена таблица «Прогнозные курсы»"
        raise CurrencyRatesSourceError(msg)
    return matches[0][1]


def _grid_from_html(table: HtmlTable) -> _GridTable:
    return _GridTable(rows=table.text_rows)


def _grids_from_attachment(path: Path) -> tuple[_GridTable, ...]:
    suffix = path.suffix.casefold()
    if suffix in HTML_SUFFIXES:
        candidates = extract_html_tables(path.read_text(encoding="utf-8", errors="replace"))
        return tuple(_grid_from_html(table) for table in candidates.tables)
    if suffix in EXCEL_SUFFIXES:
        return _grids_from_excel(path)
    return ()


def _grids_from_excel(path: Path) -> tuple[_GridTable, ...]:
    workbook = load_openpyxl_workbook(path, data_only=True, read_only=True, keep_links=False)
    try:
        worksheet = next((sheet for sheet in workbook.worksheets if sheet.sheet_state == "visible"), None)
        if worksheet is None:
            return ()
        rows = tuple(
            tuple("" if value is None else str(value) for value in row) for row in worksheet.iter_rows(values_only=True)
        )
        return (_GridTable(rows=rows),) if rows else ()
    finally:
        workbook.close()


def _is_target_table(grid: _GridTable) -> bool:
    rows = grid.rows
    heading_index = next(
        (index for index, row in enumerate(rows) if any(_normalize(cell) == HEADING for cell in row)),
        None,
    )
    if heading_index is None:
        return False
    for row in rows[heading_index + 1 :]:
        non_empty = [value for value in (_normalize(cell) for cell in row) if value]
        if not non_empty:
            continue
        return non_empty == [HEADER_CODE, HEADER_RATE]
    return False


def _validate_rows(grid: _GridTable) -> list[CurrencyRate]:
    heading_index = next(
        index for index, row in enumerate(grid.rows) if any(_normalize(cell) == HEADING for cell in row)
    )
    header_index = next(
        index
        for index, row in enumerate(grid.rows[heading_index + 1 :], start=heading_index + 1)
        if [_normalize(cell) for cell in row if _normalize(cell)]
    )
    rows: list[CurrencyRate] = []
    seen: dict[str, int] = {}
    duplicates: list[str] = []
    for source_row, row in enumerate(grid.rows[header_index + 1 :], start=header_index + 2):
        values = [cell.strip() for cell in row[:GRADE_COLUMNS]]
        if not any(values):
            continue
        if len(values) < GRADE_COLUMNS or not all(values):
            msg = f"строка {source_row}: незаполненный код валюты или курс"
            raise CurrencyRatesDataError(msg)
        code = _validate_code(values[0], source_row=source_row)
        rate = _parse_rate(values[1], source_row=source_row)
        if code in seen:
            duplicates.append(f"{code} (строки {seen[code]} и {source_row})")
            continue
        seen[code] = source_row
        rows.append(CurrencyRate(code=code, rate=rate, source_row=source_row))
    if duplicates:
        msg = "повторяющиеся коды валют: " + "; ".join(duplicates)
        raise CurrencyRatesDataError(msg)
    if not rows:
        msg = "в таблице курсов нет строк с данными"
        raise CurrencyRatesDataError(msg)
    return rows


def _validate_code(value: str, *, source_row: int) -> str:
    code = _normalize(value).upper()
    if len(code) != CURRENCY_CODE_LENGTH or not code.isascii() or not code.isalpha():
        msg = f"строка {source_row}: некорректный код валюты {value!r}"
        raise CurrencyRatesDataError(msg)
    return code


def _parse_rate(value: str, *, source_row: int) -> Decimal:
    normalized = _normalize(value).replace("\xa0", "").replace(" ", "")
    if normalized.count(",") and normalized.count("."):
        msg = f"строка {source_row}: неоднозначный разделитель в курсе {value!r}"
        raise CurrencyRatesDataError(msg)
    normalized = normalized.replace(",", ".")
    if not normalized or not normalized.replace(".", "", 1).isdigit():
        msg = f"строка {source_row}: некорректный курс {value!r}"
        raise CurrencyRatesDataError(msg)
    try:
        rate = Decimal(normalized)
    except InvalidOperation as error:
        msg = f"строка {source_row}: некорректный курс {value!r}"
        raise CurrencyRatesDataError(msg) from error
    if not rate.is_finite() or rate <= 0 or rate >= MAX_RATE:
        msg = f"строка {source_row}: курс вне допустимого диапазона {value!r}"
        raise CurrencyRatesDataError(msg)
    exponent = rate.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -MAX_RATE_SCALE:
        msg = f"строка {source_row}: курс имеет более четырёх знаков после запятой {value!r}"
        raise CurrencyRatesDataError(msg)
    return rate.quantize(RATE_QUANTUM)


def _normalize(value: str) -> str:
    return " ".join(value.replace("\xa0", " ").split()).casefold()
