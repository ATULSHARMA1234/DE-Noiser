"""
Reporting formatters for CLI output (Rich table, JSON, Markdown).

All three formats are built from the same rows (`build_rows`), so a cluster's
anomaly status, its order and its counts cannot disagree between them.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from denoiser.clustering.models import Cluster
from denoiser.config import AnomalyLabel, OutputFormat
from denoiser.detection.models import SEVERITY_ORDER, AnomalyResult, severity_rank

_STATUS_TEXT = {
    AnomalyLabel.KNOWN: ("known", "green"),
    AnomalyLabel.RARE_KNOWN: ("rare", "cyan"),
    AnomalyLabel.NEW_PATTERN: ("NEW", "yellow"),
    AnomalyLabel.HIGH_RISK_ANOMALY: ("HIGH RISK", "bold red"),
}

_RAW_DISPLAY_LIMIT = 300


def cluster_anomaly(
    cluster: Cluster, anomalies: dict[str, AnomalyResult] | None
) -> AnomalyResult | None:
    """The most severe result among a cluster's templates.

    A cluster is as anomalous as its worst member: one never-seen template in
    an otherwise familiar group is still something new in the logs.
    """
    if not anomalies:
        return None
    worst: AnomalyResult | None = None
    for t in cluster.templates:
        res = anomalies.get(t)
        if res is None:
            continue
        if worst is None or (severity_rank(res.label), res.distance) > (
            severity_rank(worst.label),
            worst.distance,
        ):
            worst = res
    return worst


def order_clusters(
    clusters: list[Cluster], anomalies: dict[str, AnomalyResult] | None
) -> list[Cluster]:
    """Largest first; with a baseline, most severe first, then largest."""
    if not anomalies:
        return sorted(clusters, key=lambda c: c.size, reverse=True)

    def key(c: Cluster) -> tuple[int, float, int]:
        res = cluster_anomaly(c, anomalies)
        rank = severity_rank(res.label) if res else -1
        return (rank, res.distance if res else 0.0, c.size)

    return sorted(clusters, key=key, reverse=True)


@dataclass(slots=True)
class ReportRow:
    cluster: Cluster
    count: int
    percent: float
    anomaly: AnomalyResult | None
    summary: str | None

    @property
    def cluster_label(self) -> str:
        return "noise" if self.cluster.cluster_id == -1 else str(self.cluster.cluster_id)

    @property
    def source(self) -> str:
        c = self.cluster
        if not c.representative_source or c.representative_source == "-":
            return "-"
        return f"{Path(c.representative_source).name}:{c.representative_line}"

    @property
    def status(self) -> str | None:
        if self.anomaly is None:
            return None
        text = _STATUS_TEXT[self.anomaly.label][0]
        if self.anomaly.acknowledged:
            text += " (ack)"
        return text


def build_rows(
    clusters: list[Cluster],
    anomalies: dict[str, AnomalyResult] | None,
    total_logs: int,
    intelligence: dict[str, Any] | None,
) -> list[ReportRow]:
    """Rows in display order. ``clusters`` must already be in that order.

    The model's ``cluster_summaries`` are positional, matching the cluster
    order it was given, which is this same order.
    """
    summaries = (intelligence or {}).get("cluster_summaries") or []
    rows = []
    for i, c in enumerate(clusters):
        summary = summaries[i] if i < len(summaries) and isinstance(summaries[i], str) else None
        rows.append(
            ReportRow(
                cluster=c,
                count=c.size,
                percent=(100.0 * c.size / total_logs) if total_logs else 0.0,
                anomaly=cluster_anomaly(c, anomalies),
                summary=summary,
            )
        )
    return rows


def _one_line(text: str, limit: int = _RAW_DISPLAY_LIMIT) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _hints(intelligence: dict[str, Any]) -> list[str]:
    hints = intelligence.get("root_cause_hints") or []
    if isinstance(hints, str):
        return [hints]
    return [str(h) for h in hints]


def _reduction(total_logs: int, patterns: int) -> str:
    if not patterns:
        return ""
    return f"{total_logs / patterns:.0f}x fewer to read"


class Reporter:
    """Formats and prints analysis results."""

    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console()

    # ── table ───────────────────────────────────────────────────────────────
    def print_table(
        self,
        clusters: list[Cluster],
        anomalies: dict[str, AnomalyResult] | None,
        top_n: int,
        total_logs: int,
        intelligence: dict[str, Any] | None = None,
    ) -> None:
        rows = build_rows(clusters, anomalies, total_logs, intelligence)
        shown = rows[:top_n]

        header = Text()
        header.append(f"{total_logs:,} lines", style="bold")
        header.append(" → ")
        header.append(f"{len(clusters):,} patterns", style="bold")
        if reduction := _reduction(total_logs, len(clusters)):
            header.append(f"  ({reduction})", style="dim")
        self.console.print()
        self.console.print(header)

        if anomalies is not None:
            counts = {label: 0 for label in SEVERITY_ORDER}
            for r in rows:
                if r.anomaly:
                    counts[r.anomaly.label] += 1
            line = Text("vs baseline: ")
            for i, label in enumerate(reversed(SEVERITY_ORDER)):
                name, style = _STATUS_TEXT[label]
                if i:
                    line.append(" · ", style="dim")
                line.append(f"{counts[label]} {name.lower()}", style=style if counts[label] else "dim")
            self.console.print(line)

        if intelligence:
            body = Text()
            domain = intelligence.get("failure_domain")
            if domain:
                body.append("Failure domain: ", style="bold")
                body.append(f"{domain}\n\n")
            body.append(str(intelligence.get("incident_summary", "")).strip())
            hints = _hints(intelligence)
            if hints:
                body.append("\n\nNext steps:\n", style="bold")
                body.append("\n".join(f"• {h}" for h in hints))
            self.console.print()
            self.console.print(Panel(body, title="Incident summary (LLM)", border_style="cyan"))

        has_summary = any(r.summary for r in shown)
        table = Table(show_header=True, header_style="bold", expand=True, pad_edge=False)
        table.add_column("#", justify="right", no_wrap=True, style="dim")
        table.add_column("Count", justify="right", no_wrap=True)
        table.add_column("%", justify="right", no_wrap=True)
        if anomalies is not None:
            table.add_column("Status", no_wrap=True)
            table.add_column("Dist", justify="right", no_wrap=True)
        table.add_column("Pattern", ratio=3, overflow="fold")
        if has_summary:
            table.add_column("Summary", ratio=2)
        # Source yields to Pattern on narrow terminals: the pattern is the point.
        show_source = (self.console.width or 120) >= 100
        if show_source:
            table.add_column(
                "Source", ratio=1, no_wrap=True, style="dim", overflow="ellipsis", max_width=28
            )

        for r in shown:
            cells: list[Any] = [r.cluster_label, f"{r.count:,}", f"{r.percent:.1f}"]
            if anomalies is not None:
                if r.anomaly:
                    style = _STATUS_TEXT[r.anomaly.label][1]
                    cells += [Text(r.status or "", style=style), f"{r.anomaly.distance:.2f}"]
                else:
                    cells += ["-", "-"]
            cells.append(Text(_one_line(r.cluster.representative_raw)))
            if has_summary:
                cells.append(Text(r.summary or ""))
            if show_source:
                cells.append(r.source)
            table.add_row(*cells)

        self.console.print()
        self.console.print(table)
        if len(rows) > len(shown):
            self.console.print(
                f"[dim]Showing {len(shown)} of {len(rows)} patterns. Use --top to see more.[/dim]"
            )
        self.console.print()

    # ── json ────────────────────────────────────────────────────────────────
    def print_json(
        self,
        clusters: list[Cluster],
        anomalies: dict[str, AnomalyResult] | None,
        top_n: int,
        total_logs: int,
        intelligence: dict[str, Any] | None = None,
    ) -> None:
        rows = build_rows(clusters, anomalies, total_logs, intelligence)
        shown = rows[:top_n]
        data: dict[str, Any] = {
            "meta": {
                "timestamp": datetime.now(UTC).isoformat(),
                "total_logs": total_logs,
                "cluster_count": len(clusters),
                "clusters_shown": len(shown),
                "baseline_used": anomalies is not None,
            },
            "intelligence": intelligence,
            "clusters": [],
        }
        for r in shown:
            c = r.cluster
            item: dict[str, Any] = {
                "id": c.cluster_id,
                "size": c.size,
                "percent": round(r.percent, 2),
                "representative_template": c.representative_template,
                "representative_raw": c.representative_raw,
                "source": c.representative_source,
                "line": c.representative_line,
                "templates": c.templates,
            }
            if r.summary:
                item["summary"] = r.summary
            if r.anomaly:
                item["anomaly"] = {
                    "label": r.anomaly.label.value,
                    "distance": round(r.anomaly.distance, 4),
                    "nearest_cluster_id": r.anomaly.nearest_cluster_id,
                    "nearest_label": r.anomaly.nearest_label,
                    "acknowledged": r.anomaly.acknowledged,
                    "reason": r.anomaly.reason,
                }
            data["clusters"].append(item)

        sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    # ── markdown ────────────────────────────────────────────────────────────
    def print_markdown(
        self,
        clusters: list[Cluster],
        anomalies: dict[str, AnomalyResult] | None,
        top_n: int,
        total_logs: int,
        intelligence: dict[str, Any] | None = None,
    ) -> None:
        rows = build_rows(clusters, anomalies, total_logs, intelligence)
        shown = rows[:top_n]

        def cell(text: str) -> str:
            return text.replace("|", "\\|").replace("`", "'")

        lines = [
            "# Semantic Log Analysis Report",
            "",
            f"- **Generated:** {datetime.now(UTC).isoformat()}",
            f"- **Lines:** {total_logs}",
            f"- **Patterns:** {len(clusters)}",
            "",
        ]

        if intelligence:
            lines += [
                "## Incident summary (LLM)",
                "",
                f"**Failure domain:** {intelligence.get('failure_domain', '')}",
                "",
                str(intelligence.get("incident_summary", "")).strip(),
                "",
            ]
            hints = _hints(intelligence)
            if hints:
                lines += ["**Next steps:**", ""] + [f"- {h}" for h in hints] + [""]

        has_summary = any(r.summary for r in shown)
        header = ["#", "Count", "%"]
        if anomalies is not None:
            header += ["Status", "Dist"]
        header.append("Pattern")
        if has_summary:
            header.append("Summary")
        header.append("Source")

        lines += [
            "## Patterns",
            "",
            "| " + " | ".join(header) + " |",
            "|" + "|".join("---" for _ in header) + "|",
        ]
        for r in shown:
            cells = [r.cluster_label, str(r.count), f"{r.percent:.1f}"]
            if anomalies is not None:
                if r.anomaly:
                    cells += [r.status or "", f"{r.anomaly.distance:.2f}"]
                else:
                    cells += ["-", "-"]
            cells.append(f"`{cell(_one_line(r.cluster.representative_raw, 200))}`")
            if has_summary:
                cells.append(cell(r.summary or ""))
            cells.append(cell(r.source))
            lines.append("| " + " | ".join(cells) + " |")

        if len(rows) > len(shown):
            lines += ["", f"_Showing {len(shown)} of {len(rows)} patterns._"]

        sys.stdout.write("\n".join(lines) + "\n")
        sys.stdout.flush()

    def report(
        self,
        format: OutputFormat,
        clusters: list[Cluster],
        anomalies: dict[str, AnomalyResult] | None,
        top_n: int,
        total_logs: int,
        intelligence: dict[str, Any] | None = None,
    ) -> None:
        """Dispatch to the correct formatting method."""
        if format == OutputFormat.JSON:
            self.print_json(clusters, anomalies, top_n, total_logs, intelligence)
        elif format == OutputFormat.MARKDOWN:
            self.print_markdown(clusters, anomalies, top_n, total_logs, intelligence)
        else:
            self.print_table(clusters, anomalies, top_n, total_logs, intelligence)
