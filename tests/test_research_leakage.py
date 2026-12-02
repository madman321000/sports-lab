"""Leakage test for research/eval/walkforward.py: week-W predictions use only data
from before week W.

Rows at and after each target week are poisoned with huge values, and the
predictions for that week must not change. All rows are synthetic.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from research.eval.walkforward import History, evaluate  # noqa: E402
from research.nfl.validate import Table  # noqa: E402

COLUMNS = ("player_id", "position", "season", "week", "season_type", "receiving_yards",
           "rushing_yards", "targets")
STATS = ["receiving_yards", "rushing_yards", "targets"]
POISON = "1000000000"
SEASONS = (2023, 2024)
WEEKS = range(1, 7)


def rows() -> list[dict]:
    out = []
    for season in SEASONS:
        for week in WEEKS:
            for n, (player, position) in enumerate((("w1", "WR"), ("r1", "RB"),
                                                    ("t1", "TE"))):
                out.append({"player_id": player, "position": position,
                            "season": str(season), "week": str(week), "season_type": "REG",
                            "receiving_yards": str(week * 3 + n + season % 10),
                            "rushing_yards": str((week * 7 + n) % 11),
                            "targets": str(week + n)})
        out.append({"player_id": "w1", "position": "WR", "season": str(season),
                    "week": "19", "season_type": "POST", "receiving_yards": "40",
                    "rushing_yards": "0", "targets": "5"})
    return out


def poisoned(source: list[dict], season: int, week: int) -> list[dict]:
    """A copy with every stat at or after (season, week) replaced by POISON (still a
    number, so the evaluator can read week W's actuals)."""
    out = []
    for r in source:
        r = dict(r)
        if (int(r["season"]), int(r["week"])) >= (season, week):
            for stat in STATS:
                r[stat] = POISON
        out.append(r)
    return out


def everything(history: History, player: str, stat: str):
    """A predictor that uses all the data it is given."""
    values = [float(r[stat]) for r in history.rows if r["player_id"] == player]
    return sum(values) + len(history.rows) if values else None


class LeakageTest(unittest.TestCase):
    def predictions(self, source: list[dict], season: int) -> dict:
        seen = {}

        def record(history, player, stat):
            value = everything(history, player, stat)
            seen[(history.season, history.week, player, stat)] = value
            return value

        evaluate(record, Table("player_week", COLUMNS, tuple(source)), [season],
                 ["WR", "RB", "TE"], STATS)
        return seen

    def test_week_w_features_use_only_pre_w_data(self):
        clean = rows()
        for season in SEASONS:
            baseline = self.predictions(clean, season)
            self.assertTrue(baseline)
            for week in WEEKS:
                with self.subTest(season=season, week=week):
                    after = self.predictions(poisoned(clean, season, week), season)
                    for key, value in baseline.items():
                        if key[:2] == (season, week):
                            self.assertEqual(after[key], value)
                            self.assertTrue(value is None or value < float(POISON))

    def test_predictor_reading_week_w_gets_nothing(self):
        source = rows()
        for season in SEASONS:
            for week in WEEKS:
                history = History(source, season, week)
                with self.subTest(season=season, week=week):
                    self.assertFalse([r for r in history.rows
                                      if (int(r["season"]), int(r["week"])) >= (season, week)])
                    for player in ("w1", "r1", "t1"):
                        current = [r for r in history.player_rows(player)
                                   if int(r["season"]) == season]
                        self.assertEqual(len(current), week - 1)
                        self.assertEqual(len(history.values(player, "targets", season=season)),
                                         week - 1)

    def test_every_column_is_cut_not_only_stats(self):
        source = rows()
        source.append({"player_id": "late", "position": "WR", "season": "2024", "week": "3",
                       "season_type": "REG", "receiving_yards": "1", "rushing_yards": "1",
                       "targets": "1"})
        history = History(source, 2024, 3)
        self.assertEqual(history.player_rows("late"), ())
        self.assertNotIn("late", {r["player_id"] for r in history.rows})


if __name__ == "__main__":
    unittest.main()
