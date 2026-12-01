"""Generic HTML table extraction: spans, nesting, tolerance and no-network safety."""

from html_tables import HtmlTable, extract_html_tables


def _single_table(html: str) -> HtmlTable:
    result = extract_html_tables(html)
    assert result.status == "single", result.status
    return result.tables[0]


def test_parses_two_column_table_with_merged_heading() -> None:
    table = _single_table(
        """
        <table><tr><td colspan="2">Прогнозные&nbsp;курсы</td></tr>
        <tr><td><b>Валюта</b></td><td><span>Курс</span></td></tr>
        <tr><td>EUR</td><td>100,5000</td></tr></table>
        """,
    )

    assert table.text_rows == (
        ("Прогнозные курсы", "Прогнозные курсы"),
        ("Валюта", "Курс"),
        ("EUR", "100,5000"),
    )
    assert table.width == 2


def test_nested_inline_tags_and_br_are_normalized() -> None:
    table = _single_table("<table><tr><td>EUR<br><b>123</b></td><td>1&nbsp;234.5000</td></tr></table>")

    assert table.text_rows == (("EUR 123", "1 234.5000"),)


def test_rowspan_and_colspan_expand_into_a_rectangular_grid() -> None:
    table = _single_table(
        """
        <table>
          <tr><td rowspan="2">A</td><td>B</td><td>C</td></tr>
          <tr><td colspan="2">D</td></tr>
        </table>
        """,
    )

    assert table.text_rows == (("A", "B", "C"), ("A", "D", "D"))


def test_nested_layout_table_is_not_counted_twice() -> None:
    result = extract_html_tables(
        """
        <table><tr><td>
          <table><tr><td>Валюта</td><td>Курс</td></tr><tr><td>USD</td><td>1.0000</td></tr></table>
        </td></tr></table>
        """,
    )

    assert result.status == "single"
    assert result.tables[0].text_rows == (("Валюта", "Курс"), ("USD", "1.0000"))


def test_unrelated_tables_are_ambiguous_candidates() -> None:
    result = extract_html_tables("<table><tr><td>A</td></tr></table><table><tr><td>B</td></tr></table>")

    assert result.status == "ambiguous"
    assert len(result.tables) == 2


def test_no_table_returns_none_status() -> None:
    assert extract_html_tables("<div>no tables here</div>").status == "none"


def test_empty_table_is_ignored() -> None:
    assert extract_html_tables("<table></table>").status == "none"


def test_malformed_but_recoverable_html_is_parsed() -> None:
    table = _single_table("<table><tr><td>A<td>B<tr><td>C</table>")

    assert any("A" in row for row in table.text_rows)


def test_external_resources_are_never_resolved() -> None:
    # An external entity declaration must not be fetched or expanded.
    result = extract_html_tables(
        '<!DOCTYPE html [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><table><tr><td>&xxe;</td></tr></table>',
    )

    assert result.status == "single"
    assert "/etc/passwd" not in result.tables[0].text_rows[0][0]
