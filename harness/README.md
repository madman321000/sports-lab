# harness/

Project-agnostic agent harness: agent loop, tool interface and registry, policy (path and command allowlists, approval modes), budgets (steps, tokens, cost, wall time), JSONL tracing, SQLite ledger, and the eval framework.

Traces and the ledger are written to `$SPORTS_LAB_PRIVATE_DIR`, never to this repo.

## Modules

Built in the order set by `docs/specs/m0a-harness-shell.md`, one PR each.

- `llm.py`: the model interface (`Message`, `ToolCall`, `Usage`, `ModelResponse`, the `Model` protocol) and `FakeModel`, a scripted test double that returns responses in order, records every request, and loads scripts from JSON. No real API client yet.

Status: M0a in progress. Next: `tools.py`. See PLAN.md.
