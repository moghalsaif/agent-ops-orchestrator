"""Command-line interface: `agentops --help`."""

from __future__ import annotations

import json
from pathlib import Path

import typer

from agentops.config import PROJECT_ROOT, Policy, Settings
from agentops.governance.audit import AuditLog

app = typer.Typer(
    help="Governed multi-agent orchestration for operations cases.", no_args_is_help=True
)
audit_app = typer.Typer(help="Audit log commands.")
app.add_typer(audit_app, name="audit")


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Run the API and web UI."""
    import uvicorn

    from agentops.api import create_app

    uvicorn.run(create_app(), host=host, port=port)


@app.command("run-case")
def run_case(
    text: str = typer.Option(..., help="Customer message"),
    customer_id: str = typer.Option(None),
    booking_ref: str = typer.Option(None),
    approve: bool = typer.Option(False, help="Approve if the case pauses for approval"),
    reject: bool = typer.Option(False, help="Reject if the case pauses for approval"),
    approver: str = "cli-operator",
) -> None:
    """Run one case end to end and print the step history."""
    from agentops.orchestrator import Orchestrator

    orch = Orchestrator(Settings())
    cid = orch.submit({"text": text, "customer_id": customer_id, "booking_ref": booking_ref})
    if orch.pending_interrupt(cid) is not None and (approve or reject):
        orch.decide(cid, "approve" if approve else "reject", approver, "via CLI")
    case = orch.get_case(cid)
    for h in case["state"].get("history", []):
        typer.echo(f"{h['seq']:>2}. {h['node']:<16} {h['summary']}")
    typer.echo(f"\ncase {cid}: {case['status']}")
    if case["pending_approval"]:
        typer.echo("pending approval: " + json.dumps(case["pending_approval"]["action"]))
    orch.close()


@app.command("eval")
def run_eval(
    scenarios: Path = PROJECT_ROOT / "evals" / "scenarios.yaml",
    out: Path = PROJECT_ROOT / "evals" / "results",
    provider: str = typer.Option("mock", help="mock | ollama"),
    model: str = typer.Option(None, help="Ollama model, e.g. llama3.2:3b"),
) -> None:
    """Run the scenario eval suite and write scorecard.md / scorecard.json."""
    from agentops.evals.runner import run_suite, to_markdown, write_scorecard

    sc = run_suite(scenarios, provider=provider, ollama_model=model)
    j, m = write_scorecard(sc, out)
    typer.echo(to_markdown(sc))
    typer.echo(f"wrote {m} and {j}")
    if sc["summary"]["passed"] != sc["summary"]["scenarios"] - sc["summary"]["skipped"]:
        raise typer.Exit(1)


@audit_app.command("verify")
def audit_verify(path: Path = typer.Option(None, help="Audit log path")) -> None:
    """Verify the hash chain of the audit log."""
    s = Settings()
    log = AuditLog(path or s.data_dir / "audit.jsonl", s.audit_hmac_key)
    res = log.verify()
    typer.echo(json.dumps(res.as_dict(), indent=2))
    if not res.ok:
        raise typer.Exit(1)


@audit_app.command("show")
def audit_show(case_id: str = typer.Option(None), limit: int = 50) -> None:
    """Print audit entries (optionally for one case)."""
    s = Settings()
    for e in AuditLog(s.data_dir / "audit.jsonl", s.audit_hmac_key).entries(case_id, limit):
        typer.echo(
            f"{e['seq']:>5} {e['ts']} {e['actor']:<20} {e['event']:<22} {e['case_id'] or ''}"
        )


@app.command("retention")
def retention() -> None:
    """Apply the data-retention policy (traces, case summaries, checkpoints)."""
    from agentops.governance.retention import apply_retention

    s = Settings()
    typer.echo(json.dumps(apply_retention(s.data_dir, Policy.load(s.policy_path)), indent=2))


@app.command("kill-switch")
def kill_switch(
    state: str = typer.Argument(..., help="on | off | status"),
    reason: str = "operator action",
    actor: str = "cli-operator",
) -> None:
    """Engage or release the global kill switch."""
    from agentops.safety.kill_switch import KillSwitch

    s = Settings()
    ks = KillSwitch(s.data_dir / "KILL_SWITCH")
    if state == "on":
        ks.engage(reason, actor)
    elif state == "off":
        ks.release()
    if state in ("on", "off"):
        AuditLog(s.data_dir / "audit.jsonl", s.audit_hmac_key).append(
            "kill_switch", actor=actor, data={"engaged": state == "on", "reason": reason}
        )
    typer.echo(json.dumps(ks.status()))


@app.command()
def metrics() -> None:
    """Print run metrics from the local case and trace stores."""
    from agentops.observability.metrics import compute_metrics
    from agentops.observability.tracing import read_spans
    from agentops.store import CaseStore

    s = Settings()
    cases = CaseStore(s.data_dir / "cases.sqlite").list(limit=100000)
    typer.echo(
        json.dumps(compute_metrics(cases, read_spans(s.data_dir / "traces.jsonl")), indent=2)
    )


@app.command()
def graph() -> None:
    """Print the LangGraph topology as Mermaid."""
    from agentops.orchestrator import Orchestrator

    orch = Orchestrator(Settings(trace_exporter="none"))
    typer.echo(orch.graph.get_graph().draw_mermaid())
    orch.close()


if __name__ == "__main__":
    app()
