# sqlserver-to-postgres-migration

[![CI](https://github.com/CaiqueMilhomem/sqlserver-to-postgres-migration/actions/workflows/ci.yml/badge.svg)](https://github.com/CaiqueMilhomem/sqlserver-to-postgres-migration/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A reliable, **validated** SQL Server → PostgreSQL migration, end to end: schema conversion,
batched idempotent loading, incremental sync and automated proof that the data arrived intact.

```bash
docker compose up -d
uv sync
uv run sql2pg run-all
```

## Results

Measured with the three commands above on fresh containers (laptop: Core i5-1135G7, 8 GB RAM,
Docker Desktop). Full numbers in [Detailed results](#detailed-results).

| What | Result |
|---|---|
| Rows migrated | **505,114** across 4 tables |
| Full load (incl. index + FK build) | **23.0 s**, ~22,000 rows/s |
| Validation (counts + checksums + samples, both sides) | **14.4 s**, **PASS** on every table |
| Incremental load after `simulate-changes` | **249 rows** read (only the delta) in 0.33 s |
| Full load re-run | **0 rows written** (idempotent) |
| Tests | 84 unit + 6 integration, green in CI on SQL Server 2022 + PostgreSQL 16 |

**Corruption demo.** Three rows were tampered with directly in PostgreSQL: a `DECIMAL` off by
0.01, a changed city and a deleted order item.

- `sql2pg validate` **failed (exit code 1) and pinpointed all three**: `orders` 4242
  `total_amount` 1628.01 → 1628.02, `customers` 777 `city`, `order_items` 123456 missing.
- `sql2pg load --full` **repaired exactly those rows** (2 updated, 1 inserted, 505,190 unchanged)
  and validation passed again.

Reports from that run: [metrics](docs/sample-reports/run_metrics.md) ·
[validation PASS](docs/sample-reports/validation_report_pass.md) ·
[validation FAIL (corruption demo)](docs/sample-reports/validation_report_fail.md)

---

## The problem

Moving off SQL Server is rarely blocked by the `COPY` itself. The hard parts are:

- **Silent type drift.** `DATETIME2(7)` has 100 ns ticks, PostgreSQL stops at microseconds.
  `UNIQUEIDENTIFIER`, `BIT`, `NVARCHAR(MAX)`, `TINYINT` (unsigned!) and `MONEY` all need an
  explicit decision. Drivers make it worse: pymssql, for example, binds `datetime` parameters
  with **millisecond** precision.
- **Re-runs.** Loads fail halfway. Running a load twice must not duplicate data.
- **Cut-over windows.** The source keeps changing during the migration. You need an
  incremental sync that picks up only the delta.
- **Trust.** "The job finished" is not proof. Stakeholders need evidence that every row and
  every value matches, and when something doesn't, exactly *which* row and column.

This project solves those four problems on a realistic sales schema and shows the numbers.

## What it demonstrates

| Capability | How |
|---|---|
| Schema conversion | Reflects SQL Server catalog views → typed models → idempotent PostgreSQL DDL. Type rules live in [`type_mapping.py`](src/sql2pg/type_mapping.py) with 45 unit tests. |
| Batched, idempotent load | Stream → `COPY` into a temp staging table → `INSERT … ON CONFLICT DO UPDATE … WHERE IS DISTINCT FROM`. Configurable batch size. |
| Incremental sync | Per-table watermark on `UpdatedAt`, stored in SQL Server's native 100 ns precision. |
| Validation | Row counts, per-table checksums over a canonical row encoding, drill-down to the exact key/column, random sampling. Markdown + JSON report. |
| Observability | Structured logs (console or JSON via `structlog`), run metrics (time and rows/s per step and per table). |
| Engineering hygiene | `uv`, `ruff`, `pytest` (unit + integration against real databases), GitHub Actions with SQL Server and PostgreSQL service containers. |

## Architecture

```mermaid
flowchart LR
    subgraph SRC["SQL Server 2022 (source)"]
        T1[(dbo.Customers<br/>dbo.Products<br/>dbo.Orders<br/>dbo.OrderItems)]
    end

    subgraph CLI["sql2pg (Python CLI)"]
        SEED[seed<br/>Faker + OPENJSON]
        SCHEMA[migrate-schema<br/>reflect, map types, DDL]
        LOAD[load<br/>batched · idempotent · incremental]
        VAL[validate<br/>counts · checksums · samples]
        SIM[simulate-changes]
    end

    subgraph TGT["PostgreSQL 16 (target)"]
        T2[(customers<br/>products<br/>orders<br/>order_items)]
        STATE[(_sql2pg_state<br/>watermarks)]
    end

    REP[["reports (markdown + JSON)"]]

    SEED --> T1
    SIM --> T1
    T1 -- "catalog views" --> SCHEMA --> T2
    T1 -- "stream rows with UpdatedAt in (lo, hi]" --> LOAD
    LOAD -- "COPY, staging, upsert" --> T2
    LOAD <--> STATE
    T1 --> VAL
    T2 --> VAL
    VAL --> REP
    LOAD --> REP
```

How one table is loaded:

```mermaid
sequenceDiagram
    participant L as loader
    participant S as SQL Server
    participant P as PostgreSQL
    L->>P: read watermark (lo) from _sql2pg_state
    L->>S: hi = CONVERT(varchar, MAX(UpdatedAt), 121)
    L->>S: SELECT rows with UpdatedAt in (lo, hi] ORDER BY pk
    loop every batch_size rows
        S-->>L: batch
        L->>P: COPY batch into temp staging table
        L->>P: INSERT ... ON CONFLICT (pk) DO UPDATE ... WHERE IS DISTINCT FROM
        L->>P: COMMIT
    end
    L->>P: setval(identity sequence, max(pk))
    L->>P: save watermark = hi
    Note over L,P: after all tables, CREATE INDEX and ADD FOREIGN KEY (idempotent)
```

## Quick start

**Prerequisites:** Docker (Docker Desktop on Windows/macOS) and [uv](https://docs.astral.sh/uv/)
(`pip install uv` works). uv installs the right Python version for you.

```bash
docker compose up -d     # SQL Server 2022 + PostgreSQL 16
uv sync                  # create .venv with all dependencies
uv run sql2pg run-all    # seed (first run) → migrate-schema → load → validate
```

`run-all` waits for SQL Server to finish booting (first start takes ~30–60 s), seeds ~500k rows
if the source is empty, migrates, loads, validates and writes:

- `reports/validation_report.md` (+ `.json`)
- `reports/run_metrics.md` (+ `.json`)

Running it again is safe: it skips the seed, loads incrementally (0 rows) and validates again.

No `.env` is needed for the local setup; every setting has a default that matches
`docker-compose.yml`. Copy [`.env.example`](.env.example) to `.env` to change anything
(credentials, ports, `BATCH_SIZE`, `SEED_SCALE`, `LOG_FORMAT=json`, …).

### CLI

| Command | What it does |
|---|---|
| `sql2pg seed [--scale 1.0] [--force]` | Create the source schema and generate synthetic data (deterministic). |
| `sql2pg migrate-schema [--drop]` | Convert the schema and create tables + primary keys on PostgreSQL. |
| `sql2pg load [--batch-size N] [--full]` | Copy data. Incremental after the first run; `--full` re-reads everything (still idempotent). Builds indexes/FKs at the end. |
| `sql2pg validate [--sample-size N]` | Compare counts, checksums and samples; write the report. **Exit code 1 on any difference** (CI/cut-over gate). |
| `sql2pg simulate-changes` | Update 50 customers, 20 products, 100 orders and insert 25 orders with items on the source. |
| `sql2pg run-all [--reseed] [--full] [--batch-size N]` | The whole pipeline, with metrics. |

Global options: `--log-format console|json`, `--log-level DEBUG|INFO|…`.

## Detailed results

Measured with the three commands above on fresh containers.
Laptop: Intel Core i5-1135G7 (4 cores / 8 threads), 8 GB RAM, Windows 11, Docker Desktop
(4 GB for containers), Python 3.12, `BATCH_SIZE=10000`.

| Step | Time | Rows | Rows/s |
|---|---:|---:|---:|
| connect (SQL Server first boot) | 48.3 s | — | — |
| seed (generate + insert into SQL Server) | 36.9 s | 505,114 | 13,676 |
| migrate-schema | 2.6 s | — | — |
| **load (full, incl. index/FK build)** | **23.0 s** | **505,114** | **21,971** |
| **validate (both sides)** | **14.4 s** | 1,010,228 | 70,296 |
| **total** | **125.2 s** | | |

| Table | Rows | Load time | Rows/s |
|---|---:|---:|---:|
| `customers` | 20,000 | 1.14 s | 17,513 |
| `products` | 5,000 | 0.34 s | 14,535 |
| `orders` | 120,000 | 6.89 s | 17,419 |
| `order_items` | 360,114 | 13.02 s | 27,656 |

Numbers will vary by machine; `reports/run_metrics.md` is regenerated on every `run-all`.

### Incremental sync: only the delta is read

```bash
uv run sql2pg simulate-changes
# Updated 50 customers, 20 products, 100 orders; inserted 25 orders with 54 items.
uv run sql2pg load
```

```text
                          Load (0.33 s, 750 rows/s)
| Table       | Mode        | Read | Inserted | Updated | Unchanged |
|-------------+-------------+------+----------+---------+-----------|
| customers   | incremental |   50 |        0 |      50 |         0 |
| products    | incremental |   20 |        0 |      20 |         0 |
| orders      | incremental |  125 |       25 |     100 |         0 |
| order_items | incremental |   54 |       54 |       0 |         0 |
```

249 of ~505k rows read: exactly what changed. A second `load` right after reads **0** rows, and
`validate` passes.

### Idempotency: re-running a full load writes nothing

`uv run sql2pg load --full` re-reads all 505k rows and reports
`inserted 0 · updated 0 · unchanged 505,193`. The `IS DISTINCT FROM` guard means identical rows
are not rewritten, so re-runs don't create dead tuples or bloat.

### Validation catches and pinpoints corruption

To prove the validation isn't a rubber stamp, three rows were tampered with directly in
PostgreSQL (one changed `DECIMAL`, one changed string, one deleted row).
[`validation_report_fail.md`](docs/sample-reports/validation_report_fail.md):

| Table | Source rows | Target rows | Count | Checksum | Result |
|---|---:|---:|:-:|:-:|:-:|
| `customers` | 20,000 | 20,000 | ✅ | ❌ | ❌ |
| `products` | 5,000 | 5,000 | ✅ | ✅ | ✅ |
| `orders` | 120,025 | 120,025 | ✅ | ❌ | ❌ |
| `order_items` | 360,168 | 360,167 | ❌ | ❌ | ❌ |

| Table | Key | Column | Source | Target |
|---|---|---|---|---|
| customers | 777 | `city` | `'Hofgeismar'` | `'Sao Paulo'` |
| orders | 4242 | `total_amount` | `'1628.01'` | `'1628.02'` |
| order_items | 123456 | `<row>` | present | missing |

`validate` exited with code 1. A subsequent `load --full` repaired exactly those three rows
(`updated 1 / updated 1 / inserted 1`, everything else unchanged), and validation passed again.

## Type mapping

Implemented in [`src/sql2pg/type_mapping.py`](src/sql2pg/type_mapping.py), tested in
[`tests/test_type_mapping.py`](tests/test_type_mapping.py). Every target column also gets a
`COMMENT` recording its source type, so the mapping stays auditable inside the database.

| SQL Server | PostgreSQL | Notes |
|---|---|---|
| `BIT` | `BOOLEAN` | |
| `TINYINT` | `SMALLINT` | TINYINT is unsigned (0–255); PostgreSQL has no 1-byte int |
| `SMALLINT` / `INT` / `BIGINT` | `SMALLINT` / `INTEGER` / `BIGINT` | `IDENTITY` → `GENERATED BY DEFAULT AS IDENTITY` |
| `DECIMAL(p,s)` / `NUMERIC(p,s)` | `NUMERIC(p,s)` | exact |
| `MONEY` / `SMALLMONEY` | `NUMERIC(19,4)` / `NUMERIC(10,4)` | avoids PostgreSQL's locale-dependent `money` |
| `FLOAT(≤24)` / `FLOAT` / `REAL` | `REAL` / `DOUBLE PRECISION` / `REAL` | |
| `CHAR(n)` / `NCHAR(n)` | `CHAR(n)` | |
| `VARCHAR(n)` / `NVARCHAR(n)` | `VARCHAR(n)` | lengths are characters on both sides |
| `VARCHAR(MAX)` / `NVARCHAR(MAX)` / `TEXT` / `NTEXT` | `TEXT` | |
| `UNIQUEIDENTIFIER` | `UUID` | |
| `DATE` | `DATE` | |
| `DATETIME` | `TIMESTAMP(3)` | |
| `SMALLDATETIME` | `TIMESTAMP(0)` | |
| `DATETIME2(p)` | `TIMESTAMP(min(p,6))` | **p = 7 is lossy:** the 100 ns digit is truncated (flagged in the report) |
| `DATETIMEOFFSET(p)` | `TIMESTAMPTZ` | normalized to UTC, original offset not preserved (flagged) |
| `TIME(p)` | `TIME(min(p,6))` | |
| `BINARY` / `VARBINARY` / `IMAGE` | `BYTEA` | |
| `ROWVERSION` / `TIMESTAMP` | `BYTEA` | SQL Server `TIMESTAMP` is a row version, not a date |
| `XML` | `XML` | |
| `SQL_VARIANT`, `HIERARCHYID`, `GEOGRAPHY`, `GEOMETRY` | — | raises `UnsupportedTypeError`: needs a human decision |

Defaults are translated too: `GETDATE()` → `LOCALTIMESTAMP`, `SYSUTCDATETIME()` →
`now() AT TIME ZONE 'utc'`, `NEWID()` → `gen_random_uuid()`, `((1))` on a `BIT` → `TRUE`, …
Untranslatable defaults are logged and skipped, never guessed.

Identifiers are converted from SQL Server PascalCase to PostgreSQL snake_case
(`OrderItems.CustomerID` → `order_items.customer_id`) so nobody has to quote identifiers in
PostgreSQL.

## Technical decisions

1. **Checksums computed in Python over a canonical encoding, not with `HASHBYTES()`/`md5()`.**
   The two engines render decimals, timestamps, booleans and UUIDs differently, so database-side
   hashes never match even when the data does. Each value is normalized (decimals without
   trailing zeros, ISO-8601 timestamps with microseconds, booleans `0/1`, lower-case UUIDs, an
   explicit NULL marker distinct from `''` and `'NULL'`) and hashed per bucket of 10,000 primary
   keys. A mismatch is located to a key range, then re-read row by row to report the exact key
   and column.

2. **Watermark stored as text in the source's precision and compared on the server.**
   `CONVERT(VARCHAR(27), MAX(UpdatedAt), 121)` keeps all 7 fractional digits. Converting it to a
   Python `datetime` would truncate to microseconds, and pymssql binds `datetime` parameters with
   only millisecond precision. Either would make the next load re-read or *skip* rows.
   The upper bound `hi` is snapshotted before reading, so rows changed during the load are
   picked up by the next run, not half-read by this one.

3. **COPY into a temp staging table + `INSERT … ON CONFLICT DO UPDATE … WHERE IS DISTINCT FROM`.**
   `COPY` is the fastest way into PostgreSQL. The staging step makes it idempotent (a plain COPY
   isn't). The `IS DISTINCT FROM` guard skips identical rows, which (a) avoids write amplification
   on re-runs and (b) lets the loader report inserted / updated / unchanged separately
   (`RETURNING xmax = 0`).

4. **One transaction per batch; watermark advanced only after the whole table succeeds.**
   A crash leaves committed batches in place and the watermark untouched; the next run re-reads
   the same window and the upsert turns already-loaded rows into no-ops. No manual cleanup.

5. **Secondary indexes and foreign keys are created after the bulk load.**
   Maintaining 10 secondary indexes (2 unique) and 3 FKs row by row dominated the initial load. Building them once
   at the end cut the full load from **49 s to 20 s**, and `ADD FOREIGN KEY` then validates
   referential integrity of the migrated data for free. All DDL is idempotent
   (`IF NOT EXISTS`, catalog-guarded `ADD CONSTRAINT`), so incremental runs are unaffected.

6. **Tables are loaded in FK dependency order** (topological sort of the reflected FKs), so
   incremental runs work with constraints in place: new orders land before their order items.

7. **Identity values are copied verbatim, then sequences are re-synced.** Columns use
   `GENERATED BY DEFAULT AS IDENTITY` and `setval()` runs after each table, so applications can
   insert into PostgreSQL right after cut-over without key collisions.

8. **Seeding via `OPENJSON` instead of multi-row `INSERT … VALUES`.** Large `VALUES` lists spend
   most of their time in SQL Server's parser/compiler (~1k rows/s measured). Sending each batch
   as one JSON document keeps the statement tiny and constant: **~10–25k rows/s per table**. The seed is
   deterministic (fixed seeds), so the README numbers are reproducible.

9. **Test data designed to break naive pipelines:** `DATETIME2(7)` values with a non-zero 100 ns
   digit, CJK text, emoji, accented Latin, embedded quotes, tabs, `\r\n`, backslashes, empty
   strings vs NULLs, the literal string `'NULL'`, nullable `BIT`, `TINYINT` > 127.

10. **pymssql as the default driver** (see below) so the quick start needs nothing but
    `uv sync`: no ODBC driver installation on the host.

### Switching to pyodbc in production

pymssql is pure-pip and convenient for a demo. In production, Microsoft's ODBC Driver 18 with
`pyodbc` is the officially supported path (Azure AD / Entra ID auth, TLS options, `fast_executemany`,
active maintenance). The switch is contained in one place,
[`Settings.mssql_url()`](src/sql2pg/config.py):

```python
# 1. Install the driver: https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server
# 2. uv add pyodbc
# 3. In config.py:
return URL.create(
    "mssql+pyodbc",
    username=self.mssql_user,
    password=self.mssql_password,
    host=self.mssql_host,
    port=self.mssql_port,
    database=database if database is not None else self.mssql_database,
    query={
        "driver": "ODBC Driver 18 for SQL Server",
        "Encrypt": "yes",
        "TrustServerCertificate": "no",
    },
)
```

The loader and validator only use SQLAlchemy and plain SQL, so they work unchanged. Two things
to re-check after switching: `seed.py` uses the raw DBAPI cursor with `%s` placeholders (pyodbc
uses `?`), and `cursor.arraysize`/`fast_executemany` can be tuned for throughput. The integration
suite (`pytest -m integration`) verifies the switch end to end.

## Testing and CI

```bash
uv run ruff check . && uv run ruff format --check .
uv run pytest                      # 84 unit tests, no database needed
uv run pytest -m integration       # 6 end-to-end tests against the containers
```

Integration tests use dedicated `sql2pg_it` databases (they never touch the demo data) and cover:
full load + validation, incremental delta after `simulate-changes`, idempotent full reload,
`DATETIME2(7)` truncation with a 100 ns watermark, Unicode/NULL fidelity, and tamper detection
followed by self-repair.

[GitHub Actions](.github/workflows/ci.yml) runs lint + unit tests, then spins up SQL Server 2022
and PostgreSQL 16 as service containers to run the integration suite, a `run-all` smoke test
and an incremental round, and uploads the reports as a build artifact.

## Project layout

```text
src/sql2pg/
  cli.py           typer CLI (seed, migrate-schema, load, validate, simulate-changes, run-all)
  config.py        pydantic-settings; defaults match docker-compose.yml
  logging.py       structlog setup (console / JSON)
  db.py            engines, wait-for-database, create source DB
  type_mapping.py  SQL Server → PostgreSQL types and defaults (pure functions)
  naming.py        PascalCase → snake_case, identifier quoting
  schema.py        catalog reflection → pydantic models → DDL, FK dependency order
  seed.py          deterministic synthetic sales data (Faker + OPENJSON)
  loader.py        batched, idempotent, incremental load (COPY + upsert + watermarks)
  validate.py      counts, bucketed checksums, drill-down, sampling, markdown report
  simulate.py      source-side updates/inserts for the incremental demo
  metrics.py       run metrics report
tests/             unit tests + integration tests (-m integration)
docs/sample-reports/  reports from the run documented above
```

## Known limitations

- **Deletes are not propagated.** A watermark on `UpdatedAt` only sees rows that still exist.
  Rows deleted on SQL Server after the first load stay in PostgreSQL. `validate` does detect it
  (count and checksum mismatch, `<row>` missing on the source side), but the loader doesn't fix it.
  See next steps for soft delete / CDC.
- **Requires a reliable `UpdatedAt`.** Incremental mode trusts the application (or a trigger) to
  maintain it. Tables without it are re-read in full on every run (still idempotent).
- **Every table needs a primary key** (idempotent upsert and row-level validation depend on it;
  the tool refuses to migrate a table without one).
- **Out of scope for schema conversion:** views, stored procedures, functions, triggers, CHECK
  constraints, computed columns, filtered indexes. Those need manual translation (T-SQL ≠ PL/pgSQL).
- **Collation semantics differ.** SQL Server's default collation is case-insensitive; PostgreSQL
  comparisons are case-sensitive. Queries relying on that need `citext` or nondeterministic ICU
  collations.
- PostgreSQL `TEXT` cannot store `NUL` (`\x00`) characters, which SQL Server allows.
- Long-running transactions committed late with an `UpdatedAt` earlier than the watermark can be
  missed by a pure timestamp watermark (classic watermark race); a small overlap window or CDC
  solves it.
- Single-threaded: tables are loaded one after another.

## Next steps

1. **Deletes:** soft deletes (`IsDeleted` + `UpdatedAt`, propagated as an upsert) where the
   application can change, otherwise **SQL Server Change Data Capture** (`cdc.fn_cdc_get_all_changes_*`)
   or Change Tracking, using the LSN as the watermark instead of a timestamp. CDC also closes the
   watermark race.
2. **Parallelism:** load independent tables concurrently and split large tables into PK ranges.
3. **Faster validation for very large tables:** push bucket hashing into the databases with
   engine-specific canonical expressions, keeping the Python path as the reference.
4. **Binary COPY** (`FORMAT BINARY` with explicit types) to cut client-side encoding cost.
5. **Cut-over runbook command:** freeze writes → final incremental → validate → re-sync sequences
   → switch connection strings, with the validation exit code as the go/no-go gate.
6. Programmable objects: assisted translation of views and procedures (e.g. with `sqlglot`).

## Detailed explanation

**What was built.** A Python CLI (`sql2pg`) that migrates a SQL Server database to PostgreSQL in
four auditable steps: seed, migrate schema, load and validate. It runs against real databases in
Docker. The source is a synthetic sales schema (customers, products, orders, order items:
505,114 rows) generated deterministically with Faker and deliberately full of types and values
that break naive migrations.

**How it works, step by step.**

1. `seed` creates `dbo.Customers`, `dbo.Products`, `dbo.Orders` and `dbo.OrderItems` with
   identity keys, FKs, defaults and indexes, and inserts data in 5,000-row JSON batches through
   `OPENJSON`.
2. `migrate-schema` reads `INFORMATION_SCHEMA` and `sys.*` catalog views into pydantic models,
   maps every type through `type_mapping.py`, converts names to snake_case and creates the tables
   and primary keys in PostgreSQL. Source types are kept as column comments.
3. `load` processes tables parent-first. For each table it snapshots `MAX(UpdatedAt)`, streams the
   rows between the stored watermark and that snapshot, and for each batch COPYs into a temp
   staging table and upserts into the target in a single transaction. Then it re-syncs the
   identity sequence and stores the new watermark. When all tables are done it builds the
   secondary indexes and foreign keys.
4. `validate` streams both sides in primary-key order, hashes a canonical form of every row per
   10k-key bucket, drills into any mismatching bucket to name the exact key and column, compares
   a random sample of rows, and writes `reports/validation_report.md`. It exits with code 1 on
   any difference.

**Key decisions and why.** Python-side canonical checksums, because database-native hashes never
agree across engines. A text watermark compared on the server, because both Python and pymssql
would lose precision and cause skipped or re-read rows. Staging + `ON CONFLICT … IS DISTINCT FROM`
for idempotent, bloat-free re-runs. Per-batch transactions with the watermark advanced last for
crash safety. Indexes and FKs built after the load (2.5x faster, plus a free integrity check).
pymssql for a zero-setup quick start, with a documented path to pyodbc. Two performance problems
were found and fixed by profiling during development: multi-row `VALUES` in the seed (replaced by
`OPENJSON`, ~15x faster) and `Result.partitions()` silently producing one-row batches under
pymssql because `cursor.arraysize` is 1 (fixed with an explicit size, ~60x faster).

**How to validate it yourself.**

1. `docker compose up -d && uv sync && uv run sql2pg run-all`: expect `Validation: PASS` and
   open `reports/validation_report.md`.
2. `uv run sql2pg simulate-changes && uv run sql2pg load`: the table should show only the changed
   rows (~250), then `uv run sql2pg validate` passes.
3. Break something on purpose:
   `docker exec sql2pg-postgres psql -U postgres -d sales -c "UPDATE orders SET total_amount = total_amount + 0.01 WHERE order_id = 4242"`,
   then `uv run sql2pg validate` → exit code 1, and the report names order 4242 / `total_amount`.
   `uv run sql2pg load --full` repairs it.
4. `uv run pytest` and `uv run pytest -m integration` for the automated checks.

**Next steps**, in priority order: propagate deletes (soft delete or SQL Server CDC with LSN
watermarks), parallel table/range loading, database-side bucket hashing for multi-billion-row
tables, binary COPY, and a guided cut-over command. Details in [Next steps](#next-steps).

## License

[MIT](LICENSE)

## Contact

Need a SQL Server migration or data pipeline? Reach out on LinkedIn or Upwork.

- LinkedIn: https://www.linkedin.com/in/caique-milhomem-01476a196/
- Upwork: https://www.upwork.com/freelancers/~01fa5e251e5513107d
