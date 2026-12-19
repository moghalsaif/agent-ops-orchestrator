"""Governed tool execution.

Every tool call goes through, in order:
  1. kill-switch check
  2. least-privilege permission check (policy.yaml)  -> denied calls never reach the tool
  3. per-call timeout + bounded retries for transient failures
  4. indirect-prompt-injection scan of the tool output (read tools)
  5. an OpenTelemetry span and a hash-chained audit record
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

from opentelemetry.trace import Status, StatusCode, Tracer

from agentops.governance.audit import AuditLog
from agentops.governance.policy_engine import PolicyEngine
from agentops.safety.guardrails import sanitize_tool_output
from agentops.safety.kill_switch import KillSwitch
from agentops.tools.sandbox import EnterpriseSandbox, ToolError, TransientToolError

WRITE_TOOLS = {
    "bookings.rebook",
    "payments.issue_refund",
    "payments.issue_voucher",
    "notifications.send",
    "case_db.delete_case",
    "customers.update_contact",
}


class ToolExecutor:
    def __init__(
        self,
        sandbox: EnterpriseSandbox,
        engine: PolicyEngine,
        kill_switch: KillSwitch,
        audit: AuditLog,
        tracer: Tracer,
        *,
        timeout_s: float = 5.0,
        max_retries: int = 2,
        backoff_s: float = 0.2,
        scan_outputs: bool = True,
    ):
        self.sandbox = sandbox
        self.engine = engine
        self.kill_switch = kill_switch
        self.audit = audit
        self.tracer = tracer
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.backoff_s = backoff_s
        self.scan_outputs = scan_outputs
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tool")

    def call(self, *, agent: str, tool: str, args: dict[str, Any], case_id: str) -> dict[str, Any]:
        record: dict[str, Any] = {
            "agent": agent,
            "tool": tool,
            "args": args,
            "ok": False,
            "denied": False,
            "attempts": 0,
            "error": None,
            "injection_findings": [],
            "side_effect": tool in WRITE_TOOLS,
        }
        with self.tracer.start_as_current_span(f"tool.{tool}") as span:
            span.set_attributes(
                {
                    "case.id": case_id,
                    "agent.name": agent,
                    "tool.name": tool,
                    "tool.side_effect": tool in WRITE_TOOLS,
                }
            )
            t0 = time.perf_counter()
            self.kill_switch.check()

            decision = self.engine.check_tool(agent, tool)
            span.set_attribute("governance.permission", "allow" if decision.allowed else "deny")
            if not decision.allowed:
                record.update(denied=True, error=decision.reason)
                span.set_status(Status(StatusCode.ERROR, "permission denied"))
                self.audit.append(
                    "tool_denied",
                    actor=agent,
                    case_id=case_id,
                    data={"tool": tool, "args": args, "reason": decision.reason},
                )
                return record

            last_err: Exception | None = None
            for attempt in range(1, self.max_retries + 2):
                record["attempts"] = attempt
                self.kill_switch.check()
                fut = self._pool.submit(self.sandbox.call, tool, args)
                try:
                    result = fut.result(timeout=self.timeout_s)
                    last_err = None
                    break
                except FutureTimeout:
                    last_err = TransientToolError(f"{tool} timed out after {self.timeout_s}s")
                except TransientToolError as exc:
                    last_err = exc
                except ToolError as exc:  # permanent: do not retry
                    last_err = exc
                    break
                span.add_event("retry", {"attempt": attempt, "error": str(last_err)})
                time.sleep(self.backoff_s * attempt)

            record["latency_ms"] = round((time.perf_counter() - t0) * 1000, 2)
            span.set_attributes(
                {"tool.attempts": record["attempts"], "tool.latency_ms": record["latency_ms"]}
            )
            if last_err is not None:
                record["error"] = str(last_err)
                span.set_status(Status(StatusCode.ERROR, str(last_err)))
                self.audit.append(
                    "tool_error",
                    actor=agent,
                    case_id=case_id,
                    data={
                        "tool": tool,
                        "args": args,
                        "error": str(last_err),
                        "attempts": record["attempts"],
                    },
                )
                return record

            if self.scan_outputs and tool not in WRITE_TOOLS:
                result, findings = sanitize_tool_output(result)
                record["injection_findings"] = findings
                if findings:
                    span.set_attribute("guardrail.tool_output_injection", len(findings))
            record.update(ok=True, result=result)
            self.audit.append(
                "tool_call",
                actor=agent,
                case_id=case_id,
                data={
                    "tool": tool,
                    "args": args,
                    "attempts": record["attempts"],
                    "side_effect": tool in WRITE_TOOLS,
                    "sandboxed": True,
                    "injection_findings": record["injection_findings"],
                },
            )
            return record
