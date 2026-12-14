"""
Semantic Log De-Noiser — CLI entry point.

Commands:
    analyze           Group log lines into patterns; with a baseline, flag what is new.
    agent             Watch a growing log file and analyze each batch of new lines.
    build-baseline    Create a baseline index from known-good logs.
    update-baseline   Merge more known-good logs into an existing baseline.
    inspect-baseline  Print a baseline's metadata and stored patterns.
    explain           Show one stored pattern from a baseline.
    label             Name a stored pattern.
    acknowledge       Mark a stored pattern as known-safe.
    push-baseline     Upload a baseline to S3.
    pull-baseline     Download a baseline from S3.

Heavy libraries (torch, sentence-transformers, hdbscan, lancedb, boto3) are
imported inside the commands that use them, so `--help` and argument errors
answer at once.
"""

from __future__ import annotations

import functools
import logging
import os
import sys
import time
import uuid
import warnings
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import urlparse

# Quiet the model stack before anything imports it: progress bars, telemetry
# and tokenizer fork warnings are noise on a terminal and in a CI log.
for _key, _value in {
    "HF_HUB_DISABLE_PROGRESS_BARS": "1",
    "HF_HUB_DISABLE_TELEMETRY": "1",
    "TRANSFORMERS_VERBOSITY": "error",
    "TOKENIZERS_PARALLELISM": "false",
}.items():
    os.environ.setdefault(_key, _value)

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from denoiser.config import (
    MODE_PRESETS,
    AnalysisMode,
    AnomalyLabel,
    OutputFormat,
    settings,
)
from denoiser.exceptions import (
    AnomalyThresholdExceeded,
    BaselineError,
    ConfigurationError,
    DenoiserError,
    IngestionError,
)
from denoiser.logging import get_logger

if TYPE_CHECKING:
    import numpy as np

    from denoiser.clustering.models import Cluster
    from denoiser.detection.models import AnomalyResult
    from denoiser.detection.scorer import AnomalyScorer
    from denoiser.embeddings.provider import LocalEmbeddingProvider
    from denoiser.ingestion.models import LogRecord
    from denoiser.preprocessing.deduplication import Deduplicator

app = typer.Typer(
    name="semantic-log",
    help="Semantic Log De-Noiser: collapse noisy logs into patterns and flag what is new.",
    add_completion=False,
    rich_markup_mode="rich",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)

# Progress, notices and errors go to stderr; the report alone goes to stdout,
# so `analyze -f json > out.json` and pipes stay clean.
err = Console(stderr=True)
logger = get_logger("cli")

_NOISY_LIBRARY_LOGGERS = (
    "sentence_transformers",
    "transformers",
    "huggingface_hub",
    "alembic",
    "httpx",
    "openai",
    "botocore",
    "boto3",
    "urllib3",
    "numba",
)


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.WARNING
    logging.getLogger("denoiser").setLevel(level)
    for name in _NOISY_LIBRARY_LOGGERS:
        logging.getLogger(name).setLevel(logging.INFO if verbose else logging.ERROR)
    if not verbose:
        warnings.filterwarnings("ignore")


@app.callback()
def _root(
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Show debug logs and full tracebacks."
    ),
) -> None:
    _configure_logging(verbose)
    _State.verbose = verbose


class _State:
    verbose = False


F = TypeVar("F", bound=Callable[..., Any])


def command(name: str | None = None) -> Callable[[F], F]:
    """Register a command whose failures end in a clean message and exit code.

    A `DenoiserError` carries its exit code (2 config, 3 ingestion, 8 baseline,
    10 anomaly threshold, ...). Anything else is a bug: exit 1, with the full
    traceback under `--verbose`.
    """

    def decorator(fn: F) -> F:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except DenoiserError as e:
                err.print(f"[bold red]Error:[/bold red] {escape(e.message)}")
                raise typer.Exit(e.exit_code) from None
            except KeyboardInterrupt:
                err.print("[yellow]Interrupted.[/yellow]")
                raise typer.Exit(130) from None
            except (typer.Exit, typer.Abort, SystemExit):
                raise
            except Exception as e:
                if _State.verbose:
                    raise
                err.print(
                    f"[bold red]Unexpected error:[/bold red] {escape(f'{type(e).__name__}: {e}')}\n"
                    "[dim]Run again with --verbose for the full traceback.[/dim]"
                )
                raise typer.Exit(1) from None

        app.command(name)(wrapper)
        return fn

    return decorator


# ── option types ─────────────────────────────────────────────────────────────
class FailLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


# The weakest anomaly label that trips each --fail-on-anomaly level.
FAIL_LEVEL_LABEL: dict[FailLevel, AnomalyLabel] = {
    FailLevel.LOW: AnomalyLabel.RARE_KNOWN,
    FailLevel.MEDIUM: AnomalyLabel.NEW_PATTERN,
    FailLevel.HIGH: AnomalyLabel.HIGH_RISK_ANOMALY,
}


@contextmanager
def _mode_settings(mode: AnalysisMode | None) -> Iterator[None]:
    """Apply a mode's clustering and threshold preset for one command.

    The clusterer and scorer read `settings` when they are built, so the preset
    has to be on the shared object; it is put back afterwards so one run (or
    one test) never changes the next.
    """
    if mode is None:
        yield
        return
    preset = MODE_PRESETS[mode]
    saved = {key: getattr(settings, key) for key in preset}
    try:
        for key, value in preset.items():
            setattr(settings, key, value)
        yield
    finally:
        for key, value in saved.items():
            setattr(settings, key, value)


# ── sources ──────────────────────────────────────────────────────────────────
def _guard(records: Iterable[LogRecord], source: str) -> Iterator[LogRecord]:
    """Report a reader's unexpected failure as an ingestion error (exit 3)."""
    try:
        yield from records
    except DenoiserError:
        raise
    except Exception as e:
        raise IngestionError(f"Could not read {source}: {e}") from e


def open_source(source: str) -> Iterator[LogRecord]:
    """Records from a file, a directory, stdin ('-'), k8s://ns/pod or aws://group[/stream]."""
    if source == "-":
        from denoiser.ingestion.stdin import StdinReader

        return _guard(StdinReader().read(), "stdin")

    if source.startswith("k8s://"):
        parts = source.removeprefix("k8s://").split("/")
        if len(parts) != 2 or not all(parts):
            raise ConfigurationError(
                f"Bad source '{source}': use k8s://<namespace>/<pod>."
            )
        from denoiser.integrations.k8s import KubernetesReader

        namespace, pod = parts
        return _guard(KubernetesReader().read(namespace, pod), source)

    if source.startswith("aws://"):
        group, _, stream = source.removeprefix("aws://").partition("/")
        if not group:
            raise ConfigurationError(
                f"Bad source '{source}': use aws://<log-group>[/<log-stream>]."
            )
        from denoiser.integrations.aws import CloudWatchReader

        return _guard(CloudWatchReader().read(group, stream or None), source)

    from denoiser.ingestion.reader import LogReader

    return _guard(LogReader().read(source), source)


# ── shared pipeline ──────────────────────────────────────────────────────────
@dataclass
class Analysis:
    templates: list[str]
    vectors: np.ndarray
    clusters: list[Cluster]
    deduper: Deduplicator

    @property
    def total_lines(self) -> int:
        return self.deduper.total_count


_BATCH_SIZE = 10_000


def run_pipeline(
    records: Iterable[LogRecord],
    *,
    redact: bool,
    source: str,
    embedder: LocalEmbeddingProvider | None = None,
    quiet: bool = False,
) -> Analysis:
    """Redact → normalize → deduplicate → embed → cluster.

    With redaction on, each record's raw text is replaced by its redacted text,
    so no secret reaches the report, the LLM, Slack or a baseline.
    """
    from denoiser.clustering.hdbscan_clusterer import LogClusterer
    from denoiser.embeddings.provider import LocalEmbeddingProvider
    from denoiser.preprocessing.deduplication import Deduplicator
    from denoiser.preprocessing.normalization import Normalizer
    from denoiser.preprocessing.redaction import Redactor

    redactor = Redactor(enabled=redact)
    normalizer = Normalizer()
    deduper = Deduplicator()

    def flush(batch: list[LogRecord]) -> None:
        texts = [redactor.redact(r.raw_text) for r in batch]
        normalized = normalizer.normalize_batch(texts)
        for record, text, norm in zip(batch, texts, normalized, strict=True):
            record.raw_text = text
            record.normalized_text = norm
            deduper.add(record)

    with _status("Reading and normalizing logs…", quiet):
        batch: list[LogRecord] = []
        for record in records:
            batch.append(record)
            if len(batch) >= _BATCH_SIZE:
                flush(batch)
                batch = []
        if batch:
            flush(batch)

    templates = deduper.get_unique_templates()
    if not templates:
        raise IngestionError(f"No log lines found in {source}.")

    with _status(f"Embedding {len(templates):,} unique patterns…", quiet):
        embedder = embedder or LocalEmbeddingProvider()
        vectors = embedder.embed(templates)

    with _status("Clustering…", quiet):
        clusters = LogClusterer().fit_predict(
            templates,
            vectors,
            deduper.get_all_groups(),
            deduper.get_all_counts(),
            with_projection=False,
        )

    return Analysis(templates=templates, vectors=vectors, clusters=clusters, deduper=deduper)


@contextmanager
def _status(message: str, quiet: bool = False) -> Iterator[None]:
    if quiet or not err.is_terminal:
        yield
        return
    with err.status(f"[dim]{message}[/dim]"):
        yield


def _score(
    analysis: Analysis, scorer: AnomalyScorer, quiet: bool = False
) -> dict[str, AnomalyResult]:
    with _status("Comparing with baseline…", quiet):
        results = scorer.score_batch(analysis.templates, analysis.vectors)
    return {r.template: r for r in results}


def _open_scorer(baseline: str) -> AnomalyScorer:
    from denoiser.baselines.manager import BaselineManager
    from denoiser.detection.scorer import AnomalyScorer

    bm = BaselineManager(baseline)
    bm.check_compatible()  # also fails fast when the baseline does not exist
    return AnomalyScorer(bm)


def _is_local_url(url: str | None) -> bool:
    if not url:
        return False
    host = (urlparse(url).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".localhost")


def _resolve_intelligence(requested: bool | None, local_only: bool) -> bool:
    """Whether this run calls the LLM; refuses a request it cannot honour."""
    configured = bool(settings.llm_api_key or settings.llm_base_url)
    if requested is None:
        # Not asked on the command line: follow SLD_LLM_ENABLED, but a
        # deployment default with no endpoint just means "off".
        enabled = settings.llm_enabled and configured
    elif requested and not configured:
        raise ConfigurationError(
            "--intelligence needs an LLM endpoint: set SLD_LLM_API_KEY "
            "(and SLD_LLM_BASE_URL for a non-OpenAI server), or drop the flag."
        )
    else:
        enabled = requested

    if enabled and local_only and not _is_local_url(settings.llm_base_url):
        if requested:
            raise ConfigurationError(
                "--local-only forbids sending logs to a remote LLM; SLD_LLM_BASE_URL "
                f"is {settings.llm_base_url or 'unset (OpenAI)'}. Point it at a local "
                "server or use --no-intelligence."
            )
        enabled = False
    return enabled


# ── run history (opt-in) ─────────────────────────────────────────────────────
def _record_cli_run(source, started_at, deduper, clusters, anomalies, llm_payload) -> None:
    """Write one terminal run into the platform's run history (`--save-run`).

    Best-effort: the user has already seen the analysis by the time this runs,
    so failing to file it is a warning, not a non-zero exit.
    """
    from denoiser.storage.db import SessionLocal, init_db
    from denoiser.storage.runs import format_clusters, record_intelligence, record_run

    try:
        init_db()
        db = SessionLocal()
    except Exception as e:  # pragma: no cover - depends on the local database
        err.print(f"[yellow]Could not open the run history; run not saved: {escape(str(e))}[/yellow]")
        return

    try:
        snapshot = format_clusters(
            clusters,
            anomalies,
            (llm_payload or {}).get("cluster_summaries", []),
        )
        run_id = f"cli_{uuid.uuid4().hex[:8]}"
        record_run(
            db,
            run_id=run_id,
            tenant_id=None,
            source=source,
            raw_lines=deduper.total_count,
            clusters_snapshot=snapshot,
            duration_sec=time.time() - started_at,
        )
        if llm_payload:
            record_intelligence(
                db,
                run_id=run_id,
                tenant_id=None,
                source=source,
                raw_lines=deduper.total_count,
                cluster_count=len(snapshot),
                clusters_snapshot=snapshot,
                intelligence=llm_payload,
            )
        db.commit()
        err.print(f"[dim]Run saved as {run_id}.[/dim]")
    except Exception as e:
        db.rollback()
        err.print(f"[yellow]Could not save this run: {escape(str(e))}[/yellow]")
    finally:
        db.close()


# ── analyze ──────────────────────────────────────────────────────────────────
@command()
def analyze(
    source: str = typer.Argument(
        ...,
        help="Log file, directory, '-' for stdin, k8s://<ns>/<pod>, aws://<group> or aws://<group>/<stream>.",
    ),
    baseline: str | None = typer.Option(
        None, "--baseline", "-b",
        help="Baseline index to compare against; marks each pattern known, rare, new or high-risk.",
    ),
    top: int = typer.Option(
        10, "--top", "-n", min=1,
        help="Number of patterns to show.",
    ),
    format: OutputFormat = typer.Option(
        OutputFormat.TABLE, "--format", "-f",
        help="Output format.",
        case_sensitive=False,
    ),
    mode: AnalysisMode | None = typer.Option(
        None, "--mode", "-m",
        help="Preset for clustering and anomaly thresholds: general, security (more sensitive) "
        "or performance (less sensitive). Default: the SLD_* settings.",
        case_sensitive=False,
    ),
    fail_on_anomaly: FailLevel | None = typer.Option(
        None, "--fail-on-anomaly",
        help="Exit 10 when the baseline comparison finds: low = any rare or new pattern, "
        "medium = a new pattern, high = a high-risk anomaly. Needs --baseline.",
        case_sensitive=False,
    ),
    local_only: bool = typer.Option(
        False, "--local-only",
        help="Never send log data off this machine: refuses a remote LLM and Slack.",
    ),
    redact: bool = typer.Option(
        True, "--redact/--no-redact",
        help="Mask secrets and PII before anything is embedded, shown or sent.",
    ),
    intelligence: bool | None = typer.Option(
        None, "--intelligence/--no-intelligence",
        help="Ask an LLM for an incident summary (needs SLD_LLM_API_KEY or SLD_LLM_BASE_URL). "
        "Default: SLD_LLM_ENABLED.",
    ),
    slack_webhook: str | None = typer.Option(
        None, "--slack-webhook",
        help="Post a summary of the report to this Slack incoming-webhook URL.",
    ),
    save_run: bool = typer.Option(
        False, "--save-run",
        help="Also record this run in the platform's run history (DATABASE_URL).",
    ),
) -> None:
    """Group log lines into patterns, most frequent (or most anomalous) first."""
    if fail_on_anomaly and not baseline:
        raise ConfigurationError("--fail-on-anomaly needs --baseline to compare against.")
    if slack_webhook and local_only:
        raise ConfigurationError("--local-only forbids posting to Slack; drop --slack-webhook.")
    use_llm = _resolve_intelligence(intelligence, local_only)

    from denoiser.detection.models import severity_rank
    from denoiser.reporting.formatters import Reporter, build_rows, order_clusters

    started_at = time.time()
    with _mode_settings(mode):
        scorer = _open_scorer(baseline) if baseline else None
        analysis = run_pipeline(open_source(source), redact=redact, source=source)
        anomalies = _score(analysis, scorer) if scorer else None

    clusters = order_clusters(analysis.clusters, anomalies)

    llm_payload = None
    if use_llm:
        from denoiser.intelligence.llm import IncidentIntelligence

        with _status("Asking the LLM for an incident summary…"):
            llm_payload = IncidentIntelligence(enabled=True).generate_summary(
                clusters, anomalies, top_n=top
            )
        if llm_payload.get("narrator") != "llm":
            err.print("[yellow]LLM call failed; report has no incident summary.[/yellow]")
            llm_payload = None

    Reporter().report(format, clusters, anomalies, top, analysis.total_lines, llm_payload)

    if slack_webhook:
        from denoiser.integrations.slack import SlackNotifier

        rows = build_rows(clusters, anomalies, analysis.total_lines, llm_payload)
        new_or_worse = severity_rank(AnomalyLabel.NEW_PATTERN)
        notifier = SlackNotifier(slack_webhook)
        payload = notifier.format_report_for_slack(
            total_logs=analysis.total_lines,
            intelligence=llm_payload,
            anomalies_found=any(
                r.anomaly and severity_rank(r.anomaly.label) >= new_or_worse for r in rows
            ),
            top_patterns=[
                (r.status or "", r.count, " ".join(r.cluster.representative_raw.split()))
                for r in rows[:5]
            ],
            pattern_count=len(clusters),
        )
        if notifier.notify(payload):
            err.print("[dim]Posted to Slack.[/dim]")
        else:
            err.print("[bold red]Error:[/bold red] could not post to Slack (see log above).")
            raise typer.Exit(1)

    if save_run:
        _record_cli_run(source, started_at, analysis.deduper, clusters, anomalies, llm_payload)

    if fail_on_anomaly and anomalies:
        threshold = FAIL_LEVEL_LABEL[fail_on_anomaly]
        worst = max(anomalies.values(), key=lambda r: severity_rank(r.label))
        if severity_rank(worst.label) >= severity_rank(threshold):
            tripped = sum(
                1 for r in anomalies.values() if severity_rank(r.label) >= severity_rank(threshold)
            )
            raise AnomalyThresholdExceeded(
                f"{tripped} pattern(s) at or above '{threshold.value}' "
                f"(--fail-on-anomaly {fail_on_anomaly.value}); worst: {worst.label.value}."
            )


# ── agent ────────────────────────────────────────────────────────────────────
class FileTail:
    """Yields the complete lines appended to a file since the last read.

    Starts at the end of the file (or its start with ``from_start``), keeps
    true line numbers, holds back a partial last line until its newline
    arrives, and starts over when the file is truncated or replaced (rotation).
    """

    def __init__(self, path: Path | str, from_start: bool = False) -> None:
        from denoiser.ingestion.reader import LogReader

        self.path = Path(path)
        if not self.path.is_file():
            raise IngestionError(f"Not a file: {self.path}")
        self._reader = LogReader()
        self._is_json = LogReader.is_json_file(self.path)
        stat = self.path.stat()
        self._inode = stat.st_ino
        self.offset = 0
        self.line_number = 0
        if not from_start:
            with self.path.open("rb") as f:
                data = f.read()
            end = data.rfind(b"\n") + 1  # a trailing partial line is read later
            self.offset = end
            self.line_number = data.count(b"\n", 0, end)

    def read_new(self) -> list[LogRecord]:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return []  # mid-rotation; the new file will appear
        if stat.st_ino != self._inode or stat.st_size < self.offset:
            self._inode = stat.st_ino
            self.offset = 0
            self.line_number = 0
        if stat.st_size == self.offset:
            return []

        with self.path.open("rb") as f:
            f.seek(self.offset)
            data = f.read(stat.st_size - self.offset)
        end = data.rfind(b"\n") + 1
        if not end:
            return []
        self.offset += end

        records = []
        for raw in data[:end].split(b"\n")[:-1]:
            self.line_number += 1
            record = self._reader.parse_line(
                raw.decode("utf-8", errors="replace"),
                str(self.path),
                self.line_number,
                self._is_json,
            )
            if record is not None:
                records.append(record)
        return records


def agent_tick(
    tail: FileTail,
    *,
    redact: bool,
    top: int,
    scorer: AnomalyScorer | None,
    embedder: LocalEmbeddingProvider | None,
    reporter: Any,
) -> int:
    """Analyze the lines appended since the last tick. Returns how many were read."""
    from denoiser.reporting.formatters import order_clusters

    records = tail.read_new()
    if not records:
        return 0
    analysis = run_pipeline(
        records, redact=redact, source=str(tail.path), embedder=embedder, quiet=True
    )
    anomalies = _score(analysis, scorer, quiet=True) if scorer else None
    clusters = order_clusters(analysis.clusters, anomalies)
    reporter.console.print(
        f"[bold]{datetime.now().strftime('%H:%M:%S')}[/bold] "
        f"{len(records):,} new line(s) in {escape(str(tail.path))}"
    )
    reporter.print_table(clusters, anomalies, top, analysis.total_lines)
    return len(records)


@command()
def agent(
    path: str = typer.Argument(..., help="Log file to watch."),
    baseline: str | None = typer.Option(
        None, "--baseline", "-b", help="Baseline index to compare each batch against."
    ),
    interval: int = typer.Option(
        10, "--interval", "-i", min=1, help="Seconds between checks for new lines."
    ),
    top: int = typer.Option(10, "--top", "-n", min=1, help="Patterns to show per batch."),
    redact: bool = typer.Option(
        True, "--redact/--no-redact", help="Mask secrets and PII before processing."
    ),
    from_start: bool = typer.Option(
        False, "--from-start", help="Analyze the lines already in the file first."
    ),
) -> None:
    """Watch a log file and analyze each batch of newly appended lines (Ctrl-C to stop)."""
    from denoiser.embeddings.provider import LocalEmbeddingProvider
    from denoiser.reporting.formatters import Reporter

    scorer = _open_scorer(baseline) if baseline else None
    tail = FileTail(path, from_start=from_start)
    embedder = LocalEmbeddingProvider()
    reporter = Reporter()

    err.print(
        f"[bold cyan]Watching[/bold cyan] {escape(path)} every {interval}s"
        + (f" against {escape(baseline)}" if baseline else "")
        + ". Ctrl-C to stop."
    )
    try:
        while True:
            agent_tick(
                tail, redact=redact, top=top, scorer=scorer, embedder=embedder, reporter=reporter
            )
            time.sleep(interval)
    except KeyboardInterrupt:
        err.print("[yellow]Stopped.[/yellow]")


# ── baselines ────────────────────────────────────────────────────────────────
def _baseline_clusters(source: str, redact: bool) -> tuple[list[Cluster], int]:
    """Known-good logs as baseline clusters: noise lines are kept one per cluster."""
    from denoiser.baselines.manager import split_noise

    analysis = run_pipeline(open_source(source), redact=redact, source=source)
    clusters = split_noise(
        analysis.clusters,
        analysis.templates,
        analysis.vectors,
        analysis.deduper.get_all_groups(),
        analysis.deduper.get_all_counts(),
    )
    return clusters, analysis.total_lines


@command("build-baseline")
def build_baseline(
    source: str = typer.Argument(..., help="Known-good log file, directory or '-' for stdin."),
    output: str = typer.Option(
        "baseline.index", "--output", "-o",
        help="Directory to write the baseline to (replaced if it is already a baseline).",
    ),
    redact: bool = typer.Option(
        True, "--redact/--no-redact", help="Mask secrets and PII before they are stored."
    ),
) -> None:
    """Create a baseline index from known-good logs."""
    from denoiser.baselines.manager import BaselineManager

    clusters, total = _baseline_clusters(source, redact)
    with _status("Writing baseline…"):
        BaselineManager(output).build(clusters, total)
    err.print(
        f"[bold green]✔[/bold green] Baseline {escape(output)}: "
        f"{len(clusters):,} patterns from {total:,} lines."
    )


@command("update-baseline")
def update_baseline(
    baseline: str = typer.Argument(..., help="Existing baseline index."),
    source: str = typer.Argument(..., help="More known-good logs to merge in."),
    redact: bool = typer.Option(
        True, "--redact/--no-redact", help="Mask secrets and PII before they are stored."
    ),
) -> None:
    """Merge more known-good logs into an existing baseline.

    A pattern close to a stored one updates it (labels and acknowledgements are
    kept); anything else is added as a new pattern.
    """
    from denoiser.baselines.manager import BaselineManager

    bm = BaselineManager(baseline)
    bm.check_compatible()
    clusters, total = _baseline_clusters(source, redact)
    with _status("Merging into baseline…"):
        merged, added = bm.merge(clusters, total)
    err.print(
        f"[bold green]✔[/bold green] Baseline {escape(baseline)}: {merged:,} pattern(s) "
        f"updated, {added:,} added, from {total:,} lines."
    )


@command("inspect-baseline")
def inspect_baseline(
    baseline: str = typer.Argument(..., help="Baseline index."),
) -> None:
    """Print a baseline's metadata and every pattern it stores."""
    from denoiser.baselines.manager import BaselineManager

    bm = BaselineManager(baseline)
    meta = bm.get_metadata()
    rows = bm.list_clusters()

    out = Console()
    out.print(f"[bold]Baseline[/bold] {escape(baseline)}")
    out.print(f"  Created:        {meta.created_at}")
    out.print(f"  Model:          {meta.embedding_model}")
    out.print(f"  Patterns:       {len(rows):,}")
    out.print(f"  Labeled:        {sum(1 for r in rows if r.get('label')):,}")
    out.print(f"  Acknowledged:   {sum(1 for r in rows if r.get('is_acknowledged')):,}")
    out.print(f"  Logs processed: {meta.total_logs_processed:,}")

    table = Table(expand=True, pad_edge=False)
    table.add_column("ID", justify="right", no_wrap=True)
    table.add_column("Size", justify="right", no_wrap=True)
    table.add_column("Label", max_width=24)
    table.add_column("Ack", no_wrap=True)
    table.add_column("Pattern", ratio=1, overflow="fold")
    for r in rows:
        raw = " ".join(str(r.get("representative_raw") or "").split())
        table.add_row(
            str(r["cluster_id"]),
            f"{r.get('size') or 0:,}",
            escape(r.get("label") or "-"),
            "yes" if r.get("is_acknowledged") else "-",
            escape(raw[:300]),
        )
    out.print()
    out.print(table)


@command()
def explain(
    cluster: int = typer.Option(..., "--cluster", "-c", help="Pattern ID (see inspect-baseline)."),
    baseline: str = typer.Option("baseline.index", "--baseline", "-b", help="Baseline index."),
) -> None:
    """Show one stored pattern from a baseline."""
    from denoiser.baselines.manager import BaselineManager

    record = BaselineManager(baseline).get_cluster(cluster)
    if record is None:
        raise BaselineError(f"Pattern {cluster} is not in baseline {baseline}.")

    out = Console()
    out.print(f"[bold]Pattern {cluster}[/bold] in {escape(baseline)}")
    out.print(f"  Label:        {escape(record.get('label') or '-')}")
    out.print(f"  Acknowledged: {'yes' if record.get('is_acknowledged') else 'no'}")
    out.print(f"  Size:         {record.get('size') or 0:,} lines")
    out.print("\n[bold]Template[/bold] (normalized)")
    out.print(f"  {escape(str(record.get('representative_template') or ''))}")
    out.print("\n[bold]Example line[/bold]")
    out.print(f"  {escape(str(record.get('representative_raw') or ''))}\n")


@command()
def label(
    cluster: int = typer.Argument(..., help="Pattern ID to label."),
    name: str = typer.Argument(..., help="Human-readable name for the pattern."),
    baseline: str = typer.Option("baseline.index", "--baseline", "-b", help="Baseline index."),
) -> None:
    """Name a stored pattern; the name shows in reports that match it."""
    from denoiser.baselines.manager import BaselineManager

    BaselineManager(baseline).update_cluster_metadata(cluster, label=name)
    err.print(f"[bold green]✔[/bold green] Pattern {cluster} labeled {escape(repr(name))}.")


@command()
def acknowledge(
    cluster: int = typer.Argument(..., help="Pattern ID to acknowledge."),
    baseline: str = typer.Option("baseline.index", "--baseline", "-b", help="Baseline index."),
    undo: bool = typer.Option(False, "--undo", help="Remove the acknowledgement."),
) -> None:
    """Mark a stored pattern as known-safe: lines near it report as known, not rare or new.

    High-risk anomalies are never downgraded.
    """
    from denoiser.baselines.manager import BaselineManager

    BaselineManager(baseline).update_cluster_metadata(cluster, is_acknowledged=not undo)
    state = "no longer acknowledged" if undo else "acknowledged"
    err.print(f"[bold green]✔[/bold green] Pattern {cluster} {state}.")


def _bucket(bucket: str | None) -> str:
    resolved = bucket or os.environ.get("SLD_S3_BUCKET")
    if not resolved:
        raise ConfigurationError("No S3 bucket: pass --bucket or set SLD_S3_BUCKET.")
    return resolved


@command("push-baseline")
def push_baseline(
    baseline: str = typer.Argument(..., help="Local baseline index."),
    name: str = typer.Argument(..., help="Remote name, e.g. 'prod-v1'."),
    bucket: str | None = typer.Option(None, "--bucket", help="S3 bucket (default: SLD_S3_BUCKET)."),
) -> None:
    """Upload a baseline to S3 (uses your AWS credentials)."""
    from denoiser.baselines.manager import BaselineManager
    from denoiser.integrations.storage import S3Storage

    BaselineManager(baseline).get_metadata()  # refuse to upload a non-baseline
    resolved = _bucket(bucket)
    if not S3Storage(resolved).push(Path(baseline), name):
        raise BaselineError(f"Upload of {baseline} to s3://{resolved}/{name}.zip failed.")
    err.print(f"[bold green]✔[/bold green] Pushed {escape(baseline)} to s3://{resolved}/{name}.zip")


@command("pull-baseline")
def pull_baseline(
    name: str = typer.Argument(..., help="Remote name of the baseline."),
    output: str = typer.Option("baseline.index", "--output", "-o", help="Local directory."),
    bucket: str | None = typer.Option(None, "--bucket", help="S3 bucket (default: SLD_S3_BUCKET)."),
) -> None:
    """Download a baseline from S3 (replaces OUTPUT if it is a baseline)."""
    from denoiser.integrations.storage import S3Storage

    resolved = _bucket(bucket)
    if not S3Storage(resolved).pull(name, Path(output)):
        raise BaselineError(f"Download of s3://{resolved}/{name}.zip failed.")
    err.print(f"[bold green]✔[/bold green] Pulled '{escape(name)}' to {escape(output)}")


def main() -> None:
    """Console-script entry point."""
    app()


if __name__ == "__main__":
    sys.exit(main())
