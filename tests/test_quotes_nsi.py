from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pandas as pd
import pytest

from business_errors import SourceColumnMissingError
from dictionaries.quotes_nsi.core_products import build_payload as build_core_products_payload
from dictionaries.quotes_nsi.sources import build_payload as build_sources_payload
from dictionary_models import WorkbookMetadata
from excel_parser import build_dictionary_payload

if TYPE_CHECKING:
    from config import Settings

PROJECT_DIR = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("value", "nullable_mode", "expected"),
    [
        (None, "nullable", None),
        (None, "required", False),
        (float("nan"), "nullable", None),
        (float("nan"), "required", False),
        (True, "required", True),
        (False, "required", False),
        (0, "required", False),
        (2, "required", True),
        (" false ", "required", False),
        ("", "nullable", None),
        ("", "required", False),
        ("0", "required", True),
        ("да", "required", True),
        ("Y", "required", True),
        ("y", "required", True),
        ("n", "required", False),
        (" N ", "required", False),
        ("yes", "required", True),
        ("YES", "required", True),
        ("no", "required", False),
        ("No", "required", False),
        ("нет", "required", False),
        ("НЕТ", "required", False),
        ("Да", "required", True),
    ],
)
def test_boolean_conversion(value: object, nullable_mode: str, expected: object) -> None:
    not_null_columns = ("flag",) if nullable_mode == "required" else ()
    payload = build_dictionary_payload(
        table_reference="el.flags",
        selected_frame=pd.DataFrame({"flag": [value]}),
        primary_key_columns=(),
        not_null_columns=not_null_columns,
        column_kinds={"flag": "bool"},
        metadata=WorkbookMetadata(
            file_modifier="tester",
            file_modified_at=datetime(2026, 7, 29, tzinfo=UTC),
            loaded_at=datetime(2026, 7, 29, tzinfo=UTC),
        ),
    )

    assert payload.rows[0]["flag"] is expected


def test_sources_are_normalized_and_have_database_constraints(settings: Settings) -> None:
    source_path = PROJECT_DIR / "mock_data" / "quotes_nsi" / "quotes_nsi_sources.xlsx"
    payload = build_sources_payload(settings, source_path)
    columns = {column.name: column for column in payload.columns}

    assert payload.primary_key_columns == ("source_code",)
    assert columns["source_code"].nullable is False
    assert columns["source_code"].unique is True
    assert columns["source_fullname"].nullable is False
    assert columns["source_fullname"].unique is True
    assert columns["source_shortname"].nullable is False
    assert columns["source_shortname"].unique is False
    assert columns["dest_table"].nullable is True
    assert columns["dest_table"].unique is True
    assert payload.rows
    assert all(row["dest_table"] is None for row in payload.rows)
    assert all(
        value == " ".join(value.split()) for row in payload.rows for value in row.values() if isinstance(value, str)
    )


def _core_products_frame(*, with_flags: bool = True, interleaved: bool = False) -> pd.DataFrame:
    columns: dict[str, list[object]] = {
        "source_code": ["S1", "S2", "S3"],
        "prod_version": ["P1", "P2", "P3"],
        "price_type": ["a", "b", "c"],
        "rep_nomenclative_group": ["G", "G", "G"],
        "rep_product_group": ["P", "P", "P"],
        "relative_plant": ["Z", "Z", "Z"],
        "rank": [1, 2, 3],
        "rep_currency": ["RUB", "RUB", "RUB"],
    }
    flags: dict[str, list[object]] = {
        "rf_influence": ["Y", None, "   "],
        "nc_influence": ["N", "", "да"],
        "fa_influence": ["N", " ", "Y"],
    }
    if with_flags:
        if interleaved:
            reordered: dict[str, list[object]] = {}
            for name, values in columns.items():
                reordered[name] = values
                if name == "source_code":
                    reordered["rf_influence"] = flags["rf_influence"]
            reordered.update({name: values for name, values in flags.items() if name != "rf_influence"})
            return pd.DataFrame(reordered)
        columns.update(flags)
    return pd.DataFrame(columns)


def _stub_core_products_source(
    monkeypatch: pytest.MonkeyPatch,
    frame: pd.DataFrame,
) -> None:
    metadata = WorkbookMetadata(
        file_modifier="tester",
        file_modified_at=datetime(2026, 7, 29, tzinfo=UTC),
        loaded_at=datetime(2026, 7, 29, tzinfo=UTC),
    )
    monkeypatch.setattr(
        "dictionaries.quotes_nsi.core_products.read_single_sheet_frame",
        lambda *_args, **_kwargs: (frame, metadata),
    )


def test_core_products_influence_flags_are_not_null_booleans(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_core_products_source(monkeypatch, _core_products_frame())

    payload = build_core_products_payload(settings, Path("core_products.xlsb"))

    columns = {column.name: column for column in payload.columns}
    for name in ("rf_influence", "nc_influence", "fa_influence"):
        assert columns[name].kind == "bool"
        assert columns[name].nullable is False
    assert [row["rf_influence"] for row in payload.rows] == [True, False, False]
    assert [row["nc_influence"] for row in payload.rows] == [False, False, True]
    assert [row["fa_influence"] for row in payload.rows] == [False, False, True]


def test_core_products_flags_inside_range_are_selected_once(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_core_products_source(monkeypatch, _core_products_frame(interleaved=True))

    payload = build_core_products_payload(settings, Path("core_products.xlsb"))

    names = [column.name for column in payload.columns]
    assert names.count("rf_influence") == 1
    assert names.count("nc_influence") == 1
    assert names.count("fa_influence") == 1
    assert [row["nc_influence"] for row in payload.rows] == [False, False, True]


def test_core_products_missing_influence_flag_is_an_error(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = _core_products_frame()
    frame = frame.drop(columns="fa_influence")
    _stub_core_products_source(monkeypatch, frame)

    with pytest.raises(SourceColumnMissingError, match="fa_influence"):
        build_core_products_payload(settings, Path("core_products.xlsb"))
