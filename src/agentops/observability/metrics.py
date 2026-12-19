"""Run metrics derived from the case store and the trace store."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Any

TERMINAL = {"resolved", "escalated", "rejected", "halted", "failed"}


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    k = max(0, math.ceil(pct / 100 * len(ordered)) - 1)
    return round(ordered[k], 3)


def compute_metrics(cases: list[dict[str, Any]], spans: list[dict[str, Any]]) -> dict[str, Any]:
    statuses = Counter(c.get("status") for c in cases)
    finished = [c for c in cases if c.get("status") in TERMINAL]
    steps = [c.get("steps", 0) for c in finished]

    approvals_requested = sum(1 for c in cases if c.get("approval_requested"))
    approved = sum(1 for c in cases if c.get("approval_decision") == "approve")
    rejected = sum(1 for c in cases if c.get("approval_decision") == "reject")
    decided = approved + rejected
    auto_resolved = sum(
        1 for c in finished if c.get("status") == "resolved" and not c.get("approval_requested")
    )

    case_latency = [s["duration_ms"] for s in spans if s["name"] in ("case.run", "case.resume")]
    node_lat: dict[str, list[float]] = defaultdict(list)
    llm_lat: list[float] = []
    tokens = 0
    cost = 0.0
    for s in spans:
        if s["name"].startswith("node."):
            node_lat[s["name"][5:]].append(s["duration_ms"])
        elif s["name"].startswith("llm."):
            llm_lat.append(s["duration_ms"])
            a = s.get("attributes", {})
            tokens += int(a.get("gen_ai.usage.input_tokens", 0)) + int(
                a.get("gen_ai.usage.output_tokens", 0)
            )
            cost += float(a.get("agentops.cost_usd", 0.0))

    guardrails = Counter()
    for c in cases:
        for g in c.get("guardrail_events", []) or []:
            guardrails[f"{g.get('guardrail')}:{g.get('decision')}"] += 1

    def rate(n: int, d: int) -> float | None:
        return round(n / d, 3) if d else None

    return {
        "cases_total": len(cases),
        "cases_by_status": dict(statuses),
        "steps_per_case": {
            "mean": round(sum(steps) / len(steps), 2) if steps else None,
            "max": max(steps) if steps else None,
        },
        "invocation_latency_ms": {
            "p50": percentile(case_latency, 50),
            "p95": percentile(case_latency, 95),
        },
        "llm_latency_ms": {
            "p50": percentile(llm_lat, 50),
            "p95": percentile(llm_lat, 95),
            "calls": len(llm_lat),
        },
        "node_latency_p95_ms": {k: percentile(v, 95) for k, v in sorted(node_lat.items())},
        "approval_rate": rate(approved, decided),
        "approvals_requested": approvals_requested,
        "auto_resolution_rate": rate(auto_resolved, len(finished)),
        "escalation_rate": rate(statuses.get("escalated", 0), len(finished)),
        "llm_tokens_total": tokens,
        "llm_cost_usd_total": round(cost, 6),
        "guardrail_events": dict(guardrails),
    }
