"""Run metrics collected by ``sql2pg run-all`` and rendered for the README."""

from __future__ import annotations

import platform
import sys
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field, computed_field

from sql2pg.loader import LoadSummary


class StepMetric(BaseModel):
    step: str
    seconds: float
    rows: int | None = None
    detail: str = ""

    @computed_field
    @property
    def rows_per_s(self) -> float | None:
        if self.rows is None or not self.seconds:
            return None
        return round(self.rows / self.seconds, 1)


class RunMetrics(BaseModel):
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC).replace(microsecond=0))
    batch_size: int
    steps: list[StepMetric] = []
    load: LoadSummary | None = None
    validation_passed: bool | None = None
    environment: str = Field(
        default_factory=lambda: (
            f"Python {sys.version.split()[0]} on {platform.system()} {platform.release()} "
            f"({platform.machine()})"
        )
    )

    @computed_field
    @property
    def total_seconds(self) -> float:
        return round(sum(s.seconds for s in self.steps), 3)


def _fmt_rate(v: float | None) -> str:
    return f"{v:,.0f}" if v is not None else "—"


def render_markdown(m: RunMetrics) -> str:
    lines = [
        "# Run metrics",
        "",
        f"- **Started:** {m.started_at.isoformat()}",
        f"- **Environment:** {m.environment}",
        f"- **Batch size:** {m.batch_size:,}",
        f"- **Validation:** {'PASS' if m.validation_passed else 'FAIL'}",
        f"- **Total time:** {m.total_seconds:.1f} s",
        "",
        "| Step | Time (s) | Rows | Rows/s | Detail |",
        "|---|---:|---:|---:|---|",
    ]
    for s in m.steps:
        rows = f"{s.rows:,}" if s.rows is not None else "—"
        lines.append(
            f"| {s.step} | {s.seconds:.2f} | {rows} | {_fmt_rate(s.rows_per_s)} | {s.detail} |"
        )
    if m.load:
        lines += [
            "",
            "## Load by table",
            "",
            "| Table | Mode | Rows read | Inserted | Updated | Unchanged | Time (s) | Rows/s |",
            "|---|---|---:|---:|---:|---:|---:|---:|",
        ]
        for t in m.load.tables:
            lines.append(
                f"| `{t.table}` | {t.mode} | {t.rows_read:,} | {t.inserted:,} | {t.updated:,} "
                f"| {t.unchanged:,} | {t.seconds:.2f} | {_fmt_rate(t.rows_per_s)} |"
            )
    lines.append("")
    return "\n".join(lines)


def write_metrics(m: RunMetrics, reports_dir: str) -> Path:
    out = Path(reports_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "run_metrics.md"
    path.write_text(render_markdown(m), encoding="utf-8", newline="\n")
    (out / "run_metrics.json").write_text(
        m.model_dump_json(indent=2), encoding="utf-8", newline="\n"
    )
    return path
