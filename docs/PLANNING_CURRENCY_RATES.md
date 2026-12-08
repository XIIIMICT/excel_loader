# `planning_currency_rates` — planned currency rates from email

A fifth module (`MODULE_CODES`) that reads one email report and loads the
validated currency rates into `<schema>.planning_currency_rates` (`raw` in the
example config). The operational source is IMAP; a local folder mode exists for
deterministic tests. The loader still sends no e-mail: all notifications go
through the existing Pushgateway → Prometheus → Alertmanager route.

## Files

| File | Responsibility |
|---|---|
| `src/planning_currency_rates/subject.py` | Russian month grammar, target-month fallback |
| `src/planning_currency_rates/parser.py` | Body/attachment precedence, table match, `Decimal` validation |
| `src/planning_currency_rates/schema.py` | Target SQLAlchemy table; describes (never creates) `dict.currencies` |
| `src/planning_currency_rates/db.py` | One-query dictionary lookup, month-exists/advisory-lock load |
| `src/planning_currency_rates/runner.py` | Orchestration, typed errors, `ModuleOutcome`, logs |
| `src/html_tables.py` | Generic lxml HTML-table extraction (no currency rules) |
| `src/source_resolver.py` | Generic `resolve_email_message` / `EmailMessageSource` |

## Configuration

```toml
[planning_currency_rates]
schema = "raw"
users_to_grant = []

[planning_currency_rates.sources]
data_dir = "data/planning_currency_rates"  # required by SourcesConfig, unused for IMAP
source = "imap"
accept_html = true
imap_subject_pattern = "Плановые курсы валют на"
```

`accept_html` lives in the shared `SourcesConfig`, defaults to `false`, and is
compiled case-insensitively like all subject patterns. When false, the HTML body
is never exposed and existing attachment-only modules behave exactly as before.
`common.imap.host/user/password` are still required for any IMAP module.

## Email resolution (`source_resolver.resolve_email_message`)

- A single IMAP connection with `BODY.PEEK[]`: fetching never marks a message Seen.
- Reverse scan over the last `common.imap.scan_depth` messages; the newest
  subject match wins — including a body-only message with no attachments.
- No silent fallback to an older message: a malformed newest report fails the
  module.
- `EmailMessageSource` carries decoded subject, sender, `Message-ID`, the raw
  and parsed RFC `Date` header, the optional MIME HTML body, and downloadable
  attachments. Inline images/resources are excluded; an attached `.html` file
  is never treated as the body.
- The HTML body is selected with the stdlib API
  (`EmailMessage.get_body(preferencelist=("html",))`), not by blindly walking
  the MIME tree. `multipart/alternative`, `multipart/related`, single-part HTML,
  RFC 2047 headers and declared/unknown charsets are handled.
- Attachment temporary files stay readable for the resolver context and are
  removed on exit. IMAP `INTERNALDATE` is never fetched or used.
- The RFC `Date` header is normalized to `settings.app_timezone`; naive dates
  get that timezone, aware dates are converted. Invalid/missing headers are
  handled in the domain month fallback below.

## Target month

Subject grammar: `Плановые курсы валют на <месяц> <год>` (case-insensitive,
whitespace-normalized). All twelve Russian month names are accepted in
nominative and genitive forms (`декабрь` / `декабря`, …). `month` is stored as a
`date` equal to the first day of the selected month.

Precedence:

1. A valid subject month/year always wins over the email `Date` header.
2. A prefix match with a missing/invalid month or year → first day of the month
   following the sender-supplied RFC `Date` header (November → December 1,
   December → January 1 of the next year).
3. A missing/unparseable `Date` header → `datetime.now(settings.app_timezone)`
   and the same next-month rule. The chosen source (`subject` / `date_header` /
   `current_time`) is logged.

## Table recognition and precedence

The generic extractor `src/html_tables.py` returns a logical cell grid with
`rowspan`/`colspan` expanded, whitespace/NBSP/entity normalization, `<br>` as a
space, tolerant recovery of malformed HTML, and nested layout tables unwrapped.
It uses lxml with `no_network=True` and no entity/DTD resolution; lxml is a
direct runtime dependency in `pyproject.toml`/`uv.lock`. It reports `none`,
`single` or `ambiguous` candidates.

The domain parser recognizes the target table by a `Прогнозные курсы` heading
(possibly `colspan=2`) followed by a header row whose two logical columns are
`Валюта` and `Курс`. Precedence when `accept_html = true`:

1. Exactly one matching body table → parse and validate it.
2. A structurally recognized body table with bad values → fail the message;
   never hide it behind an attachment.
3. No target-format body table → inspect attachments (`.xlsx`/`.xlsm` via
   `excel_parser.load_openpyxl_workbook`, `.html`/`.htm` via the generic parser).
4. Several matching attachments, or several matching body tables → fail as
   ambiguous rather than merging or choosing one.
5. No table anywhere → source-format error.

Fully blank trailing rows are ignored; a partially populated row is an error.

## Rate validation (`Decimal` only)

Currency codes are uppercased ASCII three-letter codes. Duplicate codes in one
report are all reported together. Rates are parsed with `decimal.Decimal` after
normalizing `.`/`,` and unambiguous grouping whitespace/NBSP (`1 234,5000`
→ `1234.5000`); a value containing both separators is rejected. Rates must be
finite, strictly positive, fit `NUMERIC(18,4)` (max 14 integral digits) and have
at most four meaningful fractional digits — no silent rounding. Accepted values
are quantized to four decimals (`1.2` → `1.2000`). No binary `float` and no
pandas inference is involved. Errors name the row and code; full HTML/email
content is never logged.

## Database contract

Prerequisite (external, not owned by this module): `dict.currencies(id UUID,
str_code TEXT)` must exist and be readable by the loader role; creating the FK
also needs `REFERENCES` on that table. Production code never creates, seeds,
alters or grants on the dictionary.

Target table (schema from the module config):

| Column | Type | Notes |
|---|---|---|
| `id` | UUID | NOT NULL, generated per inserted row (not the PK) |
| `currency_id` | UUID | NOT NULL, FK `dict.currencies(id)`, part of the composite PK |
| `month` | DATE | NOT NULL, first day of target month, part of the composite PK |
| `rate` | NUMERIC(18,4) | NOT NULL, `> 0` (CHECK) |
| `created_at` | TIMESTAMPTZ | NOT NULL, `DEFAULT now()` |
| `updated_at` | TIMESTAMPTZ | NULL, no default |
| `deleted_at` | TIMESTAMPTZ | NULL, no default |

The primary key is composite `(currency_id, month)`; `id` is only a regular
NOT NULL UUID column. An existing table is inspected (columns, types,
nullability, `created_at` default, composite PK, FK and check constraints) and
an incompatible DDL fails with an actionable infrastructure error —
`create_all` is never assumed to migrate it.

All distinct currency codes are resolved in **one** `dict.currencies` query
matching `upper(btrim(str_code))`; the original dictionary value is never
modified. Unknown codes are collected and fail the whole report before any
mutation. Duplicate dictionary matches, a missing relation/permission or an
unavailable database are typed failures (dictionary/infrastructure), not
"unknown currency".

## Idempotency, reset and concurrency

- The whole email/table is parsed and validated before any DB write; all codes
  are resolved before any delete/insert.
- `postgres_session(settings)` is the only engine owner.
- In normal mode a transaction-scoped advisory lock (keyed by target table +
  month) serializes concurrent runs. If any row exists for the month —
  **including a soft-deleted one** — the run logs an idempotent skip and
  changes nothing.
- `--reset-month` physically `DELETE`s only that month's rows and bulk-inserts
  the replacement in the same transaction; a failed insert rolls back the old
  rows. `deleted_at` is not a reset mechanism while the composite primary key
  exists. Never `TRUNCATE`; other months are untouched.
- Schema/table creation is idempotent (`CreateSchema ... IF NOT EXISTS`,
  `create_all` restricted to the target table).
- `ModuleOutcome.tables_to_grant` returns the target table, so the existing
  post-actions handle `USAGE`/`SELECT` grants — no special-case code in `main`.

## CLI

`--reset-month` is a CLI-only boolean (not config). It is valid when
`planning_currency_rates` is explicitly selected, in a combined selection, or
when no module is selected (all five run); it is rejected with exit code `2`
when only unrelated modules are selected. `--module` repeats and legacy flags
still form a union. There is no SMTP flag, recipient config or sender-reply code.

## Errors, logs and monitoring

Typed errors: source (no matching email, no table, ambiguous), data (bad row,
invalid/duplicate code, invalid rate, unknown currency), dictionary (duplicate
dictionary code) and infrastructure (DB/permissions/incompatible DDL). Each
sets `has_errors=True`, produces a non-zero exit and pushes the failed module
status through the existing bounded `el_loader_module_status{module}` label.
Unexpected exceptions are logged once with a traceback at the module boundary.
There is no separate Prometheus client and no new alert rule: the generic run
failure alert covers this module.

Structured logs include safe fields only: module, non-sensitive source
reference, target month, parsed row count and typed error code. Never log full
HTML, full email content, credentials, recipient lists or rate values.
