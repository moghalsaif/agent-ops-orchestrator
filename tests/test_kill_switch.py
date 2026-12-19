import pytest

from agentops.safety.kill_switch import KillSwitch, KillSwitchEngaged


def test_kill_switch_roundtrip(tmp_path):
    ks = KillSwitch(tmp_path / "KILL")
    assert not ks.engaged()
    ks.check()
    ks.engage("incident 42", actor="sre")
    assert ks.status()["reason"] == "incident 42"
    with pytest.raises(KillSwitchEngaged):
        ks.check()
    ks.release()
    assert not ks.engaged()
