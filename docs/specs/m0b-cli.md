# M0b addition: the cli module in detail

Status: approved (2026-11-30)

Amends `docs/specs/m0b-evals-and-gates.md`, module 7 (cli). That module names four
commands but leaves open the suite file format, how the eval and hidden-grader
summaries reach the bundle, and how the owner commits a session, sets the baseline,
and acknowledges sabotage findings. Without those, the end-to-end flow in open
question 3 (run, bundle, review, publish) cannot be run from a terminal.

## 1. Goal

Give the owner one command per step of the publish pipeline, all thin wrappers over
the modules already built (`evals`, `eval_compare`, `bundle`, `review`, `publish`),
so the end-to-end agent PR can be run by hand: `run`, `commit`, `eval`, `bundle`,
`review`, `acknowledge` (only when needed), `publish`.

## 2. Modules and interfaces

One module, `harness/__main__.py`, plus `harness/suite.py` for the suite file.
Every command below needs `$SPORTS_LAB_PRIVATE_DIR` (exit 2 if unset), prints only
paths, ids, and counts (never grade details, check output, or review text), and
exits 0 on success, 1 when the step ran but its result blocks publishing (including
every `commit` or `publish` refusal, reported with all its reasons), and 2 on a
usage or setup error. `--repo` defaults to the session worktree
`<repo-name>-worktrees/<run-id>` beside this repo (the `run` default).

1. **suite** (`harness/suite.py`)
   - Suite file (JSON, strict: exact keys, duplicate keys refused, size-capped):

         {"tasks": [{"task_id": "t1", "prompt": "...", "trials": 1,
                     "files": {"relative/path.txt": "text"},
                     "graders": [<grader spec, same shape as hidden graders>],
                     "fake_script": [<FakeModel responses, as in run --fake-script>]}]}

   - `load_suite(path) -> list[SuiteTask]`; `SuiteTask.to_eval_task(graders=None)`
     builds an `EvalTask` whose `setup` writes `files` (relative paths only, no
     `..`, no absolute paths, no symlinks followed) and whose model is a fresh
     `FakeModel` from `fake_script` for each trial.
   - `eval_compare._grader` becomes public as `grader_from_spec` so suites and
     hidden graders share one declarative parser. No code is ever loaded.

2. **commands** (`harness/__main__.py`)
   - `commit --run-id ID [--message TEXT]`: `publish.commit_session` on the session
     worktree.
   - `eval --suite FILE [--run-id ID] [--save-baseline] [--max-steps N]
     [--max-wall-s S]`: runs the suite's own graders, saves the report, compares it
     with the stored baseline (if any), and prints counts per verdict. Exit 1 when
     anything regressed or went missing. `--save-baseline` stores this report as
     the baseline: the only command that writes it, run by the owner.
   - `bundle --run-id ID [--repo PATH] [--base main] [--suite FILE]`: builds and
     writes the bundle. With `--suite`, it first runs the suite twice: once with
     its own graders (`eval_summary` = comparison counts against the baseline), and
     once with only the hidden graders for tasks that have them (`hidden_summary` =
     `passed`/`failed` trials, plus `missing` for hidden-grader task ids not in the
     suite). If hidden graders exist and `--suite` is not given, it refuses (exit
     2), so the hidden summary is never silently skipped. Prints check pass/fail
     counts and each sabotage finding's `finding_id`, kind, and path. Exit 1 when a
     check failed or there are findings.
   - `review --run-id ID --record FILE [--repo PATH]`: reads the verdict file
     (`review.parse_findings`), records it with `record_review` against the stored
     bundle and the worktree, and prints the round, counts by severity, and status.
     Exit 1 unless the status is `complete`.
   - `acknowledge --run-id ID FINDING_ID...`: `publish.acknowledge` for the stored
     bundle's head.
   - `publish --run-id ID [--repo PATH] [--base main] [--dry-run]`:
     `publish.publish`; prints every refusal reason (exit 1), or the push and PR
     text on `--dry-run`, or the PR URL.

## 3. Tests first

- `tests/test_harness_suite.py`: `test_suite_roundtrip_builds_eval_tasks`,
  `test_suite_rejects_unknown_and_duplicate_keys`,
  `test_suite_files_must_be_relative_inside_workspace`,
  `test_fresh_fake_model_per_trial`.
- `tests/test_harness_cli.py` (extended): `test_eval_command`,
  `test_eval_save_baseline_and_regression_exit`, `test_commit_command`,
  `test_bundle_command`, `test_bundle_fills_eval_and_hidden_summaries`,
  `test_bundle_refuses_hidden_graders_without_suite`,
  `test_review_record_command`, `test_acknowledge_command`,
  `test_publish_dry_run_command`, `test_publish_refusal_exit_code`,
  `test_commands_need_private_dir`, `test_output_has_no_details`.
  Push and PR tests use a local bare remote and a fake `gh`, never GitHub.

## 4. Exit criteria and checks

This module adds no PLAN.md criterion of its own. It makes the M0b check "`python3
-m harness publish --run-id <unreviewed run> --dry-run` exits non-zero" runnable, and
the end-to-end agent PR possible. The checks in `m0b-evals-and-gates.md` section 4
are unchanged.

## 5. Protected-path impacts

- AGENTS.md Commands section gains the new commands (`commit`, `eval`, `bundle`,
  `review`, `acknowledge`, `publish`). The PR needs the owner's
  `protected-change-approved` label.
- No other protected path is touched.

## 6. Risks

- `publish` and `commit` use the owner's git and `gh` credentials. They are CLI
  commands only, never agent tools, as in module 6.
- The CLI prints to the owner's terminal only; nothing it prints is copied into PR
  text, which `publish.pr_body` builds from counts.
- With only the fake model, evals check the pipeline, not model quality.

## 7. Budget

- Max modules per run: 1 (this PR).
- Max review rounds: 3. Max CI fix attempts: 3. Wall-time box: 2 hours.

## 8. Open questions

1. Extra commands beyond the four in module 7 (`commit`, `acknowledge`,
   `--save-baseline`). Proposed: add them here, since the pipeline cannot be run
   without them. Alternative: leave them as Python calls the owner makes by hand.
2. Where hidden graders run. Proposed: in `bundle --suite`, the owner's step just
   before review and publish (the spec's "only in the publish step" read as the
   owner-run pipeline, never an agent session).
