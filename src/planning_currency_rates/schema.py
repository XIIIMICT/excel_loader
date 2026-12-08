"""SQLAlchemy schema for the target table; the external dictionary is never created."""

from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    Column,
    Date,
    ForeignKey,
    MetaData,
    Numeric,
    PrimaryKeyConstraint,
    Table,
    Text,
)
from sqlalchemy.dialects.postgresql import TIMESTAMP, UUID
from sqlalchemy.sql import func, text

from planning_currency_rates.models import (
    RATE_PRECISION,
    RATE_SCALE,
    CurrencyRatesInfrastructureError,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection

TABLE_NAME = "planning_currency_rates"
DICT_SCHEMA = "dict"
DICT_TABLE = "currencies"
PRIMARY_KEY_CONSTRAINT = "pk_planning_currency_rates_currency_month"
CHECK_CONSTRAINT = "ck_planning_currency_rates_rate_positive"


def build_currency_rates_table(schema_name: str) -> Table:
    """Build the target table; ``create_all`` must be restricted to it."""
    metadata = MetaData(schema=schema_name)
    Table(
        DICT_TABLE,
        metadata,
        Column("id", UUID(as_uuid=True), primary_key=True),
        Column("str_code", Text, nullable=False),
        schema=DICT_SCHEMA,
    )
    return Table(
        TABLE_NAME,
        metadata,
        Column("id", UUID(as_uuid=True), nullable=False),
        Column("currency_id", UUID(as_uuid=True), ForeignKey(f"{DICT_SCHEMA}.{DICT_TABLE}.id"), nullable=False),
        Column("month", Date, nullable=False),
        Column("rate", Numeric(RATE_PRECISION, RATE_SCALE), nullable=False),
        Column("created_at", TIMESTAMP(timezone=True), nullable=False, server_default=func.now()),
        Column("updated_at", TIMESTAMP(timezone=True), nullable=True),
        Column("deleted_at", TIMESTAMP(timezone=True), nullable=True),
        PrimaryKeyConstraint("currency_id", "month", name=PRIMARY_KEY_CONSTRAINT),
        CheckConstraint("rate > 0", name=CHECK_CONSTRAINT),
    )


async def validate_currency_rates_table(connection: AsyncConnection, table: Table) -> None:
    """Fail with an actionable error when an existing table is incompatible."""
    columns = {
        str(row["column_name"]): row
        for row in (
            await connection.execute(
                text(
                    """
                    SELECT column_name, data_type, is_nullable, numeric_precision, numeric_scale, column_default
                    FROM information_schema.columns
                    WHERE table_schema = :schema_name AND table_name = :table_name
                    """,
                ),
                {"schema_name": table.schema, "table_name": table.name},
            )
        ).mappings()
    }
    expected = {
        "id": ("uuid", "NO"),
        "currency_id": ("uuid", "NO"),
        "month": ("date", "NO"),
        "rate": ("numeric", "NO"),
        "created_at": ("timestamp with time zone", "NO"),
        "updated_at": ("timestamp with time zone", "YES"),
        "deleted_at": ("timestamp with time zone", "YES"),
    }
    missing = sorted(set(expected) - set(columns))
    if missing:
        msg = f"таблица {table.schema}.{table.name}: отсутствуют столбцы {', '.join(missing)}"
        raise CurrencyRatesInfrastructureError(msg)
    for name, (data_type, nullable) in expected.items():
        actual = columns[name]
        if actual["data_type"] != data_type or actual["is_nullable"] != nullable:
            msg = (
                f"таблица {table.schema}.{table.name}: столбец {name} имеет тип "
                f"{actual['data_type']}/{actual['is_nullable']}, ожидалось {data_type}/{nullable}"
            )
            raise CurrencyRatesInfrastructureError(msg)
    rate = columns["rate"]
    if rate["numeric_precision"] != RATE_PRECISION or rate["numeric_scale"] != RATE_SCALE:
        msg = f"таблица {table.schema}.{table.name}: столбец rate должен быть NUMERIC(18,4)"
        raise CurrencyRatesInfrastructureError(msg)
    if not columns["created_at"]["column_default"]:
        msg = f"таблица {table.schema}.{table.name}: у created_at нет DEFAULT now()"
        raise CurrencyRatesInfrastructureError(msg)

    constraints = {
        str(row["conname"]): str(row["definition"])
        for row in (
            await connection.execute(
                text(
                    """
                    SELECT con.conname, pg_get_constraintdef(con.oid) AS definition
                    FROM pg_constraint AS con
                    JOIN pg_class AS relation ON relation.oid = con.conrelid
                    JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
                    WHERE namespace.nspname = :schema_name AND relation.relname = :table_name
                    """,
                ),
                {"schema_name": table.schema, "table_name": table.name},
            )
        ).mappings()
    }
    if (
        PRIMARY_KEY_CONSTRAINT not in constraints
        or constraints[PRIMARY_KEY_CONSTRAINT] != "PRIMARY KEY (currency_id, month)"
    ):
        msg = f"таблица {table.schema}.{table.name}: нет составного PRIMARY KEY ({PRIMARY_KEY_CONSTRAINT})"
        raise CurrencyRatesInfrastructureError(msg)
    if CHECK_CONSTRAINT not in constraints:
        msg = f"таблица {table.schema}.{table.name}: нет проверки rate > 0 ({CHECK_CONSTRAINT})"
        raise CurrencyRatesInfrastructureError(msg)
    if not any(
        definition.startswith("FOREIGN KEY (currency_id)") and f"{DICT_SCHEMA}.{DICT_TABLE}" in definition
        for definition in constraints.values()
    ):
        msg = f"таблица {table.schema}.{table.name}: нет FOREIGN KEY currency_id -> {DICT_SCHEMA}.{DICT_TABLE}.id"
        raise CurrencyRatesInfrastructureError(msg)
