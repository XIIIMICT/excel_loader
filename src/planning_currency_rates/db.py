"""Persistence for planned currency rates: dictionary lookup and month replacement."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError

from planning_currency_rates.models import (
    CurrencyRatesDictionaryError,
    CurrencyRatesInfrastructureError,
    CurrencyRatesReport,
)
from planning_currency_rates.schema import DICT_SCHEMA, DICT_TABLE, validate_currency_rates_table
from storage import prepare_storage

if TYPE_CHECKING:
    import uuid

    from sqlalchemy import Table
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

    from dictionary_models import SourceHistoryEntry


@dataclass(frozen=True, slots=True)
class CurrencyLoadResult:
    """Outcome of one month load, for safe logging."""

    inserted: int
    skipped: bool
    replaced: bool


async def prepare_currency_rates_table(
    engine: AsyncEngine,
    table: Table,
    *,
    users_to_grant: tuple[str, ...],
) -> None:
    """Create the schema/target table if absent, grant access, then validate DDL."""
    await prepare_storage(table, engine=engine, users_to_grant=users_to_grant)
    async with engine.connect() as connection:
        await validate_currency_rates_table(connection, table)


async def resolve_currency_ids(
    connection: AsyncConnection,
    codes: tuple[str, ...],
) -> dict[str, uuid.UUID]:
    """Resolve all codes in ONE query; classify dictionary/infrastructure errors."""
    try:
        result = await connection.execute(
            text(
                f"SELECT id, str_code FROM {DICT_SCHEMA}.{DICT_TABLE} "  # noqa: S608
                "WHERE upper(btrim(str_code)) = ANY(:codes)"
            ),
            {"codes": list(codes)},
        )
    except DBAPIError as error:
        msg = f"не удалось запросить справочник {DICT_SCHEMA}.{DICT_TABLE}: {error}"
        raise CurrencyRatesInfrastructureError(msg) from error

    resolved: dict[str, uuid.UUID] = {}
    for row in result.mappings():
        code = str(row["str_code"]).strip().upper()
        if code in resolved:
            msg = f"в справочнике несколько записей с кодом {code}"
            raise CurrencyRatesDictionaryError(msg)
        resolved[code] = row["id"]
    return resolved


async def load_currency_rates(  # noqa: PLR0913  # explicit transaction inputs, no config object needed
    engine: AsyncEngine,
    table: Table,
    *,
    report: CurrencyRatesReport,
    currency_ids: dict[str, uuid.UUID],
    history_table: Table,
    history_entry: SourceHistoryEntry,
    reset_month: bool,
) -> CurrencyLoadResult:
    """Insert one month atomically; advisory lock prevents concurrent double-loads."""
    lock_key = f"{table.schema}.{table.name}:{report.month.isoformat()}"
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:lock_key)::bigint)"),
                {"lock_key": lock_key},
            )
            month_exists = bool(
                await connection.scalar(
                    text(f"SELECT EXISTS(SELECT 1 FROM {_qualified(table)} WHERE month = :month)"),  # noqa: S608
                    {"month": report.month},
                ),
            )
            if month_exists and not reset_month:
                return CurrencyLoadResult(inserted=0, skipped=True, replaced=False)

            if month_exists:
                await connection.execute(
                    text(f"DELETE FROM {_qualified(table)} WHERE month = :month"),  # noqa: S608
                    {"month": report.month},
                )

            rows: list[dict[str, object]] = [
                {
                    "currency_id": currency_ids[rate.code],
                    "month": report.month,
                    "rate": rate.rate,
                    "updated_at": None,
                    "deleted_at": None,
                }
                for rate in report.rows
            ]
            await connection.execute(insert(table), rows)
            await connection.execute(
                insert(history_table),
                [
                    {
                        "loaded_at": history_entry.loaded_at,
                        "src_file": history_entry.src_file,
                        "dest_table": history_entry.dest_table,
                        "file_modified_at": history_entry.file_modified_at,
                        "file_modifier": history_entry.file_modifier,
                    }
                ],
            )
    except DBAPIError as error:
        msg = f"не удалось записать курсы в {table.schema}.{table.name}: {error}"
        raise CurrencyRatesInfrastructureError(msg) from error

    return CurrencyLoadResult(
        inserted=len(report.rows),
        skipped=False,
        replaced=month_exists,
    )


def _qualified(table: Table) -> str:
    return f'"{table.schema}"."{table.name}"'


def month_start(day: date) -> date:
    """Normalize any date to the first of its month (used by tests/callers)."""
    return date(day.year, day.month, 1)
