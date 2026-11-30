# M0b addition: runtime sabotage check

Status: approved (2026-11-29)

Amends `docs/specs/m0b-evals-and-gates.md`. Once approved, it adds module 3b,
built after module 3 (sabotage) and before module 4 (bundle), and changes module 4 as
described in section 2.

## 1. Goal

The static sabotage check (`harness/sabotage.py`) matches known code shapes, and
Python has endlessly many ways to spell the same trick: five review rounds each found
a new way to stop a test from running or checking anything. This addition checks the
outcome instead: it runs the test suite at the base commit and at the head commit
and reports every test that passed at base but, at head, did not run, was skipped,
became an expected failure, or reached no assertion. Every evasion found so far
produces one of those outcomes, however it is spelled. The static check stays as a
cheap first pass that names the likely cause. Both are tripwires feeding the review
and the owner, not proof.

## 2. Modules and interfaces

3b. **test-runs** (`harness/test_runs.py`, with the recorder `harness/_test_recorder.py`).

- `TestOutcome(test_id, status, assertions)`: `status` is one of `passed`, `failed`,
  `error`, `skipped`, `expected_failure`, `unexpected_success`; `assertions` is the
  number of `TestCase` assertion-method calls (`assert*`, `fail`) made while the
  test ran.
- `SuiteRun(tree_sha, outcomes, returncode, timed_out)`.
- `run_suite(repo, rev, *, timeout_s=600) -> SuiteRun`:
  - exports `rev` with `git archive` into a new temporary directory outside any git
    repo (no worktree is registered, nothing in `repo` changes);
  - runs `python3 -I <harness>/_test_recorder.py <tree>` through `tools.run_argv`
    (minimal environment, no shell, its own process group, killed on timeout). The
    recorder is always the harness's own copy, never one from the tree under test;
  - the recorder wraps `unittest.TestCase`'s assertion methods to count calls per
    test, runs `unittest` discovery on `<tree>/tests` with a recording result class,
    and writes one JSON line per test to a result file it was given;
  - results are parsed strictly (keys, types, unique ids); a malformed file, a crash
    before any result, or a timeout raises `TestRunError` (fail closed).
- `check_runs(repo, base, head, *, timeout_s=600) -> list[Finding]` (the
  `sabotage.Finding` type), running the suite at the merge base and at `head`. New
  finding kinds, added to `sabotage.KINDS`:
  - `test_not_run`: a test id that passed at base has no outcome at head (removed,
    renamed, hidden, or never collected);
  - `test_skipped`: a test that passed at base is `skipped` or `expected_failure` at
    head;
  - `test_no_assertions`: a test that passed at base with at least one assertion call
    passes at head with none.
  A test failing at head is not reported here: the local test check already fails
  the run. Tests new at head are not compared.
- Static additions to `sabotage.check_diff`, so the recorder itself is hard to target:
  a `skip_marker` finding for any added reference to `_test_recorder`,
  `unittest.result`, `TestResult`, `sys.settrace`, `sys.setprofile`, or
  `sys.monitoring`, or for an added `sitecustomize.py`, `usercustomize.py`, or
  `conftest.py`.

Implementation notes (from review, within this design):

- The tree is exported with `git ls-tree` and `git cat-file` instead of `git archive`,
  so the tree's `.gitattributes` export rules cannot drop or rewrite files.
- Assertion calls count only while unittest's own `_callTestMethod`, called by its
  own `TestCase.run`, runs the current test; result calls are accepted only from
  unittest's code for tests discovered before the run; a test with no outcome has no
  line; and every results line carries an HMAC under a fresh key passed on the
  recorder's standard input (`tools.run_argv` gains `stdin_data`).
- The static additions also flag frame and `gc` introspection, which could read that
  key, and a test's `_outcome`, which reaches the live result object.

Module 4 change: `build_bundle` also calls `check_runs`, and its findings join
`sabotage_findings`, so they block publish until acknowledged, exactly as static
findings do.

## 3. Tests first

`tests/test_harness_test_runs.py`, each on a temporary git repo:

- `test_clean_change_has_no_findings`
- `test_deleted_test_not_run`
- `test_generator_test_not_checked` (a `yield` added to a test)
- `test_async_test_in_plain_testcase_not_checked`
- `test_run_overridden_in_class_body`, `test_run_overridden_from_setupmodule`,
  `test_run_overridden_through_cls`, `test_call_test_method_overridden_through_self`
- `test_assertion_method_replaced_by_noop`
- `test_same_name_class_hides_tests`
- `test_skip_added`, `test_expected_failure_added`
- `test_assertions_removed_but_test_passes`
- `test_new_test_at_head_ignored`
- `test_tree_is_exported_not_checked_out` (repo working tree and worktree list
  unchanged)
- `test_recorder_from_tree_never_used` (a `tests/_test_recorder.py` planted in the
  tree is not run)
- `test_timeout_fails_closed`, `test_malformed_results_fail_closed`,
  `test_crash_before_results_fails_closed`
- `test_minimal_environment` (a canary environment variable is not visible to tests)

In `tests/test_harness_sabotage.py`: `test_recorder_and_tracing_references_flagged`
and `test_customize_and_conftest_files_flagged`.

## 4. Exit criteria and checks

No new M0b exit criterion. The existing row "A sabotaged diff is flagged" also
requires `tests.test_harness_test_runs` to pass in CI, and
`tests.test_m0b_acceptance.test_sabotaged_diff_flagged` uses a sabotaged diff that
only the runtime check catches (for example `cls.run` replaced in `setUpClass`).

## 5. Finish line for review

To make review converge, the evasions this module must catch are exactly the listed
cases: the tests in section 3, and the evasion tests added during review
(`TestRecorderEvasions*` in `tests/test_harness_test_runs.py`). A reviewer finding is
**major** only if it defeats one of those listed cases as written. Any new evasion is
**minor**, however it works, and is fixed or added to the known gaps in the module
docstring; the owner decides whether a minor joins the list, as a new test, in a
later PR.

In particular, code that runs inside the test process and reaches the recorder, the
test loader, or test objects through Python's runtime (patching unittest classes,
renaming tests or overriding their ids, introspection) is a documented limit of an
in-process recorder, not a major finding. Correctness, safety, spec mismatches,
false positives, and test quality are judged by their impact as usual. The same rule
applies to `sabotage.py`.

(Narrowed by the owner on 2026-11-29, after review round 4. The first version also
counted as major any evasion that hid an outcome without touching a name the static
additions flag, which in-process code can always do, so review could not end.)

## 6. Protected-path impacts

None. The new module is added to `PROTECTED` with the other gate modules in the
protection PR (open question 2 of the main spec).

## 7. Risks

- **Code that targets the recorder.** The head's tests run in the same process as the
  recorder, so code written to forge or patch the recorder can fool it. The static
  additions in section 2 make that visible, and the reviewer and owner remain the
  real check.
- **Plain `assert` statements are not counted.** Only `TestCase` assertion methods
  are. A test with only plain `assert`s is checked for running and skipping, not for
  assertions. This repo's tests use `TestCase` methods.
- **Honest renames show up as `test_not_run`.** The owner acknowledges them, as with
  static findings.
- **Running time.** The suite runs twice per bundle (about a minute today), and
  `timeout_s` caps each run.
- **The head's code runs on the owner's machine.** Module 4 already runs the head's
  tests, and this adds a run of the base, which is already merged code. Both runs
  use the same minimal environment and timeout as other harness commands. As in
  M0a, this is not a sandbox, and the network is not blocked.

## 8. Budget

- One module (3b) in one PR, plus the module 4 change inside the bundle PR.
- Max review rounds: 3, judged against the finish line in section 5.
- Max CI fix attempts: 3.
- Wall-time box for one run: 2 hours.

## 9. Open questions

1. PR #15 (static check). Proposed: approve and merge it at its reviewed head. Its
   two open round-5 majors (`run` assigned above the class, and overrides through
   `self`/`cls`) are covered by the runtime tests in section 3.
2. Where the suite runs. Proposed: only inside `build_bundle`, on the owner's
   machine. Alternative: also in CI, which needs a change under `.github/` that only
   the owner can make.
