# harness/

Project-agnostic agent harness: agent loop, tool interface and registry, policy (path and command allowlists, approval modes), budgets (steps, tokens, cost, wall time), JSONL tracing, SQLite ledger, and the eval framework.

Traces and the ledger are written to `$SPORTS_LAB_PRIVATE_DIR`, never to this repo.

## Modules

Built in the order set by `docs/specs/m0a-harness-shell.md`, one PR each.

- `llm.py`: the model interface (`Message`, `ToolCall`, `Usage`, `ModelResponse`, the `Model` protocol) and `FakeModel`, a scripted test double that returns responses in order, records every request, and loads scripts from JSON. No real API client yet.
- `tools.py`: the tool interface (`Tool`, `ToolResult`) and `ToolRegistry`, which validates arguments and turns unknown tools, bad arguments, and handler errors into error results. `builtin_tools(workspace, policy)` provides `read_file`, `list_dir`, `write_file`, and `run_command` (argv list, no shell, timeout that kills the process group, minimal environment, capped output). Each refuses paths outside the workspace and asks the policy before acting.
- `policy.py`: `Policy` and `Decision`, the read, write, and command checks the built-in tools ask before acting. Hard rules apply in every mode: paths must resolve inside the workspace (no absolute paths, `..`, or symlink escapes); protected paths (imported from `scripts/check_protected.py`) and `.git` are never writable, compared case-insensitively; `.env*`, key and credential files and directories, `$SPORTS_LAB_PRIVATE_DIR`, and configured holdout paths are off limits; `--no-verify` and its abbreviations, `gh`, network tools, shells, listed command wrappers, git's network and config subcommands, git options that override config or switch repositories, and `commit`/`merge`/`am -n` never run and cannot be allowlisted, and neither can git commands that run other programs (`rebase --exec`, `difftool`, `bisect`, `grep -O`, ...) or write files outside the path rules (`--output`, `--no-index`); a git allowlist entry must name a safe subcommand, never a bare `git`. Then `ApprovalMode` decides: `DENY` runs only allowlisted actions, `ALLOWLIST` runs allowlisted actions and asks a callback about the rest, `ASK` asks about everything. The callback fails closed. It is an allowlist, not a sandbox: an allowed command can still reach anything the user can, including the network; allowlisted git subcommands that update the working tree can change any tracked file, protected paths included; and every git command reads the user's own config and aliases.

Status: M0a in progress. Next: `budget.py`. See PLAN.md.
