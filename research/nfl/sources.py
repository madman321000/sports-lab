"""The nflverse dataset registry and the fetcher (M1 module 1).

`DATASETS` names each dataset M1 ingests: `schedules` (with game lines),
`player_week` (weekly player stats), `rosters`, `injuries`, and `snaps`. Each
`Dataset` has a URL template, its key columns, the columns validation requires, and
plausible row bounds per season (used by `validate.py`). The URLs point at public
nflverse files on GitHub; no key or account is needed. Asset and column names change
between nflverse releases, so they are pinned here and confirmed on the owner's first
ingest; validation fails closed when a required column is missing.

`fetch(dataset, season, private_dir, *, opener, max_bytes, timeout_s, max_wall_s)`
downloads one file and is the only network access in M1. It is run by the owner
(`python3 -m research ingest`), never by an agent session, and tests always pass a
fake opener. It fetches only registered datasets, and allows only HTTPS on the hosts
in `ALLOWED_HOSTS` for the first request (whose path must also start with
`/nflverse/`), every redirect (`SafeRedirectHandler`, wired into `default_opener`),
and the final URL. GitHub serves release assets through redirects to its download
hosts, and `schedules` comes from the nflverse `nfldata` repository on
`raw.githubusercontent.com`. It caps the size, each socket operation (`timeout_s`),
and the whole download (`max_wall_s`). The file goes to
`<private>/data/raw/nflverse/<name>/<season>.csv` (or `all.csv` for a dataset that is
one file for all seasons) through a temporary file and a rename, so a failed download
never leaves a partial file or replaces a good one. Each fetch records its URL,
sha256, size, and time in `<private>/data/raw/nflverse/manifest.json` (read strictly
before any download, replaced atomically after the raw file). If writing the manifest
fails after the raw file was replaced, the two disagree; a sha256 mismatch means
"fetch again". Fetches are run one at a time by the owner; the manifest is not
locked. Directories are 0700 and files 0600; symlinks are refused; the private
directory must be outside any git working tree. Raw data never enters the repo.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import stat
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from harness.workspace import ensure_private_layout

ALLOWED_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "raw.githubusercontent.com",
})
MIN_SEASON = 1999
MAX_SEASON = 2100
DEFAULT_MAX_BYTES = 300_000_000
DEFAULT_TIMEOUT_S = 120.0  # per socket operation
DEFAULT_MAX_WALL_S = 1800.0  # for the whole download
FIRST_URL_PATH_PREFIX = "/nflverse/"  # the first request goes to an nflverse repository
MAX_MANIFEST_BYTES = 10_000_000
USER_AGENT = "sports-lab-ingest"
_CHUNK = 1 << 16
_monotonic = time.monotonic  # the deadline clock (patched in tests)
_RELEASES = "https://github.com/nflverse/nflverse-data/releases/download"


class FetchError(RuntimeError):
    """A download failed or was refused; nothing was written."""


@dataclass(frozen=True)
class Dataset:
    name: str
    url_template: str  # "{season}" is replaced for per-season datasets
    key_columns: tuple[str, ...]
    required_columns: tuple[str, ...]
    row_bounds: tuple[int, int]  # plausible rows per season, inclusive

    @property
    def per_season(self) -> bool:
        return "{season}" in self.url_template


DATASETS: dict[str, Dataset] = {d.name: d for d in (
    Dataset(
        name="schedules",
        url_template="https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv",
        key_columns=("game_id",),
        required_columns=("game_id", "season", "game_type", "week", "gameday", "away_team",
                          "home_team", "away_score", "home_score", "spread_line",
                          "total_line"),
        row_bounds=(250, 300),
    ),
    Dataset(
        name="player_week",
        url_template=_RELEASES + "/stats_player/stats_player_week_{season}.csv",
        key_columns=("player_id", "season", "week", "season_type"),
        required_columns=("player_id", "player_display_name", "position", "team", "season",
                          "week", "season_type", "opponent_team", "completions", "attempts",
                          "passing_yards", "passing_tds", "rushing_yards", "rushing_tds",
                          "receptions", "targets", "receiving_yards", "receiving_tds",
                          "fantasy_points", "fantasy_points_ppr"),
        row_bounds=(12_000, 25_000),  # every player with a stat line, defense included
    ),
    Dataset(
        name="rosters",
        url_template=_RELEASES + "/rosters/roster_{season}.csv",
        key_columns=("season", "team", "gsis_id"),
        required_columns=("season", "team", "position", "gsis_id", "full_name", "status"),
        row_bounds=(1_500, 6_000),
    ),
    Dataset(
        name="injuries",
        url_template=_RELEASES + "/injuries/injuries_{season}.csv",
        key_columns=("season", "game_type", "week", "team", "gsis_id"),  # trades
        required_columns=("season", "game_type", "team", "week", "gsis_id", "position",
                          "report_status", "date_modified"),
        row_bounds=(500, 20_000),
    ),
    Dataset(
        name="snaps",
        url_template=_RELEASES + "/snap_counts/snap_counts_{season}.csv",
        key_columns=("game_id", "pfr_player_id"),
        required_columns=("game_id", "season", "game_type", "week", "player", "pfr_player_id",
                          "position", "team", "opponent", "offense_snaps", "offense_pct"),
        row_bounds=(10_000, 40_000),
    ),
)}


def dataset(name: str) -> Dataset:
    """The registered dataset called `name` (KeyError if there is none)."""
    return DATASETS[name]


def _check_season(ds: Dataset, season: Any) -> None:
    if not ds.per_season:
        if season is not None:
            raise ValueError(f"{ds.name} is one file for all seasons; pass season=None")
        return
    if isinstance(season, bool) or not isinstance(season, int):
        raise TypeError(f"season must be an int, not {season!r}")
    if not MIN_SEASON <= season <= MAX_SEASON:
        raise ValueError(f"season must be in {MIN_SEASON}..{MAX_SEASON}: {season}")


def url_for(ds: Dataset, season: int | None) -> str:
    _check_season(ds, season)
    return ds.url_template.format(season=season) if ds.per_season else ds.url_template


def _check_url(url: str, *, first: bool = False) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        raise FetchError(f"refusing a URL that is not HTTPS on an allowed host: {url}")
    if first:
        segments = parsed.path.split("/")
        if (not parsed.path.startswith(FIRST_URL_PATH_PREFIX) or "%" in parsed.path
                or any(seg in (".", "..") for seg in segments) or parsed.query
                or parsed.fragment):
            raise FetchError(f"refusing a first URL outside {FIRST_URL_PATH_PREFIX} "
                             f"(or with dot segments, escapes, a query, or a fragment): {url}")


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to HTTPS URLs on `ALLOWED_HOSTS`."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        parsed = urlparse(newurl)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
            raise urllib.error.HTTPError(newurl, code, f"refusing a redirect to {newurl}",
                                         headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_opener(url: str, timeout: float) -> Any:
    """Open `url` with the safe redirect handler and the ingest User-Agent."""
    opener = urllib.request.build_opener(SafeRedirectHandler())
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return opener.open(request, timeout=timeout)


@dataclass(frozen=True)
class FetchResult:
    dataset: str
    season: int | None
    url: str
    path: Path
    sha256: str
    bytes: int


def _raw_root(private: Path) -> Path:
    return private / "data" / "raw" / "nflverse"


def raw_path(private_dir: str | Path, ds: Dataset, season: int | None) -> Path:
    """Where `fetch` stores `ds` for `season`."""
    _check_season(ds, season)
    name = f"{season}.csv" if ds.per_season else "all.csv"
    return _raw_root(Path(private_dir).expanduser().resolve()) / ds.name / name


def _make_dirs(private: Path, directory: Path) -> None:
    """Create `directory` (under `private`) with mode 0700, refusing symlinks.

    Existing directories on the way are tightened to 0700 too.
    """
    current = private
    for part in directory.relative_to(private).parts:
        current = current / part
        if os.path.islink(current):
            raise ValueError(f"refusing a raw-data path that is a symlink: {current}")
        if not os.path.lexists(current):
            os.mkdir(current, 0o700)
        elif not current.is_dir():
            raise ValueError(f"not a directory: {current}")
        os.chmod(current, 0o700)


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate keys")
    return dict(pairs)


_ENTRY_KEYS = {"url": str, "sha256": str, "bytes": int, "fetched_at": str}


def _read_manifest(path: Path) -> dict[str, dict[str, Any]]:
    if not os.path.lexists(path):
        return {}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise FetchError(f"cannot open the manifest: {exc.strerror}") from None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MANIFEST_BYTES:
        os.close(fd)
        raise FetchError("the manifest must be a regular file under the size cap")
    with os.fdopen(fd, "rb") as fh:
        raw = fh.read(MAX_MANIFEST_BYTES + 1)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError) as exc:
        raise FetchError(f"the manifest is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise FetchError("the manifest must be a JSON object")
    for key, entry in data.items():
        if (not isinstance(entry, dict) or set(entry) != set(_ENTRY_KEYS)
                or any(isinstance(entry[k], bool) or not isinstance(entry[k], t)
                       for k, t in _ENTRY_KEYS.items())):
            raise FetchError(f"bad manifest entry: {key!r}")
    return data


def _write_atomic(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise


def _download(url: str, dest_dir: Path, opener: Callable[[str, float], Any],
              max_bytes: int, timeout_s: float, max_wall_s: float) -> tuple[str, str, int]:
    """Download into a temporary file in `dest_dir`; return (temp path, sha256, size)."""
    deadline = _monotonic() + max_wall_s
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=dest_dir)
    digest, size = hashlib.sha256(), 0
    try:
        with os.fdopen(fd, "wb") as out:
            try:
                with opener(url, timeout_s) as response:
                    status = getattr(response, "status", None) or response.getcode()
                    if status != 200:
                        raise FetchError(f"HTTP {status} for {url}")
                    _check_url(response.geturl())
                    # read1 returns after one socket read, so the deadline is checked
                    # at least once per timeout_s even when a server trickles bytes.
                    read = getattr(response, "read1", None) or response.read
                    while True:
                        chunk = read(_CHUNK)
                        if not chunk:
                            break
                        size += len(chunk)
                        if _monotonic() > deadline:
                            raise FetchError(f"{url} passed its {max_wall_s} s deadline")
                        if size > max_bytes:
                            raise FetchError(f"{url} is larger than {max_bytes} bytes")
                        digest.update(chunk)
                        out.write(chunk)
            except FetchError:
                raise
            except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
                raise FetchError(f"download failed for {url}: {exc}") from None
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o600)
        return tmp, digest.hexdigest(), size
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise


def fetch(ds: Dataset, season: int | None, private_dir: str | Path, *,
          opener: Callable[[str, float], Any] = default_opener,
          max_bytes: int = DEFAULT_MAX_BYTES,
          timeout_s: float = DEFAULT_TIMEOUT_S,
          max_wall_s: float = DEFAULT_MAX_WALL_S) -> FetchResult:
    """Download `ds` for `season` into the private directory and record it."""
    if not isinstance(ds, Dataset):
        raise TypeError("ds must be a Dataset")
    if DATASETS.get(ds.name) != ds:  # its name becomes a path part
        raise ValueError(f"not a registered dataset: {ds.name!r}")
    url = url_for(ds, season)
    _check_url(url, first=True)  # before any request
    private = ensure_private_layout(private_dir)  # refuses paths inside a git tree
    dest = raw_path(private, ds, season)
    root = _raw_root(private)
    _make_dirs(private, dest.parent)
    manifest_path = root / "manifest.json"
    manifest = _read_manifest(manifest_path)  # a bad manifest stops before any download
    if os.path.islink(dest) or (os.path.lexists(dest) and not dest.is_file()):
        raise FetchError(f"refusing a raw file path that is a symlink or not a file: {dest}")
    tmp, sha256, size = _download(url, dest.parent, opener, max_bytes, timeout_s, max_wall_s)
    try:
        os.replace(tmp, dest)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise
    key = f"{ds.name}/{season if ds.per_season else 'all'}"
    manifest[key] = {"url": url, "sha256": sha256, "bytes": size,
                     "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _write_atomic(manifest_path, (json.dumps(manifest, indent=1, sort_keys=True) + "\n")
                  .encode("utf-8"))
    return FetchResult(dataset=ds.name, season=season, url=url, path=dest, sha256=sha256,
                       bytes=size)
