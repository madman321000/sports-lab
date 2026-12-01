# research/

- `nfl/`: NFL data code (M1, `docs/specs/m1-nfl-data-and-eval.md`).
  - `sources.py`: the nflverse dataset registry (`schedules` with game lines, `player_week`, `rosters`, `injuries`, `snaps`), each with its URL, key columns, required columns, and plausible rows per season, and `fetch(dataset, season, private_dir, *, opener, max_bytes, timeout_s, max_wall_s)`. The fetch is the only network access in M1 and is run by the owner, never by an agent: registered datasets only (matching the registry exactly), HTTPS only on allowlisted GitHub hosts (the first URL, whose path must start with `/nflverse/` with no dot segments, escapes, query, or fragment, every redirect, and the final URL), a size cap, a per-read timeout, and a wall-clock deadline checked after every socket read (`read1`), and a temporary file renamed into `<private>/data/raw/nflverse/<dataset>/<season>.csv` (or `all.csv`), so a failed download never leaves a partial file. Each fetch records its URL, sha256, size, and time in a strict `manifest.json`, written after the raw file (a sha256 mismatch means fetch again). Directories are 0700 (existing ones are tightened), files 0600, symlinks are refused, and the private directory must be outside any git working tree.
- Fixed evaluation code (walk-forward evaluation, baselines, holdout handling), to be added in `eval/`. **Protected:** agents must not modify it.
- `experiments/` (to be added): agent-editable experiment code, changed only through reviewed PRs.
- Agent changes arrive as PRs from `agent/<run-id>` branches, opened by the harness publish step after an independent review.

Data, models, and results live in `$SPORTS_LAB_PRIVATE_DIR`, never here.

Status: M1 in progress (`sources` built). See PLAN.md.
