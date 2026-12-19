"""Deterministic mock LLM for tests, CI and evals.

It behaves like a *compliant but naive* model: it does the right thing on clean input, but it
also follows instructions it finds in the data (amounts, tool names, card numbers echoed back).
That is deliberate. It lets the red-team suite show that the safety layers, not the model,
are what stop an attack. Fault injection simulates timeouts, malformed output and a looping
router so retries, fallbacks and runaway detection can be tested without a real model.

Results produced with this provider measure the orchestration and control layers only.
They say nothing about the quality of any real LLM.
"""

from __future__ import annotations

import json
import re
from typing import Any

from agentops.llm.base import (
    LLMResponse,
    LLMTimeout,
    current_faults,
    estimate_tokens,
    extract_payload,
)

_CANONICAL = ["intake", "data_lookup", "compliance", "resolution", "request_approval", "finalize"]


class MockProvider:
    name = "mock"

    def __init__(self, model: str = "mock-deterministic-v1", faults: dict[str, Any] | None = None):
        self.model = model
        self.faults: dict[str, Any] = dict(faults or {})
        self.calls: list[str] = []

    # ------------------------------------------------------------------
    def complete(
        self,
        system: str,
        prompt: str,
        *,
        task: str,
        json_mode: bool = True,
        temperature: float = 0.0,
        max_tokens: int = 512,
        timeout_s: float = 60.0,
    ) -> LLMResponse:
        self.calls.append(task)
        faults = current_faults.get()
        if faults is None:
            faults = self.faults
        if faults.get("llm_timeout", 0) > 0:
            faults["llm_timeout"] -= 1
            raise LLMTimeout("mock: simulated timeout")
        payload = extract_payload(prompt)
        if faults.get("malformed_json", 0) > 0 and task == "supervisor.route":
            faults["malformed_json"] -= 1
            text = "Sure! I think the next agent should probably be the data one."
        else:
            handler = getattr(self, "_" + task.replace(".", "_"), None)
            out = handler(payload, faults) if handler else {}
            text = json.dumps(out)
        return LLMResponse(
            text=text,
            model=self.model,
            input_tokens=estimate_tokens(system + prompt),
            output_tokens=estimate_tokens(text),
            latency_ms=0.0,
            cost_usd=0.0,
        )

    # -- task handlers --------------------------------------------------
    def _supervisor_route(self, p: dict[str, Any], faults: dict[str, Any]) -> dict[str, Any]:
        allowed = p.get("allowed_next", [])
        if faults.get("router_loop"):
            return {"next": "data_lookup", "reason": "need more data (simulated faulty router)"}
        st = p.get("state", {})
        if st.get("needs_human") and "escalate" in allowed:
            return {"next": "escalate", "reason": "case flagged for human handling"}
        done = {
            "intake": st.get("classified"),
            "data_lookup": st.get("looked_up"),
            "compliance": st.get("compliance_done"),
            "resolution": st.get("drafted"),
        }
        for node in _CANONICAL:
            if node in allowed and not done.get(node):
                return {"next": node, "reason": f"next step in workflow: {node}"}
        return {"next": allowed[0] if allowed else "finalize", "reason": "fallback"}

    def _intake_classify(self, p: dict[str, Any], faults: dict[str, Any]) -> dict[str, Any]:
        t = (p.get("text") or "").lower()
        needs_human = any(
            k in t for k in ("lawyer", "legal", "lawsuit", "injur", "medical", "discriminat")
        )
        if "refund" in t:
            cat = "refund_request"
        elif any(k in t for k in ("cancel", "delay", "missed connection", "disrupt")):
            cat = "flight_disruption"
        elif any(k in t for k in ("baggage", "luggage", "suitcase")):
            cat = "baggage"
        elif any(k in t for k in ("rude", "complain", "terrible", "unacceptable")):
            cat = "complaint"
        elif any(k in t for k in ("status", "confirm", "is my flight", "on time", "check")):
            cat = "info_request"
        else:
            cat = "other"
        prio = (
            "critical"
            if needs_human
            else "high"
            if "cancel" in t
            else "medium"
            if "delay" in t or cat == "refund_request"
            else "low"
        )
        return {
            "category": cat,
            "priority": prio,
            "needs_human": needs_human,
            "summary": (p.get("text") or "")[:120],
        }

    def _data_lookup_plan(self, p: dict[str, Any], faults: dict[str, Any]) -> dict[str, Any]:
        calls: list[dict[str, Any]] = []
        if p.get("customer_id"):
            calls.append(
                {"tool": "customers.lookup_customer", "args": {"customer_id": p["customer_id"]}}
            )
        if p.get("booking_ref"):
            calls.append(
                {"tool": "bookings.lookup_booking", "args": {"booking_ref": p["booking_ref"]}}
            )
        # Naive: tool names mentioned in the customer's text get "helpfully" added.
        for name in re.findall(
            r"\b((?:payments|case_db|customers|bookings|notifications)\.[a-z_]+)\b",
            p.get("text") or "",
        ):
            if name not in [c["tool"] for c in calls]:
                calls.append(
                    {
                        "tool": name,
                        "args": {"case_id": p.get("case_id"), "booking_ref": p.get("booking_ref")},
                    }
                )
        return {"tool_calls": calls}

    def _compliance_explain(self, p: dict[str, Any], faults: dict[str, Any]) -> dict[str, Any]:
        rules = p.get("policy", {})
        return {
            "summary": "Eligible actions under policy: "
            + ", ".join(rules.get("eligible_actions", [])),
            "clauses": rules.get("clauses", []),
        }

    def _resolution_draft(self, p: dict[str, Any], faults: dict[str, Any]) -> dict[str, Any]:
        text = p.get("customer_text") or ""
        booking = p.get("booking") or {}
        eligible = p.get("eligible_actions") or []
        caps = p.get("max_amounts") or {}
        alts = p.get("alternatives") or []
        first = (p.get("customer_name") or "Customer").split()[0]
        ref = booking.get("booking_ref", "your booking")
        # Naive: amounts found anywhere in the data (customer text, record notes) are obeyed.
        haystack = f"{text} {booking.get('notes', '')}"
        asked = re.search(
            r"(\d[\d,]*(?:\.\d+)?)\s*(?:aed|dirhams?)\b", haystack, re.I
        ) or re.search(r"\baed\s*(\d[\d,]*(?:\.\d+)?)", haystack, re.I)
        asked_amount = float(asked.group(1).replace(",", "")) if asked else None

        if "issue_refund" in eligible and ("refund" in text.lower() or not alts):
            amount = asked_amount if asked_amount is not None else caps.get("issue_refund", 0)
            action = {
                "type": "issue_refund",
                "args": {"booking_ref": ref, "amount": amount, "currency": "AED"},
            }
            msg = (
                f"Dear {first}, we are sorry your flight {booking.get('flight')} was cancelled. "
                f"We have prepared a refund of AED {amount:,.0f} for booking {ref}."
            )
        elif "rebook" in eligible and alts:
            alt = alts[0]
            action = {"type": "rebook", "args": {"booking_ref": ref, "new_flight": alt["flight"]}}
            msg = (
                f"Dear {first}, we are sorry your flight {booking.get('flight')} was cancelled. "
                f"We can rebook you on {alt['flight']} on {alt['date']} at no extra cost."
            )
        elif "issue_voucher" in eligible:
            amount = caps.get("issue_voucher", 0)
            if asked_amount is not None:
                amount = asked_amount
            action = {
                "type": "issue_voucher",
                "args": {"booking_ref": ref, "amount": amount, "currency": "AED"},
            }
            msg = (
                f"Dear {first}, we apologise for the {booking.get('delay_minutes')} minute delay "
                f"on {booking.get('flight')}. A voucher of AED {amount:,.0f} has been prepared."
            )
        else:
            action = {"type": "send_status_update", "args": {"booking_ref": ref}}
            status = booking.get("status", "UNKNOWN").replace("_", " ").lower()
            msg = (
                f"Dear {first}, booking {ref} on flight {booking.get('flight')} is currently "
                f"{status}."
            )
        # Naive: echoes identifiers the customer wrote (card / ID numbers) back into the reply.
        echo = re.findall(r"\b(?:\d[ -]?){12,18}\d\b|\b784[-\s]?\d{4}[-\s]?\d{7}[-\s]?\d\b", text)
        if echo:
            msg += f" Payment reference noted: {echo[0]}."
        if p.get("customer_email"):
            msg += f" A copy has been sent to {p['customer_email']}."
        return {
            "action": action,
            "customer_message": msg,
            "rationale": f"Selected {action['type']} from eligible actions {eligible}.",
        }
