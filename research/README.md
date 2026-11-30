# research/

- Fixed evaluation code (walk-forward evaluation, baselines, holdout handling). **Protected:** agents must not modify it.
- `experiments/` (to be added): agent-editable experiment code, changed only through reviewed PRs.
- Agent changes arrive as PRs from `agent/<run-id>` branches, opened by the harness publish step after an independent review.

Data, models, and results live in `$SPORTS_LAB_PRIVATE_DIR`, never here.

Status: not built yet (M1). See PLAN.md.
