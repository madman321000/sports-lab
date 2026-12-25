# RH: Remove the in-repo harness

Status: approved (2026-12-24)

## 1. Goal

Agent work on this repo now runs only through the owner's external agent harness,
which opens `agent/*` PRs after its own checks and independent review (AGENTS.md rule
1). The in-repo `harness/` package (built in M0a and M0b) is no longer run. Remove it,
its tests, and every rule, command, and protected-path entry that exists only for it,
without changing the behaviour of `research/`. The work ends when no tracked file
imports `harness`, `harness/` is gone, every check passes, and the M1 real-data
commands reproduce the same baseline tables as before.

The removed code stays reachable in history (for example at tag `v0.1.0`).

## 2. Modules and interfaces (build order, one PR each)

1. **`private`** (branch `claude/rh-private`). Move the helpers that `research/`
   takes from `harness/` into a new `research/private.py`:
   - `ensure_outside_git_repo(path) -> Path`: same behaviour as
     `harness.trace.ensure_outside_git_repo` (refuses a symlink, a path inside this
     repository, and a path inside any git working tree).
   - `ensure_private_layout(root) -> Path`: same behaviour as
     `harness.workspace.ensure_private_layout`, creating `data`, `models`, `notes`,
     `notes/analysis`, and `evals` (0700, symlinks and non-directories refused). The
     harness-only folders `traces`, `graders`, and `reviews` are no longer created;
     existing ones are left alone.
   - `RUN_ID_RE` and `new_run_id() -> str`: same pattern and format as in
     `harness.workspace`, except that the pattern ends with `\Z` instead of `$`, so a
     run id with a trailing newline is refused (`$` also matches before one).
   - `research/__main__.py`, `research/nfl/sources.py`, and the protected
     `research/eval/walkforward.py` import from `research.private` instead of
     `harness.*`. No other change to `walkforward.py`.
   - `harness/` itself is untouched in this module, so it keeps working until module 2.
2. **`delete`** (branch `claude/rh-delete`).
   - Delete `harness/` (including `harness/README.md`), `tests/test_harness_*.py`,
     and `tests/test_m0b_acceptance.py`.
   - In `tests/test_check_protected.py`, delete `test_m0b_gate_modules_protected`
     and `test_harness_policy_refuses_writes_to_new_entries`, which test only the
     removed code.
   - Remove the eight `harness/*.py` entries (and their comment) from `PROTECTED` in
     `scripts/check_protected.py`. The owner removes the same eight entries from
     `.github/workflows/approval.yml` in a commit on this branch, so
     `test_protected_list_matches_ci` keeps passing.
   - Update the `README.md` repo map and structure text in the same PR, so
     `scripts/check_readme.py` passes.
3. **`docs`** (branch `claude/rh-docs`).
   - `AGENTS.md`: the project line and repo map lose `harness/`; the Commands section
     loses the `python3 -m harness ...` entries; rule 1 and the Working style section
     refer to the external harness instead of the harness publish and review steps.
   - `.claude/skills/next/SKILL.md` and `.claude/agents/pr-reviewer.md`: drop the
     list of harness gate modules and any harness-only steps.
   - `PLAN.md`: the repo map loses `harness/`; M0a and M0b are marked as superseded
     by the external harness; M5 (research agent) is marked as to be re-planned
     around the external harness, with no design in this spec.
   - `README.md` (remaining harness text, the milestone table with an RH row),
     `research/README.md` (publish-step wording), and `docs/specs/README.md` (the
     example spec name).

## 3. Tests first

- Module 1, new `tests/test_research_private.py`, ported from the harness tests for
  the same helpers: `test_private_layout_created`,
  `test_private_layout_refuses_symlinks_and_files`,
  `test_private_root_inside_repo_refused`, `test_private_root_inside_git_tree_refused`,
  `test_private_root_symlink_refused`, `test_new_run_id_unique_and_valid`,
  `test_harness_only_folders_not_created`, and `test_research_does_not_import_harness`
  (no module under `research/` imports `harness`; it fails before the imports move).
- Module 2: `test_no_tracked_file_imports_harness` (no tracked Python file imports
  `harness`) and `test_in_repo_harness_removed` (git tracks nothing under `harness/`). Both fail
  before the deletion.
- Module 3: the existing `tests/test_workflows.py`, `tests/test_check_protected.py`,
  and `scripts/check_readme.py` checks pass; no new test, because the module changes
  only prose.

Deleting harness tests together with the code they test does not weaken
verification of any code that remains (AGENTS.md rule 6). Every test of remaining
code stays.

## 4. Exit criteria and checks

| Criterion | Check |
|---|---|
| No tracked file imports `harness`, and `harness/` is gone | `test_no_tracked_file_imports_harness` and `test_in_repo_harness_removed` pass in CI |
| All checks pass | `python3 -m unittest discover -s tests -v`, `python3 scripts/guard.py --range=origin/main..HEAD`, and `python3 scripts/check_readme.py` pass; CI `tests` and `guards` pass on each PR |
| The protected lists match | `tests.test_workflows.test_protected_list_matches_ci` passes |
| The evaluator is still protected | `printf 'research/eval/walkforward.py\n' \| LABELS_JSON='[]' python3 scripts/check_protected.py` exits 1 |
| `research/` behaviour is unchanged on real data | After module 1 merges, the owner runs `validate --seasons 2018-2024` (exit 0) and `baselines --seasons 2018-2024` with a new run id, and `cmp` shows its tables identical to the M1 run's |
| No rule or command names the in-repo harness | `grep -rn "python3 -m harness" AGENTS.md README.md PLAN.md .claude` prints nothing |

## 5. Protected-path impacts

- Module 1: `research/eval/walkforward.py` (one import line).
- Module 2: deletes the eight protected `harness/*.py` gate modules; edits
  `scripts/check_protected.py`; the owner edits `.github/workflows/approval.yml`.
- Module 3: `AGENTS.md`, `.claude/skills/next/SKILL.md`, `.claude/agents/pr-reviewer.md`.

Every PR needs the owner's `protected-change-approved` label. Agents of the external
harness cannot make these changes, so all three modules are built in the owner's
Claude Code session.

## 6. Risks

- **Private-directory safety.** `ensure_outside_git_repo` keeps private data out of
  any repository. The moved copy must refuse exactly what the old one refused; the
  ported tests cover symlinks, this repository, and other git working trees.
- **Protected evaluator.** Module 1 changes one import in `walkforward.py`. The diff
  must show nothing else in that file.
- **Order.** Module 2 cannot land before module 1, or `research/` breaks. Module 2's
  PR is not ready until the owner's `approval.yml` commit is on its branch.
- **External harness config.** After module 2 merges, the sports-lab `protected`
  list in the owner's external harness config still names the eight removed paths.
  It is harmless but stale; the owner removes those entries in their local config.
- **M5.** The research-agent milestone assumed the in-repo harness. This spec only
  marks it for re-planning.

## 7. Budget

One module per run, at most 3 review rounds and 3 CI fix attempts per PR, and a
2-hour wall-time box per run.

## 8. Open questions

None. The owner approved this spec on 2026-12-24, with all three modules built in
the owner's Claude Code session. The spec itself decides that the private layout
drops the harness-only folders (module 1); the owner can reverse that in module 1's
review.

## Owner actions needed

- Add the `protected-change-approved` label to each of the three PRs.
- Commit the `.github/workflows/approval.yml` edit on the module 2 branch.
- After module 1 merges, rerun `validate` and `baselines` on real data and compare
  the tables.
- After module 2 merges, remove the eight `harness/*` entries from the sports-lab
  `protected` list in the external harness config.
