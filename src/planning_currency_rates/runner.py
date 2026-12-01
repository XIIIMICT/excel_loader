"""Orchestration for the planned currency rates module."""

import logging
from datetime import UTC, datetime, time
from pathlib import Path  # noqa: TC003  # runtime local-source directory
from typing import TYPE_CHECKING

from app_logging import get_logger
from db import postgres_session
from dictionary_models import SourceHistoryEntry
from module_models import ModuleOutcome
from planning_currency_rates.db import load_currency_rates, prepare_currency_rates_table, resolve_currency_ids
from planning_currency_rates.models import (
    CurrencyRatesDataError,
    CurrencyRatesError,
    PlanningCurrencyRatesRunOptions,
)
from planning_currency_rates.parser import parse_currency_report
from planning_currency_rates.schema import build_currency_rates_table
from source_history import prepare_source_history
from source_resolver import (
    EmailMessageNotFoundError,
    EmailMessageSource,
    SourceAuthError,
    SourceError,
    SourceFile,
    resolve_email_message,
)
from stage_metrics import stage_timer

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy import Table

    from config import ModuleConfig, Settings
    from planning_currency_rates.models import CurrencyRatesReport

LOGGER = get_logger("planning_currency_rates")


async def run_planning_currency_rates(
    settings: Settings,
    *,
    options: PlanningCurrencyRatesRunOptions | None = None,
) -> ModuleOutcome:
    """Resolve one email, validate the whole report, then load one month."""
    options = options or PlanningCurrencyRatesRunOptions()
    module = settings.modules["planning_currency_rates"]
    table = build_currency_rates_table(module.schema_name)
    try:
        with stage_timer("planning_currency_rates", "parse"):
            message = _resolve_message(settings, module)
            report = parse_currency_report(message, timezone=settings.app_timezone)
        with stage_timer("planning_currency_rates", "validate"):
            codes = tuple(rate.code for rate in report.rows)
            LOGGER.info(
                "Плановые курсы валют: источник=%s, месяц=%s (%s), валют=%s.",
                message.source_reference,
                report.month.isoformat(),
                report.month_source,
                len(codes),
            )
        async with postgres_session(settings) as engine:
            with stage_timer("planning_currency_rates", "load"):
                history_table = await prepare_source_history(engine, users_to_grant=module.users_to_grant)
                await prepare_currency_rates_table(engine, table, users_to_grant=module.users_to_grant)
                async with engine.connect() as connection:
                    currency_ids = await resolve_currency_ids(connection, codes)
                _raise_for_unknown_codes(currency_ids, codes)
                result = await load_currency_rates(
                    engine,
                    table,
                    report=report,
                    currency_ids=currency_ids,
                    history_table=history_table,
                    history_entry=_history_entry(settings, message, report, table),
                    reset_month=options.reset_month,
                )
    except CurrencyRatesError as error:
        LOGGER.error("Плановые курсы валют: ожидаемая ошибка: %s.", error)  # noqa: TRY400  # no traceback for data errors
        return _outcome(table, has_errors=True)
    except SourceAuthError as error:
        LOGGER.log(logging.ERROR, "Плановые курсы валют: ошибка IMAP: %s.", error)
        return _outcome(table, has_errors=True)
    except EmailMessageNotFoundError as error:
        LOGGER.error("Плановые курсы валют: %s.", error)  # noqa: TRY400  # a missing email is expected
        return _outcome(table, has_errors=True)
    except SourceError as error:
        LOGGER.error("Плановые курсы валют: ошибка источника: %s.", error)  # noqa: TRY400  # typed source error
        return _outcome(table, has_errors=True)
    except Exception:
        LOGGER.exception("Плановые курсы валют: внутренняя ошибка обработки.")
        return _outcome(table, has_errors=True)

    if result.skipped:
        LOGGER.info(
            "Плановые курсы валют: месяц %s уже загружен, пропуск без изменений.",
            report.month.isoformat(),
        )
    else:
        LOGGER.info(
            "Плановые курсы валют: месяц %s %s, строк=%s.",
            report.month.isoformat(),
            "заменён" if result.replaced else "загружен",
            result.inserted,
        )
    return _outcome(table, has_errors=False)


def _resolve_message(settings: Settings, module: ModuleConfig) -> EmailMessageSource:
    sources = module.sources
    if sources.source == "imap":
        with resolve_email_message(settings, source_config=sources, timezone=settings.app_timezone) as message:
            return message
    return _local_message(sources.data_dir)


def _local_message(data_dir: Path) -> EmailMessageSource:
    """Deterministic local fixtures: a .html body and optional attachments."""
    if not data_dir.is_dir():
        msg = f"папка источника не найдена: {data_dir}"
        raise CurrencyRatesDataError(msg)
    html_files = sorted(data_dir.glob("*.html")) + sorted(data_dir.glob("*.htm"))
    body = html_files[0].read_text(encoding="utf-8", errors="replace") if html_files else None
    attachments = tuple(
        SourceFile(path=path, display_name=str(path), original_name=path.name)
        for path in sorted(data_dir.iterdir())
        if path.is_file() and path.suffix.casefold() not in {".html", ".htm"}
    )
    return EmailMessageSource(
        subject="Плановые курсы валют на локальный источник",
        sender="local",
        message_id=None,
        date_header=None,
        date_value=None,
        html_body=body,
        attachments=attachments,
        source_reference=str(data_dir),
    )


def _raise_for_unknown_codes(currency_ids: Mapping[str, object], codes: tuple[str, ...]) -> None:
    unknown = sorted(set(codes) - set(currency_ids))
    if unknown:
        msg = "неизвестные коды валют в справочнике: " + ", ".join(unknown)
        raise CurrencyRatesDataError(msg)


def _history_entry(
    settings: Settings,
    message: EmailMessageSource,
    report: CurrencyRatesReport,
    table: Table,
) -> SourceHistoryEntry:
    loaded_at = datetime.now(tz=settings.app_timezone)
    return SourceHistoryEntry(
        loaded_at=loaded_at,
        src_file=message.source_reference,
        dest_table=settings.modules["planning_currency_rates"].table_reference(table.name),
        file_modified_at=datetime.combine(report.month, time.min, tzinfo=UTC),
        file_modifier=message.sender or "email",
    )


def _outcome(table: Table, *, has_errors: bool) -> ModuleOutcome:
    return ModuleOutcome(
        has_errors=has_errors,
        has_warnings=False,
        has_format_changes=False,
        tables_to_grant=(table,),
        relation_references_to_grant=(),
    )
