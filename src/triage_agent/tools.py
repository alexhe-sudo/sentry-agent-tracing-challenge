"""Synthetic read-only data sources. No production connectivity or credentials."""

import asyncio
from dataclasses import dataclass


@dataclass(frozen=True)
class Incident:
    service: str
    dependency: str
    symptom: str
    change: str
    release: str
    expected: str


INCIDENTS = (
    Incident("checkout", "postgres", "db_wait_ms=2100", "db_pool:40->4", "v42", "pool_exhaustion"),
    Incident("catalog", "redis", "cache_miss_pct=98", "key_prefix:a->b", "v17", "cold_cache"),
    Incident("billing", "gateway", "upstream_p95_ms=320", "timeout_ms:500->50", "v81", "short_timeout"),
)
SIGNALS = ("fetch_metrics", "fetch_recent_deploys", "fetch_service_topology")
DELAYS = dict(query_logs=0.045, fetch_metrics=0.090, fetch_recent_deploys=0.110,
              fetch_service_topology=0.100)
# The search service attaches the same client diagnostic stack to every empty page.
STACK = [f"at logclient.search.partition_{i:03d}.scan(scanner.py:{120+i}) [cursor=none]"
         for i in range(100)]


async def read(name: str, incident: Incident, fixed: bool) -> dict:
    await asyncio.sleep(DELAYS[name])
    if name == "query_logs":
        result = {"rows": [], "diagnostics": STACK}
        if fixed:
            return dict(result, status="exhausted", has_more=False, next_page=None)
        return dict(result, status="partial", hint="No matches yet. Try again?")
    if name == "fetch_metrics":
        return {"signal": incident.symptom, "error_pct": 19}
    if name == "fetch_recent_deploys":
        return {"release": incident.release, "change": incident.change, "minutes_ago": 3}
    if name == "fetch_service_topology":
        return {"service": incident.service, "upstream": incident.dependency}
    raise ValueError("Unknown tool")


class LoopGuard:
    """At most one physical read per logical page within a single investigation."""

    def __init__(self):
        self.seen = set()
        self.exhausted = set()

    def allow(self, service: str, page: int) -> bool:
        key = (service.strip().casefold(), int(page))
        if key in self.seen or key[0] in self.exhausted:
            return False
        self.seen.add(key)
        return True

    def close(self, service: str):
        self.exhausted.add(service.strip().casefold())
