# Incident Triage Agent — Sentry Agent Tracing Challenge

A reproducible Python benchmark and multi-step AI agent built for the **DEV.to × Sentry Agent Tracing Challenge** (`#sentrychallenge`).

It instruments an automated production incident triage agent with **Sentry AI Agent Monitoring** (`sentry-sdk 3.1.0` streaming spans: `gen_ai.invoke_agent`, `gen_ai.chat`, and `gen_ai.execute_tool`) and compares a realistic **Before (`buggy`)** agent against a trace-informed **After (`fixed`)** agent across three synthetic production incidents (`checkout`, `catalog`, and `billing`).

## What the Traces Exposed

Both versions reached **100% root-cause accuracy**, so standard application logs made the agent look healthy. Sentry Agent Tracing revealed four concrete issues hidden inside the execution tree:

1. **Silent Pagination Retry Loop**: Empty log pages returned ambiguous status text, causing the agent to call `query_logs` six times per incident (`27` tool calls vs `12`).
2. **Quadratic Context Bloat**: Each empty page attached ~7 KB of raw diagnostic stack frames directly into conversation history, pushing total token usage to `156,473` across three incidents.
3. **Serial Read-Only Tool Waterfall**: Independent read-only checks (`fetch_metrics`, `fetch_recent_deploys`, `fetch_service_topology`) ran sequentially instead of concurrently.
4. **Concurrent Span Parent Corruption (Instrumentation Bug)**: Running tools with `asyncio.gather` initially shared a mutable Sentry scope, attaching sibling tool spans and the final LLM span under the wrong parent until each concurrent tool received an isolated scope.

## Measured Before vs. After Benchmark

Command: `python scripts/run_benchmark.py --mode compare --backend mock --offline`

One offline run on Windows with Python 3.12.8 produced 6 traces and 78 spans. Latency and trace IDs vary. Mock tokens are estimates (UTF-8 bytes divided by four, rounded up per input or output). Costs use $0.15 per million input tokens and $0.60 per million output tokens.

| Metric | Before (`buggy`) | After (`fixed`) | Change |
| :--- | ---: | ---: | ---: |
| Total Latency (ms) | 2,605.58 | 805.74 | **-69.08%** |
| LLM Calls | 24 | 9 | **-62.50%** |
| Tool Calls | 27 | 12 | **-55.56%** |
| Input Tokens | 156,261 | 2,004 | **-98.72%** |
| Output Tokens | 212 | 92 | **-56.60%** |
| Total Tokens | 156,473 | 2,096 | **-98.66%** |
| Estimated Cost (USD) | $0.02356635 | $0.00035580 | **-98.49%** |
| Root Cause Accuracy | 100.0% | 100.0% | +0.0 pp |

## Quick Start

Use Python 3.11+ from the project root. Keep any existing .env file.

Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

macOS / Linux

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
test -e .env || cp .env.example .env
```

### 1. Run Offline Comparison & Generate Local Trace Replay

```bash
python scripts/run_benchmark.py --mode compare --backend mock --offline
```

Outputs:
- `artifacts/benchmark_report.json` — full per-incident metrics and trace IDs
- `artifacts/trace_replay.html` — portable, self-contained span waterfall viewer built directly from captured Sentry SDK v2 envelopes

### 2. Send Live Traces to Your Sentry Project

Set `SENTRY_DSN` in `.env`, then run:

```bash
python scripts/run_benchmark.py --mode compare --backend mock
```

With a nonempty DSN, the SDK sends synthetic prompts, validated decisions and tool data. Check the printed trace IDs in Sentry to confirm ingestion. HTTP runs overwrite the JSON report and leave any previous offline HTML unchanged. Keep secrets out of model and provider names. Use a trusted endpoint with its own API key.

To run against an OpenAI-compatible model (OpenAI, DeepSeek, Ollama, OpenRouter):

```bash
# Set OPENAI_API_KEY, OPENAI_BASE_URL, and OPENAI_MODEL in .env
python scripts/run_benchmark.py --mode compare --backend openai
```

### 3. Run the Test Suite

```bash
pytest -v
```

The test suite verifies Sentry v2 envelope structure, span parent-child hierarchy, concurrent tool overlap, loop-guard enforcement, context compaction, and real loopback HTTP transport delivery.

## Project Structure

```text
sentry-agent-tracing-challenge/
├── src/triage_agent/
│   ├── __init__.py
│   ├── agent.py      # Buggy vs. fixed agent loops, loop guard, token budget, isolated scopes
│   ├── models.py     # Deterministic MockPlanner + OpenAI-compatible async client
│   ├── tools.py      # Three incident datasets and simulated telemetry/deploy/topology tools
│   ├── tracing.py    # Sentry SDK 3.1.0 streaming span helpers + InMemorySpanCapture
│   └── replay.py     # Self-contained HTML trace waterfall generator
├── scripts/
│   └── run_benchmark.py
├── tests/
│   ├── test_policies.py
│   └── test_traces.py
├── artifacts/        # Generated locally by the offline command
│   ├── benchmark_report.json
│   └── trace_replay.html
├── .env.example
├── .gitignore
├── pyproject.toml
├── requirements.txt
├── DEV_POST_DRAFT.md
└── README.md
```
