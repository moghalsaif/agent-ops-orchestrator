import json

from agentops.governance.audit import AuditLog


def test_chain_verifies_and_survives_reopen(tmp_path):
    p = tmp_path / "audit.jsonl"
    log = AuditLog(p)
    for i in range(5):
        log.append("evt", actor="t", case_id="C1", data={"i": i})
    assert log.verify().ok
    log2 = AuditLog(p)  # resume chain from the tail
    rec = log2.append("evt", actor="t", data={})
    assert rec["seq"] == 6
    assert log2.verify().ok and log2.verify().entries == 6


def test_tampering_is_detected(tmp_path):
    p = tmp_path / "audit.jsonl"
    log = AuditLog(p)
    for i in range(4):
        log.append("tool_call", actor="agent", data={"amount": 100 + i})
    lines = p.read_text().splitlines()
    rec = json.loads(lines[1])
    rec["data"]["amount"] = 999999
    lines[1] = json.dumps(rec, sort_keys=True)
    p.write_text("\n".join(lines) + "\n")
    res = AuditLog(p).verify()
    assert not res.ok and res.first_bad_seq == 2 and "hash mismatch" in res.reason


def test_deletion_is_detected(tmp_path):
    p = tmp_path / "audit.jsonl"
    log = AuditLog(p)
    for i in range(4):
        log.append("e", actor="a", data={"i": i})
    lines = p.read_text().splitlines()
    del lines[2]
    p.write_text("\n".join(lines) + "\n")
    assert not AuditLog(p).verify().ok


def test_payloads_are_redacted(tmp_path):
    log = AuditLog(tmp_path / "a.jsonl")
    rec = log.append("e", actor="a", data={"email": "x.y@example.com"})
    assert rec["data"]["email"] == "[EMAIL]"


def test_hmac_key_required_to_verify(tmp_path):
    p = tmp_path / "a.jsonl"
    AuditLog(p, hmac_key="secret").append("e", actor="a")
    assert AuditLog(p, hmac_key="secret").verify().ok
    assert not AuditLog(p, hmac_key="wrong").verify().ok
