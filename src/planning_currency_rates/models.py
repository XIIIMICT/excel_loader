"""Domain models and typed errors for the planned currency rates module."""

from dataclasses import dataclass
from datetime import date  # noqa: TC003  # dataclass field type, kept at runtime for clarity
from decimal import Decimal  # noqa: TC003  # dataclass field type

from business_errors import BusinessLoadError

CURRENCY_CODE_LENGTH = 3
RATE_PRECISION = 18
RATE_SCALE = 4


class CurrencyRatesError(BusinessLoadError):
    """Base class for expected currency-rate module failures."""


class CurrencyRatesSourceError(CurrencyRatesError):
    """No suitable email/source or target table was found."""


class CurrencyRatesDataError(CurrencyRatesError):
    """A report table was found but its content is invalid."""


class CurrencyRatesDictionaryError(CurrencyRatesError):
    """The external dict.currencies lookup failed or is inconsistent."""


class CurrencyRatesInfrastructureError(CurrencyRatesError):
    """Database/schema/permission problem, not a data problem."""


@dataclass(frozen=True, slots=True)
class CurrencyRate:
    """One validated rate; ``source_row`` is the 1-based table row for errors."""

    code: str
    rate: Decimal
    source_row: int


@dataclass(frozen=True, slots=True)
class CurrencyRatesReport:
    """A fully validated report, ready for persistence."""

    month: date
    rows: tuple[CurrencyRate, ...]
    month_source: str
    source_reference: str
    sender: str


@dataclass(frozen=True, slots=True)
class PlanningCurrencyRatesRunOptions:
    """CLI-only run options for this module."""

    reset_month: bool = False
