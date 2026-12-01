"""Config and CLI registration tests for the fifth module."""

import pytest
from pydantic import ValidationError

import config
from config import MODULE_CODES, Settings
from main import (
    _build_parser,
    _planning_currency_rates_options,
    _selected_modules,
)
from planning_currency_rates.models import PlanningCurrencyRatesRunOptions


def _module_data() -> dict[str, object]:
    return {code: {"schema": "raw", "sources": {"data_dir": "data"}} for code in MODULE_CODES}


def test_new_module_is_registered_once() -> None:
    assert MODULE_CODES.count("planning_currency_rates") == 1
    assert "planning_currency_rates" in MODULE_CODES


def test_accept_html_defaults_to_false_and_existing_configs_validate() -> None:
    settings = Settings.model_validate(_module_data())

    for module in settings.modules.values():
        assert module.sources.accept_html is False


def test_accept_html_true_is_accepted_for_imap_source() -> None:
    data = _module_data()
    data["planning_currency_rates"] = {
        "schema": "raw",
        "sources": {
            "data_dir": "data/planning_currency_rates",
            "source": "imap",
            "accept_html": True,
            "imap_subject_pattern": "Плановые курсы валют на",
        },
    }
    data["common"] = {"imap": {"host": "imap.example.com", "user": "u", "password": "p"}}

    settings = Settings.model_validate(data)

    assert settings.modules["planning_currency_rates"].sources.accept_html is True


def test_unknown_config_keys_are_rejected() -> None:
    data = _module_data()
    data["planning_currency_rates"] = {
        "schema": "raw",
        "sources": {"data_dir": "data", "accept_html": True, "reply_to": ["a@example.com"]},
    }

    with pytest.raises(ValidationError):
        Settings.model_validate(data)


def test_reset_month_flag_parses_and_defaults() -> None:
    parser = _build_parser()

    assert parser.parse_args([]).reset_month is False
    assert parser.parse_args(["--reset-month"]).reset_month is True


def test_reset_month_without_selected_module_is_rejected() -> None:
    args = _build_parser().parse_args(["--pd", "--reset-month"])

    with pytest.raises(ValueError, match="--reset-month"):
        _planning_currency_rates_options(args)


def test_reset_month_with_explicit_module_selection() -> None:
    args = _build_parser().parse_args(["--planning-currency-rates", "--reset-month"])

    assert _selected_modules(args) == ("planning_currency_rates",)
    assert _planning_currency_rates_options(args) == PlanningCurrencyRatesRunOptions(reset_month=True)


def test_reset_month_with_default_all_modules_is_valid() -> None:
    args = _build_parser().parse_args(["--reset-month"])

    assert _selected_modules(args) == MODULE_CODES
    assert _planning_currency_rates_options(args) == PlanningCurrencyRatesRunOptions(reset_month=True)


def test_reset_month_with_combined_selection() -> None:
    args = _build_parser().parse_args(["--module", "pd", "--module", "planning_currency_rates", "--reset-month"])

    assert _planning_currency_rates_options(args) == PlanningCurrencyRatesRunOptions(reset_month=True)


def test_no_reset_month_returns_none() -> None:
    args = _build_parser().parse_args(["--planning-currency-rates"])
    assert _planning_currency_rates_options(args) is None


def test_example_config_has_all_five_modules() -> None:
    example = (config.PROJECT_DIR / "config.example.toml").read_text(encoding="utf-8")

    for code in MODULE_CODES:
        assert f"[{code}]" in example
    assert "accept_html = true" in example
    assert 'imap_subject_pattern = "Плановые курсы валют на"' in example
    assert "reply_to" not in example


def test_argparse_rejects_unknown_module() -> None:
    with pytest.raises(SystemExit) as raised:
        _build_parser().parse_args(["--module", "unknown"])

    assert raised.value.code == 2
