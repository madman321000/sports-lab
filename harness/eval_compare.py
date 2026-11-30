"""Baseline comparison, the stored baseline, and hidden graders.

`compare(report, baseline)` compares an eval report with a baseline report task by
task. Pass rates are compared exactly (as fractions, so 2/3 equals 4/6). Each task is
`improved`, `same`, or `regressed`; a task only in the report is `new`, and one only
in the baseline is `missing`. `Comparison.ok` is true when no task regressed and none
is missing. `counts()` gives the number of tasks per verdict, for sanitized summaries.

The baseline is an `EvalReport` stored at `<private>/evals/baseline.json`.
`save_baseline` replaces it atomically and is called only by an explicit owner
command, never automatically. `load_baseline` returns None when there is none.

Hidden graders are declarative specs at `<private>/graders/<task-id>.json`:

    {"graders": [{"type": "command", "argv": [...], "expect_exit": 0, "timeout_s": 60},
                 {"type": "file_contains", "path": "out.txt", "text": "..."},
                 {"type": "final_text", "pattern": "..."}]}

`load_hidden_graders` builds the module 1 graders from them; no code is ever loaded.
Unknown types, unknown or missing keys, duplicate JSON keys, wrong value types, files
not named `<task-id>.json`, two specs whose task ids differ only in case, symlinks,
and non-regular or oversized files are refused (ValueError), so a mistake fails
closed instead of silently dropping a grader. The agent's policy denies the private
directory, so agents cannot read these specs. They run only in the publish step.

`save_baseline` validates the report (as `EvalReport.from_json` would) before writing,
so a bad report never replaces a good baseline.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from harness.evals import (CommandGrader, EvalReport, FileContainsGrader, FinalTextGrader,
                           Grader, TaskResult, load_report)
from harness.trace import ensure_outside_git_repo, make_private_parents, open_private
from harness.workspace import RUN_ID_RE

VERDICTS = ("improved", "same", "regressed", "new", "missing")
BASELINE_NAME = "baseline.json"
MAX_GRADER_SPEC_BYTES = 100_000
# A task id (workspace.RUN_ID_RE, as for EvalTask) plus ".json".
_SPEC_NAME_RE = re.compile(r"^(?P<task_id>" + RUN_ID_RE.pattern.strip("^$") + r")\.json$")

# Grader type -> (required keys, optional keys).
_GRADER_KEYS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "command": (frozenset({"argv"}), frozenset({"expect_exit", "timeout_s"})),
    "file_contains": (frozenset({"path", "text"}), frozenset()),
    "final_text": (frozenset({"pattern"}), frozenset()),
}


# --- comparison ---------------------------------------------------------------------


@dataclass(frozen=True)
class TaskComparison:
    task_id: str
    verdict: str  # one of VERDICTS
    passes: int | None  # None for a missing task
    trials: int | None
    baseline_passes: int | None  # None for a new task
    baseline_trials: int | None


@dataclass(frozen=True)
class Comparison:
    tasks: tuple[TaskComparison, ...]  # sorted by task id

    def _ids(self, verdict: str) -> tuple[str, ...]:
        return tuple(t.task_id for t in self.tasks if t.verdict == verdict)

    @property
    def regressions(self) -> tuple[str, ...]:
        return self._ids("regressed")

    @property
    def missing(self) -> tuple[str, ...]:
        return self._ids("missing")

    @property
    def new(self) -> tuple[str, ...]:
        return self._ids("new")

    @property
    def ok(self) -> bool:
        return not self.regressions and not self.missing

    def counts(self) -> dict[str, int]:
        return {v: len(self._ids(v)) for v in VERDICTS}


def _by_id(report: Any, what: str) -> dict[str, TaskResult]:
    if not isinstance(report, EvalReport):
        raise TypeError(f"{what} must be an EvalReport")
    tasks: dict[str, TaskResult] = {}
    for t in report.tasks:
        if t.task_id in tasks:
            raise ValueError(f"{what} has duplicate task id {t.task_id!r}")
        tasks[t.task_id] = t
    return tasks


def _rate(t: TaskResult) -> Fraction:
    return Fraction(t.passes, len(t.trials)) if t.trials else Fraction(0)


def compare(report: EvalReport, baseline: EvalReport) -> Comparison:
    """Compare a report with a baseline, task by task."""
    new, old = _by_id(report, "report"), _by_id(baseline, "baseline")
    rows = []
    for task_id in sorted(set(new) | set(old)):
        n, b = new.get(task_id), old.get(task_id)
        if n is None:
            verdict = "missing"
        elif b is None:
            verdict = "new"
        elif _rate(n) > _rate(b):
            verdict = "improved"
        elif _rate(n) < _rate(b):
            verdict = "regressed"
        else:
            verdict = "same"
        rows.append(TaskComparison(
            task_id=task_id, verdict=verdict,
            passes=n.passes if n else None, trials=len(n.trials) if n else None,
            baseline_passes=b.passes if b else None,
            baseline_trials=len(b.trials) if b else None))
    return Comparison(tasks=tuple(rows))


# --- the stored baseline ------------------------------------------------------------


def _baseline_path(private_dir: str | Path) -> Path:
    private = ensure_outside_git_repo(private_dir)
    evals = private / "evals"
    if os.path.islink(evals):
        raise ValueError(f"refusing an evals directory that is a symlink: {evals}")
    return evals / BASELINE_NAME


def save_baseline(report: EvalReport, private_dir: str | Path) -> Path:
    """Replace the baseline with `report` (an explicit owner action) and return its path."""
    if not isinstance(report, EvalReport):
        raise TypeError("report must be an EvalReport")
    # Round-tripped through the validating parser, so a bad report (duplicate tasks,
    # counts that disagree with grades) never replaces a good baseline.
    text = report.to_json()
    EvalReport.from_json(text)
    path = _baseline_path(private_dir)
    if os.path.islink(path):
        raise ValueError(f"refusing a baseline that is a symlink: {path}")
    make_private_parents(path)
    if not path.parent.is_dir():
        raise ValueError(f"not a directory: {path.parent}")
    # Written to a new file and renamed over the old one, so a reader never sees a
    # half-written baseline.
    tmp = path.parent / f".{BASELINE_NAME}.{secrets.token_hex(4)}.tmp"
    fd = open_private(tmp, os.O_WRONLY | os.O_EXCL)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(text + "\n")
            fh.flush()
            os.fsync(fh.fileno())  # on disk before the rename, so a crash leaves old or new
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return path.resolve()


def load_baseline(private_dir: str | Path) -> EvalReport | None:
    """Return the stored baseline, or None if there is none."""
    path = _baseline_path(private_dir)
    if not os.path.lexists(path):
        return None
    return load_report(path)


# --- hidden graders -----------------------------------------------------------------


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError(f"duplicate keys: {sorted({k for k in keys if keys.count(k) > 1})}")
    return dict(pairs)


def _read_spec(path: Path) -> Any:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(f"cannot open hidden grader spec {path.name}: {exc.strerror}") \
            from None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_GRADER_SPEC_BYTES:
        os.close(fd)
        raise ValueError(f"hidden grader spec {path.name} must be a regular file of at most "
                         f"{MAX_GRADER_SPEC_BYTES} bytes")
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(MAX_GRADER_SPEC_BYTES + 1)
    if len(data) > MAX_GRADER_SPEC_BYTES:  # it grew after the fstat
        raise ValueError(f"hidden grader spec {path.name} is larger than "
                         f"{MAX_GRADER_SPEC_BYTES} bytes")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"hidden grader spec {path.name} is not valid JSON: "
                         f"{type(exc).__name__}: {exc}") from None


def grader_from_spec(spec: Any, where: str) -> Grader:
    """Build one module-1 grader from a declarative spec; ValueError names `where`."""
    if not isinstance(spec, dict) or not isinstance(spec.get("type"), str):
        raise ValueError(f"{where}: each grader must be an object with a string 'type'")
    kind = spec["type"]
    if kind not in _GRADER_KEYS:
        raise ValueError(f"{where}: unknown grader type {kind!r}")
    required, optional = _GRADER_KEYS[kind]
    keys = set(spec) - {"type"}
    if not required <= keys or not keys <= required | optional:
        raise ValueError(f"{where}: a {kind} grader takes {sorted(required)} and optionally "
                         f"{sorted(optional)}, not {sorted(keys)}")
    args = {k: v for k, v in spec.items() if k != "type"}
    try:
        if kind == "command":
            return CommandGrader(**args)
        if kind == "file_contains":
            if not isinstance(args["path"], str) or not isinstance(args["text"], str):
                raise TypeError("path and text must be strings")
            return FileContainsGrader(**args)
        return FinalTextGrader(**args)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{where}: bad {kind} grader: {exc}") from None


def load_hidden_graders(private_dir: str | Path) -> dict[str, list[Grader]]:
    """Build the hidden graders for each task from <private>/graders/<task-id>.json."""
    private = ensure_outside_git_repo(private_dir)
    directory = private / "graders"
    if os.path.islink(directory):
        raise ValueError(f"refusing a graders directory that is a symlink: {directory}")
    if not os.path.lexists(directory):
        return {}
    if not directory.is_dir():
        raise ValueError(f"not a directory: {directory}")
    hidden: dict[str, list[Grader]] = {}
    folded: set[str] = set()
    for entry in sorted(os.scandir(directory), key=lambda e: e.name):
        match = _SPEC_NAME_RE.match(entry.name)
        if match is None:
            raise ValueError(f"unexpected file in graders/ (want <task-id>.json): "
                             f"{entry.name!r}")
        if entry.is_symlink():
            raise ValueError(f"refusing a hidden grader spec that is a symlink: {entry.name}")
        spec = _read_spec(Path(entry.path))
        if not isinstance(spec, dict) or set(spec) != {"graders"}:
            raise ValueError(f"{entry.name}: must be an object with only a 'graders' list")
        items = spec["graders"]
        if not isinstance(items, list) or not items:
            raise ValueError(f"{entry.name}: 'graders' must be a non-empty list")
        if match["task_id"].casefold() in folded:
            raise ValueError(f"two hidden grader specs for one task id (ignoring case): "
                             f"{entry.name}")
        folded.add(match["task_id"].casefold())
        hidden[match["task_id"]] = [grader_from_spec(g, f"{entry.name}[{i}]")
                                    for i, g in enumerate(items)]
    return hidden
