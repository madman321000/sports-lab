"""Tests for research/eval/walkforward.py: splits, the History view, the holdout, and
the error table.

Every row here is synthetic (made-up players and numbers); no real data is read, and
reports are written only to temporary directories outside the repository.
"""

from __future__ import annotations

import math
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from research.eval.walkforward import (HOLDOUT_SEASON, ErrorTable, History,  # noqa: E402
                                       HoldoutError, evaluate, save_error_table, splits)
from research.nfl.validate import Table  # noqa: E402

COLUMNS = ("player_id", "position", "season", "week", "season_type", "receiving_yards",
           "rushing_yards")


def row(player: str, season: int, week: int, position: str = "WR", season_type: str = "REG",
        receiving_yards: float | str = 0, rushing_yards: float | str = 0) -> dict:
    return {"player_id": player, "position": position, "season": str(season),
            "week": str(week), "season_type": season_type,
            "receiving_yards": str(receiving_yards), "rushing_yards": str(rushing_yards)}


def table(rows: list[dict]) -> Table:
    return Table(dataset="player_week", columns=COLUMNS, rows=tuple(rows))


def last_value(history: History, player: str, stat: str):
    values = history.values(player, stat)
    return values[-1] if values else None


class SplitsTest(unittest.TestCase):
    def test_splits_in_walk_forward_order(self):
        self.assertEqual(list(splits([2023, 2022], [2, 1, 2])),
                         [(2022, 1), (2022, 2), (2023, 1), (2023, 2)])
        self.assertEqual(list(splits([], [1])), [])

    def test_splits_refuse_non_integers(self):
        for seasons, weeks in (([True], [1]), (["2022"], [1]), ([2022], [1.0]),
                               ([2022], [0]), ([1900], [1])):
            with self.subTest(seasons=seasons, weeks=weeks), self.assertRaises(
                    (TypeError, ValueError)):
                list(splits(seasons, weeks))


class ConstantsTest(unittest.TestCase):
    def test_local_constants_match_the_data_modules(self):
        from research.eval import walkforward
        from research.nfl import sources, validate
        self.assertEqual((walkforward.MIN_SEASON, walkforward.MAX_SEASON),
                         (sources.MIN_SEASON, sources.MAX_SEASON))
        self.assertEqual((walkforward.MAX_WEEK, walkforward.REGULAR),
                         (validate.MAX_WEEK, validate.REGULAR))


class HistoryTest(unittest.TestCase):
    ROWS = [row("p1", 2022, 17, receiving_yards=7),
            row("p1", 2022, 19, season_type="POST", receiving_yards=9),
            row("p1", 2023, 1, receiving_yards=10),
            row("p1", 2023, 2, receiving_yards=20),
            row("p1", 2023, 3, receiving_yards=30),
            row("p1", 2023, 4, receiving_yards=40),
            row("p2", 2023, 2, receiving_yards=5),
            row("p1", 2024, 1, receiving_yards=50)]

    def test_history_excludes_target_week_and_later(self):
        history = History(self.ROWS, 2023, 3)
        self.assertEqual((history.season, history.week), (2023, 3))
        seen = {(int(r["season"]), int(r["week"])) for r in history.rows}
        self.assertEqual(seen, {(2022, 17), (2022, 19), (2023, 1), (2023, 2)})
        self.assertTrue(all((s, w) < (2023, 3) for s, w in seen))
        self.assertEqual(history.values("p1", "receiving_yards"), (7.0, 9.0, 10.0, 20.0))
        self.assertEqual(history.values("p1", "receiving_yards", season=2023), (10.0, 20.0))
        self.assertEqual(history.values("p3", "receiving_yards"), ())
        self.assertEqual([r["week"] for r in history.player_rows("p1")], ["17", "19", "1", "2"])

    def test_history_sorts_rows_in_walk_forward_order(self):
        history = History(list(reversed(self.ROWS)), 2023, 3)
        self.assertEqual(history.values("p1", "receiving_yards"), (7.0, 9.0, 10.0, 20.0))
        self.assertEqual([(r["season"], r["week"]) for r in history.rows],
                         [("2022", "17"), ("2022", "19"), ("2023", "1"), ("2023", "2"),
                          ("2023", "2")])
        self.assertEqual([r["player_id"] for r in history.rows if r["week"] == "2"],
                         ["p1", "p2"])  # ties sorted by player, not input order

    def test_history_is_a_read_only_copy(self):
        source = [dict(r) for r in self.ROWS]
        history = History(source, 2023, 3)
        source[2]["receiving_yards"] = "999"  # changing the source does not leak in
        source.append(row("p1", 2023, 3, receiving_yards=1))
        self.assertEqual(history.values("p1", "receiving_yards", season=2023), (10.0, 20.0))
        with self.assertRaises(TypeError):
            history.rows[0]["receiving_yards"] = "1"
        with self.assertRaises(AttributeError):
            history.week = 99
        with self.assertRaises(AttributeError):
            del history._rows

    def test_history_numbers_compare_as_numbers(self):
        history = History([row("p1", 2023, 2), {**row("p1", 2023, 10), "week": "010"},
                           {**row("p1", 2023, 3), "week": " 03 "}], 2023, 4)
        self.assertEqual(len(history.rows), 2)  # week 2 and week 3, not week 10

    def test_history_refuses_malformed_rows_and_values(self):
        for bad in ({**row("p1", 2023, 1), "week": "1.5"}, {**row("p1", 2023, 1), "season": ""}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                History([bad], 2023, 4)
        history = History([row("p1", 2023, 1, receiving_yards="NA"),
                           row("p2", 2023, 1, receiving_yards="inf")], 2023, 4)
        for player in ("p1", "p2"):
            with self.subTest(player=player), self.assertRaises(ValueError):
                history.values(player, "receiving_yards")
        with self.assertRaises(KeyError):
            history.values("p1", "no_such_stat")


class HoldoutTest(unittest.TestCase):
    def test_holdout_refused_by_default(self):
        self.assertEqual(HOLDOUT_SEASON, 2025)
        rows = table([row("p1", HOLDOUT_SEASON, 1, receiving_yards=1),
                      row("p1", HOLDOUT_SEASON, 2, receiving_yards=2)])
        with self.assertRaises(HoldoutError):
            evaluate(last_value, rows, [HOLDOUT_SEASON], ["WR"], ["receiving_yards"])
        with self.assertRaises(HoldoutError):
            evaluate(last_value, rows, [2024, HOLDOUT_SEASON], ["WR"], ["receiving_yards"])
        result = evaluate(last_value, rows, [HOLDOUT_SEASON], ["WR"], ["receiving_yards"],
                          allow_holdout=True)
        self.assertEqual(result.cell("WR", "receiving_yards").count, 1)

    def test_holdout_rows_never_reach_the_predictor(self):
        seen = []

        def spy(history, player, stat):
            seen.extend(int(r["season"]) for r in history.rows)
            return None

        rows = table([row("p1", 2024, 1), row("p1", HOLDOUT_SEASON, 5),
                      row("p1", 2026, 1), row("p1", 2026, 2)])
        evaluate(spy, rows, [2026], ["WR"], ["receiving_yards"])
        self.assertTrue(seen)
        self.assertNotIn(HOLDOUT_SEASON, seen)


class EvaluateTest(unittest.TestCase):
    ROWS = [row("a", 2023, 1, receiving_yards=10, rushing_yards=1),
            row("a", 2023, 2, receiving_yards=20, rushing_yards=3),
            row("a", 2023, 3, receiving_yards=26, rushing_yards=3),
            row("b", 2023, 1, position="RB", receiving_yards=2, rushing_yards=50),
            row("b", 2023, 3, position="RB", receiving_yards=4, rushing_yards=70),
            row("c", 2023, 2, position="QB", rushing_yards=9),
            row("a", 2023, 19, season_type="POST", receiving_yards=99),
            row("a", 2022, 18, receiving_yards=0)]

    def test_error_table_by_position_and_stat(self):
        result = evaluate(last_value, table(self.ROWS), [2023], ["WR", "RB"],
                          ["receiving_yards", "rushing_yards"])
        self.assertIsInstance(result, ErrorTable)
        self.assertEqual([(c.position, c.stat) for c in result.cells],
                         [("RB", "receiving_yards"), ("RB", "rushing_yards"),
                          ("WR", "receiving_yards"), ("WR", "rushing_yards")])
        # WR a: week 1 vs 0 (2022 week 18), week 2 vs 10, week 3 vs 20; the playoff
        # week 19 is not a target.
        wr = result.cell("WR", "receiving_yards")
        self.assertEqual((wr.count, wr.skipped), (3, 0))
        self.assertAlmostEqual(wr.mae, (10 + 10 + 6) / 3)
        self.assertAlmostEqual(result.cell("WR", "rushing_yards").mae, (1 + 2 + 0) / 3)
        # RB b: week 1 has no history (skipped), week 3 vs week 1.
        rb = result.cell("RB", "rushing_yards")
        self.assertEqual((rb.count, rb.skipped, rb.mae), (1, 1, 20.0))
        self.assertIsNone(result.cell("QB", "rushing_yards"))  # not a requested position

    def test_no_predictions_leaves_mae_empty(self):
        result = evaluate(lambda h, p, s: None, table(self.ROWS), [2023], ["QB"],
                          ["rushing_yards"])
        cell = result.cell("QB", "rushing_yards")
        self.assertEqual((cell.count, cell.skipped), (0, 1))
        self.assertIsNone(cell.mae)

    def test_predictor_gets_player_id_and_stat(self):
        calls = []

        def spy(history, player, stat):
            calls.append((history.season, history.week, player, stat))
            return 0

        evaluate(spy, table(self.ROWS), [2023], ["RB"], ["rushing_yards"])
        self.assertEqual(calls, [(2023, 1, "b", "rushing_yards"),
                                 (2023, 3, "b", "rushing_yards")])

    def test_bad_predictions_and_inputs_refused(self):
        for bad in (True, "3", float("nan"), float("inf")):
            with self.subTest(prediction=bad), self.assertRaises((TypeError, ValueError)):
                evaluate(lambda h, p, s, bad=bad: bad, table(self.ROWS), [2023], ["WR"],
                         ["receiving_yards"])
        with self.assertRaises(ValueError):
            evaluate(last_value, table(self.ROWS), [2023], ["WR"], ["no_such_stat"])
        with self.assertRaises(ValueError):
            evaluate(last_value, table(self.ROWS), [2023], ["WR"], [])
        with self.assertRaises(ValueError):
            evaluate(last_value, table(self.ROWS), [2023], [], ["receiving_yards"])
        with self.assertRaises(ValueError):
            evaluate(last_value, Table("rosters", COLUMNS, ()), [2023], ["WR"],
                     ["receiving_yards"])
        with self.assertRaises(ValueError):  # a non-numeric actual fails closed
            evaluate(last_value, table([row("a", 2023, 1, receiving_yards="NA")]), [2023],
                     ["WR"], ["receiving_yards"])

    def test_predictors_see_ties_sorted_by_player(self):
        def ties(rows):
            seen = []

            def spy(history, player, stat):
                seen.append([(r["season"], r["week"], r["player_id"]) for r in history.rows])
                return None

            evaluate(spy, table(rows), [2023], ["WR"], ["receiving_yards"])
            return seen

        forward = ties(self.ROWS)
        self.assertEqual(forward, ties(list(reversed(self.ROWS))))
        self.assertEqual(forward[-1], sorted(forward[-1], key=lambda k: (int(k[0]), int(k[1]),
                                                                         k[2])))

    def test_error_table_csv_deterministic(self):
        args = (last_value, table(self.ROWS), [2023], ["WR", "RB", "QB"],
                ["rushing_yards", "receiving_yards"])
        first = evaluate(*args).to_csv()
        reordered = evaluate(last_value, table(list(reversed(self.ROWS))), [2023],
                             ["QB", "RB", "WR"], ["receiving_yards", "rushing_yards"])
        self.assertEqual(first, reordered.to_csv())
        lines = first.splitlines()
        self.assertEqual(lines[0], "position,stat,count,skipped,mae")
        self.assertIn("RB,rushing_yards,1,1,20.000000", lines)
        self.assertIn("QB,receiving_yards,0,1,", lines)
        self.assertTrue(first.endswith("\n"))
        self.assertFalse(any(math.isnan(c.mae) for c in evaluate(*args).cells
                             if c.mae is not None))


class SaveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.result = evaluate(last_value, table(EvaluateTest.ROWS), [2023], ["WR"],
                               ["receiving_yards"])

    def test_report_saved_in_private_dir_only(self):
        private = self.tmp / "private"
        path = save_error_table(self.result, private, "20261201T000000Z-abcd1234")
        self.assertEqual(path, private / "evals" / "baselines" / "20261201T000000Z-abcd1234.csv")
        self.assertEqual(path.read_text(encoding="utf-8"), self.result.to_csv())
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(path.parent).st_mode), 0o700)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), [path.name])
        with self.assertRaises(FileExistsError):  # a run's report is never overwritten
            save_error_table(self.result, private, "20261201T000000Z-abcd1234")

    def test_report_refuses_repo_paths_bad_run_ids_and_symlinks(self):
        with self.assertRaises(ValueError):
            save_error_table(self.result, REPO_ROOT / "private-test", "run1")
        self.assertFalse((REPO_ROOT / "private-test").exists())
        repo = self.tmp / "other-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        with self.assertRaises(ValueError):
            save_error_table(self.result, repo / "private", "run1")
        for run_id in ("../escape", "a/b", "", ".hidden"):
            with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                save_error_table(self.result, self.tmp / "private", run_id)
        private = self.tmp / "linked"
        (private / "evals").mkdir(parents=True)
        (self.tmp / "elsewhere").mkdir()
        os.symlink(self.tmp / "elsewhere", private / "evals" / "baselines")
        with self.assertRaises(ValueError):
            save_error_table(self.result, private, "run1")
        self.assertEqual(list((self.tmp / "elsewhere").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
