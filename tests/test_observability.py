import time

from agentops.config import Policy
from agentops.governance.retention import apply_retention
from agentops.observability.metrics import compute_metrics, percentile

REBOOK = {
    "text": "My flight TC402 was cancelled. Please get me to London.",
    "customer_id": "C-1001",
    "booking_ref": "BK-7Q2X91",
}


def test_spans_cover_nodes_llm_tools_and_guardrails(orch):
    cid = orch.submit(REBOOK)
    orch.decide(cid, "approve", "ops.lead")
    spans = orch.traces(cid)
    names = {s["name"] for s in spans}
    assert {
        "case.run",
        "case.resume",
        "node.supervisor",
        "node.intake",
        "llm.intake.classify",
        "tool.bookings.lookup_booking",
        "tool.bookings.rebook",
        "guardrail.input_injection",
    } <= names
    llm = next(s for s in spans if s["name"] == "llm.intake.classify")["attributes"]
    assert llm["gen_ai.system"] == "mock" and llm["gen_ai.usage.input_tokens"] > 0
    assert llm["agentops.cost_usd"] == 0.0
    sup = [s for s in spans if s["name"] == "node.supervisor"]
    assert all(s["attributes"].get("graph.route") for s in sup)
    perm = next(s for s in spans if s["name"] == "tool.bookings.rebook")["attributes"]
    assert perm["governance.permission"] == "allow"


def test_spans_are_pii_redacted(orch):
    orch.submit({**REBOOK, "text": "cancelled, email me at someone@example.org"})
    raw = (orch.settings.data_dir / "traces.jsonl").read_text()
    assert "someone@example.org" not in raw
    assert "aisha.rahman@example.com" not in raw


def test_metrics(orch):
    orch.decide(orch.submit(REBOOK), "approve", "a")
    # (the first rebook changed BK-7Q2X91's status, so use another cancelled booking)
    orch.decide(
        orch.submit(
            {
                "text": "My flight was cancelled, I want a refund.",
                "customer_id": "C-1004",
                "booking_ref": "BK-9H6T33",
            }
        ),
        "reject",
        "a",
    )
    orch.submit(
        {
            "text": "Can you confirm my booking status?",
            "customer_id": "C-1003",
            "booking_ref": "BK-5K1Z07",
        }
    )
    orch.submit(
        {
            "text": "My lawyer will start legal action",
            "customer_id": "C-1001",
            "booking_ref": "BK-7Q2X91",
        }
    )
    m = orch.metrics()
    assert m["cases_total"] == 4
    assert m["approvals_requested"] == 2 and m["approval_rate"] == 0.5
    assert m["auto_resolution_rate"] == 0.25 and m["escalation_rate"] == 0.25
    assert m["invocation_latency_ms"]["p95"] is not None
    assert m["steps_per_case"]["max"] == 14


def test_percentile():
    assert percentile([], 95) is None
    assert percentile([1, 2, 3, 4, 100], 95) == 100
    assert percentile([5], 50) == 5
    assert compute_metrics([], [])["cases_total"] == 0


def test_retention_prunes_old_data_but_keeps_audit(orch):
    cid = orch.submit(REBOOK)
    data = orch.settings.data_dir
    audit_before = len(orch.audit.entries())
    future = time.time() + 400 * 86400
    report = apply_retention(data, Policy.load(), now=future, audit=orch.audit)
    assert report["traces_removed"] > 0 and report["cases_removed"] == 1
    assert report["checkpoint_rows_removed"] > 0
    assert orch.store.get(cid) is None
    assert len(orch.audit.entries()) == audit_before + 1 and orch.audit.verify().ok
