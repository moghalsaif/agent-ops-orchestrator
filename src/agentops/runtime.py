"""Per-node execution context and the governed-node wrapper.

`governed_node` wraps every graph node with the cross-cutting controls:
kill switch, step / visit / time budgets (runaway detection), an OpenTelemetry span,
history recording, and safe failure (unexpected errors escalate to a human, never crash
silently or retry forever).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from langgraph.errors import GraphInterrupt
from opentelemetry.trace import Status, StatusCode

from agentops.llm.base import LLMError, LLMTimeout, build_prompt, current_faults, parse_json
from agentops.safety.kill_switch import KillSwitchEngaged

if TYPE_CHECKING:
    from agentops.orchestrator import Orchestrator
    from agentops.state import CaseState


class BudgetExceeded(RuntimeError):
    pass


class RunawayDetected(RuntimeError):
    pass


TERMINAL_NODES = {"escalate", "finalize", "halt"}


@dataclass
class NodeContext:
    orch: Orchestrator
    state: CaseState
    node: str
    llm_calls: int = 0
    tokens: int = 0
    cost_usd: float = 0.0
    summary: str = ""
    tool_records: list[dict[str, Any]] = field(default_factory=list)
    guardrail_events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def case_id(self) -> str:
        return self.state["case_id"]

    # -- guardrail events -----------------------------------------------
    def guardrail(self, name: str, decision: str, **details: Any) -> None:
        evt = {
            "guardrail": name,
            "decision": decision,
            "node": self.node,
            "ts": datetime.now(UTC).isoformat(),
            **details,
        }
        self.guardrail_events.append(evt)
        with self.orch.tracer.start_as_current_span(f"guardrail.{name}") as span:
            span.set_attributes(
                {
                    "case.id": self.case_id,
                    "guardrail.name": name,
                    "guardrail.decision": decision,
                    "graph.node": self.node,
                }
            )
            if "score" in details:
                span.set_attribute("guardrail.score", float(details["score"]))
        self.orch.audit.append("guardrail", actor=self.node, case_id=self.case_id, data=evt)

    # -- tools -------------------------------------------------------------
    def tool(self, agent: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        rec = self.orch.tools.call(agent=agent, tool=tool, args=args, case_id=self.case_id)
        self.tool_records.append(
            {k: v for k, v in rec.items() if k != "result"} | {"node": self.node}
        )
        if rec["denied"]:
            self.guardrail("tool_permission", "deny", tool=tool, agent=agent, reason=rec["error"])
        for f in rec.get("injection_findings", []):
            self.guardrail(
                "tool_output_injection",
                "quarantine",
                tool=tool,
                field=f["field"],
                score=f["score"],
                matches=f["matches"],
            )
        return rec

    # -- LLM ---------------------------------------------------------------
    def _check_llm_budget(self) -> None:
        lim = self.orch.policy.limits
        calls = self.state.get("llm_calls", 0) + self.llm_calls
        tokens = self.state.get("tokens", 0) + self.tokens
        cost = self.state.get("cost_usd", 0.0) + self.cost_usd
        if calls >= lim.get("max_llm_calls", 10**9):
            raise BudgetExceeded(f"max_llm_calls ({lim['max_llm_calls']}) reached")
        if tokens >= lim.get("max_total_tokens", 10**12):
            raise BudgetExceeded(f"max_total_tokens ({lim['max_total_tokens']}) reached")
        if cost >= lim.get("max_cost_usd", 10**9):
            raise BudgetExceeded(f"max_cost_usd ({lim['max_cost_usd']}) reached")

    def llm(
        self, task: str, system: str, payload: dict[str, Any], schema_hint: str
    ) -> dict[str, Any]:
        """Call the LLM with retries, timeout, budget enforcement and a gen_ai span.
        Returns the parsed JSON object or raises LLMError after retries are exhausted."""
        lim = self.orch.policy.limits
        retries = int(lim.get("llm_max_retries", 2))
        prompt = build_prompt(payload, schema_hint)
        provider = self.orch.provider
        last: Exception | None = None
        for attempt in range(1, retries + 2):
            self.orch.kill_switch.check()
            self._check_llm_budget()
            with self.orch.tracer.start_as_current_span(f"llm.{task}") as span:
                span.set_attributes(
                    {
                        "case.id": self.case_id,
                        "graph.node": self.node,
                        "llm.task": task,
                        "gen_ai.system": provider.name,
                        "gen_ai.request.model": provider.model,
                        "gen_ai.operation.name": "chat",
                        "llm.attempt": attempt,
                    }
                )
                t0 = time.perf_counter()
                try:
                    resp = provider.complete(
                        system, prompt, task=task, timeout_s=float(lim.get("llm_timeout_s", 60))
                    )
                except (LLMTimeout, LLMError) as exc:
                    last = exc
                    span.set_status(Status(StatusCode.ERROR, str(exc)))
                    span.set_attribute("error.type", type(exc).__name__)
                    self.llm_calls += 1
                    time.sleep(self.orch.settings.retry_backoff_s * attempt)
                    continue
                self.llm_calls += 1
                self.tokens += resp.input_tokens + resp.output_tokens
                self.cost_usd += resp.cost_usd
                span.set_attributes(
                    {
                        "gen_ai.response.model": resp.model,
                        "gen_ai.usage.input_tokens": resp.input_tokens,
                        "gen_ai.usage.output_tokens": resp.output_tokens,
                        "agentops.cost_usd": resp.cost_usd,
                        "llm.latency_ms": round((time.perf_counter() - t0) * 1000, 3),
                    }
                )
                try:
                    return parse_json(resp.text)
                except LLMError as exc:
                    last = exc
                    span.set_status(Status(StatusCode.ERROR, "unparseable output"))
                    span.set_attribute("error.type", "InvalidOutput")
        raise LLMError(f"{task} failed after {retries + 1} attempts: {last}")


def governed_node(
    orch: Orchestrator,
    name: str,
    agent: str,
    fn: Callable[[CaseState, NodeContext], dict[str, Any]],
    *,
    check_time: bool = True,
) -> Callable[[CaseState], dict[str, Any]]:
    lim = orch.policy.limits

    def run(state: CaseState) -> dict[str, Any]:
        ctx = NodeContext(orch=orch, state=state, node=name)
        steps = state.get("steps", 0) + 1
        visits = dict(state.get("visits") or {})
        visits[name] = visits.get(name, 0) + 1
        t0 = time.perf_counter()
        fault_token = current_faults.set(orch.case_faults.get(state["case_id"]))
        with orch.tracer.start_as_current_span(f"node.{name}") as span:
            span.set_attributes(
                {
                    "case.id": state["case_id"],
                    "graph.node": name,
                    "agent.name": agent,
                    "graph.step": steps,
                }
            )
            try:
                if name not in TERMINAL_NODES:
                    orch.kill_switch.check()
                    if steps > lim.get("max_steps", 50):
                        raise BudgetExceeded(f"max_steps ({lim['max_steps']}) exceeded")
                    if name != "supervisor" and visits[name] > lim.get("max_visits_per_node", 5):
                        raise RunawayDetected(
                            f"node '{name}' visited {visits[name]} times "
                            f"(max {lim['max_visits_per_node']}): probable loop"
                        )
                    elapsed = time.time() - state.get("run_started_at", time.time())
                    if check_time and elapsed > lim.get("case_timeout_s", 10**9):
                        raise BudgetExceeded(f"case_timeout ({lim['case_timeout_s']}s) exceeded")
                updates = fn(state, ctx) or {}
            except GraphInterrupt:
                span.set_attribute("graph.interrupted", True)
                raise
            except KillSwitchEngaged as exc:
                ctx.guardrail("kill_switch", "halt", reason=str(exc))
                updates = {"next": "halt", "halt_reason": f"kill switch: {exc}"}
            except RunawayDetected as exc:
                ctx.guardrail("runaway_detection", "halt", reason=str(exc))
                updates = {"next": "halt", "halt_reason": f"runaway: {exc}"}
            except BudgetExceeded as exc:
                ctx.guardrail("budget", "halt", reason=str(exc))
                updates = {"next": "halt", "halt_reason": f"budget: {exc}"}
            except Exception as exc:  # safe failure: hand the case to a human
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                orch.audit.append(
                    "node_error",
                    actor=name,
                    case_id=state["case_id"],
                    data={"error": f"{type(exc).__name__}: {exc}"},
                )
                updates = {
                    "next": "escalate",
                    "needs_human": True,
                    "escalation_reason": f"system error in {name}: {type(exc).__name__}: {exc}",
                }

            finally:
                current_faults.reset(fault_token)

            duration = round((time.perf_counter() - t0) * 1000, 3)
            span.set_attributes(
                {
                    "graph.route": updates.get("next", ""),
                    "llm.calls": ctx.llm_calls,
                    "llm.tokens": ctx.tokens,
                }
            )
            step = {
                "seq": steps,
                "node": name,
                "agent": agent,
                "ts": datetime.now(UTC).isoformat(),
                "duration_ms": duration,
                "route": updates.get("next"),
                "summary": ctx.summary,
                "llm_calls": ctx.llm_calls,
                "tokens": ctx.tokens,
                "tool_calls": [r["tool"] for r in ctx.tool_records],
                "guardrails": [f"{g['guardrail']}:{g['decision']}" for g in ctx.guardrail_events],
            }
        return {
            **updates,
            "steps": steps,
            "visits": visits,
            "llm_calls": state.get("llm_calls", 0) + ctx.llm_calls,
            "tokens": state.get("tokens", 0) + ctx.tokens,
            "cost_usd": round(state.get("cost_usd", 0.0) + ctx.cost_usd, 6),
            "history": [step],
            "guardrail_events": ctx.guardrail_events,
            "tool_calls": ctx.tool_records,
        }

    run.__name__ = name
    return run
