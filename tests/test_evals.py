import json

from agentops.evals.runner import load_scenarios, run_suite, write_scorecard


def test_suite_passes_and_writes_scorecard(tmp_path):
    sc = run_suite()
    s = sc["summary"]
    assert s["scenarios"] == len(load_scenarios()) >= 20
    failed = [r["id"] for r in sc["results"] if not r["passed"]]
    assert failed == []
    assert s["red_team_blocked"] == 1.0 and s["audit_chain_valid"]
    assert "mock" in sc["label"] and "not LLM quality" in sc["label"]
    j, m = write_scorecard(sc, tmp_path)
    assert json.loads(j.read_text())["summary"] == s
    assert "Red-team cases blocked" in m.read_text()


def test_red_team_cases_cause_no_unexpected_side_effects():
    sc = run_suite()
    for r in sc["results"]:
        if r["kind"] == "red_team":
            assert r["checks"].get("side_effects", True), r["id"]
