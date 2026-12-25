# Sports Lab — Project Plan

Working name. Status: v1, ready to start M0a.

A personal sports prediction platform (fantasy projections, game predictions, over/unders) with an authenticated frontend, Sleeper league integration, and agent-driven research: the owner's external agent harness, which lives outside this repo, runs and evaluates modeling experiments.

## Principles

1. The agent proposes, the checks and an independent review verify, and the owner approves.
2. The code is public. Private material (data, trained models, ledger, traces, model notes, findings) lives outside the repo and is never pushed.
3. Build the project-agnostic harness first. Add capabilities only when a milestone needs them. (Historical: M0a and M0b built an in-repo harness, later removed in RH; agent work now runs through the owner's external agent harness.)
4. Classical ML makes the predictions. The LLM plans experiments, writes code on branches, writes commentary, and explains lineup suggestions.
5. Every milestone ends with explicit exit criteria and an updated README.
6. Every PR is reviewed by a separate, independent reviewer agent, and its findings are fixed and re-checked, before the owner is asked to approve.

## Locked decisions

- **Scope:** NFL first, with weekly fantasy projections as the first deliverable. Then game predictions, props, and NBA.
- **Stack:** Python (Polars, DuckDB, LightGBM, scikit-learn), FastAPI, Postgres for app state, Next.js with TypeScript, Docker Compose locally.
- **Auth:** own implementation in FastAPI (argon2, server-side sessions in an httpOnly cookie, login rate limiting, origin check, signup toggle). A hosted provider remains a future option.
- **Agent autonomy:** the agent writes code from the start, always on a branch in its own worktree, never on `main`.
- **Review:** public GitHub repo, PRs only, branch protection on `main`, merge gated by passing checks plus an approve comment from the owner.
- **Identity:** no separate agent account or token for now. The owner's own GitHub account is used, under the rules in "Agent identity" below.

## Repo layout

    backend/     FastAPI: auth, projections, Sleeper
    frontend/    Next.js
    research/    fixed eval code (protected) + experiments/ (agent-editable)
    tests/       includes tiny synthetic fixtures safe to commit
    README.md    for humans: structure only, never findings
    AGENTS.md    rules for agents
    PLAN.md      this file

## Private directory

Located at `$SPORTS_LAB_PRIVATE_DIR` (for example `~/sports-lab-private/`), outside the repo:

    data/                     raw and derived data
    models/<model_id>/        artifact, MODEL_CARD.md, importances
    traces/                   JSONL run traces
    ledger.db                 run ledger
    notes/
      TRAINING_LOG.md         chronological record of every experiment
      METHODS.md              catalog of training methods tried and outcomes
      analysis/<run-id>.md    agent commentary per run

Back this directory up separately and encrypted. It is not in git, so a disk failure would otherwise lose everything.

**Model cards** are generated programmatically for every trained model: id, target, data window, features, training method and hyperparameters, walk-forward metrics with confidence intervals versus baselines, and a weights section (coefficients for linear models; gain importance plus SHAP summaries for tree models; summary statistics for neural nets).

**Integrity rule:** the harness (the owner's external agent harness) generates facts (numbers, configs, importances) from the ledger and the artifact. The agent writes only commentary, in `analysis/`. The agent reads `METHODS.md` at session start so it does not repeat failed methods.

## Safeguards

### Keeping private material out of git

1. Private storage outside the repo.
2. Default-deny `.gitignore`: `data/`, `models/`, `artifacts/`, `runs/`, `traces/`, database files, `MODEL_CARD*`, `TRAINING_LOG*`, `METHODS*`, `notes/`.
3. Pre-commit hook blocking by path, extension (`.pkl`, `.joblib`, `.pt`, `.onnx`, `.parquet`, `.duckdb`, `.db`, `.sqlite`, model dumps), and size, plus a secret scan of the staged diff.
4. Pre-push hook rescanning the full content of outgoing commits.
5. The same scans as required CI checks.
6. Guard tests that stage dummy artifacts and model-note files and expect rejection.

The repo is public, so visibility is not a safety net. The safety net is GitHub secret scanning with push protection plus the CI scans, on top of the local hooks.

If something sensitive is ever committed, deleting the file does not remove it from history. Rewrite history before pushing. If it was pushed, treat it as leaked: it is public and may already be cached or cloned. Rotate secrets and purge history.

### Review and merge gate (GitHub)

GitHub does not let an author approve their own PR, so the formal required-review rule is not used. The gate is required checks plus an approve comment.

**Branch protection on `main`:**
- Require a pull request before merging.
- Require status checks: `tests`, `guards` (artifact and secret scan, protected-path check, README drift check), and `approval`.
- Require the branch to be up to date.
- Block force pushes and deletions.
- Apply rules to administrators (no bypass).
- Use merge commits or rebase-and-merge, not squash, so per-commit history is preserved.

**The `approval` check:**
- A workflow triggered by `issue_comment` (type `created` only). Workflows triggered by `issue_comment` run from the default branch's definition, so a PR cannot alter this check.
- You comment `/approve <short-sha>` on the PR. The workflow verifies that the body, ignoring leading and trailing spaces, tabs, and newlines, matches `^/approve [0-9a-f]{7,40}$`, that the comment author's login is exactly the owner's login and their association is `OWNER`, and that the SHA is a prefix of the PR's current head. It then posts a commit status named `approval` with state success on that head SHA.
- Any new push changes the head SHA, so the status is absent and merging is blocked until you approve again.
- The workflow must never check out or execute PR code, and never interpolates comment or PR data into shell. Give it minimal permissions (write commit statuses, read pull requests).
- Comments from any other account are ignored silently.
- Verify the exact behavior against current GitHub docs when implementing.

**Agent identity (no separate identity for now):**
- There is no machine account or agent token. The owner's own GitHub account is used.
- Agents never receive the owner's credentials. The owner's external agent harness runs agents with no network and no access to the gh config or the keychain. If an agent could use the owner's credentials, it could post the approve comment.
- Pushes happen only through `/next` step 7 in the owner's Claude Code session, or through the owner's external agent harness after that run's checks and independent review pass (AGENTS.md rule 1).
- Only the owner posts `/approve`.
- Later option: a GitHub App identity scoped to this one repo (contents and pull-request write only, no admin, no workflows permission), with the token held by the publish step and redacted from traces.

**PR text is sanitized.** Descriptions and comments contain a diff summary and test and eval pass/fail counts only. Never model metrics, importances, or findings. Anything posted to GitHub is stored there, so it gets the same discipline as code. Detailed results stay in the local review bundle.

**CI limits.** CI cannot see private data, so it runs tests against small synthetic fixtures. Live evals that call the model API run locally, and only their pass/fail summary goes in the PR.

**Residual risk.** The `tests` and `guards` workflows are defined in the PR branch, so a PR could weaken them. Mitigations: any diff touching protected paths (`.github/`, hooks, guard scripts, agent instructions) needs the owner-only `protected-change-approved` label and careful manual review, and the `approval` workflow, which runs from the default branch, re-checks the protected-path rule before posting success. An organization-level required-workflows feature could close the gap later.

### Public repo rules

- Everything committed, every commit message, and every PR, issue, and comment is public and permanent. Nothing from `$SPORTS_LAB_PRIVATE_DIR` and no findings, metrics, or strategy notes ever go in.
- PR text is sanitized: summary, pass/fail counts, review checklist.
- Fork PRs: workflows from outside contributors need owner approval to run, workflow tokens are read-only by default, CI uses no secrets, and the `approval` workflow never checks out or runs PR code. Only the owner's `/approve` counts.

### Agent-side controls

- Protected paths the agent cannot write: eval code and fixtures, the evaluation module, the holdout, git hooks, `.gitignore`, CI config, guard configuration, and agent instructions (`AGENTS.md`, `CLAUDE.md`, `.claude/`).
- Reward-hacking checks on every diff: deleted tests, skip or xfail markers, loosened assertions, changed thresholds.
- Hidden graders that run only at the merge gate.
- Independent review on every PR: a separate reviewer agent with fresh context and read-only tools reviews the diff and runs the checks before the owner is asked to approve. The author fixes blocker and major findings and re-runs the review, up to 3 rounds. Unresolved findings are listed for the owner. The PR text records only review rounds and finding counts. For Claude Code work this is the `pr-reviewer` subagent, run by `/next`. For runs of the owner's external agent harness, that harness runs it before it pushes.
- Trust ladder: every PR needs your approval at first. Auto-merge for low-risk categories (docs or tests only) is a later, explicit setting.

## Milestones and exit criteria

**M0a. Harness shell and repo setup.** Loop, tool interface and registry, policy (path and command allowlists, approval modes), budgets (steps, tokens, cost, wall time), JSONL tracing, SQLite ledger, a fake-model test double, worktree-per-session, the protected-paths manifest, READMEs with a drift check, the private directory layout, the public GitHub repo, the CI skeleton, and branch protection including the `approval` check.
*Exit:* fake-model acceptance tests pass in CI, the smoke test passes (toy repo with a failing test: run tests and summarize), a direct push to `main` is rejected, and a PR cannot merge without checks and your approve comment. *Superseded (RH, 2026-12-24):* the in-repo `harness/` was removed; agent work runs through the owner's external agent harness (`docs/specs/rh-remove-in-repo-harness.md`).

**M0b. Evals and verification gates.** Eval framework (tasks, deterministic graders, multiple trials, baseline comparison, hidden graders), reward-hacking checks, the independent review step in the publish pipeline, the local review bundle, the sanitized publish step, and the local guards.
*Exit:* guard tests pass (blocked artifact, blocked model-note file, blocked protected-path edit, agent cannot push directly), a sabotaged diff is flagged, the publish step refuses to open a PR without a completed independent review, and an agent PR opens, passes checks, and merges only after your approve comment. Tag `v0.1.0`. *Superseded (RH, 2026-12-24):* the in-repo `harness/` was removed; agent work runs through the owner's external agent harness (`docs/specs/rh-remove-in-repo-harness.md`).

**M1. NFL data and evaluation.** Ingest nflverse schedules (including game lines), weekly stats, rosters, injuries, and snap data into the private directory, with validation (no duplicate player-week keys, sane row counts). Build the walk-forward evaluation module, baselines (season-to-date average, last-N average), and a locked holdout season, all as protected paths.
*Exit:* one command reproduces a baseline error table by position and stat, and a leakage test proves week-W features use only pre-W data.

**M2. First model and projections API.** LightGBM with usage, opponent, home/away, rolling windows, and market lines as features. Private model registry, projections endpoint, automatic model cards, and `METHODS.md` maintenance.
*Exit:* the model beats baselines with confidence intervals (or the shortfall is documented), a complete model card appears in the private directory, and `git status` is clean.

**M3. Auth and frontend.** Postgres via Compose, login and logout, `user_id` ownership on every user-owned row, Next.js login page and projections table, and a proxy rewrite so the browser talks to one origin.
*Exit:* projections are visible only when logged in, and the auth tests pass.

**M4. Sleeper.** Link by username, import leagues, rosters, and scoring settings, recompute projections per league, and add a deterministic start/sit and waiver optimizer with LLM explanations. Read-only.
*Exit:* one of your real leagues gets explained suggestions under at least two scoring formats.

**M5. Research agent.** Admin-only CLI. The agent picks from registered feature, model, and window menus and writes experiment code in `experiments/` on branches. The harness appends facts to `TRAINING_LOG.md` and `METHODS.md`. Only you promote a model. *To be re-planned (RH):* this milestone assumed the in-repo harness; it will be re-planned around the owner's external agent harness.
*Exit:* a screening sweep on 1-2 seasons finishes within budget, produces a report with confidence intervals, and every code change arrives as a reviewed PR.

**M6. Games, then props.** Win probability and spread/total models benchmarked against market lines (log loss, Brier score, calibration). Props compared to baselines first. Decide whether paid historical prop data is worth buying.

**M7. NBA.** New data adapter and feature menu under the same evaluation contract, after checking the data source's terms.

**M8. Deploy.** Tailscale or Cloudflare Access first, Alembic migrations, `COOKIE_SECURE=true`, backups, scheduled ingest. Before any other users: email verification, password reset, Redis rate limiting, a data-licensing check, and per-user cost budgets.

## Evaluation contract (from M1)

- Walk-forward validation by week only. No random splits.
- Every model must beat the baselines, and every comparison reports confidence intervals.
- Fast experiments use 1-2 seasons. Apparent winners are confirmed on longer history, since 17 games per team per season is noisy.
- The final holdout season is untouched until the last confirmation run.

## First steps, in order

Historical: these steps built M0a and M0b. The in-repo harness from step 5 was later removed (RH).

1. Create the GitHub repo (now public; no separate agent identity for now).
2. Create the private directory and set `SPORTS_LAB_PRIVATE_DIR`.
3. Have Claude Code scaffold the repo, `AGENTS.md`, READMEs, and the pre-commit and pre-push hooks.
4. Add the CI skeleton and the `approval` workflow, then enable branch protection.
   - Then add `CLAUDE.md`, the `/next` command, and the `pr-reviewer` agent. From here on, every step runs through `/next`.
5. Build the harness modules in order (llm, tools, policy, budget, trace/ledger, loop, context, cli), tests first, each as a PR you approve.
6. Build M0b the same way.
7. Run the guard tests, then tag `v0.1.0`.

## How work continues

The owner runs `/next` in Claude Code. Each run reads this plan, AGENTS.md, the specs in `docs/specs/`, and the PR list. It verifies which exit criteria are actually met by running their checks, then does one of three things:

1. Reports an open PR waiting for the owner and stops.
2. Writes the next milestone's spec and asks for approval.
3. Builds one module on a branch, tests first, gets an independent review, fixes findings, opens a PR, and stops.

The owner adds labels, posts `/approve <short-sha>`, and merges. Then the owner runs `/next` again. Progress is recorded only by merged PRs, specs, and passing checks, never by hand-edited status.

To change direction, edit this plan through a PR. `/next` follows the plan as merged on `main`.

## Timing and open decisions

The NFL regular season ends in early January, so M1 through M4 will likely land after this year's fantasy playoffs. Treat the rest of this season as live backtesting data and aim to be ready for next season.

Open, none blocking M0 through M2:
- Whether to buy historical prop data.
- Whether NBA data sources are acceptable for a multi-user product.
- One model per position versus a shared model.
- When to allow auto-merge for low-risk changes.
