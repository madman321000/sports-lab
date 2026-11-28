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

TODO: fill in as they are created (install, run tests, lint, run harness, run evals). Do not assume a command exists until it is listed here.

## Hard rules

1. Never work on `main`. Use your assigned branch (`agent/<run-id>`) and worktree. Never merge, and never push unless the harness publish step does it.
2. Never commit private material: data, trained models, ledger, traces, model cards, training logs, methods notes, `.env`, keys, or anything from `$SPORTS_LAB_PRIVATE_DIR`. If a task seems to require it, stop and ask.
3. Never use `--no-verify`, edit git hooks, change `.gitignore`, or modify anything under `.github/`.
4. Protected paths are read-only to you: eval code and fixtures, the evaluation module, the holdout, hook and guard configuration, CI config. If a task needs a change there, stop and tell the human why.
5. Never read the holdout season. Never print or log the contents of `.env` or credentials.
6. Never weaken verification: do not delete tests, add skip or xfail markers, loosen assertions, or change thresholds to make something pass.
7. PR descriptions, commit messages, READMEs, and comments contain structure and pass/fail counts only. No model metrics, feature importances, weights, or findings about what works.
8. Do not use the network unless the task explicitly allows it. Respect step, token, cost, and time budgets, and stop when one is hit.

## Working style

- Write tests first. Keep commits small and atomic with clear messages, so each can be reviewed.
- Update README.md and the package README whenever structure changes.
- Follow existing conventions. Prefer simple code over clever code.
- Do not claim work is done on your own judgment. Run the tests and evals and report their actual output. The harness decides pass or fail.
- When uncertain about scope, permissions, or a protected path, ask instead of guessing.

## Merging

Every PR needs passing checks (`tests`, `guards`) and an `/approve <short-sha>` comment from the owner. A new push invalidates approval. You cannot approve your own work.
