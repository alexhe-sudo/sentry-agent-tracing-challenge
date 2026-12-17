"""Run the experiment from a source checkout, with or without an editable install."""

import argparse
import asyncio
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

import httpx
import sentry_sdk
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from triage_agent.agent import Rates, investigate
from triage_agent.models import MockPlanner, OpenAIPlanner
from triage_agent.replay import render
from triage_agent.tools import INCIDENTS
from triage_agent.tracing import configure

ROWS = (
    ("Total Latency (ms)", "latency_ms", ",.2f"),
    ("LLM Calls", "llm_calls", ","),
    ("Tool Calls", "tool_calls", ","),
    ("Input Tokens", "input_tokens", ","),
    ("Output Tokens", "output_tokens", ","),
    ("Total Tokens", "total_tokens", ","),
    ("Estimated Cost USD", "estimated_usd", ".8f"),
    ("Root Cause Accuracy", "accuracy", ".1%"),
)


async def benchmark(modes, backend):
    rates = Rates.from_env()
    async with httpx.AsyncClient(timeout=60) as client:
        planner = MockPlanner() if backend == "mock" else OpenAIPlanner(client)
        report = {"backend": backend, "model": planner.model, "provider": planner.provider,
                  "usd_per_million": asdict(rates), "results": {}}
        for mode in modes:
            runs = []
            for incident in INCIDENTS:
                run = await investigate(incident, mode, planner, rates)
                runs.append(run)
                result = run["decision"]
                print(f"{mode:5}  {incident.service:9}  {result['cause']:16} "
                      f"{result['release']:6}  trace={run['trace_id']}")
            totals = {key: sum(r[key] for r in runs) for _, key, _ in ROWS[:-1]}
            totals["accuracy"] = sum(r["correct"] for r in runs) / len(runs)
            report["results"][mode] = {"summary": totals, "runs": runs}
        return report


def table(results):
    titles = {"buggy": "Before (buggy)", "fixed": "After (fixed)"}
    header = f"{'Metric':24}" + "".join(f"{titles[m]:>17}" for m in results)
    if len(results) == 2:
        header += f"{'Change':>12}"
    print("\n" + header + "\n" + "-" * len(header))
    for label, key, fmt in ROWS:
        values = [r["summary"][key] for r in results.values()]
        line = f"{label:24}" + "".join(f"{format(v, fmt):>17}" for v in values)
        if len(values) == 2:
            a, b = values
            if key == "accuracy":
                change = f"{(b-a)*100:+.1f} pp"
            else:
                change = f"{b/a-1:+.2%}" if a else "n/a"
            line += f"{change:>12}"
        print(line)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("buggy", "fixed", "compare"), default="compare")
    parser.add_argument("--backend", choices=("mock", "openai"), default="mock")
    parser.add_argument("--offline", action="store_true", help="Disable Sentry upload even with a DSN")
    args = parser.parse_args()
    load_dotenv(ROOT / ".env", interpolate=False)
    modes = ("buggy", "fixed") if args.mode == "compare" else (args.mode,)
    dsn = "" if args.offline else os.getenv("SENTRY_DSN", "").strip()
    print("Sentry SDK:", "HTTP transport configured" if dsn else "in memory")
    try:
        capture = configure(dsn)
        try:
            report = asyncio.run(benchmark(modes, args.backend))
        finally:
            sentry_sdk.flush(timeout=10)
    except (ValueError, KeyError, TypeError, IndexError, RuntimeError, httpx.HTTPError) as error:
        # Don't echo remote bodies, credentials or endpoint URLs.
        reason = str(error) if type(error) is RuntimeError else type(error).__name__
        parser.error(f"{reason}. Check DSN, endpoint, key, model and JSON action format.")
    report["transport"] = "http" if dsn else "memory"
    table(report["results"])
    output = ROOT / "artifacts"
    output.mkdir(exist_ok=True)
    (output / "benchmark_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    print("\nReport: artifacts/benchmark_report.json")
    if capture is not None:
        (output / "trace_replay.html").write_text(render(report, capture.spans), encoding="utf8")
        print(f"Captured {len(capture.spans)} SDK spans: artifacts/trace_replay.html")
    else:
        print("SDK flush requested. Verify ingestion in Sentry using the trace IDs above.")


if __name__ == "__main__":
    main()
