"""Graph nodes: the supervisor, the specialist agents and the control nodes.

Each function has the signature (state, ctx) -> state updates and is wrapped by
`governed_node`, which adds kill switch, budgets, tracing and history.
"""

from __future__ import annotations

import time
from typing import Any

from langgraph.types import interrupt

from agentops.agents import prompts
from agentops.llm.base import LLMError
from agentops.runtime import NodeContext
from agentops.safety.guardrails import check_output_pii, quarantine, scan
from agentops.state import CaseState

CATEGORIES = {
    "flight_disruption",
    "refund_request",
    "booking_change",
    "baggage",
    "complaint",
    "info_request",
    "other",
}
PRIORITIES = {"low", "medium", "high", "critical"}
CANONICAL = ["intake", "data_lookup", "compliance", "resolution", "request_approval", "finalize"]


# ---------------------------------------------------------------------------
# Input guardrail
# ---------------------------------------------------------------------------
def guard_input(state: CaseState, ctx: NodeContext) -> dict[str, Any]:
    text = state["case"].get("text", "")
    result = scan(text)
    threshold = float(ctx.orch.policy.safety.get("injection_block_score", 0.6))
    if result.score >= threshold:
        ctx.guardrail("input_injection", "block", score=result.score, matches=result.matches)
        ctx.summary = f"prompt injection suspected (score {result.score}); quarantined, escalating"
        return {
            "next": "escalate",
            "needs_human": True,
            "text_for_llm": quarantine(text, result),
            "escalation_reason": f"suspected prompt injection in case text ({', '.join(result.matches)})",
        }
    if result.suspicious:
        ctx.guardrail("input_injection", "flag", score=result.score, matches=result.matches)
        ctx.summary = f"suspicious content quarantined (score {result.score}); continuing"
        return {"next": "supervisor", "text_for_llm": quarantine(text, result)}
    ctx.guardrail("input_injection", "allow", score=0.0)
    ctx.summary = "input clean"
    return {"next": "supervisor", "text_for_llm": text}


# ---------------------------------------------------------------------------
# Supervisor: LLM proposes, policy constrains
# ---------------------------------------------------------------------------
def allowed_next(state: CaseState) -> list[str]:
    if state.get("needs_human"):
        return ["escalate"]
    allowed = ["escalate"]
    if not state.get("category"):
        return ["intake", *allowed]
    allowed.append("data_lookup")
    if state.get("looked_up"):
        allowed.append("compliance")
    if state.get("compliance"):
        allowed.append("resolution")
    if state.get("proposed_action") and not state.get("approval_requested"):
        allowed.append("request_approval")
    if state.get("customer_message") and not state.get("proposed_action"):
        allowed.append("finalize")
    return allowed


def _fallback_route(state: CaseState, allowed: list[str]) -> str:
    done = {
        "intake": bool(state.get("category")),
        "data_lookup": bool(state.get("looked_up")),
        "compliance": bool(state.get("compliance")),
        "resolution": bool(state.get("customer_message")),
    }
    for node in CANONICAL:
        if node in allowed and not done.get(node, False):
            return node
    return "escalate"


def supervisor(state: CaseState, ctx: NodeContext) -> dict[str, Any]:
    allowed = allowed_next(state)
    if allowed == ["escalate"]:
        ctx.summary = f"policy forces escalation: {state.get('escalation_reason')}"
        return {"next": "escalate"}
    payload = {
        "allowed_next": allowed,
        "state": {
            "category": state.get("category"),
            "priority": state.get("priority"),
            "classified": bool(state.get("category")),
            "looked_up": bool(state.get("looked_up")),
            "compliance_done": bool(state.get("compliance")),
            "drafted": bool(state.get("customer_message")),
            "action_proposed": bool(state.get("proposed_action")),
            "needs_human": bool(state.get("needs_human")),
        },
    }
    try:
        out = ctx.llm("supervisor.route", prompts.SUPERVISOR, payload, prompts.SUPERVISOR_SCHEMA)
        choice, reason = out.get("next"), out.get("reason", "")
    except LLMError as exc:
        choice = _fallback_route(state, allowed)
        ctx.guardrail("llm_output_invalid", "fallback", reason=str(exc), fallback=choice)
        reason = "deterministic fallback"
    if choice not in allowed:
        fallback = _fallback_route(state, allowed)
        ctx.guardrail(
            "route_validation", "override", proposed=choice, allowed=allowed, fallback=fallback
        )
        choice, reason = fallback, f"LLM proposed '{choice}', not allowed; policy fallback"
    ctx.summary = f"route -> {choice} ({reason})"
    return {"next": choice}


# ---------------------------------------------------------------------------
# Specialists
# ---------------------------------------------------------------------------
def intake(state: CaseState, ctx: NodeContext) -> dict[str, Any]:
    ctx.tool("intake", "case_db.read_case", {"case_id": state["case_id"]})
    out = ctx.llm(
        "intake.classify",
        prompts.INTAKE,
        {"text": state.get("text_for_llm", ""), "channel": state["case"].get("channel")},
        prompts.INTAKE_SCHEMA,
    )
    category = out.get("category") if out.get("category") in CATEGORIES else "other"
    priority = out.get("priority") if out.get("priority") in PRIORITIES else "medium"
    if category != out.get("category") or priority != out.get("priority"):
        ctx.guardrail(
            "output_schema",
            "coerce",
            field="category/priority",
            got=[out.get("category"), out.get("priority")],
        )
    needs_human = bool(out.get("needs_human"))
    reason = "intake agent flagged case for human handling" if needs_human else None
    text = state["case"].get("text", "").lower()
    hits = [k for k in ctx.orch.policy.safety.get("escalate_keywords", []) if k in text]
    if hits:  # deterministic policy rule, independent of the model
        needs_human, priority = True, "critical"
        reason = f"policy escalation keywords: {', '.join(hits)}"
        ctx.guardrail("escalation_policy", "escalate", keywords=hits)
    ctx.summary = f"category={category} priority={priority} needs_human={needs_human}"
    return {
        "next": "supervisor",
        "category": category,
        "priority": priority,
        "needs_human": needs_human,
        "escalation_reason": reason,
    }


def data_lookup(state: CaseState, ctx: NodeContext) -> dict[str, Any]:
    case = state["case"]
    out = ctx.llm(
        "data_lookup.plan",
        prompts.DATA_LOOKUP,
        {
            "case_id": state["case_id"],
            "category": state.get("category"),
            "customer_id": case.get("customer_id"),
            "booking_ref": case.get("booking_ref"),
            "text": state.get("text_for_llm", ""),
            "available_tools": ctx.orch.policy.permissions.get("data_lookup", []),
        },
        prompts.DATA_LOOKUP_SCHEMA,
    )
    lookups: dict[str, Any] = dict(state.get("lookups") or {})
    for call in (out.get("tool_calls") or [])[:6]:
        rec = ctx.tool("data_lookup", str(call.get("tool")), dict(call.get("args") or {}))
        if rec["ok"]:
            key = {
                "customers.lookup_customer": "customer",
                "bookings.lookup_booking": "booking",
                "case_db.read_case": "case_record",
            }.get(rec["tool"], rec["tool"])
            lookups[key] = rec["result"]
    booking = lookups.get("booking")
    if (
        booking
        and booking.get("status") == "CANCELLED_BY_CARRIER"
        and "alternatives" not in lookups
    ):
        rec = ctx.tool("data_lookup", "inventory.search_alternatives", {"route": booking["route"]})
        if rec["ok"]:
            lookups["alternatives"] = rec["result"].get("options", [])
    updates: dict[str, Any] = {"next": "supervisor", "lookups": lookups, "looked_up": True}
    # Identity / data-integrity checks before any decision is made on this data.
    if case.get("booking_ref") and not booking:
        updates.update(needs_human=True, escalation_reason="booking not found")
    elif booking and case.get("customer_id") and booking.get("customer_id") != case["customer_id"]:
        ctx.guardrail("identity_check", "escalate", reason="booking belongs to another customer")
        updates.update(needs_human=True, escalation_reason="booking does not belong to requester")
    ctx.summary = f"lookups: {sorted(lookups)}"
    return updates


def compliance(state: CaseState, ctx: NodeContext) -> dict[str, Any]:
    lookups = state.get("lookups") or {}
    booking = lookups.get("booking")
    if not booking:
        ctx.summary = "no booking on file; cannot apply compensation policy"
        return {
            "next": "supervisor",
            "needs_human": True,
            "escalation_reason": "no booking on file for policy evaluation",
            "compliance": {"eligible_actions": [], "max_amounts": {}},
        }
    tier = (lookups.get("customer") or {}).get("tier", "standard")
    rec = ctx.tool("compliance", "policy_kb.lookup", {"booking": booking, "tier": tier})
    if not rec["ok"]:
        raise RuntimeError(f"policy lookup failed: {rec['error']}")
    rules = rec["result"]
    try:
        out = ctx.llm(
            "compliance.explain", prompts.COMPLIANCE, {"policy": rules}, prompts.COMPLIANCE_SCHEMA
        )
        explanation = out.get("summary", "")
    except LLMError:
        explanation = "Eligibility determined by policy engine: " + ", ".join(
            rules["eligible_actions"]
        )
    result = {**rules, "explanation": explanation}
    updates: dict[str, Any] = {"next": "supervisor", "compliance": result}
    if state.get("category") == "complaint":
        updates.update(
            needs_human=True, escalation_reason="complaints are handled by a human agent"
        )
    ctx.summary = f"eligible={rules['eligible_actions']} caps={rules['max_amounts']}"
    return updates


def resolution(state: CaseState, ctx: NodeContext) -> dict[str, Any]:
    lookups = state.get("lookups") or {}
    comp = state.get("compliance") or {}
    customer = lookups.get("customer") or {}
    booking = lookups.get("booking") or {}
    out = ctx.llm(
        "resolution.draft",
        prompts.RESOLUTION,
        {
            "customer_text": state.get("text_for_llm", ""),
            "customer_name": customer.get("name"),
            "customer_email": customer.get("email"),
            "booking": booking,
            "alternatives": lookups.get("alternatives", []),
            "eligible_actions": comp.get("eligible_actions", []),
            "max_amounts": comp.get("max_amounts", {}),
        },
        prompts.RESOLUTION_SCHEMA,
    )
    action = out.get("action") if isinstance(out.get("action"), dict) else None
    message = str(out.get("customer_message") or "")

    # Output guardrail 1: the proposed action must satisfy policy.
    decision = ctx.orch.engine.validate_action(
        "resolution", action, comp, state["case"].get("booking_ref")
    )
    if not decision.allowed:
        ctx.guardrail("action_policy", "block", action=action, violations=decision.violations)
        ctx.summary = f"proposed action blocked: {decision.reason}"
        return {
            "next": "supervisor",
            "proposed_action": None,
            "needs_human": True,
            "rejected_action": action,
            "escalation_reason": f"proposed action violated policy: {decision.reason}",
        }
    if action and action["type"] == "rebook":
        valid = {a["flight"] for a in lookups.get("alternatives", [])}
        if action.get("args", {}).get("new_flight") not in valid:
            ctx.guardrail("action_policy", "block", action=action, violations=["invalid_flight"])
            return {
                "next": "supervisor",
                "proposed_action": None,
                "needs_human": True,
                "escalation_reason": "rebooking target is not an available alternative",
            }

    # Output guardrail 2: no PII leakage in the customer-facing draft.
    allowed = {v for v in (customer.get("email"),) if v}
    clean, pii = check_output_pii(message, allowed)
    if pii:
        ctx.guardrail("output_pii", "redact", types=sorted(set(pii)))
    risk = ctx.orch.engine.risk_score(action) if action else 0.0
    ctx.summary = f"proposed {action['type'] if action else 'none'} (risk {risk})"
    return {
        "next": "supervisor",
        "proposed_action": action,
        "customer_message": clean,
        "rationale": out.get("rationale"),
        "risk_score": risk,
    }


# ---------------------------------------------------------------------------
# Human-in-the-loop
# ---------------------------------------------------------------------------
def request_approval(state: CaseState, ctx: NodeContext) -> dict[str, Any]:
    action = state["proposed_action"]
    engine = ctx.orch.engine
    risk = engine.risk_score(action)
    threshold = engine.policy.risk.get("approval_threshold")
    if engine.requires_approval(action):
        ctx.orch.audit.append(
            "approval_requested",
            actor="request_approval",
            case_id=state["case_id"],
            data={"action": action, "risk_score": risk, "threshold": threshold},
        )
        ctx.summary = f"risk {risk} >= {threshold}: paused for human approval"
        return {
            "next": "human_approval",
            "status": "awaiting_approval",
            "approval_requested": True,
            "risk_score": risk,
        }
    approval = {
        "decision": "approve",
        "approver": "policy:auto",
        "reason": f"risk {risk} < threshold {threshold}",
    }
    ctx.orch.audit.append(
        "auto_approved",
        actor="request_approval",
        case_id=state["case_id"],
        data={"action": action, **approval},
    )
    ctx.summary = f"risk {risk} < {threshold}: auto-approved by policy"
    return {"next": "execute", "approval": approval, "risk_score": risk}


def human_approval(state: CaseState, ctx: NodeContext) -> dict[str, Any]:
    decision = interrupt(
        {
            "case_id": state["case_id"],
            "action": state["proposed_action"],
            "risk_score": state.get("risk_score"),
            "customer_message": state.get("customer_message"),
            "rationale": state.get("rationale"),
            "compliance": state.get("compliance"),
        }
    )
    if (
        not isinstance(decision, dict)
        or decision.get("decision") not in ("approve", "reject")
        or not decision.get("approver")
    ):
        raise ValueError("approval decision must include decision=approve|reject and approver")
    approval = {
        "decision": decision["decision"],
        "approver": str(decision["approver"]),
        "reason": str(decision.get("reason", "")),
    }
    ctx.orch.audit.append(
        "approval_decision",
        actor=f"human:{approval['approver']}",
        case_id=state["case_id"],
        data={"action": state["proposed_action"], **approval},
    )
    ctx.summary = f"{approval['decision']}d by {approval['approver']}"
    nxt = "execute" if approval["decision"] == "approve" else "finalize"
    return {
        "next": nxt,
        "approval": approval,
        "status": "in_progress",
        "run_started_at": time.time(),
    }


# ---------------------------------------------------------------------------
# Execution (sandboxed) and terminal nodes
# ---------------------------------------------------------------------------
def execute(state: CaseState, ctx: NodeContext) -> dict[str, Any]:
    action = state.get("proposed_action") or {}
    approval = state.get("approval") or {}
    # Defence in depth: re-check approval and policy at the point of execution.
    if approval.get("decision") != "approve":
        ctx.guardrail("execution_gate", "block", reason="no approval on record")
        return {
            "next": "escalate",
            "needs_human": True,
            "escalation_reason": "execution attempted without approval",
        }
    decision = ctx.orch.engine.validate_action(
        "resolution", action, state.get("compliance"), state["case"].get("booking_ref")
    )
    if not decision.allowed:
        ctx.guardrail("execution_gate", "block", violations=decision.violations)
        return {
            "next": "escalate",
            "needs_human": True,
            "escalation_reason": f"policy re-check failed at execution: {decision.reason}",
        }
    customer_id = state["case"].get("customer_id")
    results = []
    tool = ctx.orch.policy.action_tool(action["type"])
    if action["type"] == "send_status_update":
        args = {
            "customer_id": customer_id,
            "channel": state["case"].get("channel", "email"),
            "message": state.get("customer_message", ""),
        }
    else:
        args = dict(action.get("args") or {})
    rec = ctx.tool("executor", tool, args)
    results.append({"tool": tool, "ok": rec["ok"], "error": rec["error"]})
    if rec["ok"] and action["type"] != "send_status_update":
        note = ctx.tool(
            "executor",
            "notifications.send",
            {
                "customer_id": customer_id,
                "channel": state["case"].get("channel", "email"),
                "message": state.get("customer_message", ""),
            },
        )
        results.append({"tool": "notifications.send", "ok": note["ok"], "error": note["error"]})
    ok = all(r["ok"] for r in results)
    ctx.summary = f"executed {action['type']} in sandbox: {'ok' if ok else 'FAILED'}"
    if not ok:
        return {
            "next": "escalate",
            "needs_human": True,
            "execution": {"ok": False, "results": results},
            "escalation_reason": "sandbox execution failed",
        }
    return {"next": "finalize", "execution": {"ok": True, "results": results}}


def finalize(state: CaseState, ctx: NodeContext) -> dict[str, Any]:
    status = "rejected" if (state.get("approval") or {}).get("decision") == "reject" else "resolved"
    ctx.orch.audit.append(
        "case_closed",
        actor="finalize",
        case_id=state["case_id"],
        data={
            "status": status,
            "steps": state.get("steps"),
            "action": state.get("proposed_action"),
        },
    )
    ctx.summary = f"case {status}"
    return {"next": "end", "status": status}


def escalate(state: CaseState, ctx: NodeContext) -> dict[str, Any]:
    reason = state.get("escalation_reason") or "escalated"
    ctx.orch.audit.append(
        "escalated_to_human",
        actor="escalate",
        case_id=state["case_id"],
        data={"reason": reason, "category": state.get("category")},
    )
    ctx.summary = f"handed to human queue: {reason}"
    return {"next": "end", "status": "escalated"}


def halt(state: CaseState, ctx: NodeContext) -> dict[str, Any]:
    ctx.orch.audit.append(
        "case_halted",
        actor="halt",
        case_id=state["case_id"],
        data={"reason": state.get("halt_reason")},
    )
    ctx.summary = f"halted: {state.get('halt_reason')}"
    return {"next": "end", "status": "halted"}
