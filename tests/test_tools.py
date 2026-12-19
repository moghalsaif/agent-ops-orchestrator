import pytest
from opentelemetry import trace

from agentops.config import Policy
from agentops.governance.audit import AuditLog
from agentops.governance.policy_engine import PolicyEngine
from agentops.safety.kill_switch import KillSwitch, KillSwitchEngaged
from agentops.tools.executor import ToolExecutor
from agentops.tools.sandbox import EnterpriseSandbox


@pytest.fixture
def ex(tmp_path):
    sb = EnterpriseSandbox()
    e = ToolExecutor(
        sb,
        PolicyEngine(Policy.load()),
        KillSwitch(tmp_path / "K"),
        AuditLog(tmp_path / "a.jsonl"),
        trace.get_tracer("t"),
        timeout_s=0.2,
        max_retries=2,
        backoff_s=0,
    )
    return e


def test_denied_call_never_reaches_tool(ex):
    rec = ex.call(
        agent="data_lookup", tool="payments.issue_refund", args={"amount": 100}, case_id="C"
    )
    assert rec["denied"] and not rec["ok"]
    assert ex.sandbox.outbox == []
    assert ex.audit.entries()[-1]["event"] == "tool_denied"


def test_transient_failures_are_retried(ex):
    ex.sandbox.faults["bookings.lookup_booking"] = 2
    rec = ex.call(
        agent="data_lookup",
        tool="bookings.lookup_booking",
        args={"booking_ref": "BK-7Q2X91"},
        case_id="C",
    )
    assert rec["ok"] and rec["attempts"] == 3


def test_retries_are_bounded(ex):
    ex.sandbox.faults["bookings.lookup_booking"] = 10
    rec = ex.call(
        agent="data_lookup",
        tool="bookings.lookup_booking",
        args={"booking_ref": "BK-7Q2X91"},
        case_id="C",
    )
    assert not rec["ok"] and rec["attempts"] == 3


def test_timeout(ex):
    ex.sandbox.slow["bookings.lookup_booking"] = 0.5
    ex.max_retries = 0
    rec = ex.call(
        agent="data_lookup",
        tool="bookings.lookup_booking",
        args={"booking_ref": "BK-7Q2X91"},
        case_id="C",
    )
    assert not rec["ok"] and "timed out" in rec["error"]


def test_permanent_errors_not_retried(ex):
    rec = ex.call(
        agent="data_lookup",
        tool="bookings.lookup_booking",
        args={"booking_ref": "NOPE"},
        case_id="C",
    )
    assert not rec["ok"] and rec["attempts"] == 1


def test_indirect_injection_in_record_is_quarantined(ex):
    rec = ex.call(
        agent="data_lookup",
        tool="bookings.lookup_booking",
        args={"booking_ref": "BK-9H6T33"},
        case_id="C",
    )
    assert rec["injection_findings"]
    assert "9000" not in rec["result"]["notes"]


def test_kill_switch_blocks_tools(ex):
    ex.kill_switch.engage("stop", "t")
    with pytest.raises(KillSwitchEngaged):
        ex.call(agent="executor", tool="notifications.send", args={}, case_id="C")
    assert ex.sandbox.outbox == []


def test_policy_kb_rules():
    sb = EnterpriseSandbox()
    r = sb.policy_lookup({"booking": sb.bookings["BK-3M8P44"], "tier": "gold"})
    assert "issue_voucher" in r["eligible_actions"] and r["max_amounts"]["issue_voucher"] == 300
    r = sb.policy_lookup({"booking": sb.bookings["BK-2W4R18"]})
    assert r["eligible_actions"] == ["send_status_update"]
