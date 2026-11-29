# harness/

Project-agnostic agent harness: agent loop, tool interface and registry, policy (path and command allowlists, approval modes), budgets (steps, tokens, cost, wall time), JSONL tracing, SQLite ledger, and the eval framework.

Traces and the ledger are written to `$SPORTS_LAB_PRIVATE_DIR`, never to this repo.

## Modules

Built in the order set by `docs/specs/m0a-harness-shell.md`, one PR each.

- `llm.py`: the model interface (`Message`, `ToolCall`, `Usage`, `ModelResponse`, the `Model` protocol) and `FakeModel`, a scripted test double that returns responses in order, records every request, and loads scripts from JSON. No real API client yet.
- `tools.py`: the tool interface (`Tool`, `ToolResult`) and `ToolRegistry`, which validates arguments and turns unknown tools, bad arguments, and handler errors into error results. `builtin_tools(workspace, policy)` provides `read_file`, `list_dir`, `write_file`, and `run_command` (argv list, no shell, timeout that kills the process group, minimal environment, capped output). Each refuses paths outside the workspace and asks the policy before acting.
- `policy.py`: `Policy` and `Decision`, the read, write, and command checks the built-in tools ask before acting. Hard rules apply in every mode: paths must resolve inside the workspace (no absolute paths, `..`, or symlink escapes); protected paths (imported from `scripts/check_protected.py`) and `.git` are never writable, compared case-insensitively; `.env*`, key and credential files and directories, `$SPORTS_LAB_PRIVATE_DIR`, and configured holdout paths are off limits; git, `gh`, network tools, shells, and listed wrappers and launchers never run, even when named in a later argument, nor does `--no-verify`, and none of them can be allowlisted (on purpose this also refuses ordinary arguments with those names, such as `-k env`) (branches and pushes happen in the harness and its publish step, not through the agent). Then `ApprovalMode` decides: `DENY` runs only allowlisted actions, `ALLOWLIST` runs allowlisted actions and asks a callback about the rest, `ASK` asks about everything. The callback fails closed. It is an allowlist, not a sandbox: an allowed command can still reach anything the user can, including the network.
- `budget.py`: `Budget(max_steps, max_tokens, max_cost_usd, max_wall_s)` (positive limits, or `None` for no limit) and `BudgetTracker(budget, clock)`: `charge(usage)` records one model step, `exceeded()` names the first limit reached (`steps`, `tokens`, `cost`, `wall_time`) and keeps reporting it, and `snapshot()` returns counts, elapsed time, limits, and the limit hit. Invalid usage is rejected; the clock is injectable for tests.

Status: M0a in progress. Next: `trace.py` and `ledger.py`. See PLAN.md.
