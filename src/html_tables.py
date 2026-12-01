"""
Generic HTML table extraction for email bodies and attachments.

This module knows nothing about currency rates: it turns HTML into a logical
cell grid that business parsers can inspect. The parser is deliberately
tolerant (``recover=True``) but never touches the network and never resolves
external entities or resources.

``rowspan``/``colspan`` are expanded into a rectangular grid, so a business
parser never sees a value shifted into the wrong column. Nested layout tables
that merely wrap a single table are unwrapped instead of being reported as a
second independent candidate.
"""

import html
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from lxml import etree  # ty: ignore[missing-module-member]  # compiled submodule, no stubs shipped
from lxml import html as lxml_html

if TYPE_CHECKING:
    from collections.abc import Iterator

MAX_SPAN = 1000
_WHITESPACE = re.compile(r"\s+")

_TABLE_STATUS_VALUES = Literal["none", "single", "ambiguous"]


@dataclass(frozen=True, slots=True)
class HtmlCell:
    """One logical cell with its position in the expanded grid."""

    text: str
    row: int
    column: int
    rowspan: int
    colspan: int


@dataclass(frozen=True, slots=True)
class HtmlTable:
    """A rectangular grid of cells; every row has the same number of cells."""

    cells: tuple[HtmlCell, ...]
    width: int

    @property
    def rows(self) -> tuple[tuple[HtmlCell, ...], ...]:
        return tuple(self.cells[index : index + self.width] for index in range(0, len(self.cells), self.width))

    @property
    def text_rows(self) -> tuple[tuple[str, ...], ...]:
        return tuple(tuple(cell.text for cell in row) for row in self.rows)


@dataclass(frozen=True, slots=True)
class HtmlTableCandidates:
    """Extraction outcome: the status controls body-first vs attachment fallback."""

    status: _TABLE_STATUS_VALUES
    tables: tuple[HtmlTable, ...]


def extract_html_tables(html_source: str) -> HtmlTableCandidates:
    """Parse HTML into candidate tables without any network or entity resolution."""
    parser = lxml_html.HTMLParser(
        encoding="utf-8",
        recover=True,
        no_network=True,
        huge_tree=False,
    )
    document = lxml_html.fromstring(html_source, parser=parser)
    tables = tuple(_table_candidates(document))
    if not tables:
        return HtmlTableCandidates(status="none", tables=())
    if len(tables) > 1:
        return HtmlTableCandidates(status="ambiguous", tables=tables)
    return HtmlTableCandidates(status="single", tables=tables)


def _table_candidates(document: etree._Element) -> Iterator[HtmlTable]:
    for element in document.iter("table"):
        if _is_wrapper_table(element):
            continue
        table = _build_table(element)
        if table is not None:
            yield table


def _is_wrapper_table(element: etree._Element) -> bool:
    """Check whether a table is a one-cell wrapper around another table."""
    rows = element.xpath("./tr | ./tbody/tr | ./thead/tr | ./tfoot/tr")
    if len(rows) != 1:
        return False
    cells = rows[0].xpath("./td | ./th")
    if len(cells) != 1:
        return False
    return bool(cells[0].xpath(".//table"))


def _build_table(element: etree._Element) -> HtmlTable | None:
    grid: list[list[HtmlCell | None]] = []
    row_index = 0
    for row_element in element.xpath("./tr | ./tbody/tr | ./thead/tr | ./tfoot/tr"):
        row_cells = row_element.xpath("./td | ./th")
        if not row_cells:
            continue
        while row_index >= len(grid):
            grid.append([])
        column_index = 0
        for cell_element in row_cells:
            while column_index < len(grid[row_index]) and grid[row_index][column_index] is not None:
                column_index += 1
            _place_cell(grid, cell_element, row_index, column_index)
            column_index += _span(cell_element.get("colspan"))
        row_index += 1
    return _finish_table(grid)


def _place_cell(
    grid: list[list[HtmlCell | None]],
    element: etree._Element,
    row_index: int,
    column_index: int,
) -> None:
    rowspan = _span(element.get("rowspan"))
    colspan = _span(element.get("colspan"))
    cell = HtmlCell(
        text=_cell_text(element),
        row=row_index,
        column=column_index,
        rowspan=rowspan,
        colspan=colspan,
    )
    for row_offset in range(rowspan):
        target_row = row_index + row_offset
        while target_row >= len(grid):
            grid.append([])
        for column_offset in range(colspan):
            target_column = column_index + column_offset
            while target_column >= len(grid[target_row]):
                grid[target_row].append(None)
            grid[target_row][target_column] = cell


def _finish_table(grid: list[list[HtmlCell | None]]) -> HtmlTable | None:
    if not grid:
        return None
    width = max(len(row) for row in grid)
    if width == 0:
        return None
    for row in grid:
        while len(row) < width:
            row.append(HtmlCell(text="", row=len(grid) - 1, column=len(row), rowspan=1, colspan=1))
    cells = tuple(cell for row in grid for cell in row if cell is not None)
    return HtmlTable(cells=cells, width=width)


def _span(raw_value: str | None) -> int:
    if raw_value is None:
        return 1
    try:
        value = int(raw_value.strip())
    except ValueError:
        return 1
    return value if 1 <= value <= MAX_SPAN else 1


def _cell_text(element: etree._Element) -> str:
    fragments: list[str] = []

    def collect(node: etree._Element, *, include_tail: bool) -> None:
        if node.tag == "br":
            fragments.append(" ")
        if node.text:
            fragments.append(node.text)
        for child in node:
            if child.tag == "table":
                # A nested layout table is not part of this cell's text.
                continue
            collect(child, include_tail=True)
        if include_tail and node.tail:
            fragments.append(node.tail)

    collect(element, include_tail=False)
    return _WHITESPACE.sub(" ", html.unescape("".join(fragments)).replace("\xa0", " ")).strip()
