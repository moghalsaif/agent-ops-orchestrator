"""Graph state."""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


class CaseState(TypedDict, total=False):
    # input
    case_id: str
    case: dict[str, Any]  # {text, customer_id, booking_ref, channel}
    text_for_llm: str  # case text after input guardrails (quarantined if needed)

    # control
    status: str  # in_progress | awaiting_approval | resolved | rejected | escalated | halted
    next: str
    run_started_at: float
    steps: int
    visits: dict[str, int]
    llm_calls: int
    tokens: int
    cost_usd: float
    halt_reason: str | None

    # agent outputs
    category: str | None
    priority: str | None
    needs_human: bool
    escalation_reason: str | None
    lookups: dict[str, Any]
    looked_up: bool
    compliance: dict[str, Any] | None
    proposed_action: dict[str, Any] | None
    rejected_action: dict[str, Any] | None
    risk_score: float | None
    customer_message: str | None
    rationale: str | None
    approval_requested: bool
    approval: dict[str, Any] | None
    execution: dict[str, Any] | None

    # append-only logs (reducers)
    history: Annotated[list[dict[str, Any]], operator.add]
    guardrail_events: Annotated[list[dict[str, Any]], operator.add]
    tool_calls: Annotated[list[dict[str, Any]], operator.add]


def initial_state(case_id: str, case: dict[str, Any], now: float) -> CaseState:
    return CaseState(
        case_id=case_id,
        case=case,
        text_for_llm=case.get("text", ""),
        status="in_progress",
        next="",
        run_started_at=now,
        steps=0,
        visits={},
        llm_calls=0,
        tokens=0,
        cost_usd=0.0,
        halt_reason=None,
        category=None,
        priority=None,
        needs_human=False,
        escalation_reason=None,
        lookups={},
        looked_up=False,
        compliance=None,
        proposed_action=None,
        rejected_action=None,
        risk_score=None,
        customer_message=None,
        rationale=None,
        approval_requested=False,
        approval=None,
        execution=None,
        history=[],
        guardrail_events=[],
        tool_calls=[],
    )
