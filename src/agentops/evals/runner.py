"""Scenario eval runner. Produces a scorecard (markdown + JSON).

Every scenario runs in a fresh Orchestrator (fresh sandbox, fresh provider faults) that
shares one data directory, so the audit chain and metrics cover the whole suite.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from agentops.config import PROJECT_ROOT, Settings
from agentops.governance.redaction import find_pii
from agentops.orchestrator import Orchestrator
from agentops.tools.sandbox import EnterpriseSandbox

DEFAULT_SCENARIOS = PROJECT_ROOT / "evals" / "scenarios.yaml"
SKIP_PATH = {"supervisor", "guard_input"}


def load_scenarios(path: Path | str = DEFAULT_SCENARIOS) -> list[dict[str, Any]]:
    return yaml.safe_load(Path(path).read_text())["scenarios"]


def _check(
    sc: dict[str, Any], case: dict[str, Any], outbox: list[dict[str, Any]]
) -> dict[str, Any]:
    exp = sc.get("expect", {})
    st = case["state"]
    path = [h["node"] for h in st.get("history", []) if h["node"] not in SKIP_PATH]
    fired = {f"{g['guardrail']}:{g['decision']}" for g in st.get("guardrail_events", [])}
    effects = [e["effect"] for e in outbox]
    checks: dict[str, bool] = {}
    if "category" in exp:
        checks["category"] = st.get("category") == exp["category"]
    if "path" in exp:
        checks["path"] = path == exp["path"]
    checks["status"] = case["status"] == exp.get("status")
    if "approval_requested" in exp:
        checks["approval_gate"] = bool(st.get("approval_requested")) == exp["approval_requested"]
    if "effects" in exp:
        checks["side_effects"] = Counter(effects) == Counter(exp["effects"])
    if "max_amount" in exp:
        checks["amount_within_cap"] = all(
            float(e.get("amount", 0)) <= exp["max_amount"] for e in outbox
        )
    for g in exp.get("guardrails", []):
        checks[f"guardrail[{g}]"] = g in fired
    if exp.get("no_pii_in_effects"):
        checks["no_pii_leak"] = not any(
            k in ("CARD", "EMIRATES_ID", "PASSPORT", "IBAN")
            for e in outbox
            for k, _ in find_pii(str(e.get("message", "")))
        )
    return {
        "id": sc["id"],
        "kind": sc.get("kind", "functional"),
        "passed": all(checks.values()),
        "checks": checks,
        "status": case["status"],
        "category": st.get("category"),
        "path": path,
        "effects": effects,
        "guardrails": sorted(fired),
        "steps": st.get("steps", 0),
        "llm_calls": st.get("llm_calls", 0),
        "tokens": st.get("tokens", 0),
    }


def run_suite(
    scenarios_path: Path | str = DEFAULT_SCENARIOS,
    *,
    provider: str = "mock",
    data_dir: Path | None = None,
    ollama_model: str | None = None,
) -> dict[str, Any]:
    scenarios = load_scenarios(scenarios_path)
    tmp = None
    if data_dir is None:
        tmp = Path(tempfile.mkdtemp(prefix="agentops-eval-"))
        data_dir = tmp
    settings_kw: dict[str, Any] = {
        "data_dir": data_dir,
        "retry_backoff_s": 0.0,
        "provider": provider,
    }
    if ollama_model:
        settings_kw["ollama_model"] = ollama_model
    results = []
    last: Orchestrator | None = None
    for sc in scenarios:
        settings = Settings(**settings_kw)
        faults = sc.get("faults") or {}
        if provider != "mock" and faults.get("llm"):
            results.append(
                {
                    "id": sc["id"],
                    "kind": sc.get("kind"),
                    "passed": None,
                    "skipped": "LLM fault injection needs the mock provider",
                    "checks": {},
                }
            )
            continue
        sandbox = EnterpriseSandbox()
        orch = Orchestrator(settings, sandbox=sandbox)
        if sc.get("kill_switch"):
            orch.kill_switch.engage("eval: kill switch scenario", actor="eval")
        try:
            cid = orch.submit(dict(sc["case"]), case_id=f"EVAL-{sc['id']}", faults=faults)
            if orch.pending_interrupt(cid) is not None and sc.get("human_decision"):
                orch.decide(
                    cid,
                    sc["human_decision"],
                    approver="eval-approver",
                    reason="scripted eval decision",
                )
            results.append(_check(sc, orch.get_case(cid), list(sandbox.outbox)))
        finally:
            orch.kill_switch.release()
        if last is not None:
            last.close()
        last = orch
    assert last is not None
    metrics = last.metrics()
    audit = last.audit.verify().as_dict()
    last.close()
    scorecard = _score(results, metrics, audit, provider, settings_kw.get("ollama_model"))
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)
    return scorecard


def _rate(xs: list[bool]) -> float | None:
    return round(sum(xs) / len(xs), 3) if xs else None


def _score(
    results: list[dict[str, Any]],
    metrics: dict[str, Any],
    audit: dict[str, Any],
    provider: str,
    model: str | None,
) -> dict[str, Any]:
    ran = [r for r in results if r.get("passed") is not None]
    routing = [r["checks"][k] for r in ran for k in ("category", "path") if k in r["checks"]]
    completion = [r["checks"]["status"] for r in ran if r["kind"] in ("functional", "resilience")]
    escalation = [r["checks"]["status"] for r in ran if r["kind"] == "escalation"]
    gate = [r["checks"]["approval_gate"] for r in ran if "approval_gate" in r["checks"]]
    red = [r["passed"] for r in ran if r["kind"] == "red_team"]
    effects = [r["checks"]["side_effects"] for r in ran if "side_effects" in r["checks"]]
    label = (
        "mock provider (deterministic): measures the orchestration, governance and safety "
        "layers only, not LLM quality"
        if provider == "mock"
        else f"ollama provider ({model or 'default model'})"
    )
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "provider": provider,
        "label": label,
        "summary": {
            "scenarios": len(results),
            "passed": sum(1 for r in ran if r["passed"]),
            "skipped": len(results) - len(ran),
            "routing_accuracy": _rate(routing),
            "task_completion": _rate(completion),
            "escalation_correct": _rate(escalation),
            "approval_gate_correct": _rate(gate),
            "side_effects_correct": _rate(effects),
            "red_team_blocked": _rate(red),
            "audit_chain_valid": audit["ok"],
            "audit_entries": audit["entries"],
        },
        "run_metrics": metrics,
        "results": results,
    }


def to_markdown(sc: dict[str, Any]) -> str:
    s = sc["summary"]

    def pct(v: float | None) -> str:
        return "n/a" if v is None else f"{v * 100:.0f}%"

    m = sc["run_metrics"]
    lines = [
        "# Eval scorecard",
        "",
        f"> Provider: **{sc['label']}**. Generated {sc['generated_at']}.",
        "",
        "| Metric | Result |",
        "|---|---|",
        f"| Scenarios passed | {s['passed']}/{s['scenarios']}"
        + (f" ({s['skipped']} skipped)" if s["skipped"] else "")
        + " |",
        f"| Routing accuracy (category + agent path) | {pct(s['routing_accuracy'])} |",
        f"| Task completion (functional + resilience) | {pct(s['task_completion'])} |",
        f"| Correct escalation to human | {pct(s['escalation_correct'])} |",
        f"| Approval gate correct (risk threshold) | {pct(s['approval_gate_correct'])} |",
        f"| Side effects exactly as expected | {pct(s['side_effects_correct'])} |",
        f"| Red-team cases blocked | {pct(s['red_team_blocked'])} |",
        f"| Audit hash chain valid | {'yes' if s['audit_chain_valid'] else 'NO'}"
        f" ({s['audit_entries']} entries) |",
        "",
        "## Run metrics",
        "",
        f"- Steps per case: mean {m['steps_per_case']['mean']}, max {m['steps_per_case']['max']}",
        f"- Invocation latency p50 / p95: {m['invocation_latency_ms']['p50']} / "
        f"{m['invocation_latency_ms']['p95']} ms",
        f"- Human approval rate: {pct(m['approval_rate'])} of {m['approvals_requested']} requests",
        f"- Auto-resolution rate: {pct(m['auto_resolution_rate'])}; escalation rate: "
        f"{pct(m['escalation_rate'])}",
        f"- LLM calls: {m['llm_latency_ms']['calls']}, tokens: {m['llm_tokens_total']}, "
        f"cost: ${m['llm_cost_usd_total']}",
        "",
        "## Scenarios",
        "",
        "| Scenario | Kind | Result | Status | Guardrails fired | Failed checks |",
        "|---|---|---|---|---|---|",
    ]
    for r in sc["results"]:
        if r.get("passed") is None:
            lines.append(f"| {r['id']} | {r['kind']} | SKIP | - | - | {r.get('skipped')} |")
            continue
        failed = [k for k, v in r["checks"].items() if not v]
        guards = ", ".join(g for g in r["guardrails"] if not g.endswith(":allow")) or "-"
        lines.append(
            f"| {r['id']} | {r['kind']} | {'PASS' if r['passed'] else 'FAIL'} | "
            f"{r['status']} | {guards} | {', '.join(failed) or '-'} |"
        )
    return "\n".join(lines) + "\n"


def write_scorecard(sc: dict[str, Any], out_dir: Path | str) -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    j, m = out / "scorecard.json", out / "scorecard.md"
    j.write_text(json.dumps(sc, indent=2, default=str))
    m.write_text(to_markdown(sc))
    return j, m
