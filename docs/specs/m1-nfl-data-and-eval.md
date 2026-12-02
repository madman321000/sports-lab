# M1: NFL data and evaluation

Status: approved (2026-12-01)

## 1. Goal

Ingest nflverse schedules (with game lines), weekly player stats, rosters, injuries,
and snap counts into `$SPORTS_LAB_PRIVATE_DIR`, with validation (no duplicate
player-week keys, sane row counts). Build the walk-forward evaluation module, the
baselines (season-to-date average and last-N average), and a locked holdout season,
all as protected paths (PLAN.md M1). The milestone ends when one command reproduces
a baseline error table by position and stat, and a leakage test proves that week-W
features use only data from before week W.

Constraints carried over: Python 3.11+ standard library only (CSV through `csv`; the
Polars, DuckDB, and LightGBM stack arrives with M2, see open question 2), `unittest`,
no network in tests, nothing written inside the repo at run time. Real data, error
tables, and manifests live only under `$SPORTS_LAB_PRIVATE_DIR`. Tests use small
synthetic fixtures under `tests/fixtures/nfl/` (made-up players and numbers, never
real data). Code lives in a `research/nfl/` package and the protected
`research/eval/` package (the guard blocks any path with a `data/` component, so no
package is named `data`).

## 2. Modules and interfaces (build order, one PR each)

1. **sources** (`research/nfl/sources.py`): the dataset registry and the fetcher.
   - `Dataset(name, url_template, key_columns, required_columns, row_bounds)` for
     `schedules`, `player_week`, `rosters`, `injuries`, and `snaps`. URLs point at
     nflverse release assets on GitHub (public, no key). The exact asset names are
     confirmed on the first owner-run ingest and pinned here.
   - `fetch(dataset, season, private_dir, *, opener=urllib.request.urlopen,
     max_bytes)`: HTTPS only, allowlisted host, size cap, and timeout. It writes
     `<private>/data/raw/nflverse/<name>/<season>.csv` atomically (mode 0600) and a
     manifest entry (URL, sha256, bytes, fetched_at) in
     `<private>/data/raw/nflverse/manifest.json`. Tests use a fake opener.
   - Implementation notes (within this design): GitHub serves release assets
     through redirects, so the allowlist is GitHub's hosts (`github.com`, its two
     release download hosts, and `raw.githubusercontent.com`), with the first
     request's path required to start with `/nflverse/`. `schedules` is nflverse's
     single `nfldata` games file for all seasons, stored as `<name>/all.csv`. Only
     registered datasets are fetched. `timeout_s` limits each socket operation and
     `max_wall_s` the whole download.

2. **validate** (`research/nfl/validate.py`)
   - `load_csv(path, dataset) -> Table`, a thin typed wrapper over `csv`
     (size-capped, required columns present).
   - `validate(table, dataset, season) -> ValidationReport`. It checks: duplicate
     keys (for `player_week`: `player_id, season, week, season_type`); rows per
     week and per season within `row_bounds`; weeks within the season's range; the
     season column matching the file; and missing required values in key columns.
     Every problem is collected, and `ok` is true only when there are none.
   - Implementation notes (within this design): the registry has bounds per season,
     so rows per week are checked against the season itself: every regular-season
     week from 1 to the last one seen must have rows (`empty_week`), and at least
     half the median regular-season week's rows (`thin_week`), except the last week
     seen, which may be in progress. Playoff weeks are not compared, and the last week
     is not checked against a full season because the current season is in progress.
     Week checks run only for datasets that require a `week` column (in `rosters`,
     week is the last week a player was listed). Season and week compare as numbers in
     keys.

3. **eval-core** (`research/eval/walkforward.py`, protected once module 6 lands)
   - `HOLDOUT_SEASON` (see open question 3) and `HoldoutError`.
   - `History`: a read-only view of player-week rows strictly before
     `(season, week)`. Reading a row at or after the cutoff is impossible by
     construction, because the view is built from a filtered copy.
   - `splits(seasons, weeks) -> Iterator[(season, week)]`, in walk-forward order
     only.
   - `evaluate(predictor, table, seasons, positions, stats, *, allow_holdout=False)
     -> ErrorTable`. For each split it calls `predictor(History, player, stat)` and
     compares the result with the actual value at `(season, week)`. Including
     `HOLDOUT_SEASON` raises `HoldoutError` unless `allow_holdout` is set, and only
     the owner's final confirmation run sets it.
   - `ErrorTable`: mean absolute error and count per (position, stat), with a
     deterministic CSV rendering. It is written only to
     `<private>/evals/baselines/<run-id>.csv`, never into git or PR text.

4. **baselines** (`research/eval/baselines.py`, protected once module 6 lands):
   `season_to_date_mean(history, player, stat)` and
   `last_n_mean(history, player, stat, n=3)`. Both return `None` when there is no
   history, and `evaluate` counts those as skipped, not as errors.

5. **cli** (`research/__main__.py`):
   - `python3 -m research ingest --seasons A-B` (network; owner only);
   - `python3 -m research validate --seasons A-B`;
   - `python3 -m research baselines --seasons A-B [--positions ...] [--stats ...]`,
     which prints the error table to the terminal and saves it to the private
     directory.

   These are added to the AGENTS.md Commands section in the same PR, which needs the
   owner's `protected-change-approved` label.

6. **protect** (protected-path configuration; see open question 4): add
   `research/eval/`, `tests/fixtures/nfl/`, and the leakage and baseline tests to
   `PROTECTED` in `scripts/check_protected.py` and in the copy embedded in
   `.github/workflows/approval.yml` (a test keeps the two in sync). The harness
   policy reads `check_protected.py`, so agent sessions cannot edit these paths
   either. Optionally, this PR also adds the M0b gate modules
   (`harness/evals.py`, `eval_compare.py`, `sabotage.py`, `test_runs.py`,
   `_test_recorder.py`, `bundle.py`, `review.py`, `publish.py`; M0b open question 2).

7. **real-data** (`research/nfl/validate.py`, `research/nfl/sources.py`): fixes found
   on the first owner-run ingest, with the owner's decisions of 2026-12-02. The
   `player_week` row bounds fit the real files, which hold every player with a stat
   line. `load_csv` drops rows with a blank identity key column and rows that exactly
   repeat an earlier row (only rows whose season parses, so none goes uncounted), and
   `validate` reports their counts per season and fails when the dropped rows exceed
   1% of the season's kept rows. Rows that share a key but differ
   still fail as `duplicate_key`. The injuries key gains `team`, since a player traded
   mid-week has a row for each team.

## 3. Tests first

- `tests/test_research_sources.py`: `test_registry_has_all_datasets`,
  `test_fetch_writes_raw_and_manifest`, `test_fetch_refuses_other_hosts_and_http`,
  `test_fetch_size_cap_and_timeout`, `test_fetch_refuses_paths_in_repo`,
  `test_fetch_atomic_on_failure`.
- `tests/test_research_validate.py`: `test_valid_fixture_passes`,
  `test_duplicate_player_week_key_flagged`, `test_row_count_out_of_bounds_flagged`,
  `test_missing_required_column_refused`, `test_week_out_of_range_flagged`,
  `test_season_mismatch_flagged`, `test_all_problems_reported_together`.
- `tests/test_research_walkforward.py`: `test_splits_in_walk_forward_order`,
  `test_history_excludes_target_week_and_later`, `test_holdout_refused_by_default`,
  `test_error_table_by_position_and_stat`, `test_error_table_csv_deterministic`,
  `test_report_saved_in_private_dir_only`.
- `tests/test_research_leakage.py`: `test_week_w_features_use_only_pre_w_data`.
  Fixture values at and after week W are poisoned (huge, NaN-like markers), and
  predictions for week W must not change; a predictor that tries to read week W
  gets nothing.
- `tests/test_research_baselines.py`: `test_season_to_date_mean`,
  `test_last_n_mean`, `test_no_history_returns_none`,
  `test_baselines_ignore_future_rows`.
- `tests/test_research_cli.py`: `test_validate_command`,
  `test_baselines_command_reproducible` (run twice on fixtures, byte-identical
  CSV), `test_ingest_needs_private_dir`, `test_ingest_uses_fake_opener_in_tests`.
- `tests/test_research_validate.py` (extended in module 7):
  `test_blank_id_rows_dropped_and_counted`,
  `test_exact_duplicate_rows_dropped_and_counted`,
  `test_conflicting_duplicates_are_not_dropped`, `test_too_many_dropped_rows_flagged`,
  `test_dropped_rows_counted_per_season`, `test_blank_roster_id_dropped`,
  `test_blank_season_or_week_in_a_key_still_flagged`; `tests/test_research_cli.py`:
  `test_validate_prints_dropped_counts`.
- `tests/test_check_protected.py` (extended in module 6):
  `test_research_eval_protected`.

## 4. Exit criteria and checks

| PLAN.md criterion | Check |
|---|---|
| Ingest with validation (no duplicate player-week keys, sane row counts) | `tests.test_research_validate` passes in CI; on real data, `python3 -m research validate --seasons <dev range>` exits 0 after the owner's ingest |
| One command reproduces a baseline error table by position and stat | `tests.test_research_cli.test_baselines_command_reproducible` passes in CI; on real data, `python3 -m research baselines --seasons <dev range>` run twice gives byte-identical CSVs in the private directory |
| A leakage test proves week-W features use only pre-W data | `tests.test_research_leakage` passes in CI |
| Eval module, baselines, and holdout are protected paths | `printf 'research/eval/walkforward.py\n' \| LABELS_JSON='[]' python3 scripts/check_protected.py` exits 1, and `tests.test_workflows.test_protected_list_matches_ci` passes |

## 5. Protected-path impacts

- Module 5 adds commands to the AGENTS.md Commands section, so it needs the label.
- Module 6 edits `scripts/check_protected.py` (protected) and
  `.github/workflows/approval.yml`. AGENTS.md rule 3 forbids agents from modifying
  `.github/`, so the owner makes the `approval.yml` edit (open question 4).
- Once protected, every later change to `research/eval/` or its fixtures needs the
  label, which is the point.

## 6. Risks

- **Upstream schema drift:** nflverse renames assets and columns between seasons.
  The registry pins names, and validation fails closed on missing columns.
- **Silent leakage through joins:** schedules and lines are joined by game, and a
  game line for week W is pre-game information, but injuries reported after
  kickoff are not. The `History` view filters every table by `(season, week)`, and
  the leakage test poisons every dataset, not only stats.
- **The holdout is only as safe as the code that reads it.** Agents cannot read the
  private directory at all; the eval module refuses the holdout unless the owner's
  flag is set.
- **Data terms:** nflverse data is openly licensed with attribution; it is used
  privately here (PLAN.md M8 has a licensing check before other users).
- **Network:** only `ingest` touches the network, only for the allowlisted host,
  and only when the owner runs it.

## 7. Budget

- Max modules per run: 1.
- Max review rounds per PR: 3.
- Max CI fix attempts per PR: 3.
- Wall-time box for one run: 2 hours.

## 8. Open questions

1. **Network for ingest.** Proposed: only `python3 -m research ingest`, run by the
   owner (or by `/next` in the owner's session after a yes), may download, and only
   from nflverse's GitHub release host over HTTPS. Tests and agent sessions never
   use the network.
2. **Dependencies.** Proposed: standard library only in M1 (CSV is enough for a
   few seasons of weekly rows), so CI needs no install step. Polars, DuckDB, and
   LightGBM come in M2 with an install command and a CI change. Alternative: adopt
   Polars now, which needs a `.github/` CI change from the owner.
3. **Seasons.** Proposed: the holdout is 2025, the last complete season, locked
   now. The dev range is 2018 to 2024, and fast experiments use 2023 to 2024. The
   in-progress 2026 season is ingested weekly as live backtesting data and is never
   the holdout. Alternative: hold out 2024 and keep 2025 for development.
4. **Who edits the protected lists.** Proposed: module 6 is a PR in which I change
   `scripts/check_protected.py` and the tests, and the owner adds the same entries
   to `approval.yml` on that branch (I supply the exact lines) before labeling it.
   Alternative: the owner explicitly allows this one `.github/` edit.
5. **Also protect the M0b gate modules in module 6?** Proposed: yes, so agents
   cannot weaken their own gates.

## Owner actions needed before M1 can finish

- Answer the open questions (one approval covers the proposed answers).
- Set `SPORTS_LAB_PRIVATE_DIR` to a directory outside any git repo, for example
  `/Users/Shared/sports-lab-private`.
- Run, or approve `/next` running, `python3 -m research ingest` once module 5 lands
  (network).
- Add `protected-change-approved` to the cli and protect PRs, and make the
  `approval.yml` edit for module 6.
- No accounts, tokens, or paid data are needed.
