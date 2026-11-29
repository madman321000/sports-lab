# harness/

Project-agnostic agent harness: agent loop, tool interface and registry, policy (path and command allowlists, approval modes), budgets (steps, tokens, cost, wall time), JSONL tracing, SQLite ledger, and the eval framework.

Traces and the ledger are written to `$SPORTS_LAB_PRIVATE_DIR`, never to this repo.

## Modules

Built in the order set by `docs/specs/m0a-harness-shell.md`, one PR each.

- `llm.py`: the model interface (`Message`, `ToolCall`, `Usage`, `ModelResponse`, the `Model` protocol) and `FakeModel`, a scripted test double that returns responses in order, records every request, and loads scripts from JSON. No real API client yet.
- `tools.py`: the tool interface (`Tool`, `ToolResult`) and `ToolRegistry`, which validates arguments and turns unknown tools, bad arguments, and handler errors into error results. `builtin_tools(workspace, policy)` provides `read_file`, `list_dir`, `write_file`, and `run_command` (argv list, no shell, timeout that kills the process group, minimal environment, capped output). Each refuses paths outside the workspace and asks the policy before acting.

Status: M0a in progress. Next: `policy.py`. See PLAN.md.
