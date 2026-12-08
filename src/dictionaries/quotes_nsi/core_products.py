from typing import TYPE_CHECKING

from excel_parser import build_dictionary_payload, read_single_sheet_frame, select_columns_between

if TYPE_CHECKING:
    from pathlib import Path

    from config import Settings
    from dictionary_models import DictionaryPayload

PRIMARY_KEY_COLUMNS = ("source_code", "prod_version")
BOOLEAN_COLUMNS = ("rf_influence", "nc_influence", "fa_influence")
TABLE_NAME = "quotes_nsi_core_products"


def build_payload(settings: Settings, source_path: Path) -> DictionaryPayload:
    frame, metadata = read_single_sheet_frame(source_path, timezone=settings.app_timezone)
    selected_frame = select_columns_between(
        frame,
        start_column="source_code",
        end_column="rep_currency",
    )
    selected_columns = tuple(str(column) for column in selected_frame.columns)
    # The influence flags may be appended after rep_currency in the workbook;
    # select_columns_between only covers the historical source_code..rep_currency range.
    extra_columns = [
        column_name
        for column_name in BOOLEAN_COLUMNS
        if column_name not in selected_columns and column_name in {str(column) for column in frame.columns}
    ]
    if extra_columns:
        selected_frame = frame.loc[:, [*selected_columns, *extra_columns]].copy()
    return build_dictionary_payload(
        table_reference=settings.modules["quotes_nsi"].table_reference(TABLE_NAME),
        selected_frame=selected_frame,
        primary_key_columns=PRIMARY_KEY_COLUMNS,
        column_kinds={"rank": "int", **dict.fromkeys(BOOLEAN_COLUMNS, "bool")},
        not_null_columns=BOOLEAN_COLUMNS,
        metadata=metadata,
        source_name=str(source_path),
    )
