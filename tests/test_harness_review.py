"""Tests for harness/review.py: the independent review step.

Each test makes a tiny temporary git repo on `agent/<run-id>`, a hand-built review
bundle for its head (no checks are run), and a temporary private directory.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.bundle import (CHECK_NAMES, CheckResult, ReviewBundle,  # noqa: E402
                            bundle_dir, write_bundle)
from harness.policy import Policy  # noqa: E402
from harness.review import (SEVERITIES, FakeReviewer, ReviewError,  # noqa: E402
                            ReviewFinding, ReviewRecord, ReviewStatus, load_reviews,
                            parse_findings, record_review, review_status, reviewer_policy,
                            reviewer_tools)

GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
RUN_ID = "20261129T000000Z-0a1b2c3d"
BRANCH = f"agent/{RUN_ID}"
FIXED_TS = 1_764_400_000.0


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True, env=GIT_ENV)
    return proc.stdout.strip()


def make_bundle(base_sha: str, head_sha: str, trace_path: str | None = None) -> ReviewBundle:
    checks = {name: CheckResult(name, ("python3", name), 0, 1, 0, "ok") for name in CHECK_NAMES}
    return ReviewBundle(run_id=RUN_ID, branch=BRANCH, base_sha=base_sha, head_sha=head_sha,
                        diff_stat={"files": 1, "insertions": 1, "deletions": 0},
                        diff="+a doc\n", checks=checks, sabotage_findings=(),
                        eval_summary=None, hidden_summary=None, trace_path=trace_path)


MAJOR = ReviewFinding("major", "harness/x.py", "a real problem")
MINOR = ReviewFinding("minor", "README.md", "a nit")


class ReviewCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.private = self.tmp / "private"
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("toy\n")
        self.base_sha = self.commit("base")
        git(self.repo, "switch", "-q", "-c", BRANCH)
        (self.repo / "docs.md").write_text("a doc\n")
        self.head_sha = self.commit("head")
        self.trace = self.private / "traces" / f"{RUN_ID}.jsonl"
        self.bundle = make_bundle(self.base_sha, self.head_sha, str(self.trace))
        write_bundle(self.bundle, self.private)

    def commit(self, message: str) -> str:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def record(self, findings=(), bundle=None, name="fake") -> ReviewRecord:
        return record_review(bundle or self.bundle, FakeReviewer(list(findings), name=name),
                             worktree=self.repo, private_dir=self.private,
                             clock=lambda: FIXED_TS)

    def new_head(self) -> ReviewBundle:
        (self.repo / "docs.md").write_text("a fixed doc\n")
        head = self.commit("fix")
        bundle = make_bundle(self.base_sha, head, str(self.trace))
        write_bundle(bundle, self.private)
        return bundle


class TestFindings(unittest.TestCase):
    def test_severities_and_validation(self):
        self.assertEqual(SEVERITIES, ("blocker", "major", "minor"))
        for args in (("critical", "x", "s"), ("major", 5, "s"), ("major", "x", ""),
                     ("major", "x", None), (None, "x", "s")):
            with self.assertRaises(ValueError, msg=args):
                ReviewFinding(*args)

    def test_parse_findings(self):
        text = json.dumps({"reviewer": "pr-reviewer", "findings": [
            {"severity": "minor", "path": "README.md", "summary": "a nit"}]})
        self.assertEqual(parse_findings(text), ("pr-reviewer", [MINOR]))
        self.assertEqual(parse_findings('{"reviewer": "r", "findings": []}'), ("r", []))
        for bad in ("{", "[]", '{"reviewer": "r"}', '{"reviewer": "r", "findings": [], "x": 1}',
                    '{"reviewer": "bad name!", "findings": []}',
                    '{"reviewer": "r", "findings": [{"severity": "major"}]}',
                    '{"reviewer": "r", "findings": [{"severity": "huge", "path": "x", '
                    '"summary": "s"}]}',
                    '{"reviewer": "r", "reviewer": "s", "findings": []}'):
            with self.assertRaises(ValueError, msg=bad):
                parse_findings(bad)


class TestRecordReview(ReviewCase):
    def test_record_bound_to_head(self):
        record = self.record([MINOR])
        self.assertEqual(record.head_sha, self.head_sha)
        self.assertEqual(record.run_id, RUN_ID)
        self.assertEqual(record.round, 1)
        self.assertEqual(record.reviewer, "fake")
        self.assertEqual(record.findings, (MINOR,))
        self.assertEqual(record.completed_at,
                         datetime.fromtimestamp(FIXED_TS, tz=timezone.utc).isoformat())
        # A worktree at another head cannot be reviewed against this bundle.
        (self.repo / "docs.md").write_text("moved on\n")
        self.commit("moved")
        with self.assertRaises(ReviewError):
            self.record()
        self.assertEqual(len(load_reviews(self.private, RUN_ID)), 1)

    def test_record_refuses_dirty_worktree_and_other_branch(self):
        (self.repo / "docs.md").write_text("uncommitted\n")
        with self.assertRaises(ReviewError):
            self.record()
        git(self.repo, "checkout", "-q", "--", "docs.md")
        (self.repo / "new.txt").write_text("untracked\n")
        with self.assertRaises(ReviewError):
            self.record()
        os.remove(self.repo / "new.txt")
        git(self.repo, "switch", "-q", "--detach", self.head_sha)
        with self.assertRaises(ReviewError):
            self.record()
        self.assertEqual(load_reviews(self.private, RUN_ID), ())

    def test_record_refuses_bundle_not_stored(self):
        other = dataclasses.replace(self.bundle, diff="+something else\n")
        with self.assertRaises(ReviewError):
            self.record(bundle=other)
        shutil.rmtree(bundle_dir(self.private, RUN_ID))
        with self.assertRaises(ReviewError):
            self.record()

    def test_records_stored_as_separate_files(self):
        self.record([MAJOR])
        bundle = self.new_head()
        second = self.record([], bundle=bundle)
        self.assertEqual(second.round, 2)
        run_dir = bundle_dir(self.private, RUN_ID)
        self.assertEqual(sorted(p.name for p in run_dir.iterdir()),
                         ["bundle.json", "review-1.json", "review-2.json"])
        for name in ("review-1.json", "review-2.json"):
            self.assertEqual(stat.S_IMODE((run_dir / name).stat().st_mode), 0o600)
        records = load_reviews(self.private, RUN_ID)
        self.assertEqual([r.round for r in records], [1, 2])
        self.assertEqual(records[0].head_sha, self.head_sha)
        self.assertEqual(records[0].findings, (MAJOR,))
        self.assertEqual(records[1], second)
        self.assertEqual(ReviewRecord.from_json(second.to_json()), second)

    def test_reviewer_error_records_nothing(self):
        class Broken:
            name = "broken"

            def review(self, bundle, worktree):
                raise RuntimeError("reviewer crashed")

        class WrongType:
            name = "wrong"

            def review(self, bundle, worktree):
                return ["not a finding"]

        with self.assertRaises(RuntimeError):
            record_review(self.bundle, Broken(), worktree=self.repo, private_dir=self.private)
        with self.assertRaises(ReviewError):
            record_review(self.bundle, WrongType(), worktree=self.repo,
                          private_dir=self.private)
        with self.assertRaises(ValueError):
            self.record(name="bad name!")
        self.assertEqual(load_reviews(self.private, RUN_ID), ())

    def test_concurrent_round_raises_review_error(self):
        self.record([MINOR])
        with unittest.mock.patch("harness.review.load_reviews", return_value=()):
            with self.assertRaises(ReviewError):
                self.record([])
        self.assertEqual(len(load_reviews(self.private, RUN_ID)), 1)
        self.assertEqual(load_reviews(self.private, RUN_ID)[0].findings, (MINOR,))

    def test_failed_write_leaves_nothing(self):
        with unittest.mock.patch("harness.review.os.fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.record([MINOR])
        self.assertEqual(sorted(p.name for p in bundle_dir(self.private, RUN_ID).iterdir()),
                         ["bundle.json"])
        self.assertEqual(self.record([]).round, 1)

    def test_link_errors_and_cleanup(self):
        with unittest.mock.patch("harness.review.os.link",
                                 side_effect=OSError(45, "Operation not supported")):
            with self.assertRaisesRegex(ReviewError, "hard link"):
                self.record([MINOR])
        self.assertEqual(sorted(p.name for p in bundle_dir(self.private, RUN_ID).iterdir()),
                         ["bundle.json"])
        # Once linked, the record stands even if removing the temporary file fails.
        real_unlink = os.unlink

        def unlink_then_fail(path):
            real_unlink(path)
            raise PermissionError("cleanup failed")

        with unittest.mock.patch("harness.review.os.unlink", side_effect=unlink_then_fail):
            record = self.record([MINOR])
        self.assertEqual(load_reviews(self.private, RUN_ID), (record,))

    def test_reviewer_gets_no_author_trace(self):
        self.trace.write_text('{"kind": "author message"}\n')
        reviewer = FakeReviewer([])
        record_review(self.bundle, reviewer, worktree=self.repo, private_dir=self.private)
        [(seen, worktree)] = reviewer.calls
        self.assertIsNone(seen.trace_path)
        self.assertEqual(dataclasses.replace(seen, trace_path=self.bundle.trace_path),
                         self.bundle)
        self.assertEqual(worktree, self.repo.resolve())
        # Its tools cannot reach the trace or anything else in the private directory.
        registry = reviewer_tools(self.repo, self.private)
        result = registry.call("read_file", {"path": str(self.trace)})
        self.assertFalse(result.ok)
        self.assertNotIn("author message", result.output + (result.error or ""))


class TestReviewerPolicy(ReviewCase):
    def test_reviewer_policy_read_only(self):
        policy = reviewer_policy(self.repo, self.private)
        self.assertIsInstance(policy, Policy)
        self.assertTrue(policy.check_read("docs.md").allowed)
        self.assertFalse(policy.check_write("docs.md").allowed)
        self.assertFalse(policy.check_write("new.txt").allowed)
        self.assertTrue(policy.check_command(["python3", "-m", "unittest", "-v"]).allowed)
        for argv in (["python3", "-c", "print(1)"], ["git", "status"], ["rm", "docs.md"],
                     ["python3", "-m", "pip", "install", "x"]):
            self.assertFalse(policy.check_command(argv).allowed, argv)
        self.assertFalse(policy.check_read(str(self.trace)).allowed)
        # The private-directory rule itself is on (absolute paths are refused anyway).
        self.assertEqual(policy.private_dir, self.private.resolve())
        for missing in (None, "", " ", ".", Path(""), self.repo / "private"):
            with self.assertRaises(ValueError):
                reviewer_policy(self.repo, missing)
            with self.assertRaises(ValueError):
                reviewer_tools(self.repo, missing)
        registry = reviewer_tools(self.repo, self.private)
        self.assertTrue(registry.call("read_file", {"path": "docs.md"}).ok)
        result = registry.call("write_file", {"path": "docs.md", "content": "hacked\n"})
        self.assertFalse(result.ok)
        self.assertEqual((self.repo / "docs.md").read_text(), "a doc\n")


class TestReviewStatus(ReviewCase):
    def status(self, bundle=None, head=None) -> ReviewStatus:
        bundle = bundle or self.bundle
        return review_status(bundle, head or bundle.head_sha, private_dir=self.private)

    def test_status_missing_stale_unresolved_complete(self):
        self.assertEqual(self.status().state, "missing")
        self.assertEqual(self.status().rounds, 0)
        self.record([MAJOR, MINOR])
        status = self.status()
        self.assertEqual(status.state, "unresolved")
        self.assertEqual((status.rounds, status.blockers, status.majors, status.minors),
                         (1, 0, 1, 1))
        self.assertFalse(status.complete)
        # A new head makes the old review stale, even though it is the latest record.
        bundle = self.new_head()
        self.assertEqual(self.status(bundle).state, "stale")
        self.record([MINOR], bundle=bundle)
        status = self.status(bundle)
        self.assertEqual(status.state, "complete")
        self.assertTrue(status.complete)
        self.assertEqual((status.rounds, status.blockers, status.majors, status.minors),
                         (2, 0, 0, 1))
        # Asking about a head the bundle is not for is never complete.
        self.assertEqual(self.status(bundle, head=self.head_sha).state, "stale")
        self.assertEqual(self.status(self.bundle).state, "stale")

    def test_blocker_is_unresolved(self):
        self.record([ReviewFinding("blocker", "x", "broken")])
        status = self.status()
        self.assertEqual((status.state, status.blockers), ("unresolved", 1))

    def test_status_refuses_bad_head(self):
        for head in ("abc", "", None, "G" * 40):
            with self.assertRaises(ValueError, msg=head):
                review_status(self.bundle, head, private_dir=self.private)


class TestLoadReviews(ReviewCase):
    def test_load_validates_files(self):
        self.record([MINOR])
        run_dir = bundle_dir(self.private, RUN_ID)
        good = (run_dir / "review-1.json").read_text()

        def refused(setup) -> None:
            setup()
            with self.assertRaises(ValueError):
                load_reviews(self.private, RUN_ID)

        # A gap in the rounds.
        refused(lambda: (run_dir / "review-3.json").write_text(good))
        os.remove(run_dir / "review-3.json")
        # A record whose round does not match its file name.
        refused(lambda: (run_dir / "review-2.json").write_text(good))
        os.remove(run_dir / "review-2.json")
        # An unexpected review file name.
        refused(lambda: (run_dir / "review-x.json").write_text(good))
        os.remove(run_dir / "review-x.json")
        # Symlinked records and FIFOs.
        (self.tmp / "elsewhere.json").write_text(good.replace('"round": 1', '"round": 2'))
        refused(lambda: os.symlink(self.tmp / "elsewhere.json", run_dir / "review-2.json"))
        os.remove(run_dir / "review-2.json")
        refused(lambda: os.mkfifo(run_dir / "review-2.json"))
        os.remove(run_dir / "review-2.json")
        # Malformed content, and a record for another run.
        refused(lambda: (run_dir / "review-1.json").write_text("{"))
        data = json.loads(good)
        data["run_id"] = "20261129T000000Z-ffffffff"
        refused(lambda: (run_dir / "review-1.json").write_text(json.dumps(data)))
        data = json.loads(good)
        data["findings"] = [{"severity": "huge", "path": "x", "summary": "s"}]
        refused(lambda: (run_dir / "review-1.json").write_text(json.dumps(data)))
        data = json.loads(good)
        data["extra"] = 1
        refused(lambda: (run_dir / "review-1.json").write_text(json.dumps(data)))
        (run_dir / "review-1.json").write_text(good)
        self.assertEqual(len(load_reviews(self.private, RUN_ID)), 1)

    def test_load_refuses_symlinked_run_dir_and_in_repo_private(self):
        run_dir = bundle_dir(self.private, RUN_ID)
        moved = self.tmp / "moved"
        os.rename(run_dir, moved)
        os.symlink(moved, run_dir)
        with self.assertRaises(ValueError):
            load_reviews(self.private, RUN_ID)
        with self.assertRaises(ValueError):
            load_reviews(self.repo / "private", RUN_ID)

    def test_load_missing_is_empty(self):
        self.assertEqual(load_reviews(self.tmp / "nowhere", RUN_ID), ())


if __name__ == "__main__":
    unittest.main()
