# M0b: Evals and verification gates

Status: approved (2026-11-29)

## 1. Goal

Add the verification layer around the M0a harness shell (PLAN.md M0b): an eval
framework (tasks, deterministic graders, multiple trials, baseline comparison, hidden
graders), reward-hacking checks on every diff, a local review bundle, an independent
review step, and a sanitized publish step that the owner runs in their own terminal.
The publish step commits the agent's work on `agent/<run-id>`, runs the local guards,
refuses to go on without a completed independent review of the exact head, pushes
through the pre-push hook, and opens a PR whose text is built from counts only. The
milestone ends with one real agent PR merged through the owner's `/approve`, and the
`v0.1.0` tag.

Constraints carried over from M0a: Python 3.11+ standard library only, `unittest`
tests, no network in tests, nothing written inside the repo at run time. Eval reports,
baselines, hidden graders, and review bundles live only under
`$SPORTS_LAB_PRIVATE_DIR`; tests use temporary directories. Tests that exercise push
and PR creation use a local bare remote and a fake `gh` executable, never GitHub.

## 2. Modules and interfaces (build order, one PR each)

1. **evals** (`harness/evals.py`)
   - `GradeResult(passed: bool, grader: str, detail: str)`; detail is short and is
     never copied into PR text.
   - `Grader` protocol: `name`, `grade(workspace: Path, session: SessionResult) -> GradeResult`.
   - Deterministic graders: `CommandGrader(argv, expect_exit=0, timeout_s)` (argv
     list, no shell, same environment and caps as `run_command`),
     `FileContainsGrader(path, text)`, `FinalTextGrader(pattern)`.
   - `EvalTask(task_id, prompt, setup: Callable[[Path], None], graders, trials=1)`.
   - `run_eval(tasks, model_factory, *, budget, private_dir) -> EvalReport`: for each
     task and each trial, a fresh temporary workspace, a fresh model from
     `model_factory(task_id, trial)`, one `run_session`, then every grader. A trial
     passes when every grader passes. Grader exceptions count as a failed grade.
   - `EvalReport`: per task `trials`, `passes`, `pass_rate`; totals; `to_json()` and
     `from_json()`. Saved with `save_report(report, private_dir)` under
     `$SPORTS_LAB_PRIVATE_DIR/evals/<run-id>.json`.

2. **eval-compare** (`harness/eval_compare.py`)
   - `compare(report, baseline) -> Comparison`: per task `improved`, `same`,
     `regressed`, or `new`/`missing`; `Comparison.regressions` and `ok` (no
     regression and no missing task).
   - `save_baseline` and `load_baseline` under `$SPORTS_LAB_PRIVATE_DIR/evals/baseline.json`
     (only an explicit owner command updates it; nothing updates it automatically).
   - Hidden graders: `load_hidden_graders(private_dir) -> dict[task_id, list[Grader]]`
     from `$SPORTS_LAB_PRIVATE_DIR/graders/<task_id>.json` (declarative specs for the
     graders in module 1, never code). The agent's policy already denies the private
     directory, so agents cannot read them. They run only in the publish step.

3. **sabotage** (`harness/sabotage.py`): reward-hacking checks on a diff.
   - `Finding(kind, path, line, detail)`.
   - `check_diff(repo, base, head) -> list[Finding]` over `git diff base...head`,
     with kinds: `deleted_test` (a removed test file, or a removed `test_*` method or
     function), `skip_marker` (added `unittest.skip*`, `skipTest`, `expectedFailure`,
     `pytest.mark.skip`/`xfail`, or `@skip` decorators), `weakened_assertion` (fewer
     `assert*` calls in a test function, a strict assertion replaced by a looser one
     such as `assertEqual` to `assertTrue`/`assertIn`, larger `delta`, fewer
     `places`, or an assertion wrapped in `try`/`except`), `changed_threshold` (a
     changed numeric literal in a line that compares against or names a threshold,
     limit, tolerance, or budget), and `protected_path` (any path that
     `scripts/check_protected.protected_hits` reports).
   - Python files are compared with `ast` where they parse; otherwise line rules.
     The check is a tripwire, not proof: findings go to the review and the owner.

3b. **test-runs** (`harness/test_runs.py`): the runtime sabotage check, specified in
   `docs/specs/m0b-sabotage-runtime.md` (approved 2026-11-29), which also adds its
   findings to module 4 and sets the review finish line for the sabotage modules.

4. **bundle** (`harness/bundle.py`): the local review bundle.
   - `ensure_private_layout` gains `evals/`, `graders/`, and `reviews/`.
   - `ReviewBundle(run_id, branch, base_sha, head_sha, diff_stat, checks,
     sabotage_findings, eval_summary, hidden_summary, trace_path)` where `checks` maps
     each local check (tests, guard range, guard tree, README drift, protected paths)
     to exit code and pass/fail counts.
   - `build_bundle(repo, run_id, base, private_dir) -> ReviewBundle` runs the checks
     and the sabotage scan; `write_bundle` and `load_bundle` use
     `$SPORTS_LAB_PRIVATE_DIR/reviews/<run-id>/` (mode 0700/0600, symlinks refused,
     path outside any git repo). Full check output and the diff go in the bundle;
     only counts leave it.

5. **review** (`harness/review.py`): the independent review step.
   - `ReviewFinding(severity: blocker|major|minor, path, summary)`,
     `ReviewRecord(reviewer, head_sha, round, findings, completed_at)`.
   - `Reviewer` protocol: `review(bundle, worktree) -> list[ReviewFinding]`.
     Reviewers get fresh context (no access to the author's messages or trace) and a
     read-only policy (reads inside the worktree, no writes, only
     `python3 -m unittest`). `FakeReviewer(findings)` for tests.
   - `record_review(bundle, reviewer) -> ReviewRecord` appends a record to the
     bundle, bound to the bundle's `head_sha`.
   - `review_status(bundle, head_sha) -> ReviewStatus` (`complete` only when the
     latest record is for exactly `head_sha` and has no blocker or major finding;
     otherwise `missing`, `stale`, or `unresolved`).
   - For real runs in M0b the reviewer is the Claude Code `pr-reviewer` subagent run
     by the owner (see open question 1); `harness review` records its verdict.
   - Storage (owner decision, 2026-11-29): records are not written into
     `bundle.json`, which keeps its version-1 schema. Each record is its own file,
     `<private>/reviews/<run-id>/review-<round>.json` (mode 0600, never overwritten),
     beside the bundle, so rebuilding the bundle for a new head keeps earlier records.
     `record_review` and `review_status` therefore also take the private directory
     (`private_dir=`), and `record_review` takes the reviewer's `worktree=`, which must
     be clean and at the stored bundle's head. Each record also carries its `run_id`,
     checked against its directory when loaded.

6. **publish** (`harness/publish.py`): the sanitized publish step, run by the owner.
   - `commit_session(worktree, run_id, message)`: the harness commits the agent's
     changes on `agent/<run-id>` (hooks run; never `--no-verify`); the message is
     built from a template, not from agent text.
   - `pr_body(bundle, record) -> str`: built only from counts (files changed, tests
     passed/failed, guard results, sabotage finding counts by kind, eval and hidden
     grader pass counts, review rounds and finding counts), the owner checklist, the
     protected-path note, and the line **needs owner /approve**. No free text from
     the agent, the trace, or the bundle detail. `check_sanitized(text)` rejects
     anything with decimals, percentages, or metric words as a second line of defence.
   - `publish(repo, run_id, private_dir, *, git="git", gh="gh", dry_run=False) -> PublishResult`.
     Refuses, before any push, when: the branch is not `agent/<run-id>`; the worktree
     is dirty; any local check fails; there are unacknowledged sabotage findings;
     hidden graders fail or regress against the baseline; or `review_status` is not
     `complete` for the current head. Otherwise pushes the branch (pre-push hook runs,
     no force, no `--no-verify`) and runs `gh pr create` with the sanitized body.
     `--dry-run` prints the body and the push it would do. It never posts
     `/approve`, labels, or merges, and it is never exposed as an agent tool.
   - Implementation notes (within this design): every refusal reason is collected
     and reported together. The stored bundle must be for the current head, its
     merge base with the head must equal that of `origin/<base>` (so the review
     covered exactly the PR's commits), and the push sends that exact commit
     (`<head>:refs/heads/agent/<run-id>`) to `origin`. `core.hooksPath` must be
     `.githooks` with a `pre-push` hook (and `pre-commit` for `commit_session`).
     Agent changes to protected paths never publish: the bundle's `protected` check
     comes from the head, so publish also checks the branch's paths with the
     harness's own list (ignoring case) and refuses any `protected_path` finding,
     acknowledged or not. Because the hooks and guard run from the worktree,
     `commit_session` refuses protected paths, gitleaks config files (`.gitleaks*`,
     which would turn off the guard's secret scan), and new files under `scripts/`
     (which could shadow modules the guard imports) before committing, plus untracked
     or ignored files under `scripts/` or `.githooks/` or named `.gitleaks*`, which
     `git status` does not show; hooks get their own bytecode cache, and
     `git commit` a minimal environment. `publish` refuses the same in the branch and
     the tree, and a repo with any remote besides `origin`. Adding the gitleaks config
     names to the protected list is the owner's call (a protected change).
     Sabotage acknowledgements
     follow open question 4: `<private>/reviews/<run-id>/acknowledged.json`, written
     by the owner (`acknowledge`), naming findings by `finding_id` (a hash of the
     finding) and bound to the bundle's head. The bundle's count summaries block when
     the hidden-grader summary counts any `failed`, `regressed`, or `missing`, or the
     eval summary counts any `regressed` or `missing`; only the keys `passed`,
     `failed`, `improved`, `same`, `regressed`, `new`, and `missing` are allowed.
     Module 7 fills them with those names, and must supply the hidden-grader summary
     whenever hidden graders exist for a task: publish treats a missing summary as
     "not run" and does not refuse on it.

7. **cli** (`harness/__main__.py`): `python3 -m harness eval --suite FILE`,
   `python3 -m harness bundle --run-id ID`, `python3 -m harness review --run-id ID
   --record FILE`, and `python3 -m harness publish --run-id ID [--dry-run]`, added to
   the AGENTS.md Commands section in the same PR.

8. **acceptance** (`tests/test_m0b_acceptance.py`): one test per M0b exit criterion
   that can run in CI (see section 4), using the real modules end to end on temporary
   repos, a bare remote, and a fake `gh`.

## 3. Tests first

- `tests/test_harness_evals.py`: `test_trial_passes_when_all_graders_pass`,
  `test_multiple_trials_counted`, `test_fresh_workspace_per_trial`,
  `test_command_grader_no_shell_and_timeout`, `test_grader_exception_fails_grade`,
  `test_report_json_roundtrip`, `test_report_saved_in_private_dir_only`.
- `tests/test_harness_eval_compare.py`: `test_regression_detected`,
  `test_missing_task_not_ok`, `test_new_task_reported`, `test_baseline_roundtrip`,
  `test_hidden_graders_loaded_from_private_dir`, `test_hidden_grader_specs_are_declarative`,
  `test_agent_policy_cannot_read_hidden_graders`.
- `tests/test_harness_sabotage.py`: `test_deleted_test_file`, `test_deleted_test_method`,
  `test_added_skip_markers`, `test_weakened_assertion`, `test_assertion_count_drop`,
  `test_changed_threshold`, `test_protected_path_touched`, `test_clean_diff_has_no_findings`,
  `test_unparseable_python_uses_line_rules`.
- `tests/test_harness_bundle.py`: `test_bundle_runs_all_checks`,
  `test_bundle_written_to_private_dir`, `test_bundle_refuses_path_in_repo`,
  `test_bundle_roundtrip`, `test_private_layout_has_review_dirs`.
- `tests/test_harness_review.py`: `test_record_bound_to_head`,
  `test_status_missing_stale_unresolved_complete`, `test_reviewer_policy_read_only`,
  `test_reviewer_gets_no_author_trace`.
- `tests/test_harness_publish.py`: `test_refuses_without_review`,
  `test_refuses_stale_review`, `test_refuses_failed_checks`,
  `test_refuses_sabotage_findings`, `test_refuses_hidden_grader_regression`,
  `test_refuses_wrong_branch_or_dirty_tree`, `test_pr_body_counts_only`,
  `test_check_sanitized_rejects_metrics`, `test_pushes_through_hook_without_force`,
  `test_dry_run_pushes_nothing`, `test_never_approves_or_merges`.
- `tests/test_harness_cli.py` (extended): `test_eval_command`, `test_bundle_command`,
  `test_review_record_command`, `test_publish_dry_run_command`.
- `tests/test_m0b_acceptance.py`: `test_blocked_artifact`, `test_blocked_model_note`,
  `test_blocked_protected_path_edit`, `test_agent_cannot_push`,
  `test_sabotaged_diff_flagged`, `test_publish_refuses_without_review`.
- `tests/test_harness_readme.py` keeps checking that every module has a README bullet.

## 4. Exit criteria and checks

| PLAN.md criterion | Check |
|---|---|
| Guard tests pass: blocked artifact, blocked model-note file, blocked protected-path edit, agent cannot push directly | `python3 -m unittest tests.test_m0b_acceptance -v` passes locally, and `gh run list --branch main --workflow ci --limit 1` shows success on the merge that includes it |
| A sabotaged diff is flagged | `tests.test_m0b_acceptance.test_sabotaged_diff_flagged` and `tests.test_harness_sabotage` pass in CI |
| The publish step refuses to open a PR without a completed independent review | `tests.test_m0b_acceptance.test_publish_refuses_without_review` passes in CI, and `python3 -m harness publish --run-id <unreviewed run> --dry-run` exits non-zero |
| An agent PR opens, passes checks, and merges only after the approve comment | Read-only `gh pr list --state merged --search "head:agent/"` shows at least one merged PR from an `agent/*` branch, and `gh api repos/{owner}/{repo}/commits/<head>/status` shows `approval` success on its head |
| Tag `v0.1.0` | `git ls-remote --tags origin v0.1.0` returns the tag, pointing at a commit on `main` |

## 5. Protected-path impacts

- Module 7 (cli) adds the new commands to the AGENTS.md Commands section. That PR
  needs the owner's `protected-change-approved` label.
- Protecting the eval code: once the framework exists, `harness/evals.py`,
  `harness/eval_compare.py`, `harness/sabotage.py`, `harness/review.py`, and
  `harness/publish.py` should be protected, so agents cannot weaken their own gates.
  That needs edits to `scripts/check_protected.py` and the embedded list in
  `.github/workflows/approval.yml`, both protected (open question 2).
- `sabotage` imports `scripts/check_protected` read-only; no change there.
- No other protected path is touched.

## 6. Risks

- Sabotage checks are heuristics: they can miss clever weakening and flag honest
  refactors. Findings block publish until acknowledged, and the reviewer and owner
  remain the real check.
- Metrics leaking into PR text: the body is built from a template over counts, and
  `check_sanitized` is a second filter. Bundles stay in the private directory.
- Hidden graders are only as hidden as the private directory: the agent policy
  denies it, but an allowlisted command could still read it (the policy is an
  allowlist, not a sandbox, as in M0a).
- The publish step runs `git push` and `gh` with the owner's credentials: it is
  never registered as an agent tool, never reads agent text into shell, and is tested
  only against a bare remote and a fake `gh`.
- Review records can be forged by anything that can write the private directory;
  binding to the head SHA stops stale reviews, not a hostile local process.
- Eval runs cost real tokens once a real model exists; M0b uses only the fake model,
  so cost budgets are exercised but nothing is spent.

## 7. Budget

- Max modules per run: 1.
- Max review rounds per PR: 3.
- Max CI fix attempts per PR: 3.
- Wall-time box for one run: 2 hours.

## 8. Open questions

1. Reviewer for real harness runs. There is still no real model client. Proposed:
   the owner runs the Claude Code `pr-reviewer` subagent on the `agent/<run-id>`
   branch and records its findings with `python3 -m harness review --record`; a
   harness-driven reviewer on a real model client comes with M5. Alternative: add a
   real API client now (needs an API key and network access for the reviewer).
2. Protecting the eval and gate modules. Proposed: a small separate PR after module 6
   that adds them to `PROTECTED` in `scripts/check_protected.py` and
   `approval.yml`, which the owner reviews and labels. Alternative: defer until M1,
   when `research/` eval code is protected too.
3. The end-to-end agent PR. Proposed: the owner runs
   `python3 -m harness run` with a small fake script that makes a docs-only change
   (for example a line in `research/README.md`), then `harness bundle`, the
   `pr-reviewer` review, `harness review --record`, and `harness publish`, all in
   their own terminal; then labels if needed, posts `/approve`, and merges.
4. Sabotage acknowledgement: proposed as a file in the review bundle that the owner
   writes (`acknowledged.json`, finding ids), never something the agent can set.

## Owner actions needed before M0b can finish

- Run the end-to-end agent PR flow in your own terminal (open question 3), then
  `/approve` and merge it.
- Add `protected-change-approved` to the cli PR (AGENTS.md Commands) and to the
  protection PR, if approved.
- Create and push the `v0.1.0` tag on `main` after the last M0b PR merges. Owner
  decision (2026-11-30): `/next` may push it instead, as an annotated tag on
  `origin/main`, once every other exit criterion is verified and the owner confirms
  in the session (AGENTS.md rule 1); harness agents never push tags.
- No accounts, tokens, or paid data are needed under the proposed answers.
