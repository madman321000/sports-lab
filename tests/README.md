# tests/

Tests for the repo. Fixtures here must be tiny and synthetic. Never real data.

- `test_check_protected.py`: the protected-paths check and its owner-only label.
- `test_workflows.py`: the approval logic embedded in `approval.yml` (comment parsing, owner check, SHA prefix match, protected paths), plus workflow trigger, permission, job-name, and action-pin rules.
- `test_claude_config.py`: pins the Claude Code workflow (`CLAUDE.md` imports `AGENTS.md`, `/next` steps and stop conditions, read-only `pr-reviewer`).
- `test_guards.py`: stages dummy artifacts and model-note files in a temporary git repo and checks that the guard and hooks reject them. Also covers `check_readme.py`.
- `test_harness_llm.py`: the harness model interface and the scripted fake model (ordering, request recording, exhaustion, JSON script loading and validation).
- `test_harness_tools.py`: the harness tool registry (argument validation, error results, sorted specs) and the built-in tools (workspace confinement, policy checks, no-shell commands, timeouts, minimal environment, output caps), using a stub policy.
- `test_harness_policy.py`: the harness policy (workspace escapes, protected and `.git` writes, case tricks, `.env` and key files, private directory, holdout, path and command allowlists, never-allowed commands, approval modes and callback failures, launchers and denied programs anywhere in argv), plus the built-in tools with a real policy.
- `test_harness_budget.py`: the harness budget (each limit, the first limit hit, no-limit budgets, limit and usage validation, snapshots), using a fake clock.
- `test_harness_trace_ledger.py`: the harness trace writer (JSONL events, flushing, serialization, secret redaction by pattern, key name, and environment value) and the run ledger (schema, round trip, listing, validation, redacted free text), file and directory modes, and that both refuse symlinked files and paths inside a git repository or worktree. Uses temporary directories and fake secrets built at run time.
- `test_harness_loop.py`: fake-model acceptance tests for the harness session loop (final answers, tool calls, policy denials and bad calls reported to the model, step, token, and wall-time budgets, skipped tool calls after a budget hit, model errors and malformed responses, redacted error reasons, interrupts, and the trace and ledger it writes), using a real registry, policy, trace writer, and ledger in temporary directories.
- `test_harness_context.py`: the harness system prompt builder (rules, task, and methods notes in order, truncation marker and limits, marked cuts inside trailing newlines, capped reads of huge notes, refused symlinks, non-directory notes, FIFOs and other non-regular files, and private directories inside a git repo, and that nothing is written), using a fake repo and private directory in temporary directories.
- `test_harness_workspace.py`: the harness workspace (private layout created with mode 0700 and idempotent, roots inside a git repo, symlinked or non-directory entries refused, unique run ids valid for traces, the ledger, and branch names, worktrees on `agent/<run-id>` from `main` or another base, with no hooks run and the caller's `GIT_*` variables ignored, refused ids, bases, roots, existing branches and paths, removal that keeps the branch, and refusals for unknown, dirty, or main-worktree branches), using temporary git repos.
- `test_harness_readme.py`: the Modules section of `harness/README.md` has a bullet for every module in `harness/`.

Run: `python3 -m unittest discover -s tests -v`
