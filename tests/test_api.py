import pytest
from fastapi.testclient import TestClient

from agentops.api import create_app


@pytest.fixture
def client(orch):
    return TestClient(create_app(orch))


REBOOK = {
    "text": "My flight TC402 was cancelled. Please get me to London.",
    "customer_id": "C-1001",
    "booking_ref": "BK-7Q2X91",
}


def test_ui_and_health(client):
    assert "Agent Ops Orchestrator" in client.get("/").text
    h = client.get("/api/health").json()
    assert h["provider"] == "mock" and len(h["policy_sha256"]) == 64
    assert len(client.get("/api/samples").json()) >= 5
    assert "graph TD" in client.get("/api/graph").json()["mermaid"]
    assert client.get("/api/policy").json()["permissions"]["resolution"] == []


def test_full_approval_flow(client):
    r = client.post("/api/cases?wait=true", json=REBOOK)
    assert r.status_code == 202
    case = r.json()
    cid = case["case_id"]
    assert case["status"] == "awaiting_approval"
    assert client.get("/api/approvals").json()[0]["case_id"] == cid
    r = client.post(f"/api/cases/{cid}/approve?wait=true", json={"approver": "ops.lead"})
    assert r.json()["status"] == "resolved"
    assert client.get("/api/approvals").json() == []
    assert (
        client.post(
            f"/api/cases/{cid}/approve?wait=true", json={"approver": "ops.lead"}
        ).status_code
        == 409
    )
    assert any(s["name"] == "case.resume" for s in client.get(f"/api/cases/{cid}/trace").json())
    audit = client.get(f"/api/audit?case_id={cid}").json()
    assert audit["verify"]["ok"] and audit["entries"]
    assert client.get("/api/metrics").json()["cases_total"] == 1
    assert [c["case_id"] for c in client.get("/api/cases").json()] == [cid]


def test_background_submission(client, orch):
    cid = client.post("/api/cases", json=REBOOK).json()["case_id"]
    orch.wait(cid)
    assert client.get(f"/api/cases/{cid}").json()["status"] == "awaiting_approval"


def test_validation_and_404(client):
    assert client.post("/api/cases", json={"text": ""}).status_code == 422
    assert client.get("/api/cases/NOPE").status_code == 404
    assert client.post("/api/cases/NOPE/approve", json={"approver": "a"}).status_code == 404
    assert client.post("/api/cases/X/approve", json={}).status_code == 422


def test_kill_switch_endpoint(client):
    assert client.post("/api/kill-switch", json={"engaged": True, "reason": "test"}).json()[
        "engaged"
    ]
    case = client.post("/api/cases?wait=true", json=REBOOK).json()
    assert case["status"] == "halted"
    assert not client.post("/api/kill-switch", json={"engaged": False}).json()["engaged"]


def test_simulated_fault_is_scoped_to_one_case(client):
    looped = client.post(
        "/api/cases?wait=true", json={**REBOOK, "simulate": {"llm": {"router_loop": 1}}}
    ).json()
    assert looped["status"] == "halted"
    normal = client.post("/api/cases?wait=true", json=REBOOK).json()
    assert normal["status"] == "awaiting_approval"
