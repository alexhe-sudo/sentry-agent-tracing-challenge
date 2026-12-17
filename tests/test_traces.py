import asyncio
import gzip
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope

from triage_agent.agent import BUDGET, investigate
from triage_agent.models import MockPlanner
from triage_agent.replay import render
from triage_agent.tools import INCIDENTS, SIGNALS
from triage_agent.tracing import InMemorySpanCapture, configure


# SDK 3.1 uses wall time for each start and monotonic duration for its end.
# On Windows adjacent spans can appear to overlap by one wall-clock tick.
CLOCK_TICK = 0.016


def attrs(span):
    return {k: v["value"] for k, v in span["attributes"].items()}


@pytest.fixture(scope="module")
def experiment():
    capture = configure()

    async def run():
        return {mode: [await investigate(i, mode, MockPlanner()) for i in INCIDENTS]
                for mode in ("buggy", "fixed")}

    runs = asyncio.run(run())
    sentry_sdk.flush()
    assert len({r["trace_id"] for batch in runs.values() for r in batch}) == 6
    assert len(capture.spans) == 78
    return runs, capture.spans


@pytest.mark.parametrize("mode", ["buggy", "fixed"])
def test_sdk_envelope_tree_and_usage(experiment, mode):
    check_tree_and_usage(experiment, mode)


def check_tree_and_usage(experiment, mode):
    runs, spans = experiment
    for run in runs[mode]:
        trace = [s for s in spans if s["trace_id"] == run["trace_id"]]
        root, = [s for s in trace if s["is_segment"]]
        assert attrs(root)["sentry.op"] == "gen_ai.invoke_agent"
        assert attrs(root)["triage.total_tokens"] == run["total_tokens"]
        assert "gen_ai.usage.total_tokens" not in attrs(root)
        assert len(trace) == 1 + run["llm_calls"] + run["tool_calls"]
        inputs, outputs, costs = [], [], []
        for span in sorted(trace, key=lambda s: s["start_timestamp"]):
            a = attrs(span)
            assert a["gen_ai.conversation.id"] == run["trace_id"]
            assert a["gen_ai.agent.name"] == f"Incident Triage ({mode})"
            assert a["sentry.op"] == "gen_ai." + a["gen_ai.operation.name"]
            assert a["triage.latency_ms"] > 0
            assert span["status"] == "ok"
            if span is root:
                continue
            assert span["parent_span_id"] == root["span_id"]
            assert root["start_timestamp"] <= span["start_timestamp"] < span["end_timestamp"]
            assert span["end_timestamp"] <= root["end_timestamp"] + CLOCK_TICK
            if a["sentry.op"] == "gen_ai.chat":
                assert a["gen_ai.request.model"] == a["gen_ai.response.model"] == MockPlanner.model
                assert json.loads(a["gen_ai.input.messages"])[0]["role"] == "user"
                assert json.loads(a["gen_ai.output.messages"])[0]["role"] == "assistant"
                turn = run["chats"][a["triage.turn"] - 1]
                assert a["gen_ai.usage.input_tokens"] == turn["input"]
                assert a["gen_ai.usage.output_tokens"] == turn["output"]
                inputs.append(a["gen_ai.usage.input_tokens"])
                outputs.append(a["gen_ai.usage.output_tokens"])
                costs.append(a["gen_ai.cost.total_tokens"])
                assert inputs[-1] + outputs[-1] == a["gen_ai.usage.total_tokens"]
            else:
                assert a["sentry.op"] == "gen_ai.execute_tool"
                assert a["gen_ai.tool.input"] == a["gen_ai.tool.call.arguments"]
                assert a["gen_ai.tool.output"] == a["gen_ai.tool.call.result"]
                if a["gen_ai.tool.name"] == "query_logs":
                    assert 6000 <= a["triage.raw_bytes"] <= 8192
                    assert json.loads(a["gen_ai.tool.input"])["page"] == 1
                    assert (a["triage.context_bytes"] < 128) == (mode == "fixed")
        assert len(inputs) == run["llm_calls"]
        assert sum(inputs) == run["input_tokens"]
        assert sum(outputs) == run["output_tokens"]
        assert sum(costs) == pytest.approx(run["estimated_usd"])
        if mode == "fixed":
            assert max(inputs) <= BUDGET
        else:
            assert all(b - a > 1600 for a, b in zip(inputs[:6], inputs[1:7]))


def test_waterfall_becomes_parallel(experiment):
    runs, spans = experiment
    for mode, batch in runs.items():
        for run in batch:
            signals = [s for s in spans if s["trace_id"] == run["trace_id"]
                       and attrs(s).get("gen_ai.tool.name") in SIGNALS]
            assert len(signals) == 3
            if mode == "fixed":
                assert max(s["start_timestamp"] for s in signals) < min(s["end_timestamp"] for s in signals)
            else:
                assert all(a["end_timestamp"] <= b["start_timestamp"] + CLOCK_TICK
                           for a, b in zip(signals, signals[1:]))


def test_improvement_and_accuracy(experiment):
    runs, _ = experiment
    for case, before, after in zip(INCIDENTS, runs["buggy"], runs["fixed"], strict=True):
        assert before["correct"] and after["correct"]
        assert before["decision"] == after["decision"] == {
            "action": "diagnose", "cause": case.expected, "release": case.release,
        }
        assert before["tools"].count("query_logs") == 6
        assert after["tools"].count("query_logs") == 1
        assert after["total_tokens"] < before["total_tokens"] * 0.1
        assert after["tool_calls"] <= before["tool_calls"] * 0.5
        assert after["estimated_usd"] < before["estimated_usd"] * 0.1
        assert after["llm_calls"] < before["llm_calls"]
    assert sum(r["latency_ms"] for r in runs["fixed"]) < 0.65 * sum(
        r["latency_ms"] for r in runs["buggy"]
    )


def test_replay_is_portable(experiment):
    runs, spans = experiment
    report = {"model": "<test>", "results": {k: {"runs": v} for k, v in runs.items()}}
    html = render(report, spans)
    assert "&lt;test&gt;" in html
    assert html.count('class="row ') == len(spans)
    assert "diagnostics" not in html and "http://" not in html


def test_real_sdk_http_transport_to_loopback(monkeypatch, tmp_path):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    received = InMemorySpanCapture()
    paths = []
    project = Path(__file__).resolve().parents[1]
    for folder in ("scripts", "src"):
        shutil.copytree(project / folder, tmp_path / folder, ignore=shutil.ignore_patterns("__pycache__"))

    class Sink(BaseHTTPRequestHandler):
        def do_POST(self):
            paths.append(self.path)
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                payload = gzip.decompress(payload)
            received.capture_envelope(Envelope.deserialize(payload))
            self.send_response(200)
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Sink) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = dict(os.environ, SENTRY_DSN=f"http://local@127.0.0.1:{server.server_port}/1")
            subprocess.run(
                [sys.executable, str(tmp_path / "scripts/run_benchmark.py"),
                 "--mode", "compare", "--backend", "mock"],
                cwd=tmp_path.parent, env=env, check=True, timeout=45,
            )
        finally:
            server.shutdown()
            thread.join()
    assert set(paths) == {"/api/1/envelope/"}
    report = json.loads((tmp_path / "artifacts/benchmark_report.json").read_text(encoding="utf8"))
    assert report["transport"] == "http"
    assert not (tmp_path / "artifacts/trace_replay.html").exists()
    runs = {mode: batch["runs"] for mode, batch in report["results"].items()}
    assert len(received.spans) == 78
    assert len({s["span_id"] for s in received.spans}) == 78
    for span in received.spans:
        assert not {"server.address", "process.command_args", "user.ip_address"} & attrs(span).keys()
    for mode in ("buggy", "fixed"):
        check_tree_and_usage((runs, received.spans), mode)
