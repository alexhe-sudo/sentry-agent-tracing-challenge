---
title: "My Incident Triage Agent Had 100% Accuracy — Until Sentry Agent Tracing Showed It Burning 98.66% of Its Tokens"
published: false
tags: sentrychallenge, ai, observability, python
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02).*

## What I Built

I built **Incident Triage Agent**, a multi-step Python AI agent that diagnoses synthetic production incidents across three services (`checkout`, `catalog`, and `billing`) by inspecting logs, metrics, recent deployments, and service dependency topology.

It uses **Sentry SDK 3.1.0 streaming spans** (`gen_ai.invoke_agent`, `gen_ai.chat`, `gen_ai.execute_tool`) and supports both real OpenAI-compatible endpoints (OpenAI, DeepSeek, Ollama, OpenRouter) and a deterministic local planner so anyone can reproduce the mock trace structure in seconds.

- **GitHub Repository**: https://github.com/alexhe-sudo/sentry-agent-tracing-challenge
- **Interactive Local Trace Replay**: `artifacts/trace_replay.html` (generated directly from captured Sentry v2 envelopes)

## Why Standard Logs Missed Everything

Across all three incidents, the agent returned the exact root cause and offending release (`pool_exhaustion / v42`, `cold_cache / v17`, `short_timeout / v81`).

On paper, accuracy was **100%**. In production, the agent would have quietly burned through latency budgets and token spend.

## What Sentry Agent Tracing Revealed

Once I wrapped each agent run in `gen_ai.invoke_agent` with sibling `gen_ai.chat` and `gen_ai.execute_tool` spans recording token usage, arguments, results, and latency, four distinct problems jumped out immediately on the waterfall.

![Sentry Before (buggy) Trace Waterfall — 884.65ms, 18 spans with 6x query_logs loop and serial tool staircase](https://raw.githubusercontent.com/alexhe-sudo/sentry-agent-tracing-challenge/main/docs/images/sentry-before-buggy.png)
*Live Sentry trace (`22a91035f3f74dcd81a75ac566892109`) for the `checkout` incident before fixes: `884.65 ms` root duration across 18 spans (6 repeated `query_logs` loops followed by 3 sequential tool calls).*

### 1. Silent Pagination Retry Loop

When `query_logs` returned an empty page, the payload looked ambiguous enough that the model kept requesting page 1 again across multiple turns. Across three incidents, the agent made **27 tool calls** and **24 LLM calls** when only 12 tool calls and 9 LLM calls were needed.

### 2. Quadratic Context Bloat (~7 KB per Empty Page)

Each empty log page carried roughly 7 KB of raw diagnostic stack metadata. Because the `buggy` loop appended raw tool results verbatim into the message history, every subsequent `gen_ai.chat` span re-sent all previous dumps. Input tokens ballooned to **156,261** for three tiny incidents.

### 3. Serial Read-Only Tool Waterfall

Metrics, deployment history, and dependency topology are independent read-only lookups. The trace waterfall showed them stacked head-to-tail in a staircase pattern (`fetch_metrics` 92.49 ms → `fetch_recent_deploys` 123.43 ms → `fetch_service_topology` 107.38 ms), inflating total 3-incident latency to **2,666.40 ms**.

### 4. Bonus Instrumentation Bug Caught by the Trace Tree

When I first switched the three read-only tools to `asyncio.gather`, the waterfall revealed a subtle bug in my own instrumentation: concurrent coroutines shared the same mutable Sentry scope, causing sibling tool spans and the final `gen_ai.chat` span to attach under the wrong parent span.

Giving each concurrent tool call its own isolated Sentry scope fixed the hierarchy so every `gen_ai.chat` and `gen_ai.execute_tool` span sits cleanly as a direct child of `gen_ai.invoke_agent` without inflating model latency with tool runtime.

## How I Fixed It

Guided directly by the trace spans, I implemented three targeted fixes in `src/triage_agent/agent.py`:

1. **Structured Pagination + Loop Guard**: Normalize empty-page responses with explicit exhaustion markers and enforce a deterministic duplicate-call guard so a stubborn model cannot spin indefinitely.
2. **Tool Result Compaction & Context Token Budget**: Extract only actionable incident signals from verbose tool payloads before appending them to conversation history, and evict oldest complete turns when approaching the budget.
3. **Concurrent Read-Only Tool Execution with Isolated Scopes**: Batch independent read-only calls via `asyncio.gather` while isolating each tool's Sentry scope so parent-child span links remain exact.

## Before vs. After Results

![Sentry After (fixed) Trace Waterfall — 260.46ms, 8 spans with single query_logs and concurrent read-only tools](https://raw.githubusercontent.com/alexhe-sudo/sentry-agent-tracing-challenge/main/docs/images/sentry-after-fixed.png)
*Live Sentry trace (`eaa01bd6fab64b1f8932f8c0a2938505`) for the same `checkout` incident after fixes: `260.46 ms` root duration across 8 spans — 1 `query_logs` call, followed by `fetch_metrics`, `fetch_recent_deploys`, and `fetch_service_topology` overlapping concurrently under isolated Sentry scopes.*

Running `python scripts/run_benchmark.py --mode compare --backend mock` (streaming live spans to Sentry Cloud):

One live run on Windows with Python 3.12.8 streamed 6 traces and 78 spans to Sentry (`o4512617714876416.ingest.de.sentry.io`). Latency and trace IDs vary by environment. Mock tokens are estimates (UTF-8 bytes divided by four, rounded up per input or output). Costs use $0.15 per million input tokens and $0.60 per million output tokens.

| Metric | Before (`buggy`) | After (`fixed`) | Change |
| :--- | ---: | ---: | ---: |
| Total Latency (ms) | 2,666.40 | 798.17 | **-70.07%** |
| Single `checkout` Trace (Sentry UI) | 884.65 ms (18 spans) | 260.46 ms (8 spans) | **-70.56%** |
| LLM Calls | 24 | 9 | **-62.50%** |
| Tool Calls | 27 | 12 | **-55.56%** |
| Input Tokens | 156,261 | 2,004 | **-98.72%** |
| Output Tokens | 212 | 92 | **-56.60%** |
| Total Tokens | 156,473 | 2,096 | **-98.66%** |
| Estimated Cost (USD) | $0.02356635 | $0.00035580 | **-98.49%** |
| Root Cause Accuracy | 100.0% | 100.0% | +0.0 pp |

Same 100% diagnostic accuracy — **98.66% fewer tokens**, **98.49% lower cost**, and **70.07% lower total latency**.

## Reproduce It Yourself

```bash
# From the repository root, Python 3.11+ (macOS / Linux)
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pytest -v

python scripts/run_benchmark.py --mode compare --backend mock --offline

# Optional: set SENTRY_DSN in the project root .env for live traces
python scripts/run_benchmark.py --mode compare --backend mock
```

## Key Takeaway

Accuracy tests alone cannot catch agent regressions. A multi-step agent can pass every functional assertion while silently looping, re-sending stale tool output, and running independent lookups one by one. Putting `gen_ai.invoke_agent`, `gen_ai.chat`, and `gen_ai.execute_tool` spans into Sentry turned invisible token burn and scope bugs into obvious, fixable waterfall shapes.
