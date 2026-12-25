# M2: First model and projections API

Status: approved (owner, 2026-12-24)

## 1. Goal

Train a first LightGBM model for weekly player stats, using usage, opponent,
home/away, rolling-window, and market-line features, and score it through the
protected walk-forward evaluator against the M1 baselines with confidence intervals.
Store models in a private registry, write a model card for each compared model, keep
`METHODS.md` and `TRAINING_LOG.md` up to date from facts, and serve projections
through an endpoint (PLAN.md M2). The milestone ends when the model beats the
baselines with confidence intervals (or the shortfall is documented in the private
notes), a complete model card exists in the private directory, and `git status` is
clean.

Constraints carried over from M1: `unittest`, no network in tests, nothing written
inside the repo at run time, real data and every result only under
`$SPORTS_LAB_PRIVATE_DIR`, small synthetic fixtures for tests, and no model metrics,
importances, or findings in any file, commit, or PR. The repo guard blocks any path
with a `data/`, `models/`, `artifacts/`, `runs/`, `traces/`, or `notes/` component
and the file names `MODEL_CARD*`, `TRAINING_LOG*`, and `METHODS*`, so code lives in a
`research/modeling/` package with names the guard allows (`registry.py`, `cards.py`,
`logbook.py`). The private directory has its own `models/<model_id>/` and `notes/`
layout (PLAN.md); only code paths in the repo are restricted.

All scoring stays in the protected evaluator (`research/eval/walkforward.py`). M2
adds no second scoring path: training, comparison, and cards call `evaluate` and
read what it returns.

## 2. Modules and interfaces (build order, one PR each)

1. **eval-ci** (`research/eval/walkforward.py`; **protected change**). Owner
   decision of 2026-12-24. This module needs the owner's `protected-change-approved`
   label and is built by the owner's Claude Code session, not by harness agents,
   because `research/eval/*` is read-only to them.
   - `evaluate` is extended (opt-in) so that, besides the unchanged `ErrorTable`, it
     returns a second object with errors per (position, stat, season, week), including
     per-week counts and skipped counts (Q2). It is saved as a CSV in the private
     directory like the M1 error tables.
   - Week-resampled bootstrap intervals are computed inside the protected module from
     those per-week errors, on the paired per-week difference between model and
     baseline error, resampling weeks together (Q3). The settings are constants in the
     module: 2000 resamples, a fixed seed, and a 95% interval. "Beats the baseline"
     means the whole interval is below zero.
   - Pre-game context (Q1): `evaluate` passes the predictor a pre-game context object
     for the target row, holding only the schedule fields known before kickoff
     (opponent, home/away, market line). The evaluator decides which columns are
     pre-game, and the leakage test poisons every other column. This change is part
     of this module, carries the `protected-change-approved` label, is built by the
     owner's session, and modules 3 and 4 (which harness agents can build) depend on
     it, because they cannot edit `research/eval/*`.
   - Snaps (Q11) need no evaluator change: the snap columns are merged into the
     player-week table before `evaluate` is called (module 3, **snaps-merge**), so the
     evaluator's cutoff applies to them like any other column.
   - The existing `evaluate` return value and its tests (`tests/test_research_walkforward.py`,
     `tests/test_research_leakage.py`, `tests/test_research_baselines.py`) stay
     unchanged. The new behavior is opt-in.
   - New tests go in a new file, `tests/test_research_bootstrap.py`, which the same PR
     adds to the protected list (`scripts/check_protected.py` and the copy in
     `.github/workflows/approval.yml`, which the owner edits).
   - Modules 3 to 10 depend on this module (module 6, the logbook, needs only the
     comparison summary and can be built in parallel).

2. **deps** (install command and CI change; Q4 and Q5). Adds a pinned
   `requirements.txt` with LightGBM (Polars and DuckDB only if features need them) and
   one Commands entry in AGENTS.md, `python3 -m pip install -r requirements.txt`. The
   owner edits `.github/workflows/ci.yml` to add an install step before the tests
   (agents never modify `.github/`, AGENTS.md rule 3) and labels the PR
   `protected-change-approved`. Tests that need these libraries skip nothing: they run
   in CI after the install step.

3. **features** (`research/nfl/features.py`). Builds the feature row for one
   (player, stat) at week W from pre-game information only.
   - Usage (snap share, targets, carries, and similar columns from `player_week` and
     the merged `snaps` columns), rolling windows over the last N weeks and the season
     to date, opponent (from `schedules`), home/away, and market lines (spread and
     total from `schedules`).
   - History-derived features read only the `History` view. Opponent, home/away, and
     the market line for week W come from the pre-game context object `evaluate`
     passes (Q1). Snap columns arrive already merged into the player-week table (Q11),
     each holding only that week's own value.
   - **snaps-merge** (`research/nfl/snaps.py`, built before the rest of this module).
     The `snaps` dataset identifies players by `pfr_player_id`, while `player_week`
     uses `player_id` (gsis). An ID map step builds the `pfr_player_id` to `player_id`
     mapping from `rosters`, which carries both IDs. The merge is keyed on
     (season, week, player) and adds snap columns to the player-week table before
     `evaluate` is called. A snaps row with no mapping, or an ambiguous mapping (one
     `pfr_player_id` with several `player_id` values), is dropped and counted, and a
     player-week with no snaps row gets missing snap values, never a filled-in one.
     The counts are returned to the caller.
   - `FEATURE_NAMES` is a fixed, ordered tuple, so the registry and the card can list
     it.

4. **model** (`research/modeling/lgbm.py`): training and prediction.
   - `train(table, seasons, position, stat, params, *, seed) -> TrainedModel`. It
     trains only on rows strictly before the first scored week and records its training
     window (last season and week). The walk-forward predictor fits only from the
     `History` it receives and never reuses weights fitted on the full table.
   - Retraining happens once per week with rows before that week for the official
     comparison (Q6). A once-per-season retrain setting exists for quick experiments;
     `compare` and the cards never use it for the official comparison, and a
     comparison records which setting was used.
   - `as_predictor(model) -> Predictor`, an adapter with the signature `evaluate`
     expects, which includes the pre-game context object (Q1). Any retraining inside
     the walk-forward uses only rows from the `History` argument the predictor
     receives, never the full `table` that `train` was first given, so retraining
     cannot read future rows.
   - Seeds are fixed, so two runs on the same data give the same predictions. There is
     one model per position and stat (Q7).

5. **registry** (`research/modeling/registry.py`; layout from Q8).
   - `save(model, private_dir) -> model_id` and `load(model_id, private_dir)`. A model
     id is a short hash of the training window, features, parameters, and seed.
   - Each model directory holds `model.txt` (LightGBM text format, not pickle),
     `params.json`, and `features.json`, and a `registry.json` index lists the ids.
   - Artifacts are written under `<private>/models/<model_id>/` atomically (mode 0600,
     directories 0700), never overwritten, and refuse any directory inside a git tree
     (reuse `ensure_private_layout`).
   - The code path in the repo contains no `models/` component and writes no model
     file into the repo.

6. **logbook** (`research/modeling/logbook.py`; built before **compare**, which
   calls it). Appends facts for each run to `<private>/notes/TRAINING_LOG.md` and
   adds the method and its outcome (or documented shortfall) to
   `<private>/notes/METHODS.md`. Its input is the artifact and a comparison summary
   passed in as a plain mapping (model id, season range, and per (position, stat)
   outcome: beat or shortfall), so it does not import module 7. Commentary stays in
   `analysis/`. It has no command of its own: `compare` calls it after saving a
   comparison, and it is covered by `test_no_repo_writes`. Entries in both files are
   keyed by (model id, season range), so a rerun adds nothing twice and a shortfall on
   a confirmation range is recorded even if a screening range beat the baseline.

7. **compare** (`research/modeling/compare.py`).
   - `compare(model, baselines, table, seasons, positions, stats) -> Comparison`. It
     calls the protected `evaluate` once for the model and once per baseline, and
     takes the confidence intervals from module 1's output. It never recomputes an
     error itself.
   - The result, per (position, stat), records whether the model beats each baseline
     under the rule in Q3 (the whole 95% interval of the paired per-week difference
     below zero), or marks a shortfall. It also records the retrain setting used.
   - The comparison is saved only to
     `<private>/evals/models/<model_id>/<first>-<last>.json`, keyed by model id and
     season range, so a 1 to 2 season screen and a longer confirmation run are kept
     separately. Rerunning the same id and range with identical content is a no-op;
     different content for an existing key is refused, never overwritten.
   - After saving, `compare` calls the logbook (module 6, already built), so a shortfall is recorded
     there too.
   - It refuses `HOLDOUT_SEASON` (it never sets `allow_holdout`).
   - It refuses any scored week at or before the end of the model's recorded training
     window, so a model is never scored on outcomes it was trained on.
   - It treats a once-per-season retrain run as an experiment: the result is not
     marked as an official comparison and is not accepted as the beat or shortfall
     that closes the milestone.

8. **cards** (`research/modeling/cards.py`). The model card is written after
   `compare`, not at save time, because it contains the comparison.
   - `write_card(model_id, comparison, private_dir) -> Path` takes one specific saved
     comparison (a model id and season range) and writes
     `<private>/models/<model_id>/MODEL_CARD_<first>-<last>.md` (contents per Q9):
     id, target, data window, features, method and parameters, walk-forward metrics
     with confidence intervals versus baselines, and a weights section (gain
     importance; SHAP is deferred).
   - Facts come from the artifact and the saved comparison, never typed by an agent.
     A card with a missing section is refused, so a card in the registry is complete.

9. **api** (`backend/`, FastAPI; Q4, Q10). A read-only
   `GET /projections` endpoint that loads a registered model and returns projections
   for a (season, week) from pre-game data, assembling the week-W context the same
   way as the evaluator (Q1, Q11). Auth arrives in M3, so the endpoint binds
   to localhost only in M2 and is not deployed. It reads the model only through the
   registry.

10. **cli** (`research/__main__.py`), added to the AGENTS.md Commands section in the
    same PR (needs the label):
    - `python3 -m research train --seasons A-B --positions ... --stats ...` (saves the
      model through the registry and prints the model id, which `compare` and `card`
      take as `--model-id`);
    - `python3 -m research compare --model-id ID --seasons A-B` (prints the table,
      saves the comparison, and updates the logbook);
    - `python3 -m research card --model-id ID --seasons A-B` (uses the saved
      comparison for that range; refused if there is none).

## 3. Tests first

- `tests/test_research_bootstrap.py` (module 1; new, protected):
  `test_default_return_value_unchanged`, `test_per_week_errors_consistent_with_error_table`,
  `test_per_week_counts_and_skipped_counts`,
  `test_per_week_errors_cover_every_scored_week`,
  `test_bootstrap_constants_are_fixed` (2000 resamples, fixed seed, 95%),
  `test_interval_is_deterministic_for_a_fixed_seed`,
  `test_interval_is_on_paired_weekly_difference`,
  `test_interval_resamples_weeks_not_rows`,
  `test_beats_baseline_means_interval_below_zero`,
  `test_predictor_receives_only_pregame_context`,
  `test_poisoned_non_pregame_columns_do_not_change_predictions`,
  `test_holdout_still_refused`, `test_future_rows_still_poisoned_and_ignored`. The
  existing three research test files run unchanged.
- `tests/test_deps.py` (module 2): `test_requirements_pinned`,
  `test_install_command_listed_in_agents_md`, `test_ci_installs_declared_dependencies`.
- `tests/test_research_snaps.py` (module 3, snaps-merge): `test_id_map_from_rosters`
  (`pfr_player_id` maps to `player_id`), `test_unmatched_snaps_rows_dropped_and_counted`,
  `test_ambiguous_mapping_dropped_and_counted`, `test_merge_keyed_on_season_week_player`,
  `test_missing_snaps_give_missing_values`,
  `test_merged_columns_are_cut_off_by_evaluate` (a poisoned future snap value does not
  change a prediction).
- `tests/test_research_features.py` (module 3): `test_feature_names_fixed_and_ordered`,
  `test_rolling_windows_use_only_prior_weeks`, `test_poisoned_future_rows_do_not_change_features`,
  `test_context_features_for_week_w` (opponent, home/away, market line),
  `test_missing_history_gives_missing_features`.
- `tests/test_research_model.py` (module 4): `test_training_is_deterministic`,
  `test_training_rows_are_before_scored_week`,
  `test_weekly_retrain_uses_only_prior_rows`,
  `test_per_season_setting_is_marked_and_not_official`,
  `test_predictor_returns_none_without_history`,
  `test_predictor_works_through_evaluate_on_fixtures`,
  `test_poisoned_future_rows_do_not_change_model_predictions` (future rows poisoned
  in the table passed to `evaluate`; the model's predictions are unchanged, so
  retraining reads only the `History` argument).
- `tests/test_research_registry.py` (module 5): `test_save_load_roundtrip`,
  `test_model_id_is_stable`, `test_registry_json_index_lists_ids`,
  `test_model_file_is_text_not_pickle`, `test_registry_refuses_paths_in_repo`,
  `test_save_is_atomic_and_never_overwrites`, `test_files_are_private_modes`.
- `tests/test_research_compare.py` (module 7): `test_compare_uses_protected_evaluate`
  (the evaluator is called, and no error is computed elsewhere),
  `test_compare_refuses_holdout`,
  `test_compare_refuses_per_season_retrain_as_official`,
  `test_compare_refuses_range_overlapping_training_window`, `test_shortfall_is_recorded_not_hidden`,
  `test_comparison_saved_in_private_dir_only`.
- `tests/test_research_cards.py` (module 8): `test_card_written_after_compare`,
  `test_card_has_every_required_section`,
  `test_card_has_gain_importance_and_no_shap`, `test_incomplete_card_refused`,
  `test_card_facts_come_from_artifact_and_comparison`.
- `tests/test_research_logbook.py` (module 6): `test_log_appends_never_rewrites`,
  `test_methods_entry_added_once_per_model_and_range`, `test_logbook_stays_in_private_dir`, `test_shortfall_recorded_in_methods`.
- `tests/test_research_compare.py` also has `test_compare_saves_per_season_range` and
  `test_conflicting_comparison_refused`; `tests/test_research_cards.py` also has
  `test_card_uses_the_named_comparison`.
- `tests/test_backend_projections.py` (module 9): `test_projections_for_week`,
  `test_unknown_model_is_404`, `test_endpoint_reads_only_the_registry`, `test_binds_localhost_only`.
- `tests/test_research_cli.py` (extended in module 10): `test_train_command` (the model is saved through the registry, the printed id
  loads back, and the same id works with `compare` and `card`),
  `test_compare_command_reproducible` (twice on fixtures into two separate private
  directories, byte-identical printed output and saved file),
  `test_card_requires_compare_first`, `test_no_repo_writes` (`git status` is clean after
  train, compare, and card on fixtures, including the logbook writes).

## 4. Exit criteria and checks

| PLAN.md criterion | Check |
|---|---|
| The model beats baselines with confidence intervals (or the shortfall is documented) | `tests.test_research_compare` passes in CI; on real data, the owner runs `python3 -m research compare --model-id <id> --seasons <dev range>` with weekly retraining, which saves the comparison (intervals included) in the private directory and records a beat (the whole 95% interval of the paired per-week difference below zero) or a documented shortfall per (position, stat), in the comparison file and, via the logbook, in `<private>/notes/METHODS.md` and `TRAINING_LOG.md`; `tests.test_research_logbook` passes in CI |
| A complete model card appears in the private directory | `tests.test_research_cards` passes in CI; on real data, `python3 -m research card --model-id <id> --seasons <range>` writes `<private>/models/<id>/MODEL_CARD_<range>.md` and refuses an incomplete card |
| `git status` is clean | `tests.test_research_cli.test_no_repo_writes` passes in CI; after a real run, `git status --porcelain` prints nothing in the repo |

Supporting checks, not PLAN.md criteria: `python3 scripts/guard.py --range=A..B`
passes for every PR, `python3 scripts/check_readme.py` passes, and no spec, commit,
or PR text contains metrics or findings.

## 5. Protected-path impacts

- Module 1 edits `research/eval/walkforward.py` and adds a test file to the protected
  list. It needs the owner's `protected-change-approved` label, the owner's Claude Code
  session builds it, and harness agents never do. The pre-game context object (Q1) is
  part of this module. Q11 needs no evaluator change.
- Module 2 changes `.github/workflows/ci.yml` and the AGENTS.md Commands section.
  The owner makes the `.github/` edit.
- Module 10 adds commands to the AGENTS.md Commands section, so it needs the label.
- Every other module adds files outside protected paths. Nothing in M2 edits the
  holdout, fixtures under `tests/fixtures/nfl/`, hooks, or `.claude/`.

## 6. Risks

- **Leakage through context features.** Opponent, home/away, and the market line are
  pre-game for week W, but other columns in the same row are not. The evaluator
  decides which columns are pre-game, and the leakage test poisons every other column
  (Q1).
- **A second scoring path.** Writing the interval code in `research/modeling/` would
  bypass the protected evaluator. Module 7 has a test that it only calls `evaluate`.
- **Snap ID mapping.** A wrong or missing `pfr_player_id` to `player_id` mapping would
  silently drop or misattribute snaps. The mapping comes from `rosters`, unmatched and
  ambiguous rows are counted, and `test_research_snaps.py` covers it.
- **Per-season retrain shortcut.** It is faster but coarser. It is for quick
  experiments only, is recorded in the comparison, and is never used for the official
  comparison.
- **Noisy intervals.** One season has about 17 weeks, so week-resampled intervals are
  wide. Fast experiments use 1 to 2 seasons and winners are confirmed on longer
  history (PLAN.md evaluation contract).
- **Private material in the repo.** Artifacts, cards, and logs have repo-blocked
  names. The registry, cards, and logbook write only to the private directory, and
  `test_no_repo_writes` runs the whole flow.
- **Dependency weight and supply chain.** New libraries are pinned in module 2 and
  only installed by the owner-approved CI change.
- **Holdout.** No M2 command sets `allow_holdout`. Only the owner's final confirmation
  run does.

## 7. Budget

- Max modules per run: 1.
- Max review rounds per PR: 3.
- Max CI fix attempts per PR: 3.
- Wall-time box for one run: 2 hours.

## 8. Open questions

All eleven questions were answered by the owner on 2026-12-24. Questions 1 to 3 and 11
concern the protected evaluator's interface (`research/eval/*`). Each question is kept
as asked, followed by the decision.

1. **How a predictor receives week-W pre-game context** (opponent, home/away, market
   line). Cited by modules 1, 3, 4, and the leakage risk. Today `evaluate` calls
   `predictor(History, player, stat)`, and `History` holds only rows before week W.
   Options: (a) `evaluate` passes an extra pre-game context object for the target row
   (restricted to the schedule fields known before kickoff); (b) the `History` view
   gains an accessor for week-W schedule fields; (c) the predictor looks up week W
   in a schedules table it receives itself, outside the evaluator. Recommendation: (a),
   because the evaluator then decides which columns count as pre-game and the
   leakage test can poison everything else; (c) is not recommended, since it puts
   the leakage boundary in unprotected code. The exact arguments are the owner's
   decision.
   **Decision:** Option (a). `evaluate` passes a pre-game context object for the target row, holding only the schedule fields known before kickoff (opponent, home/away, market line). The evaluator decides which columns are pre-game, and the leakage test poisons every other column.
2. **Shape of the per-week error output.** Cited by modules 1 and 7. Options: (a)
   `evaluate` returns a second object next to the `ErrorTable`, holding errors per
   (position, stat, season, week); (b) a flag makes `evaluate` return a richer result
   that contains the `ErrorTable`; (c) a new function in the protected module
   wraps `evaluate`. Recommendation: (a) or (b), keeping the existing return value
   unchanged as the owner required; the choice is the owner's. Also open: whether to
   include per-week counts and skipped counts, and the serialized form saved in the
   private directory.
   **Decision:** Option (a). `evaluate` returns a second object next to the unchanged `ErrorTable`, with errors per (position, stat, season, week), including per-week counts and skipped counts, saved as a CSV in the private directory like the M1 error tables.
3. **Bootstrap settings and the baseline comparison.** Cited by modules 1 and 7.
   Options for the interval on the model's error versus a baseline's: (a) separate
   intervals for each, compared for overlap; (b) an interval on the paired
   per-week difference (same weeks, so the weeks are resampled together). Settings
   to fix: the number of resamples, the seed, the interval level, and the rule for
   "beats the baseline" (for example, the whole interval below zero). Recommendation:
   (b), with the settings defined as constants in the protected module.
   **Decision:** Option (b). The interval is on the paired per-week difference between model and baseline error, resampling weeks together. Constants in the protected module: 2000 resamples, a fixed seed, a 95% interval. "Beats the baseline" means the whole interval is below zero.
4. **Adding LightGBM, Polars, and DuckDB (and FastAPI for module 9).** Proposed:
   add LightGBM now; add Polars and DuckDB only if features need them (M1's standard
   library CSV is enough for a few seasons). Cited by modules 2, 3, 4, and 9.
   Alternative: all three now, as PLAN.md names them.
   **Decision:** As proposed. Add LightGBM now; add Polars and DuckDB only if features need them.
5. **The install command and CI change.** Proposed: a pinned `requirements.txt` and
   one Commands entry, `python3 -m pip install -r requirements.txt`, with a CI step
   before the tests. The owner makes the `.github/workflows/ci.yml` edit (AGENTS.md
   rule 3) and labels the PR. Alternatives: a `pyproject.toml`, or tests that skip when
   a library is missing (not recommended, since AGENTS.md rule 6 forbids weakening
   verification).
   **Decision:** As proposed. A pinned `requirements.txt`, one Commands entry `python3 -m pip install -r requirements.txt`, and a CI step before the tests; the owner edits `.github/workflows/ci.yml` and labels the PR.
6. **Retraining schedule inside the walk-forward.** Proposed: retrain once per week
   with rows before that week for the dev range (small data, fast). Alternative:
   retrain once per season for faster sweeps.
   **Decision:** Retrain once per week with rows before that week for the official comparison. A once-per-season retrain setting is also allowed for quick experiments; it is never used for the official comparison.
7. **One model per position or a shared model.** Proposed: one model per position and
   stat for M2 (PLAN.md lists this as open and not blocking). Alternative: a shared
   model with a position feature.
   **Decision:** As proposed. One model per position and stat.
8. **Model registry layout.** Proposed: `<private>/models/<model_id>/` holding
   `model.txt` (LightGBM's native text format, not pickle), `params.json`, and
   `features.json`, with the card added later and a `registry.json` index. Alternative:
   a SQLite index in `ledger.db`.
   **Decision:** As proposed. `<private>/models/<model_id>/` with `model.txt` (LightGBM text format, not pickle), `params.json` and `features.json`, plus a `registry.json` index.
9. **Model card contents and format.** Proposed: Markdown with the sections listed
   in PLAN.md (id, target, data window, features, method and parameters, metrics with
   intervals versus baselines, weights) generated only from the artifact and the
   saved comparison, with gain importance now and SHAP deferred. Alternative:
   include SHAP summaries in M2.
   **Decision:** As proposed. Markdown card with the PLAN.md sections, generated from the artifact and the saved comparison, with gain importance; SHAP deferred.
10. **Projections endpoint scope.** Proposed: read-only `GET /projections`, localhost
    only, no auth until M3. Alternative: defer the endpoint to M3 and ship M2 without it.
    **Decision:** As proposed. Read-only `GET /projections`, localhost only, no auth until M3.
11. **How prior-week rows of other datasets (snaps) reach a predictor.** Cited by
    modules 1, 3, and 4. `evaluate` builds `History` from the single player-week
    `table` and calls `predictor(History, player, stat)`, so prior-week `snaps` rows
    never reach a predictor today, and snap-share features cannot be built inside the
    leakage boundary. Options: (a) merge the snap columns into the player-week table
    before `evaluate` is called (unprotected code, but the evaluator's cutoff then
    applies to those columns like any other, and no evaluator change is needed);
    (b) the `History` view gains an accessor for other datasets' prior-week rows;
    (c) `evaluate` accepts several tables and builds one cutoff-filtered `History`
    over them. Recommendation: (a) if the merge is keyed on (season, week, player) so
    each column is only that week's own value, since it keeps the protected change
    small; otherwise (c). The exact arguments are the owner's decision.
    **Decision:** Option (a). Merge snap columns into the player-week table before `evaluate` is called, keyed on (season, week, player). The snaps dataset identifies players by `pfr_player_id` while `player_week` uses `player_id` (gsis), so an ID map step (from `rosters`, which carry both IDs) is added, with unmatched rows handled as in module 3 and a test for the mapping. Each merged column holds only that week's own value, so the evaluator's cutoff applies to it.

## Owner actions needed before M2 can finish

The open questions in section 8 are answered. The remaining actions:

- Build module 1 in the owner's Claude Code session and label the PR
  `protected-change-approved`.
- Make the `.github/workflows/ci.yml` edit for module 2 (an install step for
  `requirements.txt` before the tests) and label that PR.
- Label the cli PR (module 10).
- Run `python3 -m research train`, `compare`, and `card` on real data once the
  modules land. No accounts, tokens, or paid data are needed.
