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
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from research.nfl.sources import (ALLOWED_HOSTS, DATASETS, FetchError,  # noqa: E402
                                  SafeRedirectHandler, dataset, fetch, raw_path, url_for)

PAYLOAD = b"season,week,player_id\n2024,1,P1\n"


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
        self.assertEqual(opener.calls, [(url_for(DATASETS["player_week"], 2024),
                                         opener.calls[0][1])])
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

    def test_fetch_refuses_other_hosts_and_http(self):
        ds = DATASETS["player_week"]
        for final in ("https://example.com/x.csv", "http://github.com/x.csv"):
            with self.subTest(final_url=final):
                with self.assertRaises(FetchError):
                    fetch(ds, 2024, self.private, opener=FakeOpener(final_url=final))
                self.assertFalse(raw_path(self.private, ds, 2024).exists())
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

    def test_fetch_refuses_bad_status(self):
        with self.assertRaises(FetchError):
            fetch(DATASETS["player_week"], 2024, self.private, opener=FakeOpener(status=404))

    def test_fetch_size_cap_and_timeout(self):
        ds = DATASETS["player_week"]
        with self.assertRaises(FetchError) as ctx:
            fetch(ds, 2024, self.private, opener=FakeOpener(b"x" * 101), max_bytes=100)
        self.assertIn("100", str(ctx.exception))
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
        manifest.write_text("{not json")
        with self.assertRaises(FetchError):
            fetch(ds, 2023, self.private, opener=FakeOpener())
        self.assertFalse(raw_path(self.private, ds, 2023).exists())


if __name__ == "__main__":
    unittest.main()
