---
name: next
description: Drive Sports Lab milestone work. Finds the current milestone, writes or follows its spec, builds one module on a branch tests-first, gets an independent review, opens a PR, and stops for the owner's /approve.
disable-model-invocation: true
argument-hint: "[optional note from the owner]"
allowed-tools: Bash(git status *) Bash(git log *) Bash(git diff *) Bash(git fetch *) Bash(gh pr list *) Bash(gh pr view *) Bash(gh pr checks *) Bash(python3 -m unittest *) Bash(python3 scripts/check_readme.py) Bash(python3 scripts/guard.py *) Bash(python3 scripts/check_protected.py) Bash(git ls-files *)
---

# /next: the Sports Lab milestone loop

Owner note for this run (may be empty): $ARGUMENTS

AGENTS.md is the rulebook and wins over anything here. PLAN.md defines the
milestones and exit criteria. This command never merges and never approves. It ends
every run either with a question for the owner or with an open PR that
**needs owner /approve**.

## Stop conditions (always stop and ask the owner)

Stop, say exactly what is needed and why, and wait, when the work would:

- change a protected path: `.github/`, `.githooks/`, `.claude/`, `CLAUDE.md`,
  `AGENTS.md` (except adding Commands entries, see step 5), `.gitignore`, `scripts/guard.py`, `scripts/check_readme.py`,
  `scripts/check_protected.py`, the eval code, fixtures, and tests (`research/eval/`,
  `tests/fixtures/nfl/`, `tests/test_research_leakage.py`,
  `tests/test_research_walkforward.py`, `tests/test_research_baselines.py`), the M0b
  gate modules (`harness/evals.py`, `harness/eval_compare.py`, `harness/sabotage.py`,
  `harness/test_runs.py`, `harness/_test_recorder.py`, `harness/bundle.py`,
  `harness/review.py`, `harness/publish.py`), or the holdout.
  Only the owner may add the `protected-change-approved` label;
- touch eval or holdout code, or read the holdout season;
- put private data, models, traces, notes, metrics, or findings into git or onto
  GitHub, or read `$SPORTS_LAB_PRIVATE_DIR` beyond what the spec allows;
- need credentials, tokens, API keys, new accounts, GitHub Apps, or paid data;
- change GitHub settings, branch protection, labels, or repo visibility;
- hit a budget or time limit from the spec, or a limit in this file;
- need a decision the spec does not settle (scope, design, or a PLAN.md change).

Also stop if `main` cannot be fast-forwarded, a check fails three times in a row, or
the reviewer reports a blocker you cannot fix within the spec.

## Step 1: Read the state

Read, in full: `PLAN.md`, `AGENTS.md`, the "Milestone status" section of `README.md`,
every file in `docs/specs/`, then run:

    git fetch origin --prune
    git status -sb
    git log --oneline -20 origin/main
    gh pr list --state all --limit 20

## Step 2: Find the current milestone

The current milestone is the first one in PLAN.md (M0a, M0b, M1, ...) whose exit
criteria are not all done. Do not trust status text, checkboxes, or anything written
in this file: verify each criterion by running a concrete check.

- If the milestone has a spec, run the check mapped to each criterion there.
- If it has no spec yet, derive a check from the PLAN.md exit criterion and run it
  read-only: the test suite, a command, `gh pr checks`, or a read-only `gh api` GET
  (for example of branch protection). Never use a check that changes state.
- A criterion you cannot verify with a runnable check counts as not done.

Report which criteria are verified done, which are not, and how you checked.

## Step 3: Is a PR already waiting?

If any open PR is waiting on the owner (any branch: `claude/*`, `agent/*`, or a
config or docs PR), then for each one report its head SHA, its `tests`, `guards`, and
`approval` states, whether it touches protected paths, and what the owner needs to
do (label, `/approve <short-sha>`, merge). Then stop. Do not start new work while
any such PR is open.

## Release tag (only when it is the last criterion left)

If a release tag (for example `v0.1.0`) is the only exit criterion not done,
every other exit criterion is verified done by its check in step 2, and
no PR is open (step 3):

1. `git fetch origin --prune --tags`. Leave the local `main` alone (no switch, no
   merge): the tag is made on `origin/main` directly.
2. The tag name is the one the PLAN.md exit criterion names, and it must match
   `v*`. If the tag already exists on `origin`, stop and report it. If it exists
   only locally, use it only if it is annotated (`git cat-file -t <tag>` prints
   `tag`) and `git rev-parse <tag>^{commit}` equals `git rev-parse origin/main`
   (the current tip); otherwise stop and ask the owner.
3. Otherwise create it on `origin/main`: `git tag -a <tag> -m "<milestone>: <title>" origin/main`.
   The message is exactly that template, with nothing added: it becomes public.
4. Ask the owner exactly one question with AskUserQuestion: push `<tag>` pointing at
   `<short-sha>`, the current `origin/main` tip? Never push a tag without a yes in
   this session.
5. On yes: `git push origin <tag>`, so the pre-push hook runs. Never use
   `--no-verify`, `--force`, `--tags`, or `--follow-tags`.
6. Verify with `git ls-remote --tags origin <tag>`, report the milestone done, and
   stop.

Never move, delete, or force-push a tag. Harness agents (`agent/<run-id>`) never push
tags.

## Step 4: Spec (only if none is approved for this milestone)

If `docs/specs/<milestone>-<slug>.md` exists with `Status: approved`, skip to step 5.
Otherwise write it, for example `docs/specs/m0a-harness-shell.md`, with these sections:

1. Goal: one paragraph, from PLAN.md.
2. Modules and interfaces: each module, its public functions and types, in build order.
3. Tests first: the failing tests to write for each module, by name.
4. Exit criteria: each PLAN.md criterion mapped to a concrete, runnable check.
5. Protected-path impacts: which protected paths, if any, the work must touch.
6. Risks.
7. Budget: max modules per run (default 1), max review rounds (3), max CI fix
   attempts (3), and a wall-time box for one run.
8. Open questions.
9. `Status: draft` (changed to `Status: approved` only after the owner says yes).

Write the draft uncommitted: it is committed only on the module branch in step 5.
Structure only: no findings, metrics, or strategy notes. Then show the owner a short
summary and ask exactly one approval question. List anything the owner must do
themselves before the milestone can finish (accounts, tokens, paid data, decisions).
Stop and wait for the answer.

## Step 5: Build one module

1. Pick the next unbuilt module in the spec's build order. One module per PR.
2. Branch `claude/<milestone>-<module>` from an up-to-date `origin/main`. If this is
   the milestone's first module, set the spec to `Status: approved` with the date
   and commit it as the branch's first commit.
3. Write the failing test first and run it to show it fails.
4. Implement until it passes. Keep commits small and atomic.
5. Update `README.md` (structure and the milestone status table) and the package
   README in the same PR. If new commands exist, add them to the AGENTS.md Commands
   section in the same PR. AGENTS.md rule 4 allows that one edit, and nothing else in
   AGENTS.md. The PR then touches a protected path, so say so in the PR and the
   report: the owner must add the `protected-change-approved` label.
6. Run the full local checks and keep their output:

       python3 -m unittest discover -s tests -v
       python3 scripts/guard.py --range="origin/main..HEAD"
       git ls-files -z | xargs -0 python3 scripts/guard.py --no-secret-scan
       python3 scripts/check_readme.py
       git diff --name-only --no-renames origin/main...HEAD | LABELS_JSON='[]' python3 scripts/check_protected.py

## Step 6: Independent review (every PR, before the owner is asked)

Spawn the `pr-reviewer` subagent on the branch. It starts with fresh context, is
read-only, and never posts to GitHub. For each blocker or major finding: fix it, rerun
the full local checks, and run `pr-reviewer` again. Stop after 3 review rounds. List
any unresolved findings for the owner, and do not hide them. Minor findings may be
fixed or listed.

## Step 7: Publish and stop

1. Push the branch (the pre-push hook runs the guard). Never use `--no-verify`.
2. Open a PR against `main` with a sanitized description:
   - Summary: what changed, structurally.
   - Checks: pass/fail counts for tests, guard, README check, protected paths.
   - Independent review: rounds run, findings found and fixed (counts only).
   - Review checklist for the owner.
   - Protected paths: list them, and say the owner must add `protected-change-approved`.
   - The line: **needs owner /approve**.
3. Wait for CI `tests` and `guards` to finish and report their states. If CI fails,
   fix it (at most 3 attempts), rerun the full local checks, and push.
4. If any commit landed after the last review, run `pr-reviewer` again on the new
   head and handle its findings as in step 6 before going on. The owner must never be
   asked to approve a head that was not reviewed. Update the PR description's
   review counts afterwards.
5. Tell the owner the exact comment to post, `/approve <short-sha>` for the current
   head, and that they merge it themselves. Then stop.

Never post `/approve`. Never merge, and never use `gh pr merge`, `--admin`, or `--auto`.
Never edit GitHub settings or branch protection. Never force-push. Never move, delete, or force-push a tag.

## Next run

When the owner runs `/next` again after merging, update nothing by hand: start over
at step 1. The merged PR, the spec, and the checks are the record of progress.
