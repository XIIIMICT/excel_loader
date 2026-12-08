"""
Real PostgreSQL tests for the currency module (integration marker).

Uses the same disposable-schema pattern as ``test_postgres_smoke.py`` and a
test-only ``dict.currencies`` fixture. Production code never creates or alters
that external dictionary.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, cast

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from config import MODULE_CODES, Settings
from db import create_postgres_engine
from dictionary_models import SourceHistoryEntry
from planning_currency_rates.db import load_currency_rates, prepare_currency_rates_table, resolve_currency_ids
from planning_currency_rates.models import CurrencyRate, CurrencyRatesInfrastructureError, CurrencyRatesReport
from planning_currency_rates.schema import build_currency_rates_table
from schema_definition import quote_identifier
from source_history import prepare_source_history

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
if not TEST_DATABASE_URL:
    pytest.skip("TEST_DATABASE_URL is not set; currency integration tests skipped", allow_module_level=True)

SCHEMA = os.environ.get("TEST_SCHEMA", "el_currency_smoke")
DICT_SCHEMA = "dict"


@pytest.fixture(scope="module")
def settings() -> Settings:
    url = make_url(TEST_DATABASE_URL or "")
    return Settings.model_validate(
        {
            "common": {
                "timezone": "UTC",
                "postgres": {
                    "host": url.host or "localhost",
                    "port": url.port or 5432,
                    "user": url.username or "postgres",
                    "password": url.password or "postgres",
                    "db": url.database or "dwh",
                },
            },
            **{code: {"schema": SCHEMA, "sources": {"data_dir": "data"}} for code in MODULE_CODES},
        },
    )


async def _reset(settings: Settings, *, drop: bool) -> None:
    engine = create_postgres_engine(settings)
    try:
        async with engine.begin() as connection:
            for name in (SCHEMA, DICT_SCHEMA):
                identifier = quote_identifier(name)
                await connection.execute(text(f"DROP SCHEMA IF EXISTS {identifier} CASCADE"))
                if not drop:
                    await connection.execute(text(f"CREATE SCHEMA {identifier}"))
                    if name == DICT_SCHEMA:
                        await connection.execute(
                            text(
                                f"CREATE TABLE {identifier}.currencies ("
                                "id UUID PRIMARY KEY, str_code TEXT UNIQUE NOT NULL)"
                            ),
                        )
    finally:
        await engine.dispose()


@pytest.fixture(scope="module", autouse=True)
def _disposable_database(settings: Settings) -> Iterator[None]:
    asyncio.run(_reset(settings, drop=False))
    try:
        yield
    finally:
        asyncio.run(_reset(settings, drop=True))


def _report(month: date, codes: tuple[str, ...]) -> CurrencyRatesReport:
    return CurrencyRatesReport(
        month=month,
        rows=tuple(
            CurrencyRate(code=code, rate=Decimal("100.5000"), source_row=index + 3) for index, code in enumerate(codes)
        ),
        month_source="subject",
        source_reference="imap/test",
        sender="sender@example.com",
    )


def _history_entry(settings: Settings, report: CurrencyRatesReport) -> SourceHistoryEntry:
    return SourceHistoryEntry(
        loaded_at=datetime.now(tz=UTC),
        src_file=report.source_reference,
        dest_table=settings.modules["planning_currency_rates"].table_reference("planning_currency_rates"),
        file_modified_at=datetime.combine(report.month, datetime.min.time(), tzinfo=UTC),
        file_modifier=report.sender,
    )


async def _seed_codes(engine: AsyncEngine, codes: tuple[str, ...]) -> dict[str, uuid.UUID]:
    ids = {code: uuid.uuid4() for code in codes}
    async with engine.begin() as connection:
        for code, identifier in ids.items():
            await connection.execute(
                text("INSERT INTO dict.currencies (id, str_code) VALUES (:id, :code)"),
                {"id": identifier, "code": code},
            )
    return ids


async def _count(engine: AsyncEngine, month: date) -> int:
    async with engine.connect() as connection:
        result = await connection.execute(
            text(
                f"SELECT COUNT(*) AS total FROM {quote_identifier(SCHEMA)}.planning_currency_rates "  # noqa: S608
                "WHERE month = :month"
            ),
            {"month": month},
        )
        return int(cast("int", result.scalar_one()))


async def _timestamps(engine: AsyncEngine, month: date) -> tuple[object, object]:
    async with engine.connect() as connection:
        result = await connection.execute(
            text(
                f"SELECT updated_at, deleted_at FROM {quote_identifier(SCHEMA)}.planning_currency_rates "  # noqa: S608
                "WHERE month = :month LIMIT 1"
            ),
            {"month": month},
        )
        return cast("tuple[object, object]", result.one())


async def test_full_flow_normal_skip_reset_and_rollback(settings: Settings) -> None:
    engine = create_postgres_engine(settings)
    table = build_currency_rates_table(SCHEMA)
    history = await prepare_source_history(engine, users_to_grant=())
    try:
        await prepare_currency_rates_table(engine, table, users_to_grant=())
        ids = await _seed_codes(engine, ("EUR", "CNY"))
        async with engine.connect() as connection:
            resolved = await resolve_currency_ids(connection, ("EUR", "CNY"))
        assert resolved == ids

        month = date(2026, 12, 1)
        report = _report(month, ("EUR", "CNY"))

        first = await load_currency_rates(
            engine,
            table,
            report=report,
            currency_ids=resolved,
            history_table=history,
            history_entry=_history_entry(settings, report),
            reset_month=False,
        )
        assert first.inserted == 2
        assert not first.skipped
        assert await _count(engine, month) == 2
        updated_at, deleted_at = await _timestamps(engine, month)
        assert updated_at is not None  # set by the database DEFAULT now()
        assert deleted_at is None

        # Normal mode skips a month that already has rows (even soft-deleted).
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    f"UPDATE {quote_identifier(SCHEMA)}.planning_currency_rates "  # noqa: S608
                    "SET deleted_at = now() WHERE month = :month"
                ),
                {"month": month},
            )
        skipped = await load_currency_rates(
            engine,
            table,
            report=report,
            currency_ids=resolved,
            history_table=history,
            history_entry=_history_entry(settings, report),
            reset_month=False,
        )
        assert skipped.skipped
        assert skipped.inserted == 0
        assert await _count(engine, month) == 2

        # Reset physically replaces only this month.
        replacement = _report(month, ("EUR",))
        replaced = await load_currency_rates(
            engine,
            table,
            report=replacement,
            currency_ids=resolved,
            history_table=history,
            history_entry=_history_entry(settings, replacement),
            reset_month=True,
        )
        assert replaced.replaced
        assert replaced.inserted == 1
        assert await _count(engine, month) == 1

        # An unknown code resolves to no id, so the report fails before any
        # mutation; the composite primary key is the final safety net.
        other_month = date(2027, 1, 1)
        async with engine.connect() as connection:
            other_ids = await resolve_currency_ids(connection, ("UNKNOWN",))
        assert other_ids == {}
        assert await _count(engine, other_month) == 0

        # Other months are untouched by resets.
        await load_currency_rates(
            engine,
            table,
            report=_report(other_month, ("CNY",)),
            currency_ids=resolved,
            history_table=history,
            history_entry=_history_entry(settings, _report(other_month, ("CNY",))),
            reset_month=True,
        )
        assert await _count(engine, month) == 1
        assert await _count(engine, other_month) == 1

        # A failed reset insert rolls back the DELETE: old rows survive.
        with pytest.raises(CurrencyRatesInfrastructureError):
            await load_currency_rates(
                engine,
                table,
                report=_report(month, ("MISSING",)),
                currency_ids={"MISSING": uuid.uuid4()},
                history_table=history,
                history_entry=_history_entry(settings, _report(month, ("MISSING",))),
                reset_month=True,
            )
        assert await _count(engine, month) == 1
    finally:
        await engine.dispose()
