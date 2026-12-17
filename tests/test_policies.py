import asyncio
import json
from dataclasses import replace

import httpx
import pytest
import sentry_sdk

from triage_agent.agent import compact, investigate, validate
from triage_agent.models import MockPlanner, OpenAIPlanner, Reply, estimate
from triage_agent.tools import INCIDENTS, LoopGuard
from triage_agent.tracing import configure


def test_budget_evicts_complete_pairs():
    messages = [{"content": str(i) * 100} for i in range(10)]
    compact(messages, budget=130)
    assert [m["content"][0] for m in messages] == list("0189")
    assert estimate(messages) <= 130
    with pytest.raises(ValueError, match="budget"):
        compact(messages, budget=10)


def test_guard_distinguishes_pages_until_exhaustion():
    guard = LoopGuard()
    assert guard.allow("checkout", 1)
    assert not guard.allow(" Checkout ", 1)
    assert guard.allow("checkout", 2)
    guard.close("checkout")
    assert not guard.allow("checkout", 3)
    assert guard.allow("catalog", 1)


def test_guard_interrupts_a_stubborn_model():
    class Stubborn(MockPlanner):
        async def complete(self, messages):
            return Reply({"action": "query_logs", "page": 1}, self.model, 20, 7, True)

    capture = configure()
    with pytest.raises(RuntimeError, match="loop guard"):
        asyncio.run(investigate(INCIDENTS[0], "fixed", Stubborn()))
    sentry_sdk.flush()
    assert sum(s["name"] == "execute_tool query_logs" for s in capture.spans) == 1
    root, = [s for s in capture.spans if s["is_segment"]]
    assert root["attributes"]["triage.guard_blocks"]["value"] == 2
    assert root["status"] != "ok"


def test_scorer_is_separate_from_planner():
    configure()
    inconsistent = replace(INCIDENTS[0], expected="short_timeout")
    run = asyncio.run(investigate(inconsistent, "fixed", MockPlanner()))
    assert not run["correct"]
    assert run["decision"]["cause"] == "pool_exhaustion"


@pytest.mark.parametrize("action", [{"action": "shell"}, {"action": "query_logs", "page": -1},
                                    {"action": "query_logs", "page": True}])
def test_unknown_or_invalid_tool_rejected(action):
    with pytest.raises(ValueError):
        validate(action)


@pytest.mark.parametrize("with_usage", [True, False])
def test_chat_completions_end_to_end(monkeypatch, with_usage):
    monkeypatch.setenv("OPENAI_API_KEY", "unit-test-only")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://provider.invalid/v1/")
    monkeypatch.setenv("OPENAI_MODEL", "example")
    capture = configure()
    actions = iter([{"action": "query_logs", "page": 1}, {"action": "collect_signals"},
                    {"action": "diagnose", "cause": "cold_cache", "release": "v17"}])

    def endpoint(request):
        assert str(request.url) == "https://provider.invalid/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer unit-test-only"
        assert json.loads(request.content)["model"] == "example"
        assert b"partition_001" not in request.content
        body = {"model": "example-2026", "choices": [
            {"message": {"content": json.dumps(next(actions))}}]}
        if with_usage:
            body["usage"] = {"prompt_tokens": 43, "completion_tokens": 12}
        return httpx.Response(200, json=body)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
            return await investigate(INCIDENTS[1], "fixed", OpenAIPlanner(client))

    result = asyncio.run(run())
    sentry_sdk.flush()
    assert result["correct"]
    assert all(c["estimated"] != with_usage for c in result["chats"])
    if with_usage:
        assert result["total_tokens"] == 165
    assert "unit-test-only" not in json.dumps(capture.spans)
    assert "example-2026" in json.dumps(capture.spans)
