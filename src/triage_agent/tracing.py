"""Manual instrumentation for sentry-sdk 3.x streaming spans."""

import json
from contextlib import contextmanager
from time import perf_counter

import sentry_sdk as sentry

from .models import encode


class InMemorySpanCapture(sentry.Transport):
    """Consume the actual v2 envelopes at the SDK transport boundary, without DNS."""

    def __init__(self):
        super().__init__()
        self.spans = []

    def capture_envelope(self, envelope):
        for item in envelope.items:
            if item.headers["type"] == "span":
                self.spans.extend(json.loads(item.get_bytes())["items"])


def configure(dsn="", capture=None):
    def sanitize(span, hint):
        attributes = span.get("attributes") or {}
        for key in ("server.address", "process.command_args", "user.ip_address"):
            attributes.pop(key, None)
        return span

    if not dsn and capture is None:
        capture = InMemorySpanCapture()
    sentry.init(
        dsn=dsn or "http://offline@localhost/1",
        transport=capture,
        traces_sample_rate=1.0,
        default_integrations=False,
        auto_enabling_integrations=False,
        environment="triage-lab",
        before_send_span=sanitize,
        server_name="triage-lab",
    )
    return capture


class Trace:
    def __init__(self, mode, planner, service):
        sentry.new_trace()
        self.agent = f"Incident Triage ({mode})"
        self.common = {
            "gen_ai.agent.name": self.agent,
            "gen_ai.provider.name": planner.provider,
            "triage.mode": mode,
            "triage.service": service,
        }

    @contextmanager
    def step(self, operation, target, **extra):
        attributes = {
            **self.common, **extra,
            "sentry.op": f"gen_ai.{operation}",
            "gen_ai.operation.name": operation,
        }
        start = perf_counter()
        with sentry.start_span(name=f"{operation} {target}", attributes=attributes) as span:
            if operation == "invoke_agent":
                self.common["gen_ai.conversation.id"] = span.trace_id
                span.set_attribute("gen_ai.conversation.id", span.trace_id)
            try:
                yield span
            finally:
                span.set_attribute("triage.latency_ms", (perf_counter() - start) * 1000)


def messages_json(messages):
    return encode([{"role": m["role"], "parts": [{"type": "text", "content": m["content"]}]}
                   for m in messages])


def tool_data(span, args, result):
    data = encode(result)
    span.set_attributes({
        "gen_ai.tool.call.arguments": encode(args),
        "gen_ai.tool.call.result": data,
        "gen_ai.tool.input": encode(args),
        "gen_ai.tool.output": data,
        "triage.raw_bytes": len(data.encode()),
    })
