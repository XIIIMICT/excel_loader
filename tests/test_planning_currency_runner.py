"""Runner-level tests: error mapping and ModuleOutcome contract (no real DB/IMAP)."""

import asyncio
import logging
from pathlib import Path  # noqa: TC003  # runtime fixture paths
from typing import TYPE_CHECKING

import pytest  # noqa: TC002  # pytest fixtures in annotations

from config import MODULE_CODES, Settings
from planning_currency_rates.models import CurrencyRatesDataError, CurrencyRatesSourceError
from planning_currency_rates.runner import run_planning_currency_rates

if TYPE_CHECKING:
    from module_models import ModuleOutcome


def _settings(tmp_path: Path) -> Settings:
    return Settings.model_validate(
        {
            "common": {"timezone": "UTC"},
            **{
                code: {
                    "schema": "raw",
                    "sources": {"data_dir": str(tmp_path), "source": "local"},
                }
                for code in MODULE_CODES
            },
        },
    )


def _run(settings: Settings) -> ModuleOutcome:
    return asyncio.run(run_planning_currency_rates(settings))


def test_missing_local_folder_fails_the_module(tmp_path: Path) -> None:
    settings = _settings(tmp_path / "absent")

    outcome = _run(settings)

    assert outcome.has_errors
    assert len(outcome.tables_to_grant) == 1
    table = outcome.tables_to_grant[0]
    assert (table.schema, table.name) == ("raw", "planning_currency_rates")
    assert outcome.relation_references_to_grant == ()


def test_source_error_sets_has_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_resolve(_settings: object, _module: object) -> object:
        msg = "no target table"
        raise CurrencyRatesSourceError(msg)

    monkeypatch.setattr("planning_currency_rates.runner._resolve_message", fake_resolve)

    outcome = _run(_settings(tmp_path))

    assert outcome.has_errors
    assert not outcome.has_format_changes


def test_unexpected_exception_is_contained(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*_args: object, **_kwargs: object) -> None:
        msg = "boom"
        raise RuntimeError(msg)

    monkeypatch.setattr("planning_currency_rates.runner._resolve_message", explode)

    outcome = _run(_settings(tmp_path))

    assert outcome.has_errors


def test_data_error_is_logged_without_full_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fake_resolve(_settings: object, _module: object) -> object:
        msg = "строка 3: некорректный курс 'SECRET'"
        raise CurrencyRatesDataError(msg)

    monkeypatch.setattr("planning_currency_rates.runner._resolve_message", fake_resolve)

    with caplog.at_level(logging.ERROR, logger="excel_loader.planning_currency_rates"):
        outcome = _run(_settings(tmp_path))

    assert outcome.has_errors
    messages = [record.getMessage() for record in caplog.records]
    assert any("ожидаемая ошибка" in message for message in messages)
