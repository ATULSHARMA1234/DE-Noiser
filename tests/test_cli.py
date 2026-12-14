"""
The `semantic-log` terminal tool does what its help text says.

Two layers:

* Unit tests for the pieces the CLI is built from (level escalation, the
  normalizer's placeholders, the mode preset, the file tail, the reporter).
* End-to-end runs of the real commands through Typer's CliRunner against a
  baseline built once from data/demo_baseline.log, checking stdout, exit codes
  and what lands on disk.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import numpy as np
import pytest
from typer.testing import CliRunner

from denoiser.cli.main import FileTail, _mode_settings, app
from denoiser.clustering.models import Cluster
from denoiser.config import AnalysisMode, AnomalyLabel, settings
from denoiser.detection.log_level import baseline_level, is_new_failure, level_rank, pattern_level
from denoiser.detection.models import AnomalyResult
from denoiser.detection.scorer import AnomalyScorer
from denoiser.exceptions import IngestionError
from denoiser.levels import level_from_text
from denoiser.preprocessing.normalization import Normalizer
from denoiser.storage.clickhouse_store import resolve_level

REPO = Path(__file__).resolve().parents[1]
BASELINE_LOG = REPO / "data" / "demo_baseline.log"
INCIDENT_LOG = REPO / "data" / "production_failure.log"
WIDE = {"COLUMNS": "200"}

runner = CliRunner()


def run(*args: str, env: dict[str, str] | None = None):
    return runner.invoke(app, list(args), env={**WIDE, **(env or {})})


# ── log levels ──────────────────────────────────────────────────────────────
class TestLogLevel:
    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ("2026-05-09 12:55:48 ERROR [DB] Timeout", "ERROR"),
            ("[info] docker says hi", "INFO"),
            ("WARNING: disk at 90%", "WARN"),
            ("CRITICAL kernel panic", "FATAL"),
            ('{"level":"warn","msg":"slow"}', "WARN"),
            ("ts=1 level=error msg=boom", "ERROR"),
            ("no errors found", None),  # lower-case prose is not a level
            ("", None),
        ],
    )
    def test_level_from_text(self, line, expected):
        assert level_from_text(line) == expected

    def test_exception_without_level_is_an_error(self):
        assert level_rank("ValueError: bad input") == level_rank("ERROR x")
        assert level_rank("Traceback (most recent call last)") == level_rank("ERROR x")

    def test_store_and_cli_read_levels_the_same_way(self):
        # One parser: a key=value level inside a plain-text message is ERROR
        # for the ClickHouse store as well as for the CLI scorer.
        assert resolve_level({"message": "ts=1 level=error msg=boom"}) == "ERROR"

    @pytest.mark.parametrize(
        ("text", "nearest", "expected"),
        [
            ("ERROR [DB] Timeout", "DEBUG [DB] Query ok", True),
            ("ERROR [DB] Timeout", "plain line with no level", True),
            ("FATAL [DB] gone", "ERROR [DB] Timeout", True),
            ("ERROR [DB] Timeout", "ERROR [DB] refused", False),
            ("ERROR [DB] Timeout", "FATAL [DB] gone", False),
            ("WARN [DB] slow", "DEBUG [DB] Query ok", False),
            ("INFO hello", None, False),
        ],
    )
    def test_is_new_failure(self, text, nearest, expected):
        assert is_new_failure(level_rank(text), level_rank(nearest)) is expected

    def test_pattern_level_is_the_worst_template(self):
        assert pattern_level(["INFO [DB] ok", "ERROR [DB] Timeout", "no level"]) == 3
        assert pattern_level(["no level here"]) is None

    def test_baseline_level_prefers_the_stored_worst_level(self):
        row = {"representative_template": "INFO [DB] ok", "max_level": 3}
        assert baseline_level(row) == 3
        # Old baselines have no max_level: fall back to the representative.
        assert baseline_level({"representative_template": "INFO [DB] ok"}) == 1
        assert baseline_level({"representative_template": "x", "max_level": None}) is None


# ── scorer ──────────────────────────────────────────────────────────────────
class _FakeBaseline:
    def __init__(self, nearest: dict):
        self.nearest = nearest

    def check_compatible(self) -> None:
        pass

    def search(self, vectors, k=1):
        return [[self.nearest] for _ in range(len(vectors))]


def _score(template: str, nearest: dict) -> AnomalyResult:
    scorer = AnomalyScorer(_FakeBaseline(nearest))  # type: ignore[arg-type]
    return scorer.score_batch([template], np.zeros((1, 4)))[0]


class TestScorer:
    def test_error_near_a_pattern_that_already_had_errors_stays_known(self):
        # The representative line is INFO, but the stored pattern also held
        # ERROR lines: the ERROR is not new to it.
        r = _score(
            "<TIMESTAMP> ERROR [DB] Timeout waiting for connection",
            {
                "_distance": 0.05,
                "cluster_id": 0,
                "representative_template": "<TIMESTAMP> INFO [DB] Query",
                "max_level": 3,
            },
        )
        assert r.label is AnomalyLabel.KNOWN
        assert r.reason is None

    def test_error_near_a_debug_pattern_is_new(self):
        r = _score(
            "<TIMESTAMP> ERROR [DB] Timeout waiting for connection",
            {"_distance": 0.2, "cluster_id": 0, "representative_template": "<TIMESTAMP> DEBUG [DB] Query"},
        )
        assert r.label is AnomalyLabel.NEW_PATTERN
        assert r.reason

    def test_error_near_an_error_pattern_stays_known(self):
        r = _score(
            "<TIMESTAMP> ERROR [DB] Timeout",
            {"_distance": 0.2, "cluster_id": 0, "representative_template": "<TIMESTAMP> ERROR [DB] refused"},
        )
        assert r.label is AnomalyLabel.KNOWN
        assert r.reason is None

    def test_acknowledged_cluster_downgrades_a_new_pattern(self):
        r = _score(
            "<TIMESTAMP> INFO [Auth] odd",
            {
                "_distance": settings.anomaly_threshold_medium + 0.01,
                "cluster_id": 3,
                "representative_template": "<TIMESTAMP> INFO [Auth] login",
                "is_acknowledged": True,
            },
        )
        assert r.label is AnomalyLabel.KNOWN
        assert r.acknowledged

    def test_acknowledgement_does_not_hide_a_new_failure(self):
        r = _score(
            "<TIMESTAMP> ERROR [Auth] locked out",
            {
                "_distance": 0.2,
                "cluster_id": 3,
                "representative_template": "<TIMESTAMP> INFO [Auth] login",
                "is_acknowledged": True,
            },
        )
        assert r.label is AnomalyLabel.NEW_PATTERN
        assert not r.acknowledged

    def test_acknowledgement_does_not_hide_high_risk(self):
        r = _score(
            "<TIMESTAMP> INFO [X] y",
            {
                "_distance": 0.99,
                "cluster_id": 3,
                "representative_template": "<TIMESTAMP> INFO [Auth] login",
                "is_acknowledged": True,
            },
        )
        assert r.label is AnomalyLabel.HIGH_RISK_ANOMALY


# ── normalizer ──────────────────────────────────────────────────────────────
def test_redacted_ip_placeholder_survives_normalization():
    n = Normalizer()
    redacted, raw = n.normalize_batch(["login from <IPV4>", "login from 10.0.0.1"])
    assert redacted == raw == "login from <IP_ADDRESS>"
    assert n.normalize_single("x <IPV6> y") == "x <IP_ADDRESS> y"


# ── mode presets ────────────────────────────────────────────────────────────
def test_mode_settings_are_restored_even_on_error():
    before = settings.anomaly_threshold_medium
    with pytest.raises(RuntimeError), _mode_settings(AnalysisMode.SECURITY):
        assert settings.anomaly_threshold_medium != before
        raise RuntimeError
    assert settings.anomaly_threshold_medium == before


# ── agent's file tail ───────────────────────────────────────────────────────
class TestFileTail:
    def test_starts_at_end_and_reads_only_new_lines(self, tmp_path):
        log = tmp_path / "app.log"
        log.write_text("old 1\nold 2\n")
        tail = FileTail(log)
        assert tail.read_new() == []
        with log.open("a") as f:
            f.write("new 1\n")
        records = tail.read_new()
        assert [r.raw_text for r in records] == ["new 1"]
        assert records[0].line_number == 3

    def test_from_start_reads_everything(self, tmp_path):
        log = tmp_path / "app.log"
        log.write_text("a\nb\n")
        assert [r.raw_text for r in FileTail(log, from_start=True).read_new()] == ["a", "b"]

    def test_partial_line_waits_for_its_newline(self, tmp_path):
        log = tmp_path / "app.log"
        log.write_text("")
        tail = FileTail(log)
        with log.open("a") as f:
            f.write("half")
        assert tail.read_new() == []
        with log.open("a") as f:
            f.write(" done\n")
        assert [r.raw_text for r in tail.read_new()] == ["half done"]

    def test_truncation_restarts_from_the_top(self, tmp_path):
        log = tmp_path / "app.log"
        log.write_text("one\ntwo\nthree\n")
        tail = FileTail(log)
        log.write_text("fresh\n")
        assert [r.raw_text for r in tail.read_new()] == ["fresh"]

    def test_rotation_follows_the_new_file(self, tmp_path):
        log = tmp_path / "app.log"
        log.write_text("one\ntwo\nthree\nfour\n")
        tail = FileTail(log)
        os.rename(log, tmp_path / "app.log.1")
        log.write_text("rotated line that is longer than before\n" * 3)
        assert len(tail.read_new()) == 3

    def test_missing_file_is_an_ingestion_error(self, tmp_path):
        with pytest.raises(IngestionError):
            FileTail(tmp_path / "nope.log")


# ── reporter ────────────────────────────────────────────────────────────────
def _cluster() -> Cluster:
    return Cluster(
        cluster_id=0,
        centroid=np.zeros(4),
        size=3,
        representative_template="<TIMESTAMP> ERROR [DB] Timeout",
        representative_raw="2026-05-09 12:55:48 ERROR [DB] Timeout waiting for connection (30s)",
        templates=["<TIMESTAMP> ERROR [DB] Timeout"],
        representative_source="some/very/long/path/to/a/production_failure.log:271",
    )


@pytest.mark.parametrize(("width", "shows_source"), [(80, False), (160, True)])
def test_table_gives_the_pattern_room_on_narrow_terminals(width, shows_source):
    from rich.console import Console

    from denoiser.reporting.formatters import Reporter

    console = Console(width=width, record=True, file=open(os.devnull, "w"))  # noqa: SIM115
    Reporter(console).print_table([_cluster()], None, 10, 3)
    out = console.export_text()
    assert ("Source" in out) is shows_source
    assert "Timeout waiting for" in out


# ── end to end ──────────────────────────────────────────────────────────────
@pytest.fixture(scope="module")
def baseline(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("bl") / "demo.index"
    result = run("build-baseline", str(BASELINE_LOG), "-o", str(path))
    assert result.exit_code == 0, result.output
    return path


@pytest.fixture
def fresh_baseline(baseline, tmp_path) -> Path:
    copy = tmp_path / "copy.index"
    shutil.copytree(baseline, copy)
    return copy


def _json(*args: str) -> dict:
    result = run("analyze", *args, "-f", "json")
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _row(report: dict, needle: str) -> dict:
    return next(c for c in report["clusters"] if needle in json.dumps(c))


class TestAnalyze:
    def test_missing_file_exits_3(self, tmp_path):
        result = run("analyze", str(tmp_path / "nope.log"))
        assert result.exit_code == 3
        assert "Traceback" not in result.output

    def test_empty_file_exits_3(self, tmp_path):
        empty = tmp_path / "empty.log"
        empty.write_text("")
        assert run("analyze", str(empty)).exit_code == 3

    def test_json_without_baseline_is_valid(self):
        report = _json(str(INCIDENT_LOG), "-n", "3")
        assert report["meta"]["total_logs"] == 300
        assert report["meta"]["clusters_shown"] == 3
        assert report["meta"]["baseline_used"] is False

    def test_secrets_are_redacted_by_default(self, tmp_path):
        log = tmp_path / "pii.log"
        log.write_text("INFO user alice@example.com signed in\n" * 5)
        result = run("analyze", str(log), "-f", "json")
        assert "alice@example.com" not in result.stdout
        assert "alice@example.com" in run("analyze", str(log), "-f", "json", "--no-redact").stdout

    def test_stdin(self):
        result = runner.invoke(app, ["analyze", "-", "-f", "json"], input=INCIDENT_LOG.read_text(), env=WIDE)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["meta"]["total_logs"] == 300

    def test_new_failure_is_flagged_against_the_baseline(self, baseline):
        report = _json(str(INCIDENT_LOG), "-b", str(baseline), "-n", "20")
        assert report["meta"]["baseline_used"] is True
        assert _row(report, "OutOfMemoryError")["anomaly"]["label"] == "new_pattern"
        timeout = _row(report, "Timeout waiting for connection")["anomaly"]
        assert timeout["label"] == "new_pattern"
        assert timeout["reason"]

    def test_all_formats_agree_on_the_status(self, baseline):
        table = run("analyze", str(INCIDENT_LOG), "-b", str(baseline), "-n", "1")
        md = run("analyze", str(INCIDENT_LOG), "-b", str(baseline), "-n", "1", "-f", "markdown")
        assert table.exit_code == md.exit_code == 0
        assert "NEW" in table.stdout and "OutOfMemoryError" in table.stdout
        assert "| NEW |" in md.stdout and "OutOfMemoryError" in md.stdout

    def test_fail_on_anomaly_exits_10(self, baseline):
        result = run("analyze", str(INCIDENT_LOG), "-b", str(baseline), "--fail-on-anomaly", "medium")
        assert result.exit_code == 10
        assert "new_pattern" in result.output

    def test_fail_on_anomaly_passes_below_the_bar(self, baseline):
        assert run("analyze", str(INCIDENT_LOG), "-b", str(baseline), "--fail-on-anomaly", "high").exit_code == 0

    def test_fail_on_anomaly_needs_a_baseline(self):
        assert run("analyze", str(INCIDENT_LOG), "--fail-on-anomaly", "high").exit_code == 2

    def test_missing_baseline_exits_8(self, tmp_path):
        assert run("analyze", str(INCIDENT_LOG), "-b", str(tmp_path / "nope.index")).exit_code == 8

    def test_local_only_refuses_slack(self):
        result = run("analyze", str(INCIDENT_LOG), "--local-only", "--slack-webhook", "https://hooks.slack.com/x")
        assert result.exit_code == 2

    def test_intelligence_without_a_key_is_a_config_error(self, monkeypatch):
        monkeypatch.setattr(settings, "llm_api_key", None, raising=False)
        monkeypatch.setattr(settings, "llm_base_url", None, raising=False)
        assert run("analyze", str(INCIDENT_LOG), "--intelligence").exit_code == 2

    def test_bad_source_uri_is_a_config_error(self):
        assert run("analyze", "k8s://only-a-namespace").exit_code == 2


class TestBaselineCommands:
    def test_build_refuses_to_overwrite_a_non_baseline_directory(self, tmp_path):
        target = tmp_path / "mine"
        target.mkdir()
        (target / "keep.txt").write_text("precious")
        result = run("build-baseline", str(BASELINE_LOG), "-o", str(target))
        assert result.exit_code == 8
        assert (target / "keep.txt").read_text() == "precious"

    def test_inspect(self, baseline):
        result = run("inspect-baseline", str(baseline))
        assert result.exit_code == 0
        assert "all-MiniLM-L6-v2" in result.stdout

    def test_label_with_an_apostrophe_round_trips(self, fresh_baseline):
        assert run("label", "-b", str(fresh_baseline), "0", "Bob's DB pool").exit_code == 0
        explained = run("explain", "-b", str(fresh_baseline), "--cluster", "0")
        assert explained.exit_code == 0
        assert "Bob's DB pool" in explained.stdout

    @pytest.mark.parametrize(
        "args",
        [
            ("explain", "--cluster", "999"),
            ("label", "999", "x"),
            ("acknowledge", "999"),
        ],
    )
    def test_unknown_pattern_exits_8(self, fresh_baseline, args):
        cmd, *rest = args
        result = run(cmd, "-b", str(fresh_baseline), *rest)
        assert result.exit_code == 8
        assert "Pattern 999 is not in baseline" in result.output

    def test_acknowledge_and_undo(self, fresh_baseline):
        assert run("acknowledge", "-b", str(fresh_baseline), "0").exit_code == 0
        assert "yes" in run("explain", "-b", str(fresh_baseline), "--cluster", "0").stdout
        assert run("acknowledge", "-b", str(fresh_baseline), "0", "--undo").exit_code == 0
        assert "Acknowledged: no" in run("explain", "-b", str(fresh_baseline), "--cluster", "0").stdout

    @pytest.mark.parametrize("log", ["globalmart_payment-gateway.log", INCIDENT_LOG.name])
    def test_a_log_is_known_to_its_own_baseline(self, log, tmp_path):
        # Mixed-level clusters (INFO and ERROR lines of one component) must not
        # flag their own ERROR lines as new failures.
        path = REPO / "data" / log
        index = tmp_path / "self.index"
        assert run("build-baseline", str(path), "-o", str(index)).exit_code == 0
        report = _json(str(path), "-b", str(index), "-n", "1000")
        flagged = [c for c in report["clusters"] if c["anomaly"]["label"] != "known"]
        assert flagged == []

    def test_update_baseline_learns_the_new_logs(self, fresh_baseline):
        result = run("update-baseline", str(fresh_baseline), str(INCIDENT_LOG))
        assert result.exit_code == 0, result.output
        assert "added" in result.output
        report = _json(str(INCIDENT_LOG), "-b", str(fresh_baseline), "-n", "20")
        assert _row(report, "Timeout waiting for connection")["anomaly"]["label"] == "known"
