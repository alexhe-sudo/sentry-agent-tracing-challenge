"""The two planners share the same JSON actions and observation history."""

import asyncio
import json
import os
from dataclasses import dataclass

import httpx

from .tools import SIGNALS


def encode(value) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def estimate(value) -> int:
    """A repeatable approximation, including the message wrappers."""
    return (len(encode(value).encode()) + 3) // 4


@dataclass
class Reply:
    decision: dict
    model: str
    inputs: int
    outputs: int
    estimated: bool


class MockPlanner:
    provider = "mock"
    model = "triage-simulator-v1"

    async def complete(self, messages):
        await asyncio.sleep(0.018)
        observations = [json.loads(m["content"]) for m in messages[2:] if m["role"] == "user"]
        logs = [o for o in observations if "query_logs" in o]
        if not logs or (logs[-1]["query_logs"]["status"] == "partial" and len(logs) < 6):
            action = {"action": "query_logs", "page": 1}
        elif SIGNALS[0] not in observations[-1]:
            action = {"action": "collect_signals"}
        else:
            metrics, deploy, topology = (observations[-1][name] for name in SIGNALS)
            # Infer from observed evidence only. The scorer owns the answer key.
            rules = {
                ("postgres", "db_wait_ms", "db_pool"): "pool_exhaustion",
                ("redis", "cache_miss_pct", "key_prefix"): "cold_cache",
                ("gateway", "upstream_p95_ms", "timeout_ms"): "short_timeout",
            }
            signature = (topology["upstream"], metrics["signal"].split("=")[0],
                         deploy["change"].split(":")[0])
            action = {"action": "diagnose", "cause": rules.get(signature, "unknown"),
                      "release": deploy["release"]}
        return Reply(action, self.model, estimate(messages), estimate(action), True)


class OpenAIPlanner:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.key = os.getenv("OPENAI_API_KEY", "")
        url = httpx.URL(self.base)
        local = url.host in {"127.0.0.1", "localhost", "::1"}
        if not local and (url.scheme != "https" or not self.key):
            raise ValueError("Remote models require HTTPS and OPENAI_API_KEY")
        self.provider = os.getenv("OPENAI_PROVIDER") or {
            "api.openai.com": "openai", "api.deepseek.com": "deepseek",
            "openrouter.ai": "openrouter",
        }.get(url.host, "ollama" if url.port == 11434 else "openai_compatible")

    async def complete(self, messages):
        headers = {"Authorization": "Bearer " + self.key} if self.key else {}
        response = await self.client.post(
            self.base + "/chat/completions", headers=headers,
            json={"model": self.model, "messages": messages},
        )
        if not response.is_success:
            raise RuntimeError(f"Chat Completions HTTP {response.status_code}")
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("Expected a completion object")
        content = body["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise ValueError("Expected text content")
        content = content.strip()
        decision = json.loads(content.removeprefix("```json").removesuffix("```"))
        usage = body.get("usage") or {}
        reported = isinstance(usage, dict) and all(type(usage.get(k)) is int and usage[k] >= 0
                       for k in ("prompt_tokens", "completion_tokens"))
        return Reply(decision, body.get("model") or self.model,
                     usage["prompt_tokens"] if reported else estimate(messages),
                     usage["completion_tokens"] if reported else estimate(content),
                     not reported)
