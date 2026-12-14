# SemanticOS

SemanticOS is a privacy-first, hyperscale, on-premise log analysis and observability platform. It uses semantic clustering (HDBSCAN), a causal proximity scorer, and a local LLM to automatically denoise millions of logs, find root causes, and trigger automated runbooks — all without your data ever leaving your infrastructure.

| Raw ingest | After semantic clustering |
|---|---|
| ![Raw logs](assets/raw_logs.png) | ![Denoised output](assets/denoised_output.png) |

*The file this previously pointed at (`semanticos_dashboard_mockup.png`) was never
in the repository, so the first thing anyone saw on GitHub was a broken image.
These two are real output, and they show the thing the product is for.*

## Why SemanticOS?
Modern enterprise observability tools (like Datadog, Splunk, or New Relic) are expensive and require you to send sensitive PII and infrastructure data to third-party clouds. SemanticOS provides the same advanced AIOps features for free, running entirely on your own hardware.

### Key Features
- **Semantic Clustering:** Automatically groups similar log lines into unique pattern templates using a hybrid Agglomerative/HDBSCAN pipeline over local sentence embeddings.
- **Issue Tracking:** Folds each run's clusters into durable issues keyed on the log pattern itself, so one failing pattern keeps a single identity across runs — first/last seen, an occurrence trend, tag prevalence, samples, triage state, assignee, comments, and the deploy that most likely introduced it. Recurrence after resolution reopens the issue as a regression.
- **Causal Root-Cause Analysis:** Correlates clustered events across services within a sliding time window to surface directed, cross-service causal links.
- **Predictive AI & SLOs:** Computes availability/latency SLIs from real ingested logs, tracks error budgets, and uses Holt-Winters forecasting to predict when an SLO will breach.
- **Distributed Tracing (OTLP):** Ingests and stores OpenTelemetry spans in ClickHouse. A separate optional **eBPF agent** captures kernel-level process-execution telemetry on Linux (via bcc/libbpf) — this is host telemetry, not span-level distributed tracing.
- **Streaming Ingestion:** A Redpanda/Kafka → worker → ClickHouse pipeline with at-least-once delivery and multi-tenant retention tiering. (Throughput depends on your hardware and broker sizing; no specific rate is guaranteed out of the box.)
- **Local LLM Incident Narratives:** Generates human-readable root-cause summaries using a local, OpenAI-compatible model (e.g. Llama 3 via Ollama). Falls back to a heuristic summary when no model is configured.
- **Log Query Language:** A custom query DSL compiled to parameterized ClickHouse SQL.
- **Automated Runbooks:** Triggers automated workflows and multi-channel alerts (Slack, PagerDuty, Teams, generic webhooks) on anomalies.
- **Enterprise Identity:** Real OIDC (Authorization Code + JWKS) *and* real SAML 2.0 SSO — assertions are signature-verified against the IdP certificate, with audience, recipient, validity-window and replay checks — plus SCIM 2.0 provisioning, per-tenant API quotas, and JWT signing-key rotation with an overlap window (no forced sign-out).
- **CI Correlation:** Pulls GitHub Actions workflow logs and deployment/release metadata, so a failing pipeline or a deploy lands in the same timeline as the incident it caused.

> **Sandbox mode.** In **development**, the Kubernetes, AWS CloudWatch, and Docker log connectors fall back to clearly-labeled `"simulated"` sample data when no cluster/credentials/socket is detected, and a mock SSO IdP is available. In **production** both are off: the connectors return a real `502` (unless `ALLOW_SIMULATED_CONNECTORS` is explicitly set) and SSO requires a configured OIDC or SAML IdP. Simulated paths are labeled as such in every API response.

## Architecture

```mermaid
graph TD
    A[Logs / eBPF Traces] --> B[FastAPI Ingestion]
    B --> C[Redpanda / Kafka]
    C --> D[Ingestion Worker]
    D --> E[(ClickHouse)]
    E --> F[Analysis Worker (Clustering & Scoring)]
    F --> G[Local LLM]
    F --> H[(PostgreSQL)]
    H --> I[Next.js Frontend]
```

## Quickstart

### Prerequisites
- Docker & Docker Compose
- Node.js v20+ (required by Next.js 16 / React 19)
- Python 3.12+
- `uv` package manager

### 1. Start Infrastructure
Start Redpanda, ClickHouse, Redis, and PostgreSQL:
```bash
docker-compose up -d
```

### 2. Start Backend
Run the FastAPI application:
```bash
uv run python -m uvicorn denoiser.api.main:app --host 0.0.0.0 --port 8000
```

### 3. Start Frontend
Run the Next.js React frontend:
```bash
cd web
npm install
npm run dev
```

The Command Center will be available at [http://localhost:3000/app](http://localhost:3000/app).

## Command-line tool: `semantic-log`

The CLI needs no services. It reads logs, collapses them into patterns, and
flags what a known-good baseline has not seen.

```bash
uv sync                      # installs the semantic-log command
make demo                    # build a baseline, then analyze an incident against it
```

### Commands

| Command | What it does |
|---|---|
| `analyze SOURCE` | Group lines into patterns, most frequent first (most anomalous first with `-b`). |
| `agent PATH` | Watch a file; analyze each batch of newly appended lines. Ctrl-C stops it (exit 0). |
| `build-baseline SOURCE -o DIR` | Create a baseline from known-good logs. Refuses to overwrite a directory that is not a baseline. |
| `update-baseline BASELINE SOURCE` | Merge more known-good logs into a baseline. |
| `inspect-baseline BASELINE` | Print a baseline's metadata and every stored pattern. |
| `explain -b BASELINE -c ID` | Show one stored pattern. |
| `label -b BASELINE ID NAME` | Name a pattern; the name shows in reports that match it. |
| `acknowledge -b BASELINE ID [--undo]` | Mark a pattern known-safe: lines near it report as known. |
| `push-baseline` / `pull-baseline` | Copy a baseline to or from S3 (`SLD_S3_BUCKET`, your AWS credentials). |

`SOURCE` is a file, a directory, `-` for stdin, `k8s://<namespace>/<pod>`,
`aws://<group>` or `aws://<group>/<stream>`.

### `analyze` options

- `-b, --baseline` compares against a baseline. Each pattern becomes `known`,
  `rare_known`, `new_pattern` or `high_risk_anomaly`.
- `-n, --top` sets how many patterns to show; `-f table|json|markdown` sets the format.
- `-m general|security|performance` picks a sensitivity preset.
- `--fail-on-anomaly low|medium|high` exits 10 when a pattern reaches that level.
  It needs `-b`.
  - `low`: any `rare_known` or worse.
  - `medium`: any `new_pattern` or worse.
  - `high`: any `high_risk_anomaly`.
- `--redact/--no-redact` masks secrets and PII before anything is embedded,
  shown or sent. Redaction is on by default.
- `--intelligence` asks an LLM for an incident summary. It needs
  `SLD_LLM_API_KEY` or `SLD_LLM_BASE_URL`.
- `--slack-webhook URL` posts the summary to Slack.
- `--local-only` refuses a remote LLM and Slack.
- `--save-run` also records the run in the platform's run history
  (`DATABASE_URL`). Without it, the CLI writes nothing outside the baseline.

**Error escalation.** Distance measures what a line is about, not whether it
failed. A line at ERROR or FATAL is at least `new_pattern` when the nearest
baseline pattern never reached that level, however close the text is. The JSON
report gives the reason. `update-baseline` keeps such a line as its own pattern
and does not fold it into the milder one.

Baselines built before this release fall back to each pattern's representative
line for its level. Rebuild them to get the per-pattern worst level and the
current IP-address placeholder.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Unexpected error (`-v` shows the traceback) |
| 2 | Bad option or configuration |
| 3 | Source missing, empty or unreadable |
| 4–7 | Parsing, redaction, embedding or clustering failed |
| 8 | Baseline missing, incompatible, or the pattern ID is not in it |
| 9 | Anomaly scoring failed |
| 10 | `--fail-on-anomaly` threshold reached |
| 130 | Interrupted |

## Documentation
- [Contributing Guidelines](CONTRIBUTING.md)
- [API Reference](docs/api.md)
- [Architecture Details](docs/architecture.md)
- [Operations Runbook (deploy, backup/restore, checklist)](docs/operations.md)
- [Helm chart](deploy/helm/semanticos)
- [Changelog](CHANGELOG.md)
- Load testing: `python scripts/loadtest.py --help`

## License
SemanticOS is source-available under the [Elastic License 2.0](LICENSE). Read it,
modify it, and run it in production on your own infrastructure — including
commercially — at no cost. The limits are that you may not offer it to third
parties as a managed service, circumvent the licence key, or strip the notices.

The core — clustering, issue tracking, RCA, ingest, the UI — is free and stays
free. Enterprise identity, automation, distributed tracing and extended retention
are the commercial tier. See [LICENSING.md](LICENSING.md) for the full boundary,
and for why commits up to `97ad799` remain MIT.
