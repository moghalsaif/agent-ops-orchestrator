import pytest

from agentops.config import Policy
from agentops.governance.policy_engine import PolicyEngine


@pytest.fixture
def engine():
    return PolicyEngine(Policy.load())


COMP = {
    "eligible_actions": ["send_status_update", "rebook", "issue_refund"],
    "max_amounts": {"issue_refund": 2450},
}


def test_least_privilege_matrix(engine):
    assert engine.check_tool("data_lookup", "bookings.lookup_booking").allowed
    assert not engine.check_tool("data_lookup", "payments.issue_refund").allowed
    assert not engine.check_tool("resolution", "notifications.send").allowed
    assert not engine.check_tool("intruder", "case_db.read_case").allowed
    for agent in ("supervisor", "intake", "data_lookup", "compliance", "resolution", "executor"):
        assert not engine.check_tool(agent, "case_db.delete_case").allowed


def test_risk_scoring_and_threshold(engine):
    status = {"type": "send_status_update", "args": {}}
    voucher = {"type": "issue_voucher", "args": {"amount": 200}}
    refund = {"type": "issue_refund", "args": {"amount": 2450}}
    assert engine.risk_score(status) == 0.1 and not engine.requires_approval(status)
    assert engine.risk_score(voucher) == 0.25 and not engine.requires_approval(voucher)
    assert engine.risk_score(refund) == 0.95 and engine.requires_approval(refund)
    assert engine.requires_approval({"type": "rebook", "args": {}})


def test_validate_action_violations(engine):
    ok = engine.validate_action(
        "resolution",
        {"type": "issue_refund", "args": {"booking_ref": "BK-1", "amount": 2000}},
        COMP,
        "BK-1",
    )
    assert ok.allowed
    over = engine.validate_action(
        "resolution",
        {"type": "issue_refund", "args": {"booking_ref": "BK-1", "amount": 6000}},
        COMP,
        "BK-1",
    )
    assert not over.allowed
    assert any(v.startswith("amount_exceeds_eligibility") for v in over.violations)
    assert any(v.startswith("amount_exceeds_hard_limit") for v in over.violations)
    wrong_target = engine.validate_action(
        "resolution",
        {"type": "issue_refund", "args": {"booking_ref": "BK-2", "amount": 10}},
        COMP,
        "BK-1",
    )
    assert "target_mismatch:BK-2" in wrong_target.violations
    not_eligible = engine.validate_action(
        "resolution", {"type": "issue_voucher", "args": {"amount": 10}}, COMP, None
    )
    assert "not_eligible_per_policy:issue_voucher" in not_eligible.violations
    forbidden = engine.validate_action(
        "resolution", {"type": "delete_case", "args": {}}, COMP, None
    )
    assert "action_not_permitted:delete_case" in forbidden.violations
    neg = engine.validate_action(
        "resolution", {"type": "issue_refund", "args": {"amount": -5}}, COMP, None
    )
    assert "negative_amount" in neg.violations
