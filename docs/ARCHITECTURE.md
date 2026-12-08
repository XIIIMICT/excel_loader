# Architecture (shared engine, config, sources, storage)

An Excel-to-PostgreSQL loader: the `el-loader` container (`compose.yaml`, `Dockerfile`) runs `python src/main.py` once, replaces the target tables' data (sales_op — only the selected months), then exits. PostgreSQL and Loki are external services; they are started inside this project only for local debugging (`just db-stand`, `just monitoring-stand`).


```
loader (src/main.py)
  ├── load_settings            config.toml + POSTGRES_HOST
  ├── _run_modules             quotes_nsi → quotes → pd → sales_op → planning_currency_rates
  ├── _run_post_actions        grants + REFRESH MATERIALIZED VIEW (per module)
  ├── _run_common_post_actions [[common.post_actions]] by run outcome
  └── _push_run_outcome_metrics run gauges to the Pushgateway (opt-in)
        │
        ├── PostgreSQL (asyncpg/SQLAlchemy) — target tables + el.excel_loader_sources_history
        └── sources: local (data_dir) or imap (email attachments; sales_op is local-only)
```

## Execution order and exit code

`src/main.py`:

1. `load_settings()` reads `config.toml`, applies CLI overrides (`--source`, plus sales_op-only `--force`/`--months`).
2. `configure_logging()` creates `logs/<timestamp>.log` (JSON Lines) and configures the console stream.
3. Modules run in a fixed order: `quotes_nsi`, `quotes`, `pd`, `sales_op`, `planning_currency_rates` (`_selected_modules`). Selection: repeated `--module <code>` unioned with the legacy `--quotes-nsi`/`--quotes`/`--pd`/`--sales-op`/`--planning-currency-rates` flags; with no selection — all five. `--force` and `--months` are sales_op-only; `--reset-month` is planning_currency_rates-only; a module-specific flag with that module not selected exits with code `2` before loading.
4. Module post-actions: `USAGE` on the schema, `SELECT` on tables/relations, `REFRESH MATERIALIZED VIEW`. A module with errors (`has_errors`) skips its post-actions.
5. Common post-actions (`[[common.post_actions]]`) run against the run outcome from `_module_run_outcome`: `success`, `partial_success` or `failure`; each action is selected by its own `run_on` (`always` also counts).
6. Run metrics are pushed to the Pushgateway when `METRICS_PUSHGATEWAY_URL` is set (see "Logs, metrics and alerts"). The loader itself sends no e-mail: error reports are delivered by the Alertmanager of the monitoring stack, which reacts to the pushed metrics — if the stack is unreachable, the failed push is logged (`ERROR`) to the run log file and no e-mail goes out.

Exit code `0` only when no module has errors/format changes and no post-action failed. Otherwise `1`; a settings-read failure — `2`.

## Configuration (`config.toml`)

`config.py`. TOML, `extra="forbid"`: an unknown key is a validation error. Relative paths (`log_dir`, `unloaded_data_dir`, `mock_data_dir`, `data_dir`, post-action `path`) resolve against the project root. The file is read as `utf-8-sig` (BOM tolerated).

- `[common]`: `log_dir`, `unloaded_data_dir`, `mock_data_dir`, `timezone` (empty/`null` → system), `[common.postgres]` (`host`/`port`/`user`/`password`/`db`/`schema`), `[common.imap]` (`host`/`port`/`user`/`password`/`mailbox`/`scan_depth`), `[[common.post_actions]]` (`path`, `run_on`).
- Module blocks `[quotes_nsi]`, `[quotes]`, `[pd]`, `[sales_op]`, `[planning_currency_rates]`: `schema`, `mviews_to_refresh`, `users_to_grant`, `[<module>.sources]`. A `before`-validator collects every non-`common` top-level block into `Settings.modules: dict[str, ModuleConfig]` (a direct `modules = {...}` value stays as-is); the required codes are declared once in `config.MODULE_CODES`. Code reads per-module data via `settings.modules[code]` (`schema_name`, `materialized_views` — bare names qualified by the module schema — `users_to_grant`, `sources`).
- `sources`: `data_dir` (required), `source = "local" | "imap"`, `file_pattern`, `imap_subject_pattern`. Regexes compile with `IGNORECASE`; their syntax is validated first.
- `mviews_to_refresh` — names `name` or `schema.name`; without a schema the module's `schema` is prepended. Duplicates and more than two parts are errors.
- External-service validation: if any module reads from IMAP, `common.imap.host/user/password` and that module's `imap_subject_pattern` are required. `[<module>.sources] accept_html` (default `false`) opts a module into receiving the selected message's MIME HTML body; it preserves attachment-only behavior for `quotes_nsi`/`quotes`/`pd`.
- Environment override: `POSTGRES_HOST` (when set) replaces `common.postgres.host`. There are no other env overrides.
- In Compose `./config.toml` is always mounted to `/app/config.toml`; `compose.yaml` sets `POSTGRES_HOST` (default `host.docker.internal`). `LOADER_CONFIG_PATH` is unused.

## Sources (local / IMAP)

`source_resolver.py`. Three modes:

- `resolve_source` — a single file: locally `data_dir / path`, or the first matching IMAP attachment.
- `resolve_all_pattern_sources` — all files of a folder by `file_pattern` (pattern loaders); locally `allow_empty=True` (empty → no `SourceFile`).
- `resolve_pattern_sources` — the same as above but without `allow_empty`.

Local mode: `data_dir` must exist, files are matched with `fullmatch` against `file_pattern` (default from the loader) and sorted by name (casefold). A missing required file is a `SourceError`.

IMAP mode: `IMAP4_SSL`, `common.imap.*`, the last `scan_depth` messages are scanned (in reverse); the subject is checked by `imap_subject_pattern.search`, attachments by `file_pattern.fullmatch` against the decoded name. Attachments are downloaded into a temp directory; `SourceFile.history_reference` for them is `imap/<original_name>`, else the file path. `SourceAuthError` — connection/authentication problems. `sales_op` does not use IMAP: its runner rejects a non-local source and walks local `YYYY-MM` month folders instead.

A fourth public resolver, `resolve_email_message`, is reusable by email-backed modules: it selects the newest subject-matching message (even without attachments), fetches it with `BODY.PEEK[]` so it is never marked Seen, and yields a frozen `EmailMessageSource` with decoded subject/sender/`Message-ID`, the sender-supplied RFC `Date` (parsed via `email.utils`), an optional MIME HTML body (only when `accept_html=true`, selected with `EmailMessage.get_body(preferencelist=("html",))`), and decoded downloadable attachments. Inline resources are not attachments; attached HTML files are never mistaken for the body. Temporary files live for the context and are removed on exit. IMAP `INTERNALDATE` is deliberately never fetched: the RFC `Date` header is the business-date fallback. See `docs/PLANNING_CURRENCY_RATES.md`.

"Not found" rules:
- a single dictionary — `WARNING` and skip (`warning_files`), not an error;
- a pattern loader with no files — `WARNING` and skip;
- a combined dictionary: missing parts are skipped with a warning; if no file is found at all — skip.

## Planning currency rates (email → `raw.planning_currency_rates`)

`src/planning_currency_rates/` (`subject.py`, `parser.py`, `schema.py`, `db.py`, `runner.py`) is the fifth module. The generic MIME/source layer stays in `source_resolver.py`; generic HTML-table extraction (lxml, no network, no external entities, rowspan/colspan expanded) lives in `src/html_tables.py`. The module owns the Russian month grammar, the `Прогнозные курсы`/`Валюта`/`Курс` table match, `Decimal` validation (no `float`), and body-first/attachment-fallback precedence. All failures flow through `ModuleOutcome.has_errors` → run outcome → Pushgateway/Alertmanager; there is no SMTP sender and no module-specific alert rule. The target table has a composite PK `(currency_id, month)` (no surrogate `id` column), a FK to external `dict.currencies(id)` (never created or seeded by this module), `NUMERIC(18,4)` rate and `created_at`/`updated_at` with `DEFAULT now()` (both NOT NULL, never inserted explicitly; `deleted_at` stays nullable with default `NULL`). Normal runs skip a month that already has rows; `--reset-month` physically replaces that month in one transaction behind an advisory lock. Full details: `docs/PLANNING_CURRENCY_RATES.md`.

## Shared dictionary engine

`dictionaries/base.py`, `dictionary_runner.py`. Three loader kinds, registries in `src/dictionaries/<module>_registry.py`:

| Kind | Meaning |
|---|---|
| `DictionaryLoader` | one file → one table |
| `CombinedDictionaryLoader` | a fixed set of files → one table (parts accumulate) |
| `PatternDictionaryLoader` | all folder files by pattern → one table |

Value frames are read through the pandas-native calamine engine (`excel_parser.EXCEL_ENGINE`; `python-calamine` reads `.xlsx`/`.xlsb` with the same values as the previous openpyxl/pyxlsb engines — value parity was verified over `mock_data/`, and the pyxlsb engine is deprecated in pandas). One `pandas.ExcelFile` handle serves the sheet names, the first-row probe and the value frame (`read_single_sheet_frame`), and the `baiinfo`/`argus_pdf` frame builders rebuild data with column slices instead of per-row `iterrows`/dicts; `sci` uses `pd.read_excel(handle, …)` (not the deprecated `ExcelFile.parse`) and `itertuples`. openpyxl stays for PD (fonts, `data_only=False`) and sales_op values (`read_only=True, keep_links=False`); the sales_op **inspection** (plan date for file selection) moved to calamine with an openpyxl fallback, while the parse path stays openpyxl (calamine trims trailing empty columns and applies number-format conversions, which would change the "first fully empty row" rule and the exact cell values — details in `docs/SALES_OP.md`); the sales_op spec reads via the direct pyxlsb API (python-calamine applies number-format conversions, e.g. dates→datetime, which could silently change the values the spec parser matches on, so neither `openpyxl` nor `pyxlsb` is removed from `pyproject.toml`). Workbook metadata comes from one shared `docProps/core.xml` reader (`excel_parser.read_core_properties` — the same zip part carries creator/lastModifiedBy and created/modified for every zip-based format): `read_workbook_metadata` no longer branches on suffix, accepts already-read `core_properties`, and sales_op derives `modified_at` from the helper instead of `properties.modified`.

**Backlog — PD single load.** PD reads the workbook twice (metadata by openpyxl, then values). A single-handle load was measured at ~0.96 s versus ~1.53 s for the current two-pass read over `mock_data/pd/pd.xlsx`, with identical output, but it touches the deferred-package recovery and is postponed; revisit it together with the PD parser (see `docs/PD.md`).

Each loader builds a `DictionaryPayload` via `build_dictionary_payload` (`excel_parser.py`): `table_reference`, `selected_frame`, `primary_key_columns`, `metadata` and optionally:

- `not_null_columns` — columns that cannot be `NULL` (in addition to the PK);
- `not_null_filtered_columns` — rows where **all** these columns are empty are skipped (after conversion; before — by raw text);
- `unique_columns` — duplicate-value check (single column; a repeat is an error with both coordinates);
- `column_kinds` — column type, default `text`;
- `column_aliases` — `{source_name: target_name}`; applied **before** all checks, so PK/NOT NULL/UNIQUE/`where`/`column_kinds` are expressed in target names; a missing source column or duplicated target names is an error;
- `where_columns` — `{column: expected_value}`; rows without a match (after `normalize_text_value`) are skipped;
- `column_converters` — `{column: callable}` instead of normal conversion (the callable itself is responsible for nullability);
- `dropped_columns` — columns not written to the table but used by `where`/`not_null_filtered`;
- `preserve_text_values` — for `text` columns keep the source string as is (no `strip`, no `-`/empty → `NULL`) — needed where the empty string and `-` are data.

Per-row order: `where` filter → skip a fully empty `not_null_filtered` row → convert each cell (converter or `convert_excel_value`) → skip `not_null_filtered` by converted values → PK duplicate check. The first PK/UNIQUE/required-field violation aborts the table load with an error and a cell coordinate.

After the payload is built: `inspect_storage` → `prepare_storage` when needed → `replace_table_rows`.

### Value conversion (`excel_parser.convert_excel_value`)

- Excel errors (`#NULL!`, `#DIV/0!`, `#VALUE!`, `#REF!`, `#NAME?`, `#NUM!`, `#N/A`, `#GETTING_DATA`) → `NULL` + `WARNING` (counted in `warning_count`). A loader that passes an `ExcelErrorWarnings` collector gets **one summary line per file** (count + first five coordinates) instead of a line per cell — `build_dictionary_payload` and `sales_op` do.
- `text`: basic normalization (`strip`, whitespace collapse), empty string and `-` → `NULL`; `preserve_text` disables this.
- `bool`: `bool` as is; empty/`None`/pandas `NaN` → `NULL` (nullable) or `false` (NOT NULL) — the missing-value check runs before the numeric one so `NaN` never becomes `true`; a number → `!= 0`; then the general rule below.
- `int`/`float`: spaces removed, `,` → `.`; a non-integer for `int` is an error.
- `date`/`datetime`: `datetime`/`date`/`pd.Timestamp` as is; a number — an Excel serial from `1899-12-30`; a string — `pd.to_datetime(dayfirst=True)`. Failure — `CellTypeConversionError` with a coordinate.
- Boolean text values: after `strip().lower()` — `y`/`yes`/`да` → `true`, `n`/`no`/`нет` → `false`, the other text `false` → `false`, everything else → `true`.
- General text normalization: `None`/`NaN` → `None`; whitespace collapsed; empty string and `-` → `None`.

### Column normalization in the dictionary engine

`dictionary_runner._normalize_payload_columns`: for columns in `columns_to_normalize` the value is converted to `capitalize` or `uppercase` (per `normalization_styles`), and the marker `(н/д)` → `NULL`. This is a separate pass on top of normal conversion.

### Cell coordinates and sheet names in errors

Errors and warnings must point at the real cell in the source workbook, not at a column position after selection/renaming. Two mechanisms carry that:

- `read_single_sheet_frame` attaches a `FrameOrigin` (`excel_parser.frame_origin`) to the frame via `DataFrame.attrs`: the sheet name, the 1-based header row and the original Excel letter of every column. `DataFrame.attrs` survives `loc`-slicing, `copy`, `rename` and `concat`, so `select_columns_between`/`select_columns_excluding_checks` keep the real letters. `build_dictionary_payload` uses the origin to compute `"<sheet>!<letter><row>"`; aliases re-key the origin letters so target names resolve too.
- Builders that concatenate several files or drop rows (`baiinfo`, `sci`, `argus_pdf`) pass `cell_locations` — a per-row mapping of column name to the original `"<sheet>!<cell>"` reference, built with `excel_parser.build_cell_locations`. These take precedence over the frame origin.

`build_dictionary_payload` threads the file (`source_name`) and the sheet into `CellTypeConversionError`, `RequiredCellValueError`, `DuplicateCellValueError` and `DuplicatePrimaryKeyError`, so a message reads like `quotes_nsi_argus_fc_exception.xlsb: dic!A2`. Coordinates are for diagnostics only — never stored in the database.

## Storage and DDL

`schema_definition.py`, `storage.py`, `postgres.py`.

- Types by `ColumnKind`: `text` → `TEXT`, `bool` → `BOOLEAN`, `date` → `DATE`, `datetime` → `TIMESTAMP`, `timestamp_tz` → `TIMESTAMPTZ`, `float` → `DOUBLE PRECISION`, `int` → `INTEGER`.
- `prepare_storage`: create the schema (`CREATE SCHEMA IF NOT EXISTS`), grant `USAGE` and `SELECT` to existing roles (`users_to_grant`), create the table if missing. The grants run through the shared connection-level helpers `grant_usage_on_schema` / `grant_select_on_table` (role-filtered via `POSTGRES_ROLE_EXISTS_SQL` in `storage.py`); table creation is an unconditional idempotent `create_all`.
- `replace_table_rows`: in one transaction `TRUNCATE` the target table → `align_table_structure` → insert rows → write source-history rows. Target tables are **replaced wholesale**, not appended to.
- `sales_op` uses the month-partitioned path instead (`sales_op/db.py: replace_month_rows`): `ensure_additive_table_structure` (create the table if missing, add only missing columns) → `DELETE` by the `doc_yearmonth` range → insert → history, all in one transaction. Existing columns are never dropped or altered; `created_at TIMESTAMPTZ NOT NULL DEFAULT now()` is the only extra physical column.
- `align_table_structure`: add missing columns, change type (`USING cast`), fix nullability, create/verify the PK, create missing single-column `UNIQUE` constraints; drop "retired" columns (`user_name`, `date_upload`, `date_modified`, plus `source_report_name` for `quotes_nsi_sources`).
- A mismatch between the existing PK and the expected one, or a PK where none is expected, is a `DatabaseOperationError`. A PK `IntegrityError` during insert is a `DuplicatePrimaryKeyError`.
- DDL must stay compatible with PostgreSQL 14: no `UNIQUE NULLS NOT DISTINCT` or features newer than 14.

## Source history

`source_history.py`. One row per successfully loaded file in `el.excel_loader_sources_history`: `loaded_at`, `src_file`, `dest_table`, `file_modified_at`, `file_modifier`. `file_modifier` is the workbook's `lastModifiedBy`/`creator`, read from `docProps/core.xml` (the same path for `.xlsx` and `.xlsb`); a missing timestamp falls back to the file mtime. The table is created/extended on every run; the retired `module` column is dropped. File metadata is not duplicated in the target tables.

## Post-actions, grants and materialized views

- `users_to_grant`: `USAGE` on the schema + `SELECT` on loaded tables and, for PD/sales_op, the analytic view. All grants go through the same `storage.py` helpers (engine-level wrappers in `postgres.py`); missing roles are skipped with a log entry, not treated as an error.
- `mviews_to_refresh`: `REFRESH MATERIALIZED VIEW` when the view exists; otherwise skip with a log entry. A refresh failure is a failed module post-action.
- `[[common.post_actions]]`: an arbitrary SQL file (`path`) executed after the module post-actions against the run outcome (`run_on`: `success`/`partial_success`/`always`). Example — `sql/post_actions/assign_object_owner.sql`.

## Logs, metrics and alerts

- `app_logging.py` attaches two handlers to the `excel_loader` logger. The `FileHandler` writes JSON Lines to `logs/<timestamp>.log` (one file per run) — this is the machine stream Alloy ships to Loki, so its fields stay stable. The `StreamHandler` writes a human-readable line to stderr (`2026-11-17 12:34:56 INFO     sales_op: …`), with ANSI colors only when stderr is a TTY; redirected output and `docker compose logs` stay plain. The module code is attached to both (`set_log_module`). At startup the folder is pruned: `.log` files older than `LOG_RETENTION_DAYS = 14` are removed (the folder grows unboundedly otherwise).
- **Container user and bind mounts.** The loader runs as **root** inside the container — a deliberate deviation from the non-root default: after a successful load it renames processed files in `./data`, and the previous `user: "${HOST_UID:-1000}:${HOST_GID:-1000}"` mapping turned those renames into permission errors on Linux. For the same reason `./data` is mounted read-write; `./config.toml` and `./mock_data/pd` stay read-only. Files created in `./logs` and `./unloaded_data` are owned by root on the host; if that matters, fix ownership after the run — do not widen permissions (777).
- The loader sends no e-mail of its own: run reports and error notifications are delivered by the Alertmanager of the monitoring stack (see below). Its own SMTP path (aiosmtplib) was removed together with the `common.smtp` config keys.
- `compose.yaml` forwards logs to `LOKI_URL` via Alloy; `infra/` holds the Alloy/Loki/Grafana/Prometheus/Alertmanager configs. The external service must be reachable at `LOKI_URL` (for example via a published host port). In the local mode `LOKI_URL=http://loki:3100` resolves by service name inside this very compose project; against the central DWH stack the value becomes `host.docker.internal:3100` (or the server address). The Alloy config stamps every log line with `app=excel_loader`, `job=excel_loader` and `env=<LOG_ENV>` (`LOG_ENV` from `.env`, `local` by default; set `prod` on the server).

**Port scheme (G2).** The three project stacks publish the same monitoring host ports (3000/3100/9090/9091/9093, Alloy 12345) and the central DWH stack uses the same set. They are **not started at the same time on one machine** — that is the documented contract, not an oversight; remap the published ports if you deliberately need two stands side by side.

**Two modes.** Local single-project (this repo, one compose project): `just monitoring-stand` brings up Loki, Grafana, Alloy, Prometheus, Pushgateway and Alertmanager, `just db-stand` — Postgres; nothing is shared with other projects. Central prod stack (DWH `infra/`): Prometheus/Alertmanager/Pushgateway live there for ALL apps, Loki is shared too, and this repo only runs its own stateless Alloy pushing to the shared `LOKI_URL` (the pushed run metrics go to the central Pushgateway via `METRICS_PUSHGATEWAY_URL`). The shared Loki config (`infra/loki/config.yaml`) and the Alertmanager entrypoint are kept byte-identical between the three stacks; the DWH `infra/check-drift.py` fails on drift.
- Retention is configurable per project with identical defaults: `LOKI_RETENTION=168h` (7 days, rendered with Loki's `-config.expand-env=true` — the `compactor` is what actually deletes chunks) and `PROMETHEUS_RETENTION=15d` (Prometheus container flag). Both are declared in `.env.example` and documented identically in the other two repos and the DWH stack.
- `infra/alloy/config.alloy` promotes `level`/`module` into labels and keeps `run_id` plus `exception` as Loki structured metadata (queryable, but not labels — a label per run would explode the index). Trace a run end to end: `{job="excel_loader"} | run_id="<run_id>"`.

### Metrics (opt-in, Pushgateway)

The loader is a batch CLI: it exits, so Prometheus cannot scrape it. When
`METRICS_PUSHGATEWAY_URL` is set (empty default in `compose.yaml`), the run
pushes the following series to the Pushgateway (`infra/compose.monitoring.yaml`).
A Pushgateway group is the unit of replacement: PUT replaces the whole group,
POST (`pushadd`) updates only the series it carries. The families therefore
live in three groups (`group` label in the grouping key, `instance` from
`METRICS_INSTANCE` or the host name):

| Group | Method | Metric | Type | Labels | Value |
|---|---|---|---|---|---|
| `run` | PUT every run | `el_loader_run_status` | Gauge | — | 0 success / 1 partial_success / 2 failure |
| `run` | PUT every run | `el_loader_run_duration_seconds` | Gauge | — | wall duration of the run |
| `run` | PUT every run | `el_loader_run_timestamp_seconds` | Gauge | — | Unix time of the push |
| `run` | PUT every run | `el_loader_stage_duration_seconds` | Histogram | `module`, `stage` | per-stage durations; buckets 0.01/0.05/0.1/0.25/0.5/1/2.5/5/15/30/60/120/300 s +Inf |
| `modules` | POST every run | `el_loader_module_status` | Gauge | `module` | 1 failed, 0 success; only selected modules |
| `last_success` | POST on full success | `el_loader_run_last_success_seconds` | Gauge | — | Unix time of the last fully successful run |
| `last_success` | POST on full success | `el_loader_run_success_seen` | Gauge | — | 1 once a full success has been pushed |

**Why three groups:** a failed run must not erase the last successful run or
the statuses of modules that did not run this time. `push_to_gateway` (PUT) is
used only for the run snapshot — it also removes stale stage buckets; the
other two groups use `pushadd_to_gateway` (POST), so their series survive
partial updates. `el_loader_run_success_seen` is the explicitly checkable flag
for "no successful run ever" — the alert fires when it is missing or when the
last success is older than 26 h. `METRICS_INSTANCE` isolates concurrent runs
and hosts: groups with different instance values never overwrite each other;
alerts and dashboards aggregate hosts with `max`. No unbounded label values
are introduced: `module` is one of `MODULE_CODES`, `stage` one of `STAGES`,
`instance` is set by the operator.

Each push replaces or updates its group at the Pushgateway; Prometheus (15 s
scrape, 15-day retention) keeps the run history. Push failures are logged ERROR
and never change the exit code.

**Stage durations** are collected in-process by `src/stage_metrics.py` and
registered into the same per-run push registry — no second endpoint, env var
or runtime dependency. Both labels are bounded: `module` is one of
`MODULE_CODES` (`quotes_nsi`, `quotes`, `pd`, `sales_op`, the same set as
`el_loader_module_status`) and `stage` is one of `parse`, `parse_sheet`,
`validate`, `load`, `commit`. No file path, date, table or sheet name is a
label. Stage meaning: `parse` — workbook(s) to in-memory rows; `parse_sheet` —
one workbook/sheet inside that parse (PD reads the first sheet, sales_op
parses one plan sheet per file; no sheet name label); `validate` — post-parse
checks (dictionary table validation, sales_op file selection/date checks, PD
metadata enrichment); `load` — SQL work inside the write transaction;
`commit` — from the end of the SQL work to the exit of the transaction
(history rows and commit). Because a bucket series is a Pushgateway snapshot,
`histogram_quantile` over it describes the **last run only**, not a rolling
baseline; `rate()` over these buckets is meaningless.

### Alerts and dashboards

- `infra/prometheus/alert-rules.yml`: `ExcelLoaderRunFailed`, `ExcelLoaderLastRunTooOld`, `ExcelLoaderNoSuccessfulRun` (all thresholds assume **daily** runs, 26 h), `ExcelLoaderStageP95Slow` (`histogram_quantile(0.95, …)` > 60 s for **10m**, warning; a slow *last run* because the histogram is a Pushgateway snapshot — raise the threshold if the regulated run legitimately takes longer), plus the full stack-self set with an `ExcelLoader` prefix — `ExcelLoaderPushgatewayDown`, `ExcelLoaderPrometheusSelfScrapeDown`, `ExcelLoaderLokiDown`, `ExcelLoaderAlertmanagerDown`, `ExcelLoaderGrafanaDown`. The project prefix is load-bearing: every project's rule file is copied into the central DWH `rules/` directory, where generic names would collide. Annotations are Russian (operator-facing) and point to the dashboard and the id to correlate (`run_id`).
- **Mail delivery — canonical description for this repo;** the other docs and `.env.example` point here. Alertmanager (`infra/alertmanager/`, port 9093) groups them (30 s wait, 4 h repeat) and delivers e-mail. Its config is **rendered from `.env` at container start** — edit `ALERT_SMTP_*`/`SUPPORT_MAIL`, then restart with `just monitoring-stand`. **Documented deviation:** Alertmanager sends plain SMTP to the local `smtp-relay` (port 25, private compose network); the relay (`juanluisbaptiste/postfix:1.11`) authenticates to the corporate SMTP over STARTTLS 587 using `SMTP_RELAY_*`. Hence `smtp_require_tls: false` for the internal hop only; port 465 (implicit TLS) remains incompatible. `ALERT_SMTP_USER` must equal the sender mailbox.
- Grafana (`infra/grafana/`): Loki datasource + Prometheus datasource + the provisioned dashboard `excel-loader-overview` (run status, duration, age of the last successful run, per-module statuses, warnings heatmap, warning/error log panel) plus two compact stage panels: p95 duration by `module`/`stage` (`histogram_quantile` over `el_loader_stage_duration_seconds_bucket`) and the per-stage observation count (`el_loader_stage_duration_seconds_count`). Dashboards come from git — edit the JSON, not the browser.
- `just monitoring-stand` starts the whole observability stack (Loki + Grafana + Alloy + Prometheus + Pushgateway + Alertmanager); logs are collected via the same stack.
