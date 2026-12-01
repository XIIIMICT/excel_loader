"""Unit tests for dictionary lookup errors and target-schema construction."""

import uuid
from typing import Any, cast

import pytest
from sqlalchemy.exc import DBAPIError

from planning_currency_rates.db import resolve_currency_ids
from planning_currency_rates.models import CurrencyRatesDictionaryError, CurrencyRatesInfrastructureError
from planning_currency_rates.schema import (
    CHECK_CONSTRAINT,
    DICT_SCHEMA,
    UNIQUE_CONSTRAINT,
    build_currency_rates_table,
)


class _Result:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    def mappings(self) -> list[dict[str, object]]:
        return self._rows


class _Connection:
    def __init__(self, rows: list[dict[str, object]], *, error: Exception | None = None) -> None:
        self.rows = rows
        self.error = error
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def execute(self, statement: object, parameters: dict[str, object] | None = None) -> _Result:
        self.calls.append((str(statement), parameters or {}))
        if self.error is not None:
            raise self.error
        return _Result(self.rows)


@pytest.mark.asyncio
async def test_resolves_all_codes_with_one_query() -> None:
    first = uuid.uuid4()
    second = uuid.uuid4()
    connection = _Connection(
        [
            {"id": first, "str_code": " EUR "},
            {"id": second, "str_code": "cny"},
        ],
    )

    resolved = await resolve_currency_ids(cast("Any", connection), ("EUR", "CNY"))

    assert resolved == {"EUR": first, "CNY": second}
    assert len(connection.calls) == 1
    codes = cast("list[str]", connection.calls[0][1]["codes"])
    assert set(codes) == {"EUR", "CNY"}


@pytest.mark.asyncio
async def test_duplicate_dictionary_codes_are_an_integrity_error() -> None:
    connection = _Connection(
        [
            {"id": uuid.uuid4(), "str_code": "EUR"},
            {"id": uuid.uuid4(), "str_code": "eur"},
        ],
    )

    with pytest.raises(CurrencyRatesDictionaryError, match="несколько записей"):
        await resolve_currency_ids(cast("Any", connection), ("EUR",))


@pytest.mark.asyncio
async def test_dictionary_query_failure_is_infrastructure_not_unknown_currency() -> None:
    class _OrigError(Exception):
        pass

    error = DBAPIError("SELECT", {}, _OrigError())  # type: ignore[arg-type]
    connection = _Connection([], error=error)

    with pytest.raises(CurrencyRatesInfrastructureError, match="справочник"):
        await resolve_currency_ids(cast("Any", connection), ("EUR",))


def test_table_has_all_required_constraints() -> None:
    table = build_currency_rates_table("raw")

    assert table.schema == "raw"
    assert table.name == "planning_currency_rates"
    assert {column.name for column in table.columns} == {
        "id",
        "currency_id",
        "month",
        "rate",
        "created_at",
        "updated_at",
        "deleted_at",
    }
    assert {column.name for column in table.primary_key.columns} == {"id"}
    constraint_names = {constraint.name for constraint in table.constraints}
    assert {UNIQUE_CONSTRAINT, CHECK_CONSTRAINT} <= constraint_names
    assert str(table.c.rate.type) == "NUMERIC(18, 4)"
    assert table.c.created_at.server_default is not None
    assert table.c.updated_at.nullable
    assert table.c.deleted_at.nullable
    target = next(iter(table.c.currency_id.foreign_keys)).target_fullname
    assert str(target) == f"{DICT_SCHEMA}.currencies.id"
