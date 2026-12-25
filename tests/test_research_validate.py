"""Tests for research/nfl/validate.py: loading raw nflverse CSVs and validating them.

Every CSV here is synthetic (made-up ids and numbers) and written to a temporary
directory; no real data is read.
"""

from __future__ import annotations

import csv
import dataclasses
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from research.nfl.sources import DATASETS, DEFAULT_MAX_BYTES  # noqa: E402
from research.nfl.validate import (MAX_CSV_BYTES, MAX_DETAIL_CHARS,  # noqa: E402
                                   MAX_DROPPED_FRACTION, MAX_WEEK, THIN_WEEK_FRACTION, Table,
                                   ValidationReport, load_csv, validate)

# A small player_week dataset: the real columns, but bounds sized for the fixtures.
WEEKLY = dataclasses.replace(DATASETS["player_week"], row_bounds=(4, 50))
SCHEDULES = dataclasses.replace(DATASETS["schedules"], row_bounds=(2, 10))
ROSTERS = dataclasses.replace(DATASETS["rosters"], row_bounds=(2, 50))


def weekly_row(player: str, week: int | str, season: int = 2024, **overrides) -> dict:
    row = {c: "0" for c in WEEKLY.required_columns}
    row.update(player_id=player, player_display_name=f"Player {player}", position="WR",
               team="AAA", season=str(season), week=str(week), season_type="REG",
               opponent_team="BBB")
    row.update({k: str(v) for k, v in overrides.items()})
    return row


def game_row(game: str, season: int, week: int) -> dict:
    row = {c: "1" for c in SCHEDULES.required_columns}
    row.update(game_id=game, season=str(season), week=str(week), game_type="REG")
    return row


class ValidateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def write(self, rows: list[dict], name: str = "2024.csv",
              columns: list[str] | None = None) -> Path:
        path = self.tmp / name
        columns = columns or list(rows[0])
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        return path

    def good_rows(self) -> list[dict]:
        return [weekly_row(p, w) for w in (1, 2, 3) for p in ("P1", "P2")]

    def kinds(self, report: ValidationReport) -> set[str]:
        return {p.kind for p in report.problems}


class TestLoadCsv(ValidateCase):
    def test_load_csv_reads_rows_and_columns(self):
        table = load_csv(self.write(self.good_rows()), WEEKLY)
        self.assertIsInstance(table, Table)
        self.assertEqual(table.dataset, "player_week")
        self.assertEqual(len(table.rows), 6)
        self.assertEqual(table.rows[0]["player_id"], "P1")
        self.assertTrue(set(WEEKLY.required_columns) <= set(table.columns))
        # A byte-order mark is accepted (some exports have one).
        path = self.tmp / "bom.csv"
        path.write_bytes(b"\xef\xbb\xbf" + self.write(self.good_rows()).read_bytes())
        self.assertEqual(load_csv(path, WEEKLY).columns[0], WEEKLY.required_columns[0])

    def test_missing_required_column_refused(self):
        columns = [c for c in WEEKLY.required_columns if c != "receiving_yards"]
        path = self.write(self.good_rows(), columns=columns)
        with self.assertRaises(ValueError) as ctx:
            load_csv(path, WEEKLY)
        self.assertIn("receiving_yards", str(ctx.exception))

    def test_malformed_files_refused(self):
        good = self.write(self.good_rows())
        header = good.read_text().splitlines()[0]
        cases = {
            "duplicate column": header + ",player_id\n",
            "ragged row": header + "\n" + "x," * (header.count(",") + 3) + "x\n",
            "short row": header + "\nP1,2024\n",
            "empty": "",
        }
        for label, text in cases.items():
            with self.subTest(case=label):
                path = self.tmp / f"{label}.csv"
                path.write_text(text)
                with self.assertRaises(ValueError):
                    load_csv(path, WEEKLY)
        bad_utf8 = self.tmp / "bad.csv"
        bad_utf8.write_bytes(good.read_bytes() + b"\xff\xfe\n")
        with self.assertRaises(ValueError):
            load_csv(bad_utf8, WEEKLY)

    def test_refuses_links_non_files_and_oversized(self):
        good = self.write(self.good_rows())
        link = self.tmp / "link.csv"
        link.symlink_to(good)
        fifo = self.tmp / "fifo.csv"
        os.mkfifo(fifo)
        for path in (link, fifo, self.tmp, self.tmp / "missing.csv"):
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                load_csv(path, WEEKLY)
        with self.assertRaises(ValueError):
            load_csv(good, WEEKLY, max_bytes=10)
        # Loading accepts whatever fetching accepted, and no more.
        self.assertEqual(MAX_CSV_BYTES, DEFAULT_MAX_BYTES)

    def test_errors_name_the_file_line(self):
        rows = self.good_rows()
        rows[0]["player_display_name"] = "two\nlines"
        path = self.write(rows)
        path.write_text(path.read_text() + "P9,2024\n")
        with self.assertRaises(ValueError) as ctx:
            load_csv(path, WEEKLY)
        self.assertIn("line 9", str(ctx.exception))


class TestValidate(ValidateCase):
    def test_valid_fixture_passes(self):
        report = validate(load_csv(self.write(self.good_rows()), WEEKLY), WEEKLY, 2024)
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(report.problems, ())
        self.assertEqual((report.dataset, report.season, report.rows), ("player_week", 2024, 6))

    def test_duplicate_player_week_key_flagged(self):
        rows = self.good_rows() + [weekly_row("P1", 2, receiving_yards=99)]
        report = validate(load_csv(self.write(rows), WEEKLY), WEEKLY, 2024)
        self.assertFalse(report.ok)
        (problem,) = [p for p in report.problems if p.kind == "duplicate_key"]
        self.assertEqual(problem.count, 1)
        self.assertIn("P1", problem.detail)
        # The same player and week in another season type is a different key.
        post = self.good_rows() + [weekly_row("P1", 2, season_type="POST")]
        self.assertTrue(validate(load_csv(self.write(post), WEEKLY), WEEKLY, 2024).ok)

    def test_row_count_out_of_bounds_flagged(self):
        few = validate(load_csv(self.write(self.good_rows()[:3]), WEEKLY), WEEKLY, 2024)
        self.assertIn("row_count", self.kinds(few))
        many = [weekly_row(f"P{i}", 1 + i % 3) for i in range(60)]
        self.assertIn("row_count",
                      self.kinds(validate(load_csv(self.write(many), WEEKLY), WEEKLY, 2024)))
        # A week with no rows between two weeks that have rows is flagged too.
        gap = [r for r in self.good_rows() if r["week"] != "2"]
        self.assertIn("empty_week",
                      self.kinds(validate(load_csv(self.write(gap), WEEKLY), WEEKLY, 2024)))

    def test_week_out_of_range_flagged(self):
        expected = {"0": "week_range", str(MAX_WEEK + 1): "week_range", "x": "bad_value",
                    "--1": "bad_value", "\u00b2": "bad_value", "\u0663": "bad_value",
                    "1_8": "bad_value", "+3": "bad_value",
                    "": "missing_value"}
        for week, kind in expected.items():
            with self.subTest(week=week):
                rows = self.good_rows() + [weekly_row("P9", week)]
                report = validate(load_csv(self.write(rows), WEEKLY), WEEKLY, 2024)
                self.assertIn(kind, self.kinds(report))
                self.assertFalse(report.ok)

    def test_thin_and_missing_weeks_flagged(self):
        full = [weekly_row(f"P{i}", w) for w in (1, 2, 3) for i in range(10)]
        thin = [r for r in full if r["week"] != "2" or r["player_id"] == "P0"]
        report = validate(load_csv(self.write(thin), WEEKLY), WEEKLY, 2024)
        (problem,) = [p for p in report.problems if p.kind == "thin_week"]
        self.assertIn("week 2", problem.detail)
        self.assertGreater(THIN_WEEK_FRACTION, 0)
        # A regular season that starts after week 1 is missing its first weeks.
        late = [r for r in full if r["week"] != "1"]
        self.assertIn("empty_week",
                      self.kinds(validate(load_csv(self.write(late), WEEKLY), WEEKLY, 2024)))
        # Playoff weeks are small by nature and are not compared with the median.
        playoffs = full + [weekly_row("P0", 19, season_type="POST")]
        self.assertTrue(validate(load_csv(self.write(playoffs), WEEKLY), WEEKLY, 2024).ok)
        # The last week seen may be in progress (fetched mid-week), so it is not thin.
        current = full + [weekly_row("P0", 4)]
        self.assertTrue(validate(load_csv(self.write(current), WEEKLY), WEEKLY, 2024).ok)

    def test_schedule_playoff_game_types_not_compared(self):
        rows = [game_row(f"G{w}-{i}", 2024, w) for w in (1, 2, 3) for i in range(3)]
        for week, kind in zip((19, 20, 21, 22), ("WC", "DIV", "CON", "SB")):
            row = game_row(f"P{week}", 2024, week)
            row["game_type"] = kind
            rows.append(row)
        schedules = dataclasses.replace(SCHEDULES, row_bounds=(2, 20))
        report = validate(load_csv(self.write(rows, "all.csv"), schedules), schedules, 2024)
        self.assertTrue(report.ok, report.problems)

    def test_unknown_season_types_flagged(self):
        for value in ("reg", "", "PRE?"):
            with self.subTest(value=value):
                rows = self.good_rows() + [weekly_row("P9", 1, season_type=value)]
                report = validate(load_csv(self.write(rows), WEEKLY), WEEKLY, 2024)
                self.assertTrue({"bad_value", "missing_value"} & self.kinds(report))

    def test_week_checks_only_for_datasets_with_weeks(self):
        # In rosters, week is the last week a player was listed, not rows per week.
        rows = []
        for i in range(12):
            row = {c: "x" for c in ROSTERS.required_columns}
            row.update(season="2024", gsis_id=f"G{i}", team="AAA",
                       week="18" if i < 10 else ("" if i == 10 else "3"), game_type="REG")
            rows.append(row)
        report = validate(load_csv(self.write(rows), ROSTERS), ROSTERS, 2024)
        self.assertTrue(report.ok, report.problems)

    def test_schedule_without_week_flagged(self):
        rows = [game_row(f"G{i}", 2024, 1 + i % 2) for i in range(4)]
        rows[0]["week"] = ""
        report = validate(load_csv(self.write(rows, "all.csv"), SCHEDULES), SCHEDULES, 2024)
        self.assertIn("missing_value", self.kinds(report))

    def test_keys_compare_season_and_week_as_numbers(self):
        rows = self.good_rows() + [weekly_row("P1", "01")]
        report = validate(load_csv(self.write(rows), WEEKLY), WEEKLY, 2024)
        self.assertIn("duplicate_key", self.kinds(report))

    def test_other_season_rows_are_left_out_of_the_other_checks(self):
        rows = self.good_rows() + [weekly_row("P1", 1, season=2023)]
        report = validate(load_csv(self.write(rows), WEEKLY), WEEKLY, 2024)
        self.assertEqual(self.kinds(report), {"season_mismatch"})
        self.assertEqual(report.rows, 6)

    def test_details_escape_control_characters(self):
        rows = self.good_rows() + [weekly_row("P1\x1b[31m", 1, receiving_yards=n)
                                   for n in (1, 2)]
        report = validate(load_csv(self.write(rows), WEEKLY), WEEKLY, 2024)
        (problem,) = [p for p in report.problems if p.kind == "duplicate_key"]
        self.assertNotIn("\x1b", problem.detail)

    def test_season_mismatch_flagged(self):
        rows = self.good_rows() + [weekly_row("P9", 1, season=2023)]
        report = validate(load_csv(self.write(rows), WEEKLY), WEEKLY, 2024)
        (problem,) = [p for p in report.problems if p.kind == "season_mismatch"]
        self.assertEqual(problem.count, 1)

    def test_blank_season_or_week_in_a_key_still_flagged(self):
        # Only blank identity columns (ids, team) are dropped; a blank season or week
        # cannot be placed in a season or week, so it stays a problem.
        rows = self.good_rows() + [weekly_row("P9", "")]
        report = validate(load_csv(self.write(rows), WEEKLY), WEEKLY, 2024)
        self.assertIn("missing_value", self.kinds(report))
        self.assertEqual(report.dropped, ())
        rows = self.good_rows() + [weekly_row("P9", 1, season="")]
        report = validate(load_csv(self.write(rows), WEEKLY), WEEKLY, 2024)
        self.assertIn("bad_value", self.kinds(report))
        self.assertEqual(report.dropped, ())

    def test_all_problems_reported_together(self):
        rows = (self.good_rows()[:2] + [weekly_row("P1", 1, receiving_yards=9)]
                + [weekly_row("P2", "")]
                + [weekly_row("P3", 30)] + [weekly_row("P4", 1, season=2022)])
        report = validate(load_csv(self.write(rows), WEEKLY), WEEKLY, 2024)
        self.assertEqual(self.kinds(report) & {"duplicate_key", "missing_value", "week_range",
                                               "season_mismatch"},
                         {"duplicate_key", "missing_value", "week_range", "season_mismatch"})
        # Problems are sorted and each kind appears once with a count.
        kinds = [p.kind for p in report.problems]
        self.assertEqual(kinds, sorted(set(kinds)))
        self.assertTrue(all(p.count >= 1 for p in report.problems))

    def test_details_are_capped(self):
        rows = [weekly_row(f"P{i}-" + "x" * 80, 1, receiving_yards=n)
                for n in (1, 2) for i in range(30)]
        report = validate(load_csv(self.write(rows), WEEKLY), WEEKLY, 2024)
        (problem,) = [p for p in report.problems if p.kind == "duplicate_key"]
        self.assertEqual(problem.count, 30)
        self.assertLessEqual(len(problem.detail), MAX_DETAIL_CHARS)
        self.assertTrue(problem.detail.endswith("..."))

    def test_all_season_file_is_filtered_to_the_season(self):
        rows = [game_row(f"G{s}{i}", s, 1 + i % 2) for s in (2023, 2024) for i in range(4)]
        table = load_csv(self.write(rows, "all.csv"), SCHEDULES)
        report = validate(table, SCHEDULES, 2024)
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(report.rows, 4)
        self.assertIn("row_count", {p.kind for p in validate(table, SCHEDULES, 2020).problems})

    def test_season_argument_checked(self):
        table = load_csv(self.write(self.good_rows()), WEEKLY)
        for bad in (None, "2024", True, 1990):
            with self.subTest(season=bad), self.assertRaises((TypeError, ValueError)):
                validate(table, WEEKLY, bad)
        with self.assertRaises(ValueError):
            validate(table, SCHEDULES, 2024)  # a table loaded for another dataset
        no_season = Table(dataset="player_week", columns=("player_id",), rows=())
        with self.assertRaises(ValueError):
            validate(no_season, WEEKLY, 2024)



# Bounds wide enough for a fixture big enough that a few dropped rows stay under
# MAX_DROPPED_FRACTION.
WIDE = dataclasses.replace(WEEKLY, row_bounds=(4, 1_000))


class TestDroppedRows(ValidateCase):
    def big_rows(self, players: int = 100) -> list[dict]:
        return [weekly_row(f"P{i}", w) for w in (1, 2, 3) for i in range(players)]

    def test_blank_id_rows_dropped_and_counted(self):
        rows = self.big_rows() + [weekly_row("", 2)]
        table = load_csv(self.write(rows), WIDE)
        self.assertEqual(len(table.rows), 300)
        self.assertTrue(all(r["player_id"] for r in table.rows))
        report = validate(table, WIDE, 2024)
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(report.dropped, (("blank_id", 1),))
        self.assertEqual(report.rows, 300)

    def test_exact_duplicate_rows_dropped_and_counted(self):
        rows = self.big_rows() + [weekly_row("P1", 2), weekly_row("P1", 2)]
        table = load_csv(self.write(rows), WIDE)
        self.assertEqual(len(table.rows), 300)
        report = validate(table, WIDE, 2024)
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(report.dropped, (("exact_duplicate", 2),))

    def test_conflicting_duplicates_are_not_dropped(self):
        rows = self.big_rows() + [weekly_row("P1", 2, receiving_yards=99)]
        report = validate(load_csv(self.write(rows), WIDE), WIDE, 2024)
        self.assertEqual(report.dropped, ())
        self.assertIn("duplicate_key", self.kinds(report))

    def test_too_many_dropped_rows_flagged(self):
        blank = int(300 * MAX_DROPPED_FRACTION) + 1
        rows = self.big_rows() + [weekly_row("", 1, receiving_yards=i) for i in range(blank)]
        report = validate(load_csv(self.write(rows), WIDE), WIDE, 2024)
        self.assertFalse(report.ok)
        (problem,) = [p for p in report.problems if p.kind == "dropped_rows"]
        self.assertEqual(problem.count, blank)
        self.assertEqual(report.dropped, (("blank_id", blank),))

    def test_dropped_rows_counted_per_season(self):
        rows = [game_row(f"G{s}{i}", s, 1 + i % 2) for s in (2023, 2024) for i in range(200)]
        rows.append(game_row("", 2023, 1))
        rows.append(game_row("G20241", 2024, 2))  # an exact copy of a 2024 game
        wide = dataclasses.replace(SCHEDULES, row_bounds=(2, 1_000))
        table = load_csv(self.write(rows, "all.csv"), wide)
        self.assertEqual(validate(table, wide, 2023).dropped, (("blank_id", 1),))
        self.assertEqual(validate(table, wide, 2024).dropped, (("exact_duplicate", 1),))

    def test_rows_without_a_season_are_never_dropped(self):
        # A blank id or a repeated row is dropped only when its season parses, so a
        # row that cannot be placed in a season is always flagged, never lost.
        blank_both = self.big_rows() + [weekly_row("", 1, season="")]
        report = validate(load_csv(self.write(blank_both), WIDE), WIDE, 2024)
        self.assertIn("bad_value", self.kinds(report))
        self.assertEqual(report.dropped, ())
        empty = self.big_rows() + [{c: "" for c in WIDE.required_columns}] * 200
        report = validate(load_csv(self.write(empty), WIDE), WIDE, 2024)
        self.assertFalse(report.ok)
        (problem,) = [p for p in report.problems if p.kind == "bad_value"]
        self.assertEqual(problem.count, 200)
        bad_dup = self.big_rows() + [weekly_row("P1", 1, season="x")] * 2
        report = validate(load_csv(self.write(bad_dup), WIDE), WIDE, 2024)
        (problem,) = [p for p in report.problems if p.kind == "bad_value"]
        self.assertEqual(problem.count, 2)

    def test_dropped_rows_of_another_season_flagged_in_a_per_season_file(self):
        other = [weekly_row("", 1, season=2022, receiving_yards=i) for i in range(200)]
        report = validate(load_csv(self.write(self.big_rows() + other), WIDE), WIDE, 2024)
        (problem,) = [p for p in report.problems if p.kind == "season_mismatch"]
        self.assertEqual(problem.count, 200)
        self.assertEqual(report.dropped, ())
        copies = self.big_rows() + [weekly_row("P1", 1, season=2022)] * 3
        report = validate(load_csv(self.write(copies), WIDE), WIDE, 2024)
        (problem,) = [p for p in report.problems if p.kind == "season_mismatch"]
        self.assertEqual(problem.count, 3)

    def test_blank_roster_id_dropped(self):
        rows = []
        for i in range(120):
            row = {c: "x" for c in ROSTERS.required_columns}
            row.update(season="2024", team="AAA", gsis_id=f"G{i}")
            rows.append(row)
        rows[-1] = dict(rows[-1], gsis_id="")
        wide = dataclasses.replace(ROSTERS, row_bounds=(2, 1_000))
        report = validate(load_csv(self.write(rows), wide), wide, 2024)
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(report.dropped, (("blank_id", 1),))


INJURIES = dataclasses.replace(DATASETS["injuries"], row_bounds=(1, 1_000))


def injury_row(player: str, modified: str, week: int = 1, **overrides) -> dict:
    row = {c: "x" for c in INJURIES.required_columns}
    row.update(season="2024", game_type="REG", week=str(week), team="AAA", gsis_id=player,
               date_modified=modified)
    row.update(overrides)
    return row


class TestSuperseded(ValidateCase):
    def base(self) -> list[dict]:
        return [injury_row(f"G{i}", "2024-09-05T10:00:00Z", week=1 + i % 3)
                for i in range(300)]

    def check(self, extra: list[dict], dataset=INJURIES):
        return validate(load_csv(self.write(self.base() + extra), dataset), dataset, 2024)

    def test_latest_row_kept_and_earlier_dropped(self):
        extra = [injury_row("G0", "2024-09-06T10:00:00Z", report_status="Out")]
        table = load_csv(self.write(self.base() + extra), INJURIES)
        report = validate(table, INJURIES, 2024)
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(report.dropped, (("superseded", 1),))
        (kept,) = [r for r in table.rows if r["gsis_id"] == "G0"]
        self.assertEqual(kept["date_modified"], "2024-09-06T10:00:00Z")

    def test_earlier_row_listed_after_the_later_one_is_still_dropped(self):
        later = injury_row("G0", "2024-09-07T10:00:00Z")
        earlier = injury_row("G0", "2024-09-06T10:00:00Z")
        report = self.check([later, earlier])
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(report.dropped, (("superseded", 2),))

    def test_blank_or_unparseable_date_drops_nothing(self):
        for value in ("", "not a date"):
            report = self.check([injury_row("G0", value)])
            self.assertEqual(report.dropped, ())
            self.assertIn("duplicate_key", self.kinds(report))

    def test_one_bad_date_protects_the_whole_group(self):
        extra = [injury_row("G0", "2024-09-06T10:00:00Z"), injury_row("G0", "")]
        report = self.check(extra)
        self.assertEqual(report.dropped, ())
        (problem,) = [p for p in report.problems if p.kind == "duplicate_key"]
        self.assertEqual(problem.count, 2)

    def test_tied_latest_date_drops_nothing(self):
        extra = [injury_row("G0", "2024-09-06T10:00:00Z", report_status="Out"),
                 injury_row("G0", "2024-09-06T10:00:00Z", report_status="Doubtful")]
        report = self.check(extra)
        self.assertEqual(report.dropped, ())
        self.assertIn("duplicate_key", self.kinds(report))

    def test_non_integer_season_never_dropped(self):
        extra = [injury_row("G0", "2024-09-05T10:00:00Z", season="x"),
                 injury_row("G0", "2024-09-06T10:00:00Z", season="x", report_status="Out")]
        table = load_csv(self.write(self.base() + extra), INJURIES)
        report = validate(table, INJURIES, 2024)
        self.assertEqual(table.dropped, ())
        self.assertEqual(len([r for r in table.rows if r["season"] == "x"]), 2)
        self.assertIn("bad_value", self.kinds(report))

    def test_tied_earlier_dates_with_unique_latest_drops_both_earlier(self):
        extra = [injury_row("G0", "2024-09-06T10:00:00Z", report_status="Doubtful"),
                 injury_row("G0", "2024-09-07T10:00:00Z", report_status="Out")]
        report = self.check(extra)
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(report.dropped, (("superseded", 2),))

    def test_player_week_duplicates_are_not_superseded(self):
        rows = [weekly_row(f"P{i}", w) | {"date_modified": "2024-09-05T10:00:00Z"}
                for w in (1, 2, 3) for i in range(100)]
        rows.append(weekly_row("P1", 2, receiving_yards=99)
                    | {"date_modified": "2024-09-06T10:00:00Z"})
        columns = list(WEEKLY.required_columns) + ["date_modified"]
        path = self.write(rows, columns=columns)
        report = validate(load_csv(path, WIDE), WIDE, 2024)
        self.assertEqual(report.dropped, ())
        self.assertIn("duplicate_key", self.kinds(report))

    def test_superseded_rows_count_toward_dropped_rows(self):
        count = int(300 * MAX_DROPPED_FRACTION) + 1
        extra = [injury_row(f"G{i}", "2024-09-06T10:00:00Z", week=1 + i % 3)
                 for i in range(count)]
        report = self.check(extra)
        self.assertEqual(report.dropped, (("superseded", count),))
        (problem,) = [p for p in report.problems if p.kind == "dropped_rows"]
        self.assertEqual(problem.count, count)
        self.assertEqual(self.kinds(report), {"dropped_rows"})


if __name__ == "__main__":
    unittest.main()
