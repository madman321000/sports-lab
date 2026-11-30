"""Tests for harness/publish.py: the sanitized publish step.

Each test makes a temporary git repo whose hooks (in `.githooks/`, set through
`core.hooksPath`) only log that they ran, a local bare remote, a fake `gh` that logs
its arguments and standard input, a hand-built review bundle for the head (no checks
are run), and a temporary private directory. Nothing talks to GitHub.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.bundle import CHECK_NAMES, CheckResult, ReviewBundle, write_bundle  # noqa: E402
from harness.publish import (PublishError, acknowledge, check_sanitized,  # noqa: E402
                             commit_session, finding_id, load_acknowledged, pr_body,
                             pr_title, publish)
from harness.review import FakeReviewer, ReviewFinding, load_reviews, record_review  # noqa: E402
from harness.sabotage import Finding  # noqa: E402

GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
RUN_ID = "20261130T000000Z-0a1b2c3d"
BRANCH = f"agent/{RUN_ID}"
PRIVATE_TEXT = "PRIVATE-DETAIL accuracy 0.731"


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True, env=GIT_ENV)
    return proc.stdout.strip()


def make_bundle(base_sha: str, head_sha: str, **changes) -> ReviewBundle:
    checks = {name: CheckResult(name, ("python3", name), 0, 3 if name == "tests" else 1, 0,
                                PRIVATE_TEXT)
              for name in CHECK_NAMES}
    bundle = ReviewBundle(run_id=RUN_ID, branch=BRANCH, base_sha=base_sha, head_sha=head_sha,
                          diff_stat={"files": 1, "insertions": 2, "deletions": 0},
                          diff=f"+{PRIVATE_TEXT}\n", checks=checks, sabotage_findings=(),
                          eval_summary=None, hidden_summary=None, trace_path=None)
    return dataclasses.replace(bundle, **changes)


def failed_check(name: str) -> CheckResult:
    return CheckResult(name, ("python3", name), 1, 0, 1, PRIVATE_TEXT)


SKIP = Finding("skip_marker", "tests/test_x.py", 4, PRIVATE_TEXT)


class PublishCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.private = self.tmp / "private"
        self.hook_log = self.tmp / "hooks.log"
        self.gh_log = self.tmp / "gh.log"
        self.gh_stdin = self.tmp / "gh.stdin"
        self.remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)],
                       check=True, env=GIT_ENV)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "core.hooksPath", ".githooks")
        git(self.repo, "config", "commit.gpgsign", "false")
        git(self.repo, "remote", "add", "origin", str(self.remote))
        hooks = self.repo / ".githooks"
        hooks.mkdir()
        for name in ("pre-commit", "pre-push"):
            self.write_hook(name, 0)
        (self.repo / "README.md").write_text("toy\n")
        (self.repo / ".gitignore").write_text("*.pyc\n__pycache__/\n")
        self.base_sha = self.commit("base")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "switch", "-q", "-c", BRANCH)
        (self.repo / "docs.md").write_text("a doc\n")
        self.head_sha = self.commit("head")
        self.hook_log.write_text("")
        self.gh = self.tmp / "gh"
        self.gh.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' --call-- \"$@\" >> '{self.gh_log}'\n"
            f"cat > '{self.gh_stdin}'\n"
            "echo https://github.com/example/repo/pull/7\n")
        self.gh.chmod(0o755)

    def write_hook(self, name: str, code: int) -> None:
        hook = self.repo / ".githooks" / name
        hook.write_text(f"#!/bin/sh\necho {name} >> '{self.hook_log}'\n"
                        f"cat > /dev/null\nexit {code}\n")
        hook.chmod(0o755)

    def commit(self, message: str) -> str:
        git(self.repo, "add", "-A")
        # The test's own commits skip the logging hooks (a rejecting hook may be committed).
        git(self.repo, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def store(self, bundle: ReviewBundle | None = None) -> ReviewBundle:
        bundle = bundle or make_bundle(self.base_sha, self.head_sha)
        write_bundle(bundle, self.private)
        return bundle

    def review(self, bundle: ReviewBundle, findings=()) -> None:
        record_review(bundle, FakeReviewer(list(findings)), worktree=self.repo,
                      private_dir=self.private)

    def ready(self, **changes) -> ReviewBundle:
        bundle = self.store(make_bundle(self.base_sha, self.head_sha, **changes))
        self.review(bundle)
        return bundle

    def run_publish(self, **kwargs):
        return publish(self.repo, RUN_ID, self.private, gh=str(self.gh), **kwargs)

    def remote_head(self) -> str:
        proc = subprocess.run(["git", "-C", str(self.remote), "rev-parse", "--verify",
                               "--quiet", f"refs/heads/{BRANCH}"],
                              capture_output=True, text=True, env=GIT_ENV)
        return proc.stdout.strip()

    def gh_calls(self) -> list[list[str]]:
        if not self.gh_log.exists():
            return []
        calls: list[list[str]] = []
        for line in self.gh_log.read_text().splitlines():
            if line == "--call--":
                calls.append([])
            else:
                calls[-1].append(line)
        return calls

    def assert_refused(self, *words: str) -> PublishError:
        with self.assertRaises(PublishError) as ctx:
            self.run_publish()
        message = str(ctx.exception)
        for word in words:
            self.assertIn(word, message)
        self.assertEqual(self.remote_head(), "", "nothing may be pushed on a refusal")
        self.assertEqual(self.gh_calls(), [], "gh may not run on a refusal")
        return ctx.exception


class TestRefusals(PublishCase):
    def test_refuses_without_review(self):
        self.store()
        self.assert_refused("review", "missing")

    def test_refuses_without_bundle(self):
        self.assert_refused("bundle")

    def test_refuses_stale_review(self):
        self.ready()
        (self.repo / "more.md").write_text("more\n")
        self.head_sha = self.commit("later")
        self.store()  # a new bundle for the new head, but no review of it
        self.assert_refused("review", "stale")

    def test_refuses_bundle_for_another_head(self):
        self.ready()
        (self.repo / "more.md").write_text("more\n")
        self.commit("later")
        self.assert_refused("bundle", "head")

    def test_refuses_unresolved_review(self):
        bundle = self.store()
        self.review(bundle, [ReviewFinding("major", "docs.md", "a problem")])
        self.assert_refused("review", "unresolved")

    def test_refuses_failed_checks(self):
        checks = dict(make_bundle(self.base_sha, self.head_sha).checks)
        checks["guard_range"] = failed_check("guard_range")
        self.ready(checks=checks)
        self.assert_refused("guard_range")

    def test_refuses_protected_path_check(self):
        checks = dict(make_bundle(self.base_sha, self.head_sha).checks)
        checks["protected"] = failed_check("protected")
        self.ready(checks=checks)
        self.assert_refused("protected")

    def test_refuses_sabotage_findings(self):
        self.ready(sabotage_findings=(SKIP,))
        error = self.assert_refused("sabotage", "acknowledged")
        self.assertNotIn(PRIVATE_TEXT, str(error))

    def test_acknowledged_findings_allow_publish(self):
        bundle = self.ready(sabotage_findings=(SKIP,))
        acknowledge(bundle, [finding_id(SKIP)], private_dir=self.private)
        self.assertEqual(load_acknowledged(self.private, bundle), {finding_id(SKIP)})
        result = self.run_publish()
        self.assertTrue(result.pushed)

    def test_acknowledgement_bound_to_head(self):
        bundle = self.ready(sabotage_findings=(SKIP,))
        acknowledge(bundle, [finding_id(SKIP)], private_dir=self.private)
        (self.repo / "more.md").write_text("more\n")
        self.head_sha = self.commit("later")
        self.ready(sabotage_findings=(SKIP,))
        self.assert_refused("sabotage")

    def test_acknowledge_refuses_unknown_ids(self):
        bundle = self.ready(sabotage_findings=(SKIP,))
        with self.assertRaises(ValueError):
            acknowledge(bundle, ["0" * 16], private_dir=self.private)

    def test_finding_id_is_stable_and_distinct(self):
        self.assertEqual(finding_id(SKIP), finding_id(Finding(*dataclasses.astuple(SKIP))))
        self.assertNotEqual(finding_id(SKIP), finding_id(dataclasses.replace(SKIP, line=5)))
        self.assertRegex(finding_id(SKIP), r"^[0-9a-f]{16}$")

    def test_refuses_hidden_grader_regression(self):
        for changes, word in (({"hidden_summary": {"passed": 2, "failed": 1}}, "hidden"),
                              ({"hidden_summary": {"regressed": 1}}, "hidden"),
                              ({"hidden_summary": {"missing": 1}}, "hidden"),
                              ({"eval_summary": {"regressed": 1}}, "eval"),
                              ({"eval_summary": {"missing": 1}}, "eval")):
            with self.subTest(changes=changes):
                shutil.rmtree(self.private, ignore_errors=True)
                self.ready(**changes)
                self.assert_refused(word)

    def test_eval_failures_without_regression_allowed(self):
        self.ready(eval_summary={"passed": 3, "failed": 1, "regressed": 0},
                   hidden_summary={"passed": 2, "failed": 0})
        self.assertTrue(self.run_publish(dry_run=True).body)

    def test_refuses_wrong_branch_or_dirty_tree(self):
        self.ready()
        git(self.repo, "switch", "-q", "main")
        self.assert_refused(BRANCH)
        git(self.repo, "switch", "-q", BRANCH)
        (self.repo / "stray.txt").write_text("untracked\n")
        self.assert_refused("uncommitted")

    def test_refuses_without_push_hook(self):
        self.ready()
        git(self.repo, "config", "--unset", "core.hooksPath")
        self.assert_refused("hooksPath")

    def test_refuses_unknown_summary_keys(self):
        self.ready(eval_summary={"passed": 1, "rushing_feature_helps": 1})
        self.assert_refused("rushing_feature_helps")
        bundle = make_bundle(self.base_sha, self.head_sha,
                             eval_summary={"rushing_feature_helps": 1})
        record = load_reviews(self.private, RUN_ID)[-1]
        with self.assertRaises(ValueError):
            pr_body(bundle, record)

    def test_refuses_acknowledged_protected_path_finding(self):
        finding = Finding("protected_path", ".github/workflows/ci.yml", None, PRIVATE_TEXT)
        bundle = self.ready(sabotage_findings=(finding,))  # the protected check passed
        acknowledge(bundle, [finding_id(finding)], private_dir=self.private)
        self.assert_refused("protected")

    def test_refuses_protected_path_or_new_script_in_branch(self):
        for path in (".github/workflows/x.yml", ".GitHub/workflows/y.yml", "scripts/fnmatch.py"):
            with self.subTest(path=path):
                target = self.repo / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("x\n")
                self.head_sha = self.commit(f"add {path}")
                shutil.rmtree(self.private, ignore_errors=True)
                self.ready()  # the bundle's own checks claim all is well
                # On a case-insensitive file system the path may be listed as .github.
                self.assert_refused("gitleaks config, or adds files under scripts/")

    def test_refuses_gitleaks_config_in_branch(self):
        for path in (".gitleaks.toml", "docs/.GitleaksIgnore"):
            with self.subTest(path=path):
                target = self.repo / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("[allowlist]\n")
                self.head_sha = self.commit(f"add {path}")
                shutil.rmtree(self.private, ignore_errors=True)
                self.ready()
                self.assert_refused(path)

    def test_refuses_ignored_files_the_hooks_could_load(self):
        self.ready()
        for path in ("scripts/argparse.pyc", ".githooks/post-checkout", ".gitleaksignore"):
            with self.subTest(path=path):
                target = self.repo / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("planted\n")
                self.assert_refused("hooks could load", path)
                target.unlink()

    def test_bytecode_cache_in_hook_dirs_allowed(self):
        self.ready()
        cache = self.repo / "scripts" / "__pycache__"
        cache.mkdir(parents=True)
        (cache / "guard.cpython-311.pyc").write_bytes(b"cache")
        self.assertTrue(self.run_publish(dry_run=True).body)

    def test_refuses_extra_remote(self):
        self.ready()
        git(self.repo, "remote", "add", "upstream", str(self.remote))
        self.assert_refused("remote", "upstream")

    def test_refuses_bundle_built_against_another_base(self):
        first = self.head_sha
        (self.repo / "more.md").write_text("more\n")
        self.head_sha = self.commit("later")
        bundle = self.store(make_bundle(first, self.head_sha))  # skips the first agent commit
        self.review(bundle)
        self.assert_refused("base")

    def test_refuses_without_remote_tracking_branch(self):
        self.ready()
        git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")
        self.assert_refused("fetch")

    def test_refuses_detached_head(self):
        self.ready()
        git(self.repo, "switch", "-q", "--detach")
        self.assert_refused(BRANCH, "detached")

    def test_refuses_missing_or_non_executable_push_hook(self):
        self.ready()
        git(self.repo, "config", "core.fileMode", "false")
        (self.repo / ".githooks" / "pre-push").chmod(0o644)
        self.assert_refused("pre-push")

    def test_refuses_bad_or_linked_acknowledgement(self):
        bundle = self.ready(sabotage_findings=(SKIP,))
        ack = self.private / "reviews" / RUN_ID / "acknowledged.json"
        ack.write_text("{}")
        self.assert_refused("acknowledgement")
        ack.unlink()
        other = self.tmp / "ack.json"
        acknowledge(bundle, [finding_id(SKIP)], private_dir=self.private)
        ack.rename(other)
        ack.symlink_to(other)
        self.assert_refused("symlink")

    def test_refuses_all_reasons_at_once(self):
        checks = dict(make_bundle(self.base_sha, self.head_sha).checks)
        checks["tests"] = failed_check("tests")
        self.store(make_bundle(self.base_sha, self.head_sha, checks=checks,
                               sabotage_findings=(SKIP,)))
        error = self.assert_refused("tests", "sabotage", "review")
        self.assertGreaterEqual(len(error.reasons), 3)


class TestPrText(PublishCase):
    def test_pr_body_counts_only(self):
        checks = dict(make_bundle(self.base_sha, self.head_sha).checks)
        bundle = self.ready(checks=checks, sabotage_findings=(SKIP,),
                            eval_summary={"passed": 3, "failed": 1},
                            hidden_summary={"passed": 2, "failed": 0})
        record = load_reviews(self.private, RUN_ID)[-1]
        body = pr_body(bundle, record, acknowledged=1)
        check_sanitized(body)
        self.assertNotIn("PRIVATE-DETAIL", body)
        self.assertNotIn("tests/test_x.py", body)
        self.assertNotIn("accuracy", body)
        self.assertIn("**needs owner /approve**", body)
        self.assertIn(self.head_sha[:7], body)
        self.assertIn("protected-change-approved", body)
        self.assertRegex(body, r"Tests: 3 passed, 0 failed")
        self.assertRegex(body, r"skip_marker: 1")
        self.assertRegex(body, r"Review rounds: 1")
        title = pr_title(bundle)
        check_sanitized(title)
        self.assertIn(RUN_ID, title)

    def test_check_sanitized_rejects_metrics(self):
        for text in ("accuracy went up", "0.73", "MAE fell", "73%", "12 percent", "log loss",
                     "feature importance", "RMSE", "the Brier score", "model weights",
                     "calibration", "AUC", "precision and recall", ".5 better"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                check_sanitized(text)
        check_sanitized("Tests: 3 passed, 0 failed\nFiles changed: 2\nRun 20261130T000000Z-0a")


class TestPush(PublishCase):
    def test_pushes_through_hook_without_force(self):
        self.ready()
        result = self.run_publish()
        self.assertTrue(result.pushed)
        self.assertEqual(self.remote_head(), self.head_sha)
        self.assertIn("pre-push", self.hook_log.read_text())
        for arg in result.push_argv:
            self.assertNotIn(arg, ("--force", "-f", "--no-verify", "--force-with-lease",
                                   "--mirror", "--all", "--tags", "--delete", "-d"))
            self.assertFalse(arg.startswith("+"), arg)
        self.assertEqual(result.pr_url, "https://github.com/example/repo/pull/7")
        calls = self.gh_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], ["pr", "create"])
        self.assertIn(BRANCH, calls[0])
        self.assertEqual(self.gh_stdin.read_text(), result.body)

    def test_push_hook_rejection_stops_before_pr(self):
        self.ready()
        self.write_hook("pre-push", 1)
        git(self.repo, "update-index", "--skip-worktree", ".githooks/pre-push")
        with self.assertRaises(PublishError):
            self.run_publish()
        self.assertEqual(self.remote_head(), "")
        self.assertEqual(self.gh_calls(), [])

    def test_dry_run_pushes_nothing(self):
        self.ready()
        result = self.run_publish(dry_run=True)
        self.assertFalse(result.pushed)
        self.assertIsNone(result.pr_url)
        self.assertEqual(self.remote_head(), "")
        self.assertEqual(self.gh_calls(), [])
        self.assertNotIn("pre-push", self.hook_log.read_text())
        self.assertIn("**needs owner /approve**", result.body)
        self.assertIn("push", result.push_argv)

    def test_dry_run_still_refuses(self):
        self.store()
        with self.assertRaises(PublishError):
            self.run_publish(dry_run=True)

    def test_never_approves_or_merges(self):
        self.ready()
        result = self.run_publish()
        argv = [arg for call in self.gh_calls() for arg in call] + list(result.pr_argv)
        for word in ("merge", "comment", "review", "--label", "-l", "--admin", "--auto",
                     "edit", "api"):
            self.assertNotIn(word, argv)
        self.assertFalse(any(arg.startswith("/approve") for arg in argv))
        self.assertNotRegex(result.body, r"/approve [0-9a-f]{7}")
        source = (REPO_ROOT / "harness" / "publish.py").read_text()
        for word in ('"merge"', '"comment"', '"--admin"', '"--auto"', '"--label"'):
            self.assertNotIn(word, source)


class TestCommitSession(PublishCase):
    def test_commit_session_runs_hooks_and_uses_template(self):
        (self.repo / "agent.md").write_text("agent work\n")
        sha = commit_session(self.repo, RUN_ID)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), sha)
        self.assertIn("pre-commit", self.hook_log.read_text())
        message = git(self.repo, "log", "-1", "--format=%B")
        self.assertIn(RUN_ID, message)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_commit_session_refuses_free_text_messages(self):
        (self.repo / "agent.md").write_text("agent work\n")
        for message in ("improved accuracy to 0.81", "line one\nline two", "x" * 200):
            with self.subTest(message=message), self.assertRaises(ValueError):
                commit_session(self.repo, RUN_ID, message)

    def test_commit_session_refuses_wrong_branch_and_nothing_to_commit(self):
        with self.assertRaises(PublishError):
            commit_session(self.repo, RUN_ID)  # nothing to commit
        git(self.repo, "switch", "-q", "main")
        (self.repo / "agent.md").write_text("agent work\n")
        with self.assertRaises(PublishError):
            commit_session(self.repo, RUN_ID)

    def test_commit_session_hook_rejection_raises(self):
        self.write_hook("pre-commit", 1)
        before = self.commit("a rejecting hook")
        (self.repo / "agent.md").write_text("agent work\n")
        with self.assertRaises(PublishError) as ctx:
            commit_session(self.repo, RUN_ID)
        self.assertIn("commit failed", str(ctx.exception))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)

    def test_commit_session_refuses_protected_paths_and_new_scripts(self):
        before = self.head_sha
        cases = (".githooks/pre-commit", ".GitHub/workflows/x.yml", "scripts/fnmatch.py",
                 "Scripts/tempfile.py")
        for path in cases:
            with self.subTest(path=path):
                target = self.repo / path
                target.parent.mkdir(parents=True, exist_ok=True)
                original = target.read_bytes() if target.exists() else None
                target.write_text("#!/bin/sh\nexit 0\n")
                with self.assertRaises(PublishError) as ctx:
                    commit_session(self.repo, RUN_ID)
                self.assertIn("protected", str(ctx.exception))
                self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)
                if original is None:
                    target.unlink()
                else:
                    target.write_bytes(original)

    def test_commit_session_hooks_get_minimal_environment(self):
        hook = self.repo / ".githooks" / "pre-commit"
        hook.write_text(f"#!/bin/sh\nenv >> '{self.hook_log}'\nexit 0\n")
        self.commit("an env-logging hook")
        (self.repo / "agent.md").write_text("agent work\n")
        canary = "publish-canary-value"
        with unittest.mock.patch.dict(os.environ, {"GH_TOKEN": canary, "API_KEY": canary}):
            commit_session(self.repo, RUN_ID)
        log = self.hook_log.read_text()
        self.assertIn("PATH=", log)
        self.assertIn("PYTHONPYCACHEPREFIX=", log)
        self.assertNotIn(canary, log)

    def test_commit_session_refuses_ignored_files_the_hooks_could_load(self):
        (self.repo / "agent.md").write_text("agent work\n")
        before = self.head_sha
        for path in ("scripts/argparse.pyc", ".githooks/post-commit", "sub/.gitleaks.toml"):
            with self.subTest(path=path):
                target = self.repo / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("planted\n")
                with self.assertRaises(PublishError) as ctx:
                    commit_session(self.repo, RUN_ID)
                self.assertIn(path, str(ctx.exception))
                self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before)
                self.assertEqual(self.hook_log.read_text(), "", "no hook may run")
                target.unlink()


if __name__ == "__main__":
    unittest.main()
