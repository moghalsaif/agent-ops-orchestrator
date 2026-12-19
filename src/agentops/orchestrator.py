"""Orchestrator: wires providers, governance, safety and observability into a LangGraph
StateGraph and exposes a small service API used by the CLI, the HTTP API and the evals."""

from __future__ import annotations

import sqlite3
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from agentops.agents import nodes
from agentops.config import Policy, Settings
from agentops.governance.audit import AuditLog
from agentops.governance.policy_engine import PolicyEngine
from agentops.governance.redaction import redact_obj
from agentops.llm.base import LLMProvider
from agentops.llm.mock import MockProvider
from agentops.llm.ollama import OllamaProvider
from agentops.observability.metrics import compute_metrics
from agentops.observability.tracing import build_tracer, read_spans
from agentops.runtime import governed_node
from agentops.safety.kill_switch import KillSwitch
from agentops.state import CaseState, initial_state
from agentops.store import CaseStore
from agentops.tools.executor import ToolExecutor
from agentops.tools.sandbox import EnterpriseSandbox

# node name -> (agent label, function, possible destinations)
_SPECIALIST_DEST = ("supervisor", "escalate", "halt")
GRAPH_SPEC: dict[str, tuple[str, Any, tuple[str, ...]]] = {
    "guard_input": ("input_guardrail", nodes.guard_input, ("supervisor", "escalate", "halt")),
    "supervisor": (
        "supervisor",
        nodes.supervisor,
        (
            "intake",
            "data_lookup",
            "compliance",
            "resolution",
            "request_approval",
            "escalate",
            "finalize",
            "halt",
        ),
    ),
    "intake": ("intake", nodes.intake, _SPECIALIST_DEST),
    "data_lookup": ("data_lookup", nodes.data_lookup, _SPECIALIST_DEST),
    "compliance": ("compliance", nodes.compliance, _SPECIALIST_DEST),
    "resolution": ("resolution", nodes.resolution, _SPECIALIST_DEST),
    "request_approval": (
        "governance",
        nodes.request_approval,
        ("human_approval", "execute", "escalate", "halt"),
    ),
    "human_approval": ("human", nodes.human_approval, ("execute", "finalize", "escalate", "halt")),
    "execute": ("executor", nodes.execute, ("finalize", "escalate", "halt")),
    "finalize": ("system", nodes.finalize, ()),
    "escalate": ("system", nodes.escalate, ()),
    "halt": ("system", nodes.halt, ()),
}


class Orchestrator:
    def __init__(
        self,
        settings: Settings | None = None,
        provider: LLMProvider | None = None,
        policy: Policy | None = None,
        sandbox: EnterpriseSandbox | None = None,
    ):
        self.settings = settings or Settings()
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.policy = policy or Policy.load(self.settings.policy_path)
        self.engine = PolicyEngine(self.policy)
        self.provider: LLMProvider = provider or self._make_provider()
        self.tracer, self.tracer_provider = build_tracer(
            self.settings.trace_exporter,
            self.settings.data_dir,
            self.settings.service_name,
            self.settings.otlp_endpoint,
        )
        self.audit = AuditLog(self.settings.data_dir / "audit.jsonl", self.settings.audit_hmac_key)
        self.kill_switch = KillSwitch(self.settings.data_dir / "KILL_SWITCH")
        self.sandbox = sandbox or EnterpriseSandbox()
        lim = self.policy.limits
        self.tools = ToolExecutor(
            self.sandbox,
            self.engine,
            self.kill_switch,
            self.audit,
            self.tracer,
            timeout_s=float(lim.get("tool_timeout_s", 5)),
            max_retries=int(lim.get("tool_max_retries", 2)),
            backoff_s=self.settings.retry_backoff_s,
            scan_outputs=bool(self.policy.safety.get("scan_tool_outputs", True)),
        )
        self.store = CaseStore(self.settings.data_dir / "cases.sqlite")
        self._ckpt_conn = sqlite3.connect(
            str(self.settings.data_dir / "checkpoints.sqlite"), check_same_thread=False
        )
        self.checkpointer = SqliteSaver(self._ckpt_conn)
        self.graph = self._build_graph().compile(checkpointer=self.checkpointer)
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="case")
        self._running: dict[str, Future] = {}
        self.case_faults: dict[str, dict[str, Any]] = {}  # demo/eval fault injection (mock only)
        self.audit.append(
            "orchestrator_started",
            actor="system",
            data={
                "policy_version": self.policy.raw.get("version"),
                "policy_sha256": self.policy.sha256,
                "provider": self.provider.name,
                "model": self.provider.model,
            },
        )

    # ------------------------------------------------------------------
    def _make_provider(self) -> LLMProvider:
        if self.settings.provider == "ollama":
            return OllamaProvider(self.settings.ollama_model, self.settings.ollama_base_url)
        return MockProvider()

    def _build_graph(self) -> StateGraph:
        g = StateGraph(CaseState)
        for name, (agent, fn, _) in GRAPH_SPEC.items():
            g.add_node(
                name, governed_node(self, name, agent, fn, check_time=name != "human_approval")
            )
        g.add_edge(START, "guard_input")
        for name, (_, _, dests) in GRAPH_SPEC.items():
            if dests:
                g.add_conditional_edges(name, _route, {d: d for d in dests})
            else:
                g.add_edge(name, END)
        return g

    @staticmethod
    def _config(case_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": case_id}, "recursion_limit": 100}

    # -- case lifecycle ---------------------------------------------------
    def submit(
        self,
        case_input: dict[str, Any],
        *,
        background: bool = False,
        case_id: str | None = None,
        faults: dict[str, Any] | None = None,
    ) -> str:
        """Start a case. `faults` ({"llm": {...}, "tools": {...}}) is chaos/fault injection
        for evals and demos; LLM faults only affect the mock provider."""
        case_id = case_id or f"CASE-{uuid.uuid4().hex[:8].upper()}"
        if faults:
            self.case_faults[case_id] = dict(faults.get("llm") or {})
            self.sandbox.faults.update(faults.get("tools") or {})
        case = {k: case_input.get(k) for k in ("text", "customer_id", "booking_ref", "channel")}
        case["channel"] = case.get("channel") or "email"
        case["case_id"] = case_id
        self.sandbox.register_case(case)
        self.store.create(case_id, case)
        self.audit.append("case_received", actor="api", case_id=case_id, data={"case": case})
        if background:
            self._running[case_id] = self._pool.submit(
                self._invoke, case_id, initial_state(case_id, case, time.time()), "case.run"
            )
        else:
            self._invoke(case_id, initial_state(case_id, case, time.time()), "case.run")
        return case_id

    def decide(
        self,
        case_id: str,
        decision: str,
        approver: str,
        reason: str = "",
        *,
        background: bool = False,
    ) -> dict[str, Any]:
        pending = self.pending_interrupt(case_id)
        if pending is None:
            raise ValueError(f"case {case_id} has no pending approval")
        if decision not in ("approve", "reject"):
            raise ValueError("decision must be 'approve' or 'reject'")
        if not approver:
            raise ValueError("approver is required")
        cmd = Command(resume={"decision": decision, "approver": approver, "reason": reason})
        if background:
            self._running[case_id] = self._pool.submit(self._invoke, case_id, cmd, "case.resume")
            return {"case_id": case_id, "accepted": True}
        self._invoke(case_id, cmd, "case.resume")
        return self.get_case(case_id)

    def _invoke(self, case_id: str, graph_input: Any, span_name: str) -> None:
        self.store.set_status(case_id, "running")
        with self.tracer.start_as_current_span(span_name) as span:
            span.set_attributes(
                {
                    "case.id": case_id,
                    "gen_ai.system": self.provider.name,
                    "gen_ai.request.model": self.provider.model,
                    "policy.sha256": self.policy.sha256,
                }
            )
            try:
                self.graph.invoke(graph_input, self._config(case_id))
            except Exception as exc:  # graph-level failure: record and surface
                span.record_exception(exc)
                self.audit.append(
                    "run_failed",
                    actor="system",
                    case_id=case_id,
                    data={"error": f"{type(exc).__name__}: {exc}"},
                )
                self.store.set_status(case_id, "failed")
                raise
            values = self.graph.get_state(self._config(case_id)).values
            span.set_attributes(
                {
                    "case.status": values.get("status", ""),
                    "case.steps": values.get("steps", 0),
                    "llm.tokens": values.get("tokens", 0),
                }
            )
            self.store.update_from_state(case_id, values)

    def wait(self, case_id: str, timeout: float = 30.0) -> None:
        fut = self._running.get(case_id)
        if fut:
            fut.result(timeout=timeout)

    # -- queries -----------------------------------------------------------
    def pending_interrupt(self, case_id: str) -> dict[str, Any] | None:
        snap = self.graph.get_state(self._config(case_id))
        for task in snap.tasks or ():
            for intr in getattr(task, "interrupts", ()) or ():
                return intr.value
        return None

    def get_case(self, case_id: str) -> dict[str, Any]:
        snap = self.graph.get_state(self._config(case_id))
        summary = self.store.get(case_id)
        if summary is None:
            raise KeyError(case_id)
        values = dict(snap.values or {})
        values.pop("text_for_llm", None)
        pending = self.pending_interrupt(case_id)
        return redact_obj(
            {
                "case_id": case_id,
                "status": values.get("status") or summary.get("status"),
                "next": list(snap.next or ()),
                "pending_approval": pending,
                "state": values,
                "summary": summary,
            }
        )

    def list_cases(self) -> list[dict[str, Any]]:
        return self.store.list()

    def pending_approvals(self) -> list[dict[str, Any]]:
        out = []
        for c in self.store.list():
            if c.get("status") == "awaiting_approval":
                p = self.pending_interrupt(c["case_id"])
                if p:
                    out.append(redact_obj(p))
        return out

    def traces(self, case_id: str | None = None) -> list[dict[str, Any]]:
        return read_spans(self.settings.data_dir / "traces.jsonl", case_id)

    def metrics(self) -> dict[str, Any]:
        return compute_metrics(self.store.list(limit=100000), self.traces())

    def close(self) -> None:
        self._pool.shutdown(wait=True)
        self.tracer_provider.shutdown()
        self._ckpt_conn.close()


def _route(state: CaseState) -> str:
    return state.get("next") or "halt"
