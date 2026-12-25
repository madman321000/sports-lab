"""Tests for research/modeling/logbook.py: append-only run facts in the private notes."""

from __future__ import annotations

import copy
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from research.modeling.logbook import record

REPO_ROOT = Path(__file__).resolve().parent.parent
GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def make_summary(**changes):
    summary = {
        "model_id": "m2-lgbm-1",
        "seasons": (2022, 2023),
        "method": "gradient_boosting",
        "parameters": {"learning_rate": 0.1, "trees": 200},
        "retrain": "weekly",
        "official": True,
        "outcomes": [
            {"position": "WR", "stat": "receptions", "outcome": "beat"},
            {"position": "QB", "stat": "passing_yards", "outcome": "shortfall"},
            {"position": "QB", "stat": "passing_tds", "outcome": "beat"},
        ],
    }
    summary.update(changes)
    return summary


def git_status():
    return subprocess.run(["git", "-C", str(REPO_ROOT), "status", "--porcelain"],
                          check=True, capture_output=True, text=True, env=GIT_ENV).stdout


class TestLogbook(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.private = self.tmp / "private"

    def test_log_appends_never_rewrites(self):
        log, methods = record(make_summary(), self.private)
        before = log.read_bytes()
        record(make_summary(model_id="m2-lgbm-2"), self.private)
        after = log.read_bytes()
        self.assertTrue(after.startswith(before))
        self.assertGreater(len(after), len(before))
        self.assertTrue(methods.is_file())

    def test_paths_are_in_notes(self):
        log, methods = record(make_summary(), self.private)
        self.assertEqual(log, self.private / "notes" / "TRAINING_LOG.md")
        self.assertEqual(methods, self.private / "notes" / "METHODS.md")

    def test_methods_entry_added_once_per_model_and_range(self):
        log, methods = record(make_summary(), self.private)
        first = (log.read_bytes(), methods.read_bytes())
        record(make_summary(), self.private)
        self.assertEqual((log.read_bytes(), methods.read_bytes()), first)
        record(make_summary(seasons=(2024, 2024)), self.private)
        self.assertTrue(log.read_bytes().startswith(first[0]))
        self.assertGreater(len(log.read_bytes()), len(first[0]))
        self.assertTrue(methods.read_bytes().startswith(first[1]))
        self.assertGreater(len(methods.read_bytes()), len(first[1]))

    def test_logbook_stays_in_private_dir(self):
        before = git_status()
        inside_repo = REPO_ROOT / "tmp_logbook_private"
        with self.assertRaises(ValueError):
            record(make_summary(), inside_repo)
        self.assertFalse(inside_repo.exists())
        work = self.tmp / "work"
        work.mkdir()
        subprocess.run(["git", "-C", str(work), "init", "-q"], check=True,
                       capture_output=True, env=GIT_ENV)
        with self.assertRaises(ValueError):
            record(make_summary(), work / "private")
        self.assertFalse((work / "private").exists())
        record(make_summary(), self.private)
        self.assertEqual(git_status(), before)

    def test_shortfall_recorded_in_methods(self):
        _, methods = record(make_summary(seasons=(2021, 2021), outcomes=[
            {"position": "QB", "stat": "passing_yards", "outcome": "beat"}]), self.private)
        record(make_summary(), self.private)
        text = methods.read_text(encoding="utf-8")
        self.assertIn("- QB passing_yards: shortfall", text)
        self.assertIn("- QB passing_yards: beat", text)
        self.assertIn("- WR receptions: beat", text)

    def test_shortfall_recorded_when_only_outcome(self):
        _, methods = record(make_summary(outcomes=[
            {"position": "RB", "stat": "rushing_yards", "outcome": "shortfall"}]), self.private)
        self.assertIn("- RB rushing_yards: shortfall", methods.read_text(encoding="utf-8"))

    def test_invalid_summary_refused_before_any_write(self):
        bad = [
            {k: v for k, v in make_summary().items() if k != "method"},
            dict(make_summary(), extra=1),
            make_summary(model_id="../x"),
            make_summary(model_id=""),
            make_summary(seasons=(2024, 2022)),
            make_summary(seasons=(2022,)),
            make_summary(retrain="daily"),
            make_summary(official="yes"),
            make_summary(parameters=[1]),
            make_summary(outcomes=[{"position": "QB", "stat": "x", "outcome": "win"}]),
            make_summary(outcomes=[{"position": "QB", "stat": "x"}]),
            make_summary(outcomes=[
                {"position": "QB", "stat": "x", "outcome": "beat"},
                {"position": "QB", "stat": "x", "outcome": "shortfall"}]),
            make_summary(method="two\nlines"),
        ]
        for summary in bad:
            with self.subTest(summary=summary):
                with self.assertRaises(ValueError):
                    record(summary, self.private)
                self.assertFalse(self.private.exists())

    def test_file_modes(self):
        log, methods = record(make_summary(), self.private)
        for path in (log, methods):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(log.parent.stat().st_mode), 0o700)

    def test_symlinked_target_refused(self):
        log, _ = record(make_summary(), self.private)
        target = self.tmp / "elsewhere.md"
        target.write_text("x", encoding="utf-8")
        log.unlink()
        log.symlink_to(target)
        with self.assertRaises(ValueError):
            record(make_summary(model_id="other"), self.private)
        self.assertEqual(target.read_text(encoding="utf-8"), "x")

    def test_deterministic_and_sorted(self):
        reordered = make_summary()
        reordered["outcomes"] = list(reversed(reordered["outcomes"]))
        reordered["parameters"] = {"trees": 200, "learning_rate": 0.1}
        a_log, a_methods = record(make_summary(), self.tmp / "a")
        b_log, b_methods = record(reordered, self.tmp / "b")
        self.assertEqual(a_log.read_bytes(), b_log.read_bytes())
        self.assertEqual(a_methods.read_bytes(), b_methods.read_bytes())
        text = a_methods.read_text(encoding="utf-8")
        self.assertLess(text.index("QB passing_tds"), text.index("QB passing_yards"))
        self.assertLess(text.index("QB passing_yards"), text.index("WR receptions"))
        self.assertNotIn("recorded", text)

    def test_timestamp_only_when_passed(self):
        log, _ = record(make_summary(), self.private, timestamp="2026-12-24T10:00:00Z")
        self.assertIn("2026-12-24T10:00:00Z", log.read_text(encoding="utf-8"))

    def test_input_not_mutated(self):
        summary = make_summary()
        snapshot = copy.deepcopy(summary)
        record(summary, self.private)
        self.assertEqual(summary, snapshot)

    def test_entries_hold_summary_facts(self):
        log, methods = record(make_summary(official=False, retrain="per_season"), self.private)
        text = log.read_text(encoding="utf-8")
        self.assertIn("## m2-lgbm-1 2022-2023", text)
        self.assertIn("- official: no", text)
        self.assertIn("- retrain: per_season", text)
        self.assertIn("gradient_boosting", methods.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
