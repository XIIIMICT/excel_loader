"""Generic email-message resolution tests with a stub IMAP connection (no network)."""

from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from typing import TYPE_CHECKING

from config import Settings
from planning_currency_rates.runner import _resolve_message
from source_resolver import (
    _decode_email_message,
    _is_attachment_part,
    _parse_email_date,
    resolve_email_message,
)

if TYPE_CHECKING:
    import pytest


class _StubImap:
    def __init__(self, messages: list[bytes], *, fetched: list[str]) -> None:
        self.messages = messages
        self.fetched = fetched
        self.closed = False
        self.logged_out = False
        self.selected: str | None = None
        self.logged_in: tuple[str, str] | None = None

    def login(self, user: str, password: str) -> None:
        self.logged_in = (user, password)

    def select(self, mailbox: str) -> None:
        self.selected = mailbox

    def search(self, _charset: str, _criteria: str) -> tuple[str, list[bytes]]:
        return "OK", [b" ".join(str(index + 1).encode() for index in range(len(self.messages)))]

    def fetch(self, message_id: str, query: str) -> tuple[str, list[object]]:
        assert query == "(BODY.PEEK[])"
        self.fetched.append(message_id)
        return "OK", [(b"1 BODY[]", self.messages[int(message_id) - 1])]

    def close(self) -> None:
        self.closed = True

    def logout(self) -> None:
        self.logged_out = True


def _settings(monkeypatch: pytest.MonkeyPatch, imap: _StubImap, *, accept_html: bool = True) -> Settings:
    module = Settings.model_validate(
        {
            "common": {
                "imap": {"host": "imap.example.com", "user": "u", "password": "p"},
                "timezone": "UTC",
            },
            **{
                code: {"schema": "raw", "sources": {"data_dir": "data"}}
                for code in (
                    "quotes_nsi",
                    "quotes",
                    "pd",
                    "sales_op",
                    "planning_currency_rates",
                )
            },
        },
    )
    module.modules["planning_currency_rates"].sources.accept_html = accept_html
    module.modules["planning_currency_rates"].sources.source = "imap"
    module.modules["planning_currency_rates"].sources.imap_subject_pattern = "Плановые курсы валют на"
    monkeypatch.setattr("source_resolver.imaplib.IMAP4_SSL", lambda *_args: imap)
    return module


def _message_html() -> bytes:
    message = EmailMessage(policy=policy.default)
    message["Subject"] = "Плановые курсы валют на декабрь 2025"
    message["From"] = "sender@example.com"
    message["Message-ID"] = "<abc@example.com>"
    message["Date"] = format_datetime(datetime(2026, 11, 30, 12, tzinfo=UTC))
    message.set_content("plain text")
    message.add_alternative("<html><table><tr><td>Валюта</td></tr></table></html>", subtype="html")
    return message.as_bytes()


def test_html_body_exposed_only_when_accept_html_is_true(monkeypatch: pytest.MonkeyPatch) -> None:
    imap = _StubImap([_message_html()], fetched=[])
    settings = _settings(monkeypatch, imap, accept_html=True)

    with resolve_email_message(
        settings,
        source_config=settings.modules["planning_currency_rates"].sources,
        timezone=UTC,
    ) as source:
        assert source.html_body is not None
        assert "<table>" in source.html_body
        assert source.subject == "Плановые курсы валют на декабрь 2025"
        assert source.date_value is not None

    settings.modules["planning_currency_rates"].sources.accept_html = False
    with resolve_email_message(
        settings,
        source_config=settings.modules["planning_currency_rates"].sources,
        timezone=UTC,
    ) as source:
        assert source.html_body is None


def test_newest_matching_message_wins_even_without_attachments(monkeypatch: pytest.MonkeyPatch) -> None:
    older = EmailMessage(policy=policy.default)
    older["Subject"] = "Плановые курсы валют на ноябрь 2025"
    older.set_content("old")
    imap = _StubImap([older.as_bytes(), _message_html()], fetched=[])
    settings = _settings(monkeypatch, imap)

    with resolve_email_message(
        settings,
        source_config=settings.modules["planning_currency_rates"].sources,
        timezone=UTC,
    ) as source:
        assert source.subject == "Плановые курсы валют на декабрь 2025"
    assert imap.fetched == ["2"]  # newest matching message first, BODY.PEEK[]


def test_body_only_message_is_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    imap = _StubImap([_message_html()], fetched=[])
    settings = _settings(monkeypatch, imap)

    with resolve_email_message(
        settings,
        source_config=settings.modules["planning_currency_rates"].sources,
        timezone=UTC,
    ) as source:
        assert source.attachments == ()
        assert source.html_body is not None


def test_inline_image_is_not_an_attachment() -> None:
    message = EmailMessage(policy=policy.default)
    message.set_content("body")
    message.add_related("<html><body><img src='cid:img'></body></html>", subtype="html")
    message.add_related(b"binary", maintype="image", subtype="png", cid="<img>", filename="logo.png")

    inline = [part for part in message.walk() if part.get_content_disposition() == "inline"]
    assert inline
    assert all(not _is_attachment_part(part) for part in inline)


def test_attached_html_file_is_not_the_body(monkeypatch: pytest.MonkeyPatch) -> None:
    message = EmailMessage(policy=policy.default)
    message["Subject"] = "Плановые курсы валют на декабрь 2025"
    message.set_content("plain")
    message.add_attachment("<table><tr><td>attached</td></tr></table>", filename="rates.html", subtype="html")
    imap = _StubImap([message.as_bytes()], fetched=[])
    settings = _settings(monkeypatch, imap)

    with resolve_email_message(
        settings,
        source_config=settings.modules["planning_currency_rates"].sources,
        timezone=UTC,
    ) as source:
        assert source.html_body is None
        assert [item.original_name for item in source.attachments] == ["rates.html"]


def test_temporary_attachments_are_readable_inside_context_and_removed_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = EmailMessage(policy=policy.default)
    message["Subject"] = "Плановые курсы валют на декабрь 2025"
    message.set_content("plain")
    message.add_attachment(b"xlsx-bytes", maintype="application", subtype="vnd.ms-excel", filename="rates.xlsx")
    imap = _StubImap([message.as_bytes()], fetched=[])
    settings = _settings(monkeypatch, imap)

    with resolve_email_message(
        settings,
        source_config=settings.modules["planning_currency_rates"].sources,
        timezone=UTC,
    ) as source:
        path = Path(source.attachments[0].path)
        assert path.read_bytes() == b"xlsx-bytes"
    assert not path.exists()


def test_rfc2047_header_and_unknown_charset_are_handled() -> None:
    raw = (
        "Subject: =?utf-8?b?0J/RgNC40LLQtdGC?=\r\n"
        "Content-Type: text/html; charset=unknown-charset\r\n"
        "Content-Transfer-Encoding: quoted-printable\r\n"
        "MIME-Version: 1.0\r\n"
        "\r\n"
        "=D0=9F=D1=80=D0=B8=D0=B2=D0=B5=D1=82"
    ).encode("ascii")
    message = message_from_bytes(raw, policy=policy.default)
    source = _decode_email_message(message, timezone=UTC, temp_dir=Path(), accept_html=True)

    assert source.subject == "Привет"
    assert source.html_body == "Привет"


def test_invalid_date_header_is_none() -> None:
    assert _parse_email_date("not a date", timezone=UTC) is None
    assert _parse_email_date(None, timezone=UTC) is None
    assert _parse_email_date("30 Nov 2026 12:00:00", timezone=UTC) == datetime(2026, 11, 30, 12, tzinfo=UTC)


def test_imap_connection_is_closed_after_context(monkeypatch: pytest.MonkeyPatch) -> None:
    imap = _StubImap([_message_html()], fetched=[])
    settings = _settings(monkeypatch, imap)

    with resolve_email_message(
        settings,
        source_config=settings.modules["planning_currency_rates"].sources,
        timezone=UTC,
    ):
        pass

    assert imap.closed
    assert imap.logged_out
    assert imap.selected == "INBOX"
    assert imap.logged_in == ("u", "p")


def test_local_mode_uses_html_fixture(tmp_path: Path) -> None:
    settings = Settings.model_validate(
        {
            "common": {"timezone": "UTC"},
            **{
                code: {"schema": "raw", "sources": {"data_dir": "data"}}
                for code in (
                    "quotes_nsi",
                    "quotes",
                    "pd",
                    "sales_op",
                    "planning_currency_rates",
                )
            },
        },
    )
    (tmp_path / "rates.html").write_text("<html></html>", encoding="utf-8")
    settings.modules["planning_currency_rates"].sources.data_dir = tmp_path
    settings.modules["planning_currency_rates"].sources.source = "local"

    message = _resolve_message(settings, settings.modules["planning_currency_rates"])

    assert message.html_body == "<html></html>"
