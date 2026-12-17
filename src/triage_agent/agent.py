"""One decision loop. Only tool semantics, context policy and scheduling vary."""

import asyncio
import math
import os
import re
from dataclasses import dataclass
from time import perf_counter

import sentry_sdk as sentry

from .models import encode, estimate
from .tools import SIGNALS, LoopGuard, read
from .tracing import Trace, messages_json, tool_data

BUDGET = 512
MAX_READS = 6
PROMPT = """Triage a service error spike. Return one JSON object per turn, no prose.
First request {"action":"query_logs","page":1}. On partial results with no cursor
retry page 1 up to six reads total. On exhausted or after six, move on.
Then request {"action":"collect_signals"} once for metrics, deploys and topology.
After signals, correlate the change and symptom and return
{"action":"diagnose","cause":"CODE","release":"VERSION"}.
CODE is pool_exhaustion, cold_cache, short_timeout or unknown. Copy the deployed version."""


@dataclass(frozen=True)
class Rates:
    input: float = 0.15
    output: float = 0.60

    @classmethod
    def from_env(cls):
        rates = cls(float(os.getenv("INPUT_USD_PER_MILLION", "0.15")),
                    float(os.getenv("OUTPUT_USD_PER_MILLION", "0.60")))
        if any(not math.isfinite(r) or r < 0 for r in (rates.input, rates.output)):
            raise ValueError("Prices must be non-negative finite numbers")
        return rates


def compact(messages, budget=BUDGET):
    # Drop whole action/result pairs. Preserve the initial alert and latest evidence.
    while len(messages) > 4 and estimate(messages) > budget:
        del messages[2:4]
    if estimate(messages) > budget:
        raise ValueError("Latest evidence exceeds the prompt budget")


def validate(decision):
    # Never forward arbitrary model prose, extra keys or executable tool names.
    action = decision["action"]
    if action == "query_logs" and type(decision.get("page")) is int and 1 <= decision["page"] <= 99:
        return {"action": action, "page": decision["page"]}
    if action == "collect_signals":
        return {"action": action}
    if action == "diagnose" and decision["cause"] in (
        "pool_exhaustion", "cold_cache", "short_timeout", "unknown"
    ) and re.fullmatch(r"v[0-9]{1,6}", decision["release"]):
        return {"action": action, "cause": decision["cause"], "release": decision["release"]}
    raise ValueError("Invalid planner action")


async def investigate(incident, mode, planner, rates=Rates()):
    fixed = mode == "fixed"
    trace = Trace(mode, planner, incident.service)
    guard = LoopGuard()
    messages = [
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": f"{incident.service} has a 19% error rate. Investigate."},
    ]
    chats, tools = [], []
    stopped = 0
    collected = False
    started = perf_counter()

    async def execute(name, **kwargs):
        args = {"service": incident.service, **kwargs}
        # gather copies context variables, but the active SDK scope is mutable.
        with sentry.new_scope(), trace.step(
            "execute_tool", name, **{"gen_ai.tool.name": name}
        ) as span:
            result = await read(name, incident, fixed)
            tool_data(span, args, result)
            tools.append(name)
            if fixed and name == "query_logs":
                result = {"status": result["status"], "has_more": result["has_more"],
                          "next_page": result["next_page"], "count": len(result["rows"])}
                if not result["has_more"]:
                    guard.close(incident.service)
            span.set_attribute("triage.context_bytes", len(encode(result).encode()))
            return result

    with trace.step("invoke_agent", trace.agent) as root:
        root.set_attribute("gen_ai.request.model", planner.model)
        root.set_attribute("gen_ai.input.messages", messages_json(messages[1:]))
        for turn in range(MAX_READS + 3):
            if fixed:
                compact(messages)
            with trace.step("chat", planner.model) as span:
                span.set_attributes({
                    "gen_ai.request.model": planner.model,
                    "gen_ai.system_instructions": PROMPT,
                    "gen_ai.input.messages": messages_json(messages[1:]),
                    "triage.turn": turn + 1,
                })
                reply = await planner.complete(messages)
                inc = reply.inputs * rates.input / 1_000_000
                out = reply.outputs * rates.output / 1_000_000
                span.set_attributes({
                    "gen_ai.response.model": reply.model,
                    "gen_ai.usage.input_tokens": reply.inputs,
                    "gen_ai.usage.output_tokens": reply.outputs,
                    "gen_ai.usage.total_tokens": reply.inputs + reply.outputs,
                    "gen_ai.cost.input_tokens": inc,
                    "gen_ai.cost.output_tokens": out,
                    "gen_ai.cost.total_tokens": inc + out,
                    "triage.estimated_usage": reply.estimated,
                })
                decision = validate(reply.decision)
                assistant = {"role": "assistant", "content": encode(decision)}
                span.set_attribute("gen_ai.output.messages", messages_json([assistant]))
                chats.append({"input": reply.inputs, "output": reply.outputs,
                              "estimated": reply.estimated, "action": decision["action"]})

            action = decision["action"]
            if action == "diagnose" and collected:
                break
            if action == "query_logs" and not collected:
                page = decision["page"]
                if fixed and not guard.allow(incident.service, page):
                    stopped += 1
                    root.set_attribute("triage.guard_blocks", stopped)
                    if stopped > 1:
                        raise RuntimeError("Model ignored the loop guard twice")
                    result = {"status": "exhausted", "blocked": True, "has_more": False}
                elif len(tools) < MAX_READS:
                    result = await execute("query_logs", page=page)
                else:
                    raise RuntimeError("Log read limit reached")
                observation = {"query_logs": result}
            elif action == "collect_signals" and tools and not collected:
                if fixed:
                    responses = await asyncio.gather(*(execute(name) for name in SIGNALS))
                else:
                    responses = [await execute(name) for name in SIGNALS]
                observation = dict(zip(SIGNALS, responses, strict=True))
                collected = True
            else:
                raise RuntimeError("Planner violated the investigation sequence")
            messages.extend([assistant, {"role": "user", "content": encode(observation)}])
        else:
            raise RuntimeError("Investigation exceeded the turn limit")

        correct = (decision["cause"], decision["release"]) == (incident.expected, incident.release)
        inputs = sum(c["input"] for c in chats)
        outputs = sum(c["output"] for c in chats)
        cost = (inputs * rates.input + outputs * rates.output) / 1_000_000
        # Only chat spans carry billable usage. Aggregating it again would double count.
        root.set_attributes({
            "gen_ai.output.messages": messages_json([assistant]),
            "triage.correct": correct, "triage.root_cause": decision["cause"],
            "triage.total_tokens": inputs + outputs, "triage.estimated_usd": cost,
            "triage.tool_calls": len(tools), "triage.llm_calls": len(chats),
        })
    return {
        "service": incident.service, "trace_id": root.trace_id, "decision": decision,
        "correct": correct, "guard_blocks": stopped, "chats": chats, "tools": tools,
        "latency_ms": round((perf_counter() - started) * 1000, 3),
        "llm_calls": len(chats), "tool_calls": len(tools), "input_tokens": inputs,
        "output_tokens": outputs, "total_tokens": inputs + outputs, "estimated_usd": cost,
    }
