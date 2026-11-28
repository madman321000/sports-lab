# harness/

Project-agnostic agent harness: agent loop, tool interface and registry, policy (path and command allowlists, approval modes), budgets (steps, tokens, cost, wall time), JSONL tracing, SQLite ledger, and the eval framework.

Traces and the ledger are written to `$SPORTS_LAB_PRIVATE_DIR`, never to this repo.

Status: not built yet (M0a). See PLAN.md.
