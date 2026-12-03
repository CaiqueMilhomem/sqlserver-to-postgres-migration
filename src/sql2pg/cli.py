"""Command-line interface: ``sql2pg <command>``."""

from __future__ import annotations

import sys
import time
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from sql2pg.config import Settings, get_settings
from sql2pg.db import ensure_mssql_database, mssql_engine, pg_engine, wait_for
from sql2pg.loader import LoadSummary, load_all
from sql2pg.logging import configure_logging, get_logger
from sql2pg.metrics import RunMetrics, StepMetric, write_metrics
from sql2pg.schema import TableDef, migrate_schema, reflect_mssql
from sql2pg.seed import seed as run_seed
from sql2pg.seed import source_has_data
from sql2pg.simulate import simulate_changes as run_simulation
from sql2pg.validate import ValidationReport, validate_all, write_report

app = typer.Typer(
    help="Migrate a SQL Server database to PostgreSQL: seed, convert schema, load, validate.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,
)
# Fixed width when output is piped/redirected, so tables never truncate table names.
console = Console(width=None if sys.stdout.isatty() else 110)
log = get_logger("sql2pg.cli")

BatchSize = Annotated[
    int | None, typer.Option("--batch-size", "-b", min=1, help="Rows per batch (default: env).")
]


@app.callback()
def main(
    log_format: Annotated[
        str | None, typer.Option(help="console or json (default: LOG_FORMAT env).")
    ] = None,
    log_level: Annotated[str | None, typer.Option(help="DEBUG, INFO, WARNING...")] = None,
) -> None:
    s = get_settings()
    configure_logging(level=log_level or s.log_level, fmt=log_format or s.log_format)


def _settings() -> Settings:
    return get_settings()


def _source_tables(s: Settings) -> list[TableDef]:
    with mssql_engine(s).connect() as conn:
        return reflect_mssql(conn)


def _print_load(summary: LoadSummary) -> None:
    table = Table(title=f"Load ({summary.seconds:.2f} s, {summary.rows_per_s:,.0f} rows/s)")
    for col in ("Table", "Mode", "Read", "Inserted", "Updated", "Unchanged", "Rows/s"):
        table.add_column(col, justify="left" if col in ("Table", "Mode") else "right")
    for t in summary.tables:
        table.add_row(
            t.table,
            t.mode,
            f"{t.rows_read:,}",
            f"{t.inserted:,}",
            f"{t.updated:,}",
            f"{t.unchanged:,}",
            f"{t.rows_per_s:,.0f}",
        )
    console.print(table)


def _print_validation(report: ValidationReport, path: str) -> None:
    table = Table(title=f"Validation -> {path}")
    for col in ("Table", "Source rows", "Target rows", "Count", "Checksum", "Sample", "Result"):
        table.add_column(col, justify="left" if col == "Table" else "right")

    def mark(ok: bool) -> str:
        return "[green]OK[/]" if ok else "[red]DIFF[/]"

    for t in report.tables:
        table.add_row(
            t.table,
            f"{t.source_rows:,}",
            f"{t.target_rows:,}",
            mark(t.count_ok),
            mark(t.checksum_ok),
            f"{t.sample_size - len({d.key for d in t.sample_diffs})}/{t.sample_size}",
            "[green]PASS[/]" if t.passed else "[red]FAIL[/]",
        )
    console.print(table)


# --- Commands --------------------------------------------------------------


@app.command()
def seed(
    scale: Annotated[
        float | None, typer.Option(min=0.001, help="1.0 = ~500k rows (default: env).")
    ] = None,
    force: Annotated[
        bool, typer.Option(help="Re-create the source tables even if they exist.")
    ] = False,
) -> None:
    """Create the source schema on SQL Server and fill it with synthetic sales data."""
    s = _settings()
    ensure_mssql_database(s)
    engine = mssql_engine(s)
    if source_has_data(engine) and not force:
        console.print("Source already seeded; use [bold]--force[/] to re-create it.")
        return
    started = time.perf_counter()
    counts = run_seed(engine, scale=scale or s.seed_scale)
    total = sum(counts.values())
    elapsed = time.perf_counter() - started
    console.print(
        f"Seeded {total:,} rows in {elapsed:.1f} s ({total / elapsed:,.0f} rows/s): {counts}"
    )


@app.command("migrate-schema")
def migrate_schema_cmd(
    drop: Annotated[
        bool, typer.Option(help="Drop target tables (and load state) before creating them.")
    ] = False,
) -> None:
    """Convert the SQL Server schema and create it on PostgreSQL (idempotent)."""
    s = _settings()
    n = migrate_schema(mssql_engine(s), pg_engine(s), s.pg_schema, drop=drop)
    console.print(f"Schema ready: {n} tables in PostgreSQL schema '{s.pg_schema}'.")


@app.command()
def load(
    batch_size: BatchSize = None,
    full: Annotated[
        bool, typer.Option(help="Ignore stored watermarks and re-read everything.")
    ] = False,
    incremental_column: Annotated[
        str, typer.Option(help="Source column used as the incremental watermark.")
    ] = "UpdatedAt",
) -> None:
    """Copy data in batches; incremental by default after the first load."""
    s = _settings()
    summary = load_all(
        mssql_engine(s),
        pg_engine(s),
        _source_tables(s),
        schema=s.pg_schema,
        batch_size=batch_size or s.batch_size,
        full=full,
        incremental_column=incremental_column,
    )
    _print_load(summary)


@app.command()
def validate(
    sample_size: Annotated[
        int | None, typer.Option(min=1, help="Rows sampled per table (default: env).")
    ] = None,
) -> None:
    """Compare counts, checksums and sampled rows; write a markdown report. Exit 1 on mismatch."""
    s = _settings()
    report = validate_all(
        mssql_engine(s),
        pg_engine(s),
        _source_tables(s),
        schema=s.pg_schema,
        sample_size=sample_size or s.sample_size,
        batch_size=s.batch_size,
    )
    path = write_report(report, s.reports_dir)
    _print_validation(report, str(path))
    if not report.passed:
        raise typer.Exit(code=1)


@app.command("simulate-changes")
def simulate_changes(
    customers: Annotated[int, typer.Option(min=0)] = 50,
    products: Annotated[int, typer.Option(min=0)] = 20,
    orders: Annotated[int, typer.Option(min=0, help="Existing orders to update.")] = 100,
    new_orders: Annotated[int, typer.Option(min=0, help="New orders (with items).")] = 25,
) -> None:
    """Update and insert some source rows so the next `load` has a delta to pick up."""
    s = _settings()
    r = run_simulation(
        mssql_engine(s),
        customers=customers,
        products=products,
        orders=orders,
        new_orders=new_orders,
    )
    console.print(
        f"Updated {r.customers_updated} customers, {r.products_updated} products, "
        f"{r.orders_updated} orders; inserted {r.orders_inserted} orders with "
        f"{r.order_items_inserted} items. Run [bold]sql2pg load[/] to sync the delta."
    )


@app.command("run-all")
def run_all(
    batch_size: BatchSize = None,
    scale: Annotated[
        float | None, typer.Option(min=0.001, help="Seed scale (default: env).")
    ] = None,
    reseed: Annotated[bool, typer.Option(help="Re-create source data even if present.")] = False,
    full: Annotated[bool, typer.Option(help="Force a full (non-incremental) load.")] = False,
) -> None:
    """End to end: seed (if needed) -> migrate-schema -> load -> validate, with metrics."""
    s = _settings()
    bs = batch_size or s.batch_size
    metrics = RunMetrics(batch_size=bs)

    def step(name: str, started: float, rows: int | None = None, detail: str = "") -> None:
        metrics.steps.append(
            StepMetric(
                step=name, seconds=round(time.perf_counter() - started, 3), rows=rows, detail=detail
            )
        )

    t0 = time.perf_counter()
    ensure_mssql_database(s)
    source, target = mssql_engine(s), pg_engine(s)
    wait_for(target, "postgres")
    step("connect", t0, detail="wait until both databases accept connections")

    t0 = time.perf_counter()
    seeded = reseed or not source_has_data(source)
    if seeded:
        counts = run_seed(source, scale=scale or s.seed_scale)
        step("seed", t0, rows=sum(counts.values()), detail="synthetic data into SQL Server")
    else:
        console.print("Source already seeded; skipping (use --reseed to re-create).")

    # A freshly seeded source is a brand-new dataset: start the target from scratch too.
    t0 = time.perf_counter()
    n = migrate_schema(source, target, s.pg_schema, drop=seeded)
    step("migrate-schema", t0, detail=f"{n} tables" + (" (recreated)" if seeded else ""))

    tables = _source_tables(s)
    t0 = time.perf_counter()
    summary = load_all(
        source, target, tables, schema=s.pg_schema, batch_size=bs, full=full or seeded
    )
    modes = sorted({t.mode for t in summary.tables})
    step("load", t0, rows=summary.rows_read, detail="/".join(modes))
    metrics.load = summary
    _print_load(summary)

    t0 = time.perf_counter()
    report = validate_all(
        source, target, tables, schema=s.pg_schema, sample_size=s.sample_size, batch_size=bs
    )
    path = write_report(report, s.reports_dir)
    rows_checked = sum(t.source_rows + t.target_rows for t in report.tables)
    step("validate", t0, rows=rows_checked, detail="counts + checksums + sample (both sides)")
    metrics.validation_passed = report.passed
    _print_validation(report, str(path))

    metrics_path = write_metrics(metrics, s.reports_dir)
    console.print(
        f"Done in {metrics.total_seconds:.1f} s. Metrics: {metrics_path} | "
        f"Validation: {'[green]PASS[/]' if report.passed else '[red]FAIL[/]'}"
    )
    if not report.passed:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
