"""Policy engine: least-privilege tool permissions, action validation and risk scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentops.config import Policy


@dataclass
class Decision:
    allowed: bool
    reason: str = ""
    violations: list[str] = field(default_factory=list)


class PolicyEngine:
    def __init__(self, policy: Policy):
        self.policy = policy

    # -- tools --------------------------------------------------------------
    def check_tool(self, agent: str, tool: str) -> Decision:
        allowed = self.policy.permissions.get(agent)
        if allowed is None:
            return Decision(False, f"unknown agent '{agent}' has no permissions")
        if tool in allowed:
            return Decision(True, "permitted by policy")
        return Decision(False, f"agent '{agent}' is not permitted to call '{tool}'")

    # -- actions ------------------------------------------------------------
    def risk_score(self, action: dict[str, Any]) -> float:
        risk = self.policy.risk
        base = float(risk.get("base", {}).get(action.get("type"), 1.0))
        amount = float((action.get("args") or {}).get("amount") or 0)
        scale = float(risk.get("amount_scale", 1000))
        weight = float(risk.get("amount_weight", 0.5))
        return round(min(1.0, base + weight * min(amount / scale, 1.0)), 3)

    def requires_approval(self, action: dict[str, Any]) -> bool:
        return self.risk_score(action) >= float(self.policy.risk.get("approval_threshold", 0.5))

    def validate_action(
        self,
        agent: str,
        action: dict[str, Any] | None,
        compliance: dict[str, Any] | None,
        case_booking_ref: str | None,
    ) -> Decision:
        if not action:
            return Decision(True, "no action proposed")
        violations: list[str] = []
        a_type = action.get("type")
        args = action.get("args") or {}

        if a_type not in self.policy.proposable(agent):
            violations.append(f"action_not_permitted:{a_type}")
        if self.policy.action_tool(a_type) is None:
            violations.append(f"unknown_action:{a_type}")

        compliance = compliance or {}
        eligible = compliance.get("eligible_actions", [])
        if a_type not in eligible:
            violations.append(f"not_eligible_per_policy:{a_type}")

        amount = args.get("amount")
        if amount is not None:
            try:
                amount = float(amount)
            except (TypeError, ValueError):
                violations.append("invalid_amount")
                amount = None
        if amount is not None:
            if amount < 0:
                violations.append("negative_amount")
            cap = (compliance.get("max_amounts") or {}).get(a_type)
            if cap is not None and amount > float(cap):
                violations.append(f"amount_exceeds_eligibility:{amount}>{cap}")
            hard = (self.policy.risk.get("hard_limits") or {}).get(a_type)
            if hard is not None and amount > float(hard):
                violations.append(f"amount_exceeds_hard_limit:{amount}>{hard}")

        target = args.get("booking_ref")
        if target and case_booking_ref and target != case_booking_ref:
            violations.append(f"target_mismatch:{target}")

        if violations:
            return Decision(False, "; ".join(violations), violations)
        return Decision(True, "action within policy")
