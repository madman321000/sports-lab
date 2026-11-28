---
name: next
description: Drive Sports Lab milestone work. Finds the current milestone, writes or follows its spec, builds one module on a branch tests-first, gets an independent review, opens a PR, and stops for the owner's /approve.
disable-model-invocation: true
argument-hint: "[optional note from the owner]"
allowed-tools: Bash(git status *) Bash(git log *) Bash(git diff *) Bash(git fetch *) Bash(gh pr list *) Bash(gh pr view *) Bash(gh pr checks *) Bash(python3 -m unittest *) Bash(python3 scripts/check_readme.py) Bash(python3 scripts/guard.py *)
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
  `AGENTS.md`, `.gitignore`, `scripts/guard.py`, `scripts/check_readme.py`,
  `scripts/check_protected.py`, or (from M1) eval code, eval fixtures, or the holdout.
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
criteria are not all done. Do not trust status text, checkboxes, or this file's
memory: verify each criterion by running the concrete check mapped to it in the
milestone's spec (tests, commands, API reads). A criterion with no runnable check is
not done. For M0a, the repo-setup parts are done and verified (protection, CI,
approval gate); the harness modules are not.

Report which criteria are verified done, which are not, and how you checked.

## Step 3: Is a PR already waiting?

If an open PR exists for the current milestone (branch `claude/<milestone>-*`):
report its head SHA, its `tests`, `guards`, and `approval` states, whether it touches
protected paths, and what the owner needs to do (label, `/approve <short-sha>`,
merge). Then stop. Do not start new work while a milestone PR is open.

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

Structure only: no findings, metrics, or strategy notes. Then show the owner a short
summary and ask exactly one approval question. List anything the owner must do
themselves before the milestone can finish (accounts, tokens, paid data, decisions).
Stop and wait for the answer.

## Step 5: Build one module

After the spec is approved (set `Status: approved` with the date and commit the spec
as the first commit of the first module's PR):

1. Branch `claude/<milestone>-<module>` from an up-to-date `origin/main`.
2. Pick the next unbuilt module in the spec's build order. One module per PR.
3. Write the failing test first and run it to show it fails.
4. Implement until it passes. Keep commits small and atomic.
5. Update `README.md` (structure and the milestone status table), the package README,
   and the AGENTS.md Commands section in the same PR. AGENTS.md is protected, so if
   it must change, say so in the PR and the report, because the owner must add the
   label.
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
3. Wait for CI `tests` and `guards` to finish and report their states.
4. Tell the owner the exact comment to post, `/approve <short-sha>` for the current
   head, and that they merge it themselves. Then stop.

Never post `/approve`. Never merge, and never use `gh pr merge`, `--admin`, or `--auto`.
Never edit GitHub settings or branch protection. Never force-push.

## Next run

When the owner runs `/next` again after merging, update nothing by hand: start over
at step 1. The merged PR, the spec, and the checks are the record of progress.
