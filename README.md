# Sports Lab

A personal sports prediction platform: weekly fantasy projections, game predictions, and over/unders, with an authenticated web frontend, Sleeper league integration, and an agentic research harness that runs and evaluates modeling experiments.

This README describes **structure only**. It never contains model metrics, feature importances, or findings. Those stay in the private directory.

## This repository is public

Everything committed, every commit message, and every PR, issue, and comment is public and permanent. **Never commit or post:**

- anything from `$SPORTS_LAB_PRIVATE_DIR`: data, trained models, the ledger, traces, model cards, training logs, methods notes, analysis notes
- model metrics, feature importances, weights, findings, or strategy notes
- `.env` files, API keys, tokens, passwords, or other credentials
- database files or model and data dumps (`.pkl`, `.joblib`, `.pt`, `.onnx`, `.parquet`, `.duckdb`, `.db`, `.sqlite`)
- files over 1 MB

- `PLAN.md`: the full project plan, milestones, and exit criteria.
- `AGENTS.md`: rules for any agent working in this repo.

## Architecture overview

- **Predictions** come from classical ML (Polars, DuckDB, LightGBM, scikit-learn).
- **The research harness** is an LLM agent loop that plans experiments, writes code on branches, and writes commentary. Every result is verified by the harness, and the owner approves every merge.
- **The backend** is FastAPI with its own auth, a projections API, and the Sleeper integration. App state lives in Postgres.
- **The frontend** is Next.js with TypeScript, served behind a proxy so the browser talks to one origin.
- **Local dev** runs on Docker Compose.

## Repo layout

| Path | Purpose |
|---|---|
| `harness/` | Agent loop, tools, policy, budgets, tracing, ledger, eval framework. Built so far: `llm.py` (model interface and scripted fake model), `tools.py` (tool registry and built-in workspace tools), `policy.py` (path and command allowlists, approval modes), `budget.py` (step, token, cost, and wall-time limits), `trace.py` (redacted JSONL traces), `ledger.py` (SQLite run ledger), `loop.py` (agent session loop), `context.py` (session system prompt), `workspace.py` (private directory layout, run ids, session worktrees), `__main__.py` (`smoke` and `run` commands, and the owner's publish pipeline commands: `commit`, `eval`, `bundle`, `review`, `acknowledge`, `publish`), `suite.py` (the eval suite file), `evals.py` (eval tasks, deterministic graders, trials, reports), `eval_compare.py` (baseline comparison, the stored baseline, hidden graders), `sabotage.py` (reward-hacking checks on a diff), `test_runs.py` and `_test_recorder.py` (the runtime sabotage check: the suite run at base and head), `bundle.py` (the local review bundle), `review.py` (review records bound to a head, and their status), `publish.py` (the sanitized publish step: session commits, owner acknowledgements, counts-only PR text, push and PR) |
| `backend/` | FastAPI: auth, projections, Sleeper |
| `frontend/` | Next.js app |
| `research/` | NFL data code and fixed eval code (protected) and `experiments/` (agent-editable). Built so far: `private.py` (the private directory layout and run ids), `nfl/sources.py` (the nflverse dataset registry and fetcher), `nfl/validate.py` (strict CSV loading and validation, dropping blank-id and exact-duplicate rows), `eval/walkforward.py` (walk-forward splits, the History view, the locked holdout, the error table; protected), `eval/baselines.py` (the season-to-date and last-N mean baselines; protected), `__main__.py` (`python3 -m research ingest`, `validate`, and `baselines`) |
| `scripts/` | Repo tooling: `guard.py` (artifact and secret guard), `check_readme.py` (README drift check), `check_protected.py` (protected-paths check) |
| `tests/` | Tests, plus tiny synthetic fixtures that are safe to commit |
| `docs/` | `docs/specs/`: one spec per milestone, written by `/next` and approved by the owner before work starts |
| `.claude/` | Claude Code project config: the `/next` skill and the `pr-reviewer` subagent |
| `CLAUDE.md` | Claude Code entry point; imports `AGENTS.md` |
| `.githooks/` | `pre-commit` and `pre-push` hooks that call the guard |
| `.github/workflows/` | CI (`ci.yml`: `tests`, `guards`) and the owner approval gate (`approval.yml`: `approval`) |

## How to run

Most components are not built yet. Placeholders are marked TODO.

```sh
# One-time, per clone: enable the repo's git hooks
git config core.hooksPath .githooks

# Guard and README tests (standard library only)
python3 -m unittest discover -s tests -v

# README drift check
python3 scripts/check_readme.py

# Protected-paths check (changed paths on stdin, PR labels as JSON)
git diff --name-only --no-renames main...HEAD | LABELS_JSON='[]' python3 scripts/check_protected.py

# Run the guard manually
python3 scripts/guard.py --staged          # what you are about to commit
python3 scripts/guard.py --range A..B      # every file in every commit of a range
```

- Continue the project: run `/next` in Claude Code. See "Agent workflow and review gate" below.
- Install dependencies: TODO
- Run the backend: TODO
- Run the frontend: TODO
- Harness smoke test: `python3 -m harness smoke` (toy project with a failing test; the session runs the tests and summarizes them, exit 0 when the failure is reported).
- Harness session with the scripted fake model: `python3 -m harness run --task TEXT --fake-script FILE` (needs `SPORTS_LAB_PRIVATE_DIR`; runs in a new worktree on `agent/<run-id>`; `--help` lists budget options). No real model client yet.
- Run evals: TODO

## Safeguards

- A default-deny `.gitignore` covers data, models, artifacts, runs, traces, database files, `.env*`, model cards, training logs, methods notes, `notes/`, and build output.
- **pre-commit** runs `scripts/guard.py --staged`. It blocks paths, extensions, and filenames on the deny list, and files over 1 MB (set `SPORTS_LAB_GUARD_MAX_BYTES` to change the limit). It then scans for secrets with gitleaks if installed, or a basic regex scan otherwise.
- **pre-push** re-runs the guard over the full content of every outgoing commit.
- **CI** (`.github/workflows/ci.yml`) runs `tests` and `guards` on every PR and push to `main`: the guard over every new commit with a pinned, checksum-verified gitleaks, a full-tree blocked-pattern check, the README drift check, and a protected-paths check. A PR touching protected paths (`.github/`, `.githooks/`, `.claude/`, guard and check scripts, `.gitignore`, `AGENTS.md`, `CLAUDE.md`, the evaluation module `research/eval/` with its fixtures and tests, and the M0b gate modules in `harness/`; the full list is `PROTECTED` in `scripts/check_protected.py`) needs the owner-only label `protected-change-approved`.
- If something sensitive is ever committed, deleting the file does not remove it from history. See PLAN.md, "Safeguards".

## Agent workflow and review gate

1. The agent works only on its own branch, never on `main`: `agent/<run-id>` for harness runs, `claude/<milestone>-<module>` for Claude Code `/next` runs.
2. The harness runs tests, evals, and guards. A publish step run in the owner's terminal pushes the branch (through the pre-push hook) and opens a PR. That is the harness publish step for harness runs, or `/next` in the owner's Claude Code session.
3. Before the owner is asked to approve, a separate reviewer agent (`pr-reviewer`) reviews the PR independently. Findings are fixed and the checks re-run.
4. PR text contains a diff summary, review rounds, and pass/fail counts only.
5. A merge needs the passing `tests` and `guards` checks plus an `/approve <short-sha>` comment from the owner on the current head. Any new push invalidates the approval.

The `approval` status is posted by `.github/workflows/approval.yml` when the owner comments `/approve <short-sha>`. That workflow runs from `main`, never checks out PR code, and also refuses to approve protected-path changes without the label. Branch protection on `main` requires a PR, the `tests`, `guards`, and `approval` checks, an up-to-date branch, and resolved conversations, with no admin bypass, force pushes, or deletions.

## Private directory

Private material lives outside the repo, at the path in the environment variable `SPORTS_LAB_PRIVATE_DIR` (for example `~/sports-lab-private/`):

    data/                     raw and derived data
    models/<model_id>/        artifacts and model cards
    traces/                   run traces
    ledger.db                 run ledger
    evals/<run-id>.json       eval reports
    evals/baseline.json       the eval baseline (updated only by the owner)
    evals/baselines/<run-id>.csv  baseline error tables by position and stat (M1)
    graders/<task-id>.json    hidden grader specs (never readable by agents)
    reviews/<run-id>/         local review bundles (check output, diff, findings)
    reviews/<run-id>/review-<n>.json  review records, one per round
    reviews/<run-id>/acknowledged.json  sabotage findings the owner acknowledged for a head
    notes/
      TRAINING_LOG.md
      METHODS.md
      analysis/<run-id>.md

Never copy anything from this directory into the repo. Back it up separately, encrypted.

## Milestone status

| Milestone | Status |
|---|---|
| M0a. Harness shell and repo setup | Done: harness shell modules built and exit criteria verified (`docs/specs/m0a-harness-shell.md`) |
| M0b. Evals and verification gates | Done: modules built, exit criteria verified, tagged `v0.1.0` (`docs/specs/m0b-evals-and-gates.md`) |
| M1. NFL data and evaluation | In progress: spec approved (`docs/specs/m1-nfl-data-and-eval.md`); modules built: `sources`, `validate`, `eval-core`, `baselines`, `cli`, `protect`, `real-data` |
| M2. First model and projections API | Spec approved (`docs/specs/m2-first-model.md`, 2026-12-24); no modules built |
| M3. Auth and frontend | Not started |
| M4. Sleeper | Not started |
| M5. Research agent | Not started |
| M6. Games, then props | Not started |
| M7. NBA | Not started |
| RH. Remove the in-repo harness | In progress: spec approved (`docs/specs/rh-remove-in-repo-harness.md`); modules built: `private` |
| M8. Deploy | Not started |
