# M0a: Harness shell

Status: approved (2026-11-28)

## 1. Goal

Build the project-agnostic harness shell (PLAN.md M0a): an agent loop that talks to a
model through a small interface, a tool interface and registry, a policy layer (path
and command allowlists, approval modes), budgets (steps, tokens, cost, wall time),
JSONL tracing, a SQLite run ledger, a fake-model test double, a worktree per session,
and the private directory layout. Repo setup items of M0a (scaffold, hooks, guards,
public repo, CI, approval gate, branch protection, protected-paths manifest, README
drift check) already exist on `main`; this spec covers what remains.

Constraints for every module: Python 3.11+ standard library only (no install command
exists yet), `unittest` tests, no network, and nothing written inside the repo at run
time. Traces and the ledger live only under `$SPORTS_LAB_PRIVATE_DIR`; tests use
temporary directories.

## 2. Modules and interfaces (build order, one PR each)

1. **llm** (`harness/llm.py`)
   - Dataclasses: `Message(role, content, tool_call_id=None)`,
     `ToolCall(id, name, arguments: dict)`, `Usage(input_tokens, output_tokens, cost_usd)`,
     `ModelResponse(text, tool_calls: list[ToolCall], usage: Usage)`.
   - `Model` protocol: `complete(messages, tool_specs) -> ModelResponse`.
   - `FakeModel(script)`: returns scripted responses in order, records every request,
     raises `ScriptExhausted` when the script runs out. Scripts load from a list or a
     JSON file (`FakeModel.from_json(path)`).
   - No real API client in M0a (see open question 1).

2. **tools** (`harness/tools.py`)
   - `Tool(name, description, params: dict[str, type], handler)`,
     `ToolResult(ok, output, error=None)`.
   - `ToolRegistry`: `register(tool)` (duplicate name raises), `get(name)`,
     `specs()` (sorted, for the model), `call(name, arguments) -> ToolResult`
     (unknown tool, missing, extra, or mistyped arguments return an error result;
     handler exceptions are caught and returned as error results).
   - Built-in tools on a workspace root: `read_file`, `list_dir`, `write_file`,
     `run_command` (argv list, no shell, timeout, output capped). Built-ins take a
     `Policy` and ask it before acting.

3. **policy** (`harness/policy.py`)
   - `Decision(allowed: bool, reason: str)`, `ApprovalMode` enum: `DENY` (anything
     outside the allowlists is denied), `ASK` (a callback decides; default callback
     denies), `ALLOWLIST` (allowlisted actions run without asking).
   - `Policy(workspace, read_allow, write_allow, command_allow, mode, ask=None)`:
     `check_read(path)`, `check_write(path)`, `check_command(argv)`.
   - Always denied, whatever the mode: paths that resolve outside the workspace
     (`..`, absolute paths, symlinks), writes to protected paths (imported from
     `scripts/check_protected.PROTECTED`, not copied), reads of `.env*`, key files,
     and `$SPORTS_LAB_PRIVATE_DIR`, and anything under a configured holdout path.
   - Commands match on the executable plus an allowed argument prefix, for example
     `("python3", "-m", "unittest")`; git (and `git-*`), `gh`, network tools, shells,
     and command launchers are never run by the agent and never allowlisted, in any
     argument position. Owner decision during the policy PR: agents run no git in
     M0a; branches, commits, and pushes happen in the harness and its publish step.

4. **budget** (`harness/budget.py`)
   - `Budget(max_steps, max_tokens, max_cost_usd, max_wall_s)`.
   - `BudgetTracker(budget, clock=time.monotonic)`: `charge(usage)` per model step,
     `exceeded() -> str | None` (names the first limit hit), `snapshot() -> dict`.

5. **trace and ledger** (`harness/trace.py`, `harness/ledger.py`)
   - `TraceWriter(path)`: appends one JSON object per event (`ts`, `run_id`, `step`,
     `kind`, `data`), flushes per event, redacts values that look like secrets
     (reusing the guard's patterns where possible) and any key named like
     `token`, `key`, `secret`, or `password`.
   - `Ledger(db_path)`: SQLite, table `runs(run_id, task, branch, started_at,
     ended_at, status, stop_reason, steps, input_tokens, output_tokens, cost_usd)`;
     `start_run`, `finish_run`, `get_run`, `list_runs`. Stores counts and status only.
   - Both refuse a path inside the git repo they run from.

6. **loop** (`harness/loop.py`)
   - `run_session(task, model, registry, budget, trace, ledger, run_id) -> SessionResult`
     with `status` (`done`, `budget`, `error`), `stop_reason`, `final_text`, `steps`.
   - Each step: check budget, call the model, charge usage, trace the response, run
     each tool call through the registry (which asks the policy), append results, and
     stop on a final answer (no tool calls), a budget limit, or a model error.

7. **context** (`harness/context.py`)
   - `build_system_prompt(repo_root, private_dir, task) -> str`: AGENTS.md text, the
     task, and `notes/METHODS.md` from the private directory if present (read into
     the prompt only, never written to the repo), truncated to a character limit
     with a visible marker.

8. **workspace** (`harness/workspace.py`)
   - `ensure_private_layout(root) -> Path`: creates `data/`, `models/`, `traces/`,
     `notes/analysis/` and refuses a root inside a git repo.
   - `new_run_id() -> str`; `create_session_worktree(repo, run_id, base="main") -> Path`
     creates branch `agent/<run-id>` and its worktree outside the repo;
     `remove_session_worktree(repo, run_id)` removes the worktree only (the branch
     stays for review).

9. **cli** (`harness/__main__.py`)
   - `python3 -m harness smoke`: builds a toy repo with one failing test in a temp
     directory, runs a session with a scripted fake model that calls `run_command`
     on the tests and returns a summary, prints the summary and the trace path,
     exits 0 when the session finishes and the summary reports the failure.
   - `python3 -m harness run --task TEXT --fake-script FILE [--budget-* ...]`:
     a session in a fresh worktree with the fake model.
   - Both need `SPORTS_LAB_PRIVATE_DIR` (smoke falls back to a temp directory).

## 3. Tests first

- `tests/test_harness_llm.py`: `test_fake_model_returns_script_in_order`,
  `test_fake_model_records_requests`, `test_fake_model_raises_when_exhausted`,
  `test_fake_model_from_json`, `test_usage_defaults_to_zero`.
- `tests/test_harness_tools.py`: `test_register_and_call`, `test_duplicate_name_rejected`,
  `test_unknown_tool_returns_error`, `test_argument_validation`,
  `test_handler_exception_becomes_error_result`, `test_specs_sorted`,
  `test_builtin_read_write_list`, `test_run_command_no_shell_and_timeout`,
  `test_builtins_respect_policy_denial`.
- `tests/test_harness_policy.py`: `test_path_escape_denied` (`..`, absolute, symlink),
  `test_protected_paths_denied_for_write`, `test_protected_list_matches_check_protected`,
  `test_env_and_private_dir_unreadable`, `test_holdout_denied`,
  `test_command_allowlist_prefix_match`, `test_push_and_gh_never_allowed`,
  `test_approval_modes`.
- `tests/test_harness_budget.py`: one test per limit (`test_step_limit`,
  `test_token_limit`, `test_cost_limit`, `test_wall_time_limit` with a fake clock),
  `test_first_limit_reported`.
- `tests/test_harness_trace_ledger.py`: `test_trace_appends_jsonl`,
  `test_trace_redacts_secrets`, `test_ledger_roundtrip`, `test_ledger_lists_runs`,
  `test_refuses_path_inside_repo`.
- `tests/test_harness_loop.py` (fake-model acceptance tests):
  `test_final_answer_without_tools`, `test_tool_call_then_answer`,
  `test_denied_tool_call_reported_to_model`, `test_stops_on_step_budget`,
  `test_stops_on_token_budget`, `test_model_error_recorded`,
  `test_trace_and_ledger_written`.
- `tests/test_harness_context.py`: `test_includes_agents_md_and_task`,
  `test_includes_methods_when_present`, `test_truncation_marker`.
- `tests/test_harness_workspace.py`: `test_private_layout_created`,
  `test_private_root_inside_repo_refused`, `test_worktree_on_agent_branch`,
  `test_remove_keeps_branch`.
- `tests/test_harness_cli.py`: `test_smoke_exits_zero_and_reports_failure`,
  `test_run_with_fake_script`, `test_requires_private_dir_for_run`.
- `tests/test_harness_readme.py` (added with module 1, extended each PR):
  `test_harness_readme_lists_every_module`.

## 4. Exit criteria and checks

| PLAN.md criterion | Check |
|---|---|
| Fake-model acceptance tests pass in CI | `python3 -m unittest tests.test_harness_loop -v` passes locally, and `gh run list --branch main --workflow ci --limit 1` shows success on the merge that includes it |
| Smoke test passes (toy repo with a failing test: run tests and summarize) | `python3 -m harness smoke` exits 0 and its summary names the failing test; `tests.test_harness_cli` passes in CI |
| A direct push to `main` is rejected | Read-only `gh api repos/{owner}/{repo}/branches/main/protection`: pull request required, `enforce_admins` true, force pushes and deletions off. Verified done on 2026-11-28 |
| A PR cannot merge without checks and the approve comment | Same GET: required checks are `tests`, `guards`, `approval` with `strict` true. Verified done on 2026-11-28 |

## 5. Protected-path impacts

- Module 9 (cli) adds `python3 -m harness smoke` and `python3 -m harness run` to the
  AGENTS.md Commands section. That PR needs the owner's `protected-change-approved`
  label.
- `policy` imports `scripts/check_protected.PROTECTED` read-only; no change there.
- No other protected path is touched.

## 6. Risks

- Policy bypass through symlinks, `..`, or case tricks: resolve real paths before
  every check and test each escape.
- Command execution: argv lists only, never `shell=True`, strict timeouts, capped
  output.
- Private material leaking into git: tests write traces and ledgers only to temp
  directories; the guard already blocks `*.db` and `traces/`.
- Secrets in traces: redaction is pattern-based and can miss things; traces stay in
  the private directory.
- The fake model may not match a real API's shape: keep the interface small and
  revisit when a real client is added.
- Git-dependent tests in CI: temp repos set their own `user.name` and `user.email`.
- Wall-time tests: inject a fake clock, never sleep.

## 7. Budget

- Max modules per run: 1.
- Max review rounds per PR: 3.
- Max CI fix attempts per PR: 3.
- Wall-time box for one run: 2 hours.

## 8. Open questions

1. Real model client: this spec ships only the fake model. A real client needs an
   API key and network access, so it is deferred to the milestone that needs it
   (M5), unless the owner wants it earlier.
2. Package README drift: proposed as a plain test (`tests/test_harness_readme.py`)
   rather than extending the protected `scripts/check_readme.py`.
3. Trace and ledger share one PR (module 5) as in PLAN.md's build order; they can be
   split if the owner prefers smaller PRs.
