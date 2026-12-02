"""Tests for research/__main__.py: the ingest, validate, and baselines commands.

Every row here is synthetic (made-up players and numbers), written into a temporary
private directory; no real data is read and no network is used (ingest gets a fake
opener).
"""

from __future__ import annotations

import contextlib
import csv
import http.client
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from research.__main__ import main  # noqa: E402
from research.eval.walkforward import HOLDOUT_SEASON  # noqa: E402
from research.nfl.sources import DATASETS, raw_path  # noqa: E402

PRIVATE_ENV = "SPORTS_LAB_PRIVATE_DIR"
PLAYER_WEEK = DATASETS["player_week"]
SCHEDULES = DATASETS["schedules"]
POSITIONS = ("QB", "RB", "WR", "TE")


def write_csv(path: Path, columns: tuple[str, ...], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def player_week_rows(season: int, players: int, weeks: int) -> list[dict]:
    rows = []
    for week in range(1, weeks + 1):
        for p in range(players):
            row = {c: "0" for c in PLAYER_WEEK.required_columns}
            row.update({
                "player_id": f"P{p:04d}", "player_display_name": f"Player {p}",
                "position": POSITIONS[p % 4], "team": f"T{p % 32:02d}",
                "season": str(season), "week": str(week), "season_type": "REG",
                "opponent_team": f"T{(p + 1) % 32:02d}",
                "receiving_yards": str((p * 7 + week * 13 + season) % 120),
                "fantasy_points_ppr": f"{((p * 3 + week * 5) % 30) / 2:.1f}",
            })
            rows.append(row)
    return rows


def schedule_rows(season: int, weeks: int, games: int) -> list[dict]:
    rows = []
    for week in range(1, weeks + 1):
        for g in range(games):
            row = {c: "" for c in SCHEDULES.required_columns}
            row.update({"game_id": f"{season}_{week:02d}_G{g:02d}", "season": str(season),
                        "game_type": "REG", "week": str(week), "gameday": "2020-01-01",
                        "away_team": f"T{2 * g:02d}", "home_team": f"T{2 * g + 1:02d}",
                        "away_score": "20", "home_score": "17", "spread_line": "3.0",
                        "total_line": "44.5"})
            rows.append(row)
    return rows


class FakeResponse:
    def __init__(self, url: str, body: bytes):
        self.url, self.body, self.status, self.offset = url, body, 200, 0

    def read(self, n: int = -1) -> bytes:
        end = len(self.body) if n < 0 else self.offset + n
        chunk = self.body[self.offset:end]
        self.offset += len(chunk)
        return chunk

    def geturl(self) -> str:
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, body: bytes = b"a,b\n1,2\n", fail_on: str | None = None,
                 error: Exception | None = None):
        self.body, self.fail_on = body, fail_on
        self.error = error or OSError("synthetic network failure")
        self.calls: list[str] = []

    def __call__(self, url: str, timeout: float) -> FakeResponse:
        self.calls.append(url)
        if self.fail_on and self.fail_on in url:
            raise self.error
        return FakeResponse(url, self.body)


class CliCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.private = self.tmp / "private"

    def run_main(self, argv: list[str], *, private: bool = True,
                 opener: FakeOpener | None = None) -> tuple[int, str, str]:
        env = {k: v for k, v in os.environ.items() if k != PRIVATE_ENV}
        if private:
            env[PRIVATE_ENV] = str(self.private)
        out, err = io.StringIO(), io.StringIO()
        kwargs = {"opener": opener} if opener is not None else {}
        with mock.patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv, **kwargs)
        return code, out.getvalue(), err.getvalue()

    def write_player_week(self, season: int, players: int = 800, weeks: int = 17,
                          extra: list[dict] | None = None) -> Path:
        path = raw_path(self.private, PLAYER_WEEK, season)
        write_csv(path, PLAYER_WEEK.required_columns,
                  player_week_rows(season, players, weeks) + (extra or []))
        return path

    def write_schedules(self, seasons: list[int]) -> Path:
        path = raw_path(self.private, SCHEDULES, None)
        rows = [r for s in seasons for r in schedule_rows(s, 17, 16)]
        write_csv(path, SCHEDULES.required_columns, rows)
        return path

    def baseline_csvs(self) -> list[Path]:
        return sorted((self.private / "evals" / "baselines").glob("*.csv"))


class IngestTest(CliCase):
    def test_ingest_needs_private_dir(self):
        opener = FakeOpener()
        code, _, err = self.run_main(["ingest", "--seasons", "2023"], private=False,
                                     opener=opener)
        self.assertEqual(code, 2)
        self.assertIn(PRIVATE_ENV, err)
        self.assertEqual(opener.calls, [])

    def test_ingest_uses_fake_opener_in_tests(self):
        opener = FakeOpener()
        code, out, _ = self.run_main(["ingest", "--seasons", "2022-2023"], opener=opener)
        self.assertEqual(code, 0)
        # schedules is one file for all seasons, fetched once; the others per season.
        per_season = [d for d in DATASETS.values() if d.per_season]
        self.assertEqual(len(opener.calls), 1 + 2 * len(per_season))
        self.assertEqual(len(set(opener.calls)), len(opener.calls))
        for ds in per_season:
            for season in (2022, 2023):
                self.assertTrue(raw_path(self.private, ds, season).is_file())
        self.assertTrue(raw_path(self.private, SCHEDULES, None).is_file())
        self.assertIn("player_week 2023", out)

    def test_ingest_datasets_option(self):
        opener = FakeOpener()
        code, _, _ = self.run_main(["ingest", "--seasons", "2023", "--datasets", "player_week"],
                                   opener=opener)
        self.assertEqual(code, 0)
        self.assertEqual(len(opener.calls), 1)
        self.assertIn("stats_player_week_2023", opener.calls[0])

    def test_ingest_stops_on_first_failure(self):
        opener = FakeOpener(fail_on="rosters")
        code, _, err = self.run_main(["ingest", "--seasons", "2023"], opener=opener)
        self.assertEqual(code, 1)
        self.assertIn("rosters", err)
        self.assertTrue(opener.calls[-1].count("roster"))

    def test_ingest_reports_a_truncated_response(self):
        opener = FakeOpener(fail_on="player_week", error=http.client.IncompleteRead(b"x", 10))
        code, _, err = self.run_main(["ingest", "--seasons", "2023"], opener=opener)
        self.assertEqual(code, 1)
        self.assertIn("player_week 2023: FAILED", err)

    def test_bad_seasons_are_usage_errors(self):
        for seasons in ("2024-2023", "abc", "2023-", "1990", "2023-2024-2025", " 2023"):
            with self.subTest(seasons=seasons):
                opener = FakeOpener()
                with contextlib.redirect_stderr(io.StringIO()):
                    code, _, _ = self.run_main(["ingest", "--seasons", seasons], opener=opener)
                self.assertEqual(code, 2)
                self.assertEqual(opener.calls, [])

    def test_unknown_dataset_is_a_usage_error(self):
        opener = FakeOpener()
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                self.run_main(["ingest", "--seasons", "2023", "--datasets", "nope"],
                              opener=opener)
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(opener.calls, [])


class ValidateTest(CliCase):
    def test_validate_command(self):
        self.write_player_week(2022)
        self.write_player_week(2023)
        self.write_schedules([2022, 2023])
        code, out, _ = self.run_main(["validate", "--seasons", "2022-2023",
                                      "--datasets", "player_week", "schedules"])
        self.assertEqual(code, 0, out)
        self.assertIn("player_week 2022: ok", out)
        self.assertIn("schedules 2023: ok", out)

    def test_validate_reports_problems(self):
        dup = [dict(player_week_rows(2023, 1, 1)[0], receiving_yards="999")]
        self.write_player_week(2023, extra=dup)
        code, out, _ = self.run_main(["validate", "--seasons", "2023",
                                      "--datasets", "player_week"])
        self.assertEqual(code, 1)
        self.assertIn("duplicate_key", out)

    def test_validate_prints_dropped_counts(self):
        blank = [dict(player_week_rows(2023, 1, 1)[0], player_id="")]
        self.write_player_week(2023, extra=blank)
        code, out, _ = self.run_main(["validate", "--seasons", "2023",
                                      "--datasets", "player_week"])
        self.assertEqual(code, 0, out)
        self.assertIn("player_week 2023: ok (13600 rows; dropped blank_id 1)", out)

    def test_validate_missing_file_fails(self):
        code, out, _ = self.run_main(["validate", "--seasons", "2023",
                                      "--datasets", "player_week"])
        self.assertEqual(code, 1)
        self.assertIn("missing", out)

    def test_validate_unreadable_file_fails(self):
        path = raw_path(self.private, PLAYER_WEEK, 2023)
        path.parent.mkdir(parents=True)
        path.write_text("player_id,season\nP1,2023\n", encoding="utf-8")
        code, out, _ = self.run_main(["validate", "--seasons", "2023",
                                      "--datasets", "player_week"])
        self.assertEqual(code, 1)
        self.assertIn("missing required columns", out)

    def test_validate_refuses_holdout(self):
        self.write_player_week(HOLDOUT_SEASON)
        with mock.patch("research.__main__.load_csv",
                        side_effect=AssertionError("a file was read")) as load:
            code, _, err = self.run_main(["validate", "--seasons", str(HOLDOUT_SEASON)])
        load.assert_not_called()
        self.assertEqual(code, 2)
        self.assertIn("holdout", err)

    def test_validate_needs_private_dir(self):
        code, _, err = self.run_main(["validate", "--seasons", "2023"], private=False)
        self.assertEqual(code, 2)
        self.assertIn(PRIVATE_ENV, err)


class BaselinesTest(CliCase):
    ARGS = ["baselines", "--seasons", "2022-2023", "--positions", "WR", "RB",
            "--stats", "receiving_yards", "fantasy_points_ppr"]

    def setUp(self):
        super().setUp()
        self.write_player_week(2022, players=12, weeks=6)
        self.write_player_week(2023, players=12, weeks=6)

    def test_baselines_command_reproducible(self):
        code1, out1, _ = self.run_main(self.ARGS)
        code2, out2, _ = self.run_main(self.ARGS)
        self.assertEqual((code1, code2), (0, 0))
        files = self.baseline_csvs()
        self.assertEqual(len(files), 4)  # two baselines, two runs
        by_name: dict[str, list[bytes]] = {}
        for path in files:
            baseline = path.stem.rsplit("-", 1)[-1]
            by_name.setdefault(baseline, []).append(path.read_bytes())
        self.assertEqual(sorted(by_name), ["last3", "std"])
        for name, contents in by_name.items():
            self.assertEqual(len(contents), 2)
            self.assertEqual(contents[0], contents[1], name)
        self.assertEqual(out1.replace(out1.split("run id: ")[1].split("\n")[0], ""),
                         out2.replace(out2.split("run id: ")[1].split("\n")[0], ""))

    def test_baselines_table_by_position_and_stat(self):
        code, out, _ = self.run_main(self.ARGS)
        self.assertEqual(code, 0)
        std = next(p for p in self.baseline_csvs() if p.stem.endswith("-std"))
        rows = list(csv.reader(io.StringIO(std.read_text(encoding="utf-8"))))
        self.assertEqual(rows[0], ["position", "stat", "count", "skipped", "mae"])
        self.assertEqual([r[:2] for r in rows[1:]],
                         [["RB", "fantasy_points_ppr"], ["RB", "receiving_yards"],
                          ["WR", "fantasy_points_ppr"], ["WR", "receiving_yards"]])
        self.assertIn(std.read_text(encoding="utf-8"), out)
        self.assertEqual(oct(std.stat().st_mode & 0o777), "0o600")

    def test_baselines_last_n_option(self):
        code, _, _ = self.run_main([*self.ARGS, "--baselines", "last_n", "--last-n", "2"])
        self.assertEqual(code, 0)
        self.assertEqual([p.stem.rsplit("-", 1)[-1] for p in self.baseline_csvs()], ["last2"])

    def test_baselines_run_id_option_never_overwrites(self):
        code, _, _ = self.run_main([*self.ARGS, "--run-id", "fixed"])
        self.assertEqual(code, 0)
        self.assertEqual([p.name for p in self.baseline_csvs()],
                         ["fixed-last3.csv", "fixed-std.csv"])
        before = [p.read_bytes() for p in self.baseline_csvs()]
        code, _, err = self.run_main([*self.ARGS, "--run-id", "fixed"])
        self.assertEqual(code, 2)
        self.assertIn("exists", err)
        self.assertEqual([p.read_bytes() for p in self.baseline_csvs()], before)

    def test_baselines_refuses_holdout_before_reading(self):
        self.write_player_week(HOLDOUT_SEASON - 1, players=4, weeks=2)
        self.write_player_week(HOLDOUT_SEASON, players=4, weeks=2)
        with mock.patch("research.__main__.load_csv",
                        side_effect=AssertionError("a file was read")) as load:
            code, _, err = self.run_main(["baselines", "--seasons",
                                          f"{HOLDOUT_SEASON - 1}-{HOLDOUT_SEASON}"])
        load.assert_not_called()
        self.assertEqual(code, 2)
        self.assertIn("holdout", err)
        self.assertEqual(self.baseline_csvs(), [])

    def test_baselines_missing_season_is_an_error(self):
        code, _, err = self.run_main(["baselines", "--seasons", "2021-2023"])
        self.assertEqual(code, 2)
        self.assertIn("2021", err)
        self.assertEqual(self.baseline_csvs(), [])

    def test_baselines_unknown_stat_is_an_error(self):
        code, _, err = self.run_main([*self.ARGS[:3], "--stats", "no_such_stat"])
        self.assertEqual(code, 2)
        self.assertIn("no_such_stat", err)
        self.assertEqual(self.baseline_csvs(), [])

    def test_baselines_needs_private_dir(self):
        code, _, err = self.run_main(self.ARGS, private=False)
        self.assertEqual(code, 2)
        self.assertIn(PRIVATE_ENV, err)


class ModuleTest(CliCase):
    def test_runs_as_module_without_network(self):
        env = {k: v for k, v in os.environ.items() if k != PRIVATE_ENV}
        env[PRIVATE_ENV] = str(self.private)
        proc = subprocess.run([sys.executable, "-m", "research", "validate", "--seasons",
                               "2023", "--datasets", "player_week"], cwd=REPO_ROOT, env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("missing", proc.stdout)


if __name__ == "__main__":
    unittest.main()
