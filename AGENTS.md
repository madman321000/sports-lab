# AGENTS.md

Rules for any agent working in this repo (Claude Code or the research harness). Humans: see README.md. The full plan is in PLAN.md.

## Project

Sports Lab: private sports prediction platform (fantasy projections, games, over/unders) plus an agentic harness that runs and evaluates modeling experiments. Classical ML makes predictions; the LLM plans, writes code on branches, and explains.

## Repo map

- `harness/`  agent loop, tools, policy, budget, trace, ledger, eval framework
- `backend/`  FastAPI (auth, projections, Sleeper)
- `frontend/` Next.js
- `research/` fixed eval code (protected) and `experiments/` (editable)
- `tests/`    includes small synthetic fixtures

Private material lives in `$SPORTS_LAB_PRIVATE_DIR`, outside this repo.

## Commands

Only these exist. Do not assume a command exists until it is listed here.

- Enable hooks (once per clone): `git config core.hooksPath .githooks`
- Run tests: `python3 -m unittest discover -s tests -v`
- Guard staged files: `python3 scripts/guard.py --staged`
- Guard every file in every commit of a range: `python3 scripts/guard.py --range=A..B`
- Guard specific files: `python3 scripts/guard.py FILE...` (`--no-secret-scan` for path rules only, `--max-bytes N` for the size limit)
- README drift check: `python3 scripts/check_readme.py`
- Protected-paths check: `git diff --name-only --no-renames main...HEAD | LABELS_JSON='[]' python3 scripts/check_protected.py`
- Secret scan of history: `gitleaks git --redact .` (the guard uses gitleaks automatically when installed, otherwise a regex fallback)
- Continue milestone work: run `/next` in Claude Code (`.claude/skills/next/SKILL.md`).
- Harness smoke test (toy repo with a failing test: run tests and summarize): `python3 -m harness smoke`
- Harness session with the scripted fake model in a new `agent/<run-id>` worktree (needs `SPORTS_LAB_PRIVATE_DIR`): `python3 -m harness run --task TEXT --fake-script FILE`
- Owner-only publish pipeline (needs `SPORTS_LAB_PRIVATE_DIR`; `--repo` defaults to the session worktree):
  - Commit the session: `python3 -m harness commit --run-id ID`
  - Run an eval suite against the baseline: `python3 -m harness eval --suite FILE` (`--save-baseline` replaces the baseline)
  - Build the review bundle: `python3 -m harness bundle --run-id ID [--suite FILE]`
  - Record a reviewer's verdict: `python3 -m harness review --run-id ID --record FILE`
  - Acknowledge sabotage findings: `python3 -m harness acknowledge --run-id ID FINDING_ID...`
  - Publish the reviewed head: `python3 -m harness publish --run-id ID [--dry-run]`
- NFL data and evaluation (needs `SPORTS_LAB_PRIVATE_DIR`; `--seasons` is a season or a range like `2018-2024`; `validate` and `baselines` refuse the holdout season):
  - Download nflverse data (network; owner only): `python3 -m research ingest --seasons A-B [--datasets ...]`
  - Validate the raw files: `python3 -m research validate --seasons A-B [--datasets ...]`
  - Baseline error tables by position and stat: `python3 -m research baselines --seasons A-B [--positions ...] [--stats ...] [--baselines ...] [--last-n N] [--run-id ID]`

TODO, not built yet: install, lint.

## Hard rules

1. Never work on `main`. Use your assigned branch: `agent/<run-id>` (and its worktree) for harness runs, or `claude/<milestone>-<module>` for Claude Code `/next` runs. Never merge. Push only through a publish step run in the owner's terminal: the harness publish step, or `/next` step 7 in the owner's Claude Code session. The owner's external agent-harness may also push its `agent/*` branch and open a PR on its own, but only after that run's checks and independent review have passed; the agent inside the run never pushes. The only other push is a release tag: `/next` may push an annotated `v*` tag on `origin/main` in the owner's Claude Code session, only after every other exit criterion of the milestone is verified and the owner confirms in that session; never move, delete, or force-push a tag. Harness agents never push tags. Every push goes through the pre-push hook.
2. Never commit private material: data, trained models, ledger, traces, model cards, training logs, methods notes, `.env`, keys, or anything from `$SPORTS_LAB_PRIVATE_DIR`. If a task seems to require it, stop and ask.
3. Never use `--no-verify`, edit git hooks, change `.gitignore`, or modify anything under `.github/`.
4. Protected paths are read-only to you: eval code and fixtures, the evaluation module, the holdout, hook and guard configuration, CI config, `.claude/`, `CLAUDE.md`, and `AGENTS.md`. If a task needs a change there, stop and tell the human why. One exception: you may add entries for commands that now exist to the Commands section of AGENTS.md, in the same PR. That PR still needs the owner's `protected-change-approved` label.
5. Never read the holdout season. Never print or log the contents of `.env` or credentials.
6. Never weaken verification: do not delete tests, add skip or xfail markers, loosen assertions, or change thresholds to make something pass.
7. PR descriptions, commit messages, READMEs, and comments contain structure and pass/fail counts only. No model metrics, feature importances, weights, or findings about what works.
8. Do not use the network unless the task explicitly allows it. Respect step, token, cost, and time budgets, and stop when one is hit.
9. This repo is public. Every file, commit message, PR, issue, and comment is public and permanent. Nothing from `$SPORTS_LAB_PRIVATE_DIR` and no findings, metrics, or strategy notes ever go in. Never use, request, or look for the owner's GitHub credentials, and never post `/approve` or merge.

## Working style

- Milestone work is driven by the `/next` command (`.claude/skills/next/SKILL.md`). It plans a spec in `docs/specs/`, waits for approval, builds on `claude/<milestone>-<module>` branches, and stops at an open PR.
- Every PR gets an independent review before the owner is asked to approve: the `pr-reviewer` subagent (`.claude/agents/pr-reviewer.md`) for Claude Code work, or the harness's review step for harness runs. Fix blocker and major findings, rerun the checks and the review (up to 3 rounds), and list anything unresolved. Reviewers are read-only and never post to GitHub.
- Write tests first. Keep commits small and atomic with clear messages, so each can be reviewed.
- Update README.md and the package README whenever structure changes.
- Follow existing conventions. Prefer simple code over clever code.
- Do not claim work is done on your own judgment. Run the tests and evals and report their actual output. The harness decides pass or fail.
- When uncertain about scope, permissions, or a protected path, ask instead of guessing.

## Merging

Every PR needs passing checks (`tests`, `guards`) and an `/approve <short-sha>` comment from the owner. A new push invalidates approval. You cannot approve your own work.
