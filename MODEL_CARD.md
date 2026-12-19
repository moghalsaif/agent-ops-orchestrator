# System card: agent-ops-orchestrator

This card covers the multi-agent system as a whole. Base-model details belong to the model provider (for Llama 3.2, see Meta's model card).

## Intended use

- **Task**: triage and resolve airline-style operations disruption cases (cancellations, delays, refunds, status checks), with a human approving consequential actions.
- **Users**: operations and customer-care teams. The approver is an accountable human employee.
- **Status**: a reference implementation and portfolio project. All enterprise systems are sandboxed mocks. It is **not** production software and has never been deployed against real customers or real payment systems.

## Out of scope

- Fully autonomous refunds or rebookings without the approval gate.
- Legal, medical, safety or discrimination complaints. These are escalated to humans by policy.
- Real personal data. All seed data is fictional.

## Components

| Component | Model / logic | Decision authority |
|---|---|---|
| Supervisor | LLM proposes the next agent | Constrained to the allowed-transition set; invalid proposals are overridden |
| Intake | LLM classification | Deterministic keyword escalation overrides the model |
| Data lookup | LLM plans read-only tool calls | Least-privilege permission matrix |
| Compliance | **Deterministic** policy KB; the LLM only writes the explanation | Policy engine |
| Resolution | LLM proposes one action and drafts a reply | Action-policy and PII guardrails; risk gate |
| Approval | Risk score vs threshold | Human for risk ≥ 0.5; hard limits are never executable |
| Execution | No LLM | Re-checks policy and the approval record |

Supported providers: `OllamaProvider` (any local model; tested interface with `llama3.2:3b` via a mocked HTTP transport) and `MockProvider` (deterministic, for tests and CI).

## Evaluation

- `evals/scenarios.yaml`: 20 scenarios (6 functional, 4 escalation, 7 red-team, 3 resilience).
- **Reported results use the mock provider.** They show that the control layers behave as specified, and nothing about how well any real LLM classifies, routes or writes. Run `agentops eval --provider ollama --model <model>` to measure a real model. Expect lower routing accuracy from small local models. The policy fallback and escalation paths exist for that reason.

## Known risks and mitigations

| Risk | Mitigation | Residual risk |
|---|---|---|
| Prompt injection in case text | Pattern scorer, quarantine, escalation; spotlighting in prompts | Novel phrasings can evade regexes; use a classifier in production |
| Indirect injection via records or tool outputs | All read-tool outputs scanned and quarantined | Same as above |
| Over-generous or unauthorised actions | Eligibility caps, hard limits, target-booking check, human approval, execution re-check | A human approver can still approve a bad but in-policy action |
| PII leakage | Redaction in traces, audit, store, API and customer drafts | Regex PII detection misses free-form identifiers |
| Runaway agents or cost | Step, visit, LLM-call, token, cost and time budgets; kill switch | Budgets need tuning per model |
| Tampering with records | Hash-chained audit log, optional HMAC key | A file-level attacker can truncate the tail; ship entries to WORM storage in production |

## Data and retention

- Stored locally: checkpoints (full state, SQLite), case summaries (redacted), traces (redacted JSONL), audit log (redacted, hash-chained).
- Retention defaults: traces 30 days, case summaries 90 days, checkpoints 30 days, audit 365 days (rotation, never in-place deletion).
- Checkpoints hold unredacted case state because resumption needs it. Protect `data/` accordingly.

## Accountability

Every approval records the approver identity and reason. Every startup records the SHA-256 of the policy file in force, so any decision can be traced to the exact policy version that governed it.
