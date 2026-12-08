"""Unit tests for dictionary lookup errors and target-schema construction."""

import uuid
from typing import TYPE_CHECKING, Any, cast

import pytest
from sqlalchemy.exc import DBAPIError

from planning_currency_rates.db import resolve_currency_ids
from planning_currency_rates.models import CurrencyRatesDictionaryError, CurrencyRatesInfrastructureError
from planning_currency_rates.schema import (
    CHECK_CONSTRAINT,
    DICT_SCHEMA,
    PRIMARY_KEY_CONSTRAINT,
    build_currency_rates_table,
    validate_currency_rates_table,
)

if TYPE_CHECKING:
    from sqlalchemy import PrimaryKeyConstraint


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
        "currency_id",
        "month",
        "rate",
        "created_at",
        "updated_at",
        "deleted_at",
    }
    assert {column.name for column in table.primary_key.columns} == {"currency_id", "month"}
    constraint_names = {constraint.name for constraint in table.constraints}
    assert {PRIMARY_KEY_CONSTRAINT, CHECK_CONSTRAINT} <= constraint_names
    assert str(table.c.rate.type) == "NUMERIC(18, 4)"
    assert table.c.created_at.server_default is not None
    assert not table.c.updated_at.nullable
    assert table.c.updated_at.server_default is not None
    assert table.c.deleted_at.nullable
    target = next(iter(table.c.currency_id.foreign_keys)).target_fullname
    assert str(target) == f"{DICT_SCHEMA}.currencies.id"
    pk = cast(
        "PrimaryKeyConstraint",
        next(constraint for constraint in table.constraints if constraint.name == PRIMARY_KEY_CONSTRAINT),
    )
    assert {column.name for column in pk.columns} == {"currency_id", "month"}


class _SchemaConnection:
    def __init__(
        self,
        constraints: list[dict[str, object]],
        *,
        columns: list[dict[str, object]] | None = None,
    ) -> None:
        self.constraints = constraints
        self.columns = columns if columns is not None else _expected_columns()

    async def execute(self, statement: object, _parameters: dict[str, object] | None = None) -> _Result:
        if "information_schema.columns" in str(statement):
            return _Result(self.columns)
        return _Result(self.constraints)


def _expected_columns() -> list[dict[str, object]]:
    return [
        {
            "column_name": name,
            "data_type": data_type,
            "is_nullable": nullable,
            "numeric_precision": 18 if name == "rate" else None,
            "numeric_scale": 4 if name == "rate" else None,
            "column_default": "now()" if name in ("created_at", "updated_at") else None,
        }
        for name, data_type, nullable in (
            ("currency_id", "uuid", "NO"),
            ("month", "date", "NO"),
            ("rate", "numeric", "NO"),
            ("created_at", "timestamp with time zone", "NO"),
            ("updated_at", "timestamp with time zone", "NO"),
            ("deleted_at", "timestamp with time zone", "YES"),
        )
    ]


def _other_constraints() -> list[dict[str, object]]:
    return [
        {"conname": CHECK_CONSTRAINT, "definition": "CHECK ((rate > 0))"},
        {
            "conname": "fk_planning_currency_rates_currency_id",
            "definition": "FOREIGN KEY (currency_id) REFERENCES dict.currencies(id)",
        },
    ]


@pytest.mark.asyncio
async def test_validation_accepts_composite_primary_key() -> None:
    connection = _SchemaConnection(
        [
            {"conname": PRIMARY_KEY_CONSTRAINT, "definition": "PRIMARY KEY (currency_id, month)"},
            *_other_constraints(),
        ],
    )

    await validate_currency_rates_table(
        cast("Any", connection),
        build_currency_rates_table("raw"),
    )


@pytest.mark.asyncio
async def test_validation_requires_updated_at_default() -> None:
    columns = _expected_columns()
    updated_at = next(column for column in columns if column["column_name"] == "updated_at")
    updated_at["column_default"] = None
    connection = _SchemaConnection(
        [
            {"conname": PRIMARY_KEY_CONSTRAINT, "definition": "PRIMARY KEY (currency_id, month)"},
            *_other_constraints(),
        ],
        columns=columns,
    )

    with pytest.raises(CurrencyRatesInfrastructureError, match="updated_at"):
        await validate_currency_rates_table(
            cast("Any", connection),
            build_currency_rates_table("raw"),
        )


@pytest.mark.asyncio
async def test_validation_rejects_id_primary_key_with_separate_unique() -> None:
    connection = _SchemaConnection(
        [
            {"conname": "planning_currency_rates_pkey", "definition": "PRIMARY KEY (id)"},
            {"conname": "uq_planning_currency_rates_currency_month", "definition": "UNIQUE (currency_id, month)"},
            *_other_constraints(),
        ],
    )

    with pytest.raises(CurrencyRatesInfrastructureError, match="PRIMARY KEY"):
        await validate_currency_rates_table(
            cast("Any", connection),
            build_currency_rates_table("raw"),
        )
