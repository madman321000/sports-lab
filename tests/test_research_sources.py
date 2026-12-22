"""Tests for research/nfl/sources.py: the nflverse dataset registry and the fetcher.

No test uses the network: every fetch gets a fake opener that serves bytes from
memory. Private directories are temporary and outside any git repo.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from research.nfl.sources import (ALLOWED_HOSTS, DATASETS, USER_AGENT,  # noqa: E402
                                  Dataset, FetchError, SafeRedirectHandler, dataset,
                                  default_opener, fetch, raw_path, url_for)

PAYLOAD = b"season,week,player_id\n2024,1,P1\n"


class Read1Response:
    """Like http.client.HTTPResponse: read1 returns after one socket read."""

    def __init__(self, body: bytes):
        self.body, self.offset, self.status = body, 0, 200
        self.read_calls = self.read1_calls = 0

    def read(self, n: int = -1) -> bytes:
        self.read_calls += 1
        raise AssertionError("fetch must use read1 when the response has it")

    def read1(self, n: int = -1) -> bytes:
        self.read1_calls += 1
        chunk = self.body[self.offset:self.offset + min(n, 10)]
        self.offset += len(chunk)
        return chunk

    def geturl(self) -> str:
        return "https://github.com/nflverse/x.csv"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeResponse:
    def __init__(self, url: str, body: bytes, status: int = 200, final_url: str | None = None,
                 chunk_error: Exception | None = None):
        self.url, self.body, self.status = url, body, status
        self.final_url = final_url or url
        self.chunk_error = chunk_error
        self.offset = 0

    def read(self, n: int = -1) -> bytes:
        if self.chunk_error is not None and self.offset > 0:
            raise self.chunk_error
        end = len(self.body) if n < 0 else self.offset + n
        chunk = self.body[self.offset:end]
        self.offset += len(chunk)
        return chunk

    def geturl(self) -> str:
        return self.final_url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, body: bytes = PAYLOAD, **kwargs):
        self.body, self.kwargs = body, kwargs
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url: str, timeout: float) -> FakeResponse:
        self.calls.append((url, timeout))
        return FakeResponse(url, self.body, **self.kwargs)


class SourcesCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.private = self.tmp / "private"

    def raw_files(self) -> list[str]:
        root = self.private / "data" / "raw" / "nflverse"
        return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) \
            if root.exists() else []

    def manifest(self) -> dict:
        return json.loads((self.private / "data" / "raw" / "nflverse" / "manifest.json")
                          .read_text())


class TestRegistry(SourcesCase):
    def test_registry_has_all_datasets(self):
        self.assertEqual(set(DATASETS), {"schedules", "player_week", "rosters", "injuries",
                                         "snaps"})
        for name, ds in DATASETS.items():
            with self.subTest(dataset=name):
                self.assertEqual(ds.name, name)
                self.assertTrue(set(ds.key_columns) <= set(ds.required_columns))
                lo, hi = ds.row_bounds
                self.assertTrue(0 < lo < hi)
                url = url_for(ds, 2024 if ds.per_season else None)
                self.assertTrue(url.startswith("https://"))
                self.assertIn(urllib.request.urlparse(url).hostname, ALLOWED_HOSTS)
        self.assertEqual(DATASETS["player_week"].key_columns,
                         ("player_id", "season", "week", "season_type"))
        # A player traded mid-week has an injury row for each team.
        self.assertEqual(DATASETS["injuries"].key_columns,
                         ("season", "game_type", "week", "team", "gsis_id"))
        # Weekly player stats include every player with a stat line, not only offense.
        lo, hi = DATASETS["player_week"].row_bounds
        self.assertTrue(lo <= 15_000 and 20_000 <= hi <= 30_000)
        self.assertIs(dataset("rosters"), DATASETS["rosters"])
        with self.assertRaises(KeyError):
            dataset("odds")

    def test_url_for_checks_season(self):
        weekly = DATASETS["player_week"]
        self.assertIn("2024", url_for(weekly, 2024))
        for bad in (None, 1998, 2101, "2024", True):
            with self.subTest(season=bad), self.assertRaises((TypeError, ValueError)):
                url_for(weekly, bad)
        if not DATASETS["schedules"].per_season:
            with self.assertRaises(ValueError):
                url_for(DATASETS["schedules"], 2024)


class TestFetch(SourcesCase):
    def test_fetch_writes_raw_and_manifest(self):
        opener = FakeOpener()
        result = fetch(DATASETS["player_week"], 2024, self.private, opener=opener)
        path = raw_path(self.private, DATASETS["player_week"], 2024)
        self.assertEqual(result.path, path)
        self.assertEqual(path, self.private / "data" / "raw" / "nflverse" / "player_week"
                         / "2024.csv")
        self.assertEqual(path.read_bytes(), PAYLOAD)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(result.sha256, hashlib.sha256(PAYLOAD).hexdigest())
        self.assertEqual(result.bytes, len(PAYLOAD))
        self.assertEqual(opener.calls, [(url_for(DATASETS["player_week"], 2024), 120.0)])
        manifest_file = self.private / "data" / "raw" / "nflverse" / "manifest.json"
        self.assertEqual(manifest_file.stat().st_mode & 0o777, 0o600)
        entry = self.manifest()["player_week/2024"]
        self.assertEqual(entry["url"], url_for(DATASETS["player_week"], 2024))
        self.assertEqual(entry["sha256"], result.sha256)
        self.assertEqual(entry["bytes"], len(PAYLOAD))
        self.assertIn("fetched_at", entry)
        # A second dataset adds to the manifest; refetching replaces its own entry.
        fetch(DATASETS["rosters"], 2023, self.private, opener=FakeOpener(b"a\n"))
        fetch(DATASETS["player_week"], 2024, self.private, opener=FakeOpener(b"new\n"))
        manifest = self.manifest()
        self.assertEqual(set(manifest), {"player_week/2024", "rosters/2023"})
        self.assertEqual(manifest["player_week/2024"]["bytes"], 4)
        self.assertEqual(path.read_bytes(), b"new\n")
        # A dataset that is one file for all seasons is stored as all.csv.
        result = fetch(DATASETS["schedules"], None, self.private, opener=FakeOpener(b"g\n"))
        self.assertEqual(result.path.name, "all.csv")
        self.assertEqual(result.path.parent.name, "schedules")
        self.assertIn("schedules/all", self.manifest())

    def test_fetch_refuses_other_hosts_and_http(self):
        ds = DATASETS["player_week"]
        for final in ("https://example.com/x.csv", "http://github.com/x.csv"):
            with self.subTest(final_url=final):
                with self.assertRaises(FetchError):
                    fetch(ds, 2024, self.private, opener=FakeOpener(final_url=final))
                self.assertFalse(raw_path(self.private, ds, 2024).exists())
                self.assertEqual(self.raw_files(), [])
        # Redirects to a host outside the allowlist, or to plain HTTP, are refused.
        handler = SafeRedirectHandler()
        request = urllib.request.Request(url_for(ds, 2024))
        for target in ("https://example.com/x.csv", "http://github.com/x.csv",
                       "ftp://github.com/x.csv"):
            with self.subTest(redirect=target), self.assertRaises(urllib.error.HTTPError):
                handler.redirect_request(request, None, 302, "Found", {}, target)
        allowed = handler.redirect_request(request, None, 302, "Found", {},
                                           "https://objects.githubusercontent.com/x")
        self.assertEqual(allowed.full_url, "https://objects.githubusercontent.com/x")

    def test_first_url_checked_before_any_request(self):
        for template in ("http://github.com/nflverse/x_{season}.csv",
                         "https://example.com/nflverse/x_{season}.csv",
                         "https://github.com/someone-else/x_{season}.csv",
                         "https://github.com/nflverse/../someone-else/x_{season}.csv",
                         "https://github.com/nflverse/%2e%2e/someone-else/x_{season}.csv"):
            with self.subTest(template=template):
                ds = Dataset(name="player_week", url_template=template,
                             key_columns=("a",), required_columns=("a",), row_bounds=(1, 2))
                opener = FakeOpener()
                # Registered under its name, so only the URL check can refuse it.
                with unittest.mock.patch.dict(DATASETS, {"player_week": ds}):
                    with self.assertRaises(FetchError):
                        fetch(ds, 2024, self.private, opener=opener)
                self.assertEqual(opener.calls, [])
                self.assertEqual(self.raw_files(), [])

    def test_only_registered_datasets_are_fetched(self):
        cases = {name: Dataset(name=name, url_template=DATASETS["rosters"].url_template,
                               key_columns=("a",), required_columns=("a",), row_bounds=(1, 2))
                 for name in ("../../models", "other")}
        # A dataset that reuses a registered name with other fields is not registered.
        cases["same name, other template"] = Dataset(
            name="rosters", url_template="https://github.com/nflverse/other/x_{season}.csv",
            key_columns=("a",), required_columns=("a",), row_bounds=(1, 2))
        for name, ds in cases.items():
            with self.subTest(name=name):
                opener = FakeOpener()
                with self.assertRaises(ValueError):
                    fetch(ds, 2024, self.private, opener=opener)
                self.assertEqual(opener.calls, [])
        self.assertFalse((self.private / "models" / "2024.csv").exists())

    def test_default_opener_uses_safe_redirects_user_agent_and_timeout(self):
        fake = unittest.mock.MagicMock()
        with unittest.mock.patch("urllib.request.build_opener", return_value=fake) as build:
            default_opener("https://github.com/nflverse/x.csv", 5)
        handlers = build.call_args.args
        self.assertTrue(any(isinstance(h, SafeRedirectHandler) for h in handlers))
        request = fake.open.call_args.args[0]
        self.assertEqual(request.get_header("User-agent"), USER_AGENT)
        self.assertEqual(fake.open.call_args.kwargs["timeout"], 5)

    def test_fetch_uses_read1_so_the_deadline_is_checked_after_each_socket_read(self):
        response = Read1Response(b"y" * 35)
        result = fetch(DATASETS["player_week"], 2024, self.private,
                       opener=lambda url, timeout: response)
        self.assertEqual(result.bytes, 35)
        self.assertEqual(response.read_calls, 0)
        self.assertGreaterEqual(response.read1_calls, 4)

    def test_fetch_refuses_bad_status(self):
        with self.assertRaises(FetchError):
            fetch(DATASETS["player_week"], 2024, self.private, opener=FakeOpener(status=404))

    def test_fetch_size_cap_and_timeout(self):
        ds = DATASETS["player_week"]
        with self.assertRaises(FetchError) as ctx:
            fetch(ds, 2024, self.private, opener=FakeOpener(b"x" * 101), max_bytes=100)
        self.assertIn("100", str(ctx.exception))
        self.assertEqual(self.raw_files(), [])
        fetch(ds, 2024, self.private, opener=FakeOpener(b"x" * 100), max_bytes=100)
        opener = FakeOpener()
        fetch(ds, 2023, self.private, opener=opener, timeout_s=7)
        self.assertEqual(opener.calls[0][1], 7)

        def timing_out(url, timeout):
            raise socket.timeout("timed out")

        def refused(url, timeout):
            raise urllib.error.URLError("refused")

        for opener in (timing_out, refused):
            with self.subTest(opener=opener.__name__), self.assertRaises(FetchError):
                fetch(ds, 2022, self.private, opener=opener)
        # timeout_s is per read; a slow trickle is stopped by the max_wall_s deadline.
        clock = iter(range(0, 10_000, 50))
        with unittest.mock.patch("research.nfl.sources._monotonic",
                                 side_effect=lambda: next(clock)):
            with self.assertRaises(FetchError) as ctx:
                fetch(ds, 2021, self.private, opener=FakeOpener(b"x" * 300_000),
                      timeout_s=10, max_wall_s=100)
        self.assertIn("deadline", str(ctx.exception))
        self.assertFalse(raw_path(self.private, ds, 2021).exists())

    def test_fetch_refuses_paths_in_repo(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        with self.assertRaises(ValueError):
            fetch(DATASETS["player_week"], 2024, repo / "private", opener=FakeOpener())
        self.assertFalse((repo / "private").exists())

    def test_fetch_refuses_symlinked_raw_dir(self):
        target = self.tmp / "elsewhere"
        target.mkdir()
        raw = self.private / "data" / "raw"
        raw.mkdir(parents=True)
        (raw / "nflverse").symlink_to(target)
        with self.assertRaises(ValueError):
            fetch(DATASETS["player_week"], 2024, self.private, opener=FakeOpener())
        self.assertEqual(list(target.iterdir()), [])

    def test_fetch_atomic_on_failure(self):
        ds = DATASETS["player_week"]
        fetch(ds, 2024, self.private, opener=FakeOpener(b"good\n"))
        before = self.manifest()
        broken = FakeOpener(b"partial-data-" * 10, chunk_error=OSError("connection reset"))
        with self.assertRaises(FetchError):
            fetch(ds, 2024, self.private, opener=broken)
        path = raw_path(self.private, ds, 2024)
        self.assertEqual(path.read_bytes(), b"good\n")  # the old file is untouched
        self.assertEqual(self.manifest(), before)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["2024.csv"])

    def test_corrupt_manifest_refused(self):
        ds = DATASETS["player_week"]
        fetch(ds, 2024, self.private, opener=FakeOpener())
        manifest = self.private / "data" / "raw" / "nflverse" / "manifest.json"
        good = json.loads(manifest.read_text())["player_week/2024"]
        bad_texts = {
            "not json": "{not json",
            "top level list": "[]",
            "duplicate keys": '{"a": %s, "a": %s}' % (json.dumps(good), json.dumps(good)),
            "missing key": json.dumps({"a": {k: v for k, v in good.items() if k != "url"}}),
            "extra key": json.dumps({"a": {**good, "extra": 1}}),
            "bool bytes": json.dumps({"a": {**good, "bytes": True}}),
        }
        for label, text in bad_texts.items():
            with self.subTest(case=label):
                manifest.write_text(text)
                opener = FakeOpener()
                with self.assertRaises(FetchError):
                    fetch(ds, 2023, self.private, opener=opener)
                self.assertEqual(opener.calls, [])
                self.assertFalse(raw_path(self.private, ds, 2023).exists())
        manifest.unlink()
        elsewhere = self.tmp / "elsewhere.json"
        elsewhere.write_text("{}")
        manifest.symlink_to(elsewhere)
        with self.assertRaises(FetchError):
            fetch(ds, 2023, self.private, opener=FakeOpener())

    def test_existing_raw_dirs_tightened_and_directory_dest_refused(self):
        root = self.private / "data" / "raw" / "nflverse"
        root.mkdir(parents=True)
        os.chmod(root, 0o755)
        os.chmod(root.parent, 0o755)
        fetch(DATASETS["rosters"], 2024, self.private, opener=FakeOpener())
        self.assertEqual(root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(root.parent.stat().st_mode & 0o777, 0o700)
        dest = raw_path(self.private, DATASETS["rosters"], 2023)
        dest.mkdir()
        opener = FakeOpener()
        with self.assertRaises(FetchError):
            fetch(DATASETS["rosters"], 2023, self.private, opener=opener)
        self.assertEqual(opener.calls, [])  # refused before downloading
        self.assertEqual(sorted(p.name for p in dest.parent.iterdir()), ["2023.csv", "2024.csv"])


if __name__ == "__main__":
    unittest.main()
