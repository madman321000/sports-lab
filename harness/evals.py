"""Eval framework: tasks, deterministic graders, multiple trials, and reports.

An `EvalTask` has an id, a prompt, a `setup(workspace)` callable that fills a fresh
workspace, one or more graders, and a trial count. `run_eval` runs every trial of
every task in its own new temporary workspace with a new model from
`model_factory(task_id, trial)`, one `run_session`, and then every grader. A trial
passes only when every grader passes. A grader that raises or returns something
other than a `GradeResult` counts as a failed grade; a failing `setup` or
`model_factory` fails the trial (status "error") without running a session.

Sessions use the built-in tools under a DENY-mode policy that reads and writes
anything in the workspace that is not protected and runs only the allowlisted
commands (by default `python3 -m unittest`). Each trial's trace and ledger row go to
the private directory, and each workspace is deleted after grading.

Graders run on the harness side, not as agent tools: `CommandGrader` runs an argv
list (no shell, minimal environment, timeout) through `tools.run_argv`, the same
runner as `run_command`; `FileContainsGrader` checks a regular file inside the
workspace without following a final symlink; `FinalTextGrader` searches the
session's final text. Grade details are short and redacted; they stay in the
private report and never go into PR text.

`EvalReport.to_json` / `from_json` round-trip a report; `save_report` writes it to
`<private>/evals/<run-id>.json` (mode 0600, directory 0700, no symlinks, never inside
a git working tree, and never over an existing report) and `load_report` reads it
back.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from harness.budget import Budget
from harness.ledger import Ledger
from harness.llm import Model
from harness.loop import SessionResult, run_session
from harness.policy import ApprovalMode, Policy
from harness.tools import ToolRegistry, builtin_tools, run_argv
from harness.trace import (IDENT_RE, TraceWriter, ensure_outside_git_repo, has_secret,
                           make_private_parents, open_private, redact)
from harness.workspace import RUN_ID_RE, ensure_private_layout, new_run_id

DEFAULT_COMMAND_ALLOW = (("python3", "-m", "unittest"),)
DEFAULT_GRADER_TIMEOUT_S = 60.0
MAX_DETAIL_CHARS = 200
MAX_FILE_CHARS = 1_000_000
MAX_REPORT_BYTES = 10_000_000
SESSION_STATUSES = ("done", "budget", "error")
# evals/baseline.json holds the baseline (see eval_compare.py), so no run may use it.
RESERVED_RUN_IDS = frozenset({"baseline"})
_GRADER_OUTPUT_CHARS = 2_000

ModelFactory = Callable[[str, int], Model]


@dataclass(frozen=True)
class GradeResult:
    passed: bool
    grader: str
    detail: str


class Grader(Protocol):
    name: str

    def grade(self, workspace: Path, session: SessionResult) -> GradeResult: ...


def _detail(text: str) -> str:
    text = redact(str(text))
    if len(text) <= MAX_DETAIL_CHARS:
        return text
    return text[:MAX_DETAIL_CHARS - 3] + "..."


# --- graders ------------------------------------------------------------------------


class CommandGrader:
    """Passes when an argv list (no shell) exits with `expect_exit` in the workspace."""

    def __init__(self, argv: list[str], expect_exit: int = 0,
                 timeout_s: float = DEFAULT_GRADER_TIMEOUT_S, *, name: str | None = None):
        if not isinstance(argv, list) or not argv:
            raise TypeError("argv must be a non-empty list of strings")
        if not all(isinstance(a, str) and a for a in argv):
            raise ValueError("argv must contain only non-empty strings")
        if isinstance(expect_exit, bool) or not isinstance(expect_exit, int):
            raise TypeError("expect_exit must be an int")
        if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                or not timeout_s > 0):
            raise ValueError("timeout_s must be a positive number")
        self.argv = list(argv)
        self.expect_exit = expect_exit
        self.timeout_s = float(timeout_s)
        self.name = name or _detail("command: " + " ".join(argv))

    def grade(self, workspace: Path, session: SessionResult) -> GradeResult:
        outcome = run_argv(self.argv, Path(workspace), timeout_s=self.timeout_s,
                           max_output_chars=_GRADER_OUTPUT_CHARS)
        if outcome.returncode is None:
            return GradeResult(False, self.name, f"timed out after {self.timeout_s:g}s")
        passed = outcome.returncode == self.expect_exit
        return GradeResult(passed, self.name,
                           f"exit {outcome.returncode} (expected {self.expect_exit})")


class FileContainsGrader:
    """Passes when a regular file inside the workspace contains `text`."""

    def __init__(self, path: str, text: str, *, name: str | None = None):
        if not isinstance(path, str) or not path:
            raise TypeError("path must be a non-empty string")
        if not isinstance(text, str) or not text:
            raise TypeError("text must be a non-empty string")
        self.path = path
        self.text = text
        self.name = name or _detail(f"file_contains: {path}")

    def grade(self, workspace: Path, session: SessionResult) -> GradeResult:
        root = Path(workspace).resolve()
        if Path(self.path).is_absolute():
            return GradeResult(False, self.name, "path must be relative to the workspace")
        target = root / self.path
        resolved = target.resolve()
        if resolved != root and root not in resolved.parents:
            return GradeResult(False, self.name, "path is outside the workspace")
        try:
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return GradeResult(False, self.name, "file is missing")
        except OSError as exc:
            return GradeResult(False, self.name, f"cannot open file: {exc.strerror}")
        # Checked on the open file, so a directory, FIFO, or device is never read.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return GradeResult(False, self.name, "not a regular file")
        with os.fdopen(fd, "rb") as fh:
            content = fh.read(MAX_FILE_CHARS * 4).decode("utf-8", errors="replace")
        found = self.text in content
        return GradeResult(found, self.name, "text found" if found else "text not found")


class FinalTextGrader:
    """Passes when a regular expression matches somewhere in the session's final text."""

    def __init__(self, pattern: str, *, name: str | None = None):
        if not isinstance(pattern, str):
            raise TypeError("pattern must be a string")
        try:
            self.pattern = re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"bad pattern {pattern!r}: {exc}") from None
        self.name = name or _detail(f"final_text: {pattern}")

    def grade(self, workspace: Path, session: SessionResult) -> GradeResult:
        found = self.pattern.search(session.final_text) is not None
        return GradeResult(found, self.name, "matched" if found else "no match")


# --- tasks and runs -----------------------------------------------------------------


@dataclass(frozen=True)
class EvalTask:
    task_id: str
    prompt: str
    setup: Callable[[Path], None]
    graders: tuple[Grader, ...]
    trials: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not RUN_ID_RE.match(self.task_id):
            raise ValueError(f"task_id must match {RUN_ID_RE.pattern}: {self.task_id!r}")
        if not isinstance(self.prompt, str):
            raise TypeError("prompt must be a string")
        if not callable(self.setup):
            raise TypeError("setup must be callable")
        graders = tuple(self.graders)
        if not graders:
            raise ValueError(f"{self.task_id}: a task needs at least one grader")
        for g in graders:
            if not isinstance(getattr(g, "name", None), str) or not callable(
                    getattr(g, "grade", None)):
                raise TypeError(f"{self.task_id}: not a grader: {g!r}")
        object.__setattr__(self, "graders", graders)
        if isinstance(self.trials, bool) or not isinstance(self.trials, int):
            raise TypeError("trials must be an int")
        if self.trials < 1:
            raise ValueError("trials must be at least 1")


@dataclass(frozen=True)
class TrialResult:
    trial: int
    passed: bool
    status: str  # the session status ("done", "budget", "error"), or "error" before it
    steps: int
    grades: tuple[GradeResult, ...]


@dataclass(frozen=True)
class TaskResult:
    task_id: str
    trials: tuple[TrialResult, ...]

    @property
    def passes(self) -> int:
        return sum(1 for t in self.trials if t.passed)

    @property
    def pass_rate(self) -> float:
        return self.passes / len(self.trials) if self.trials else 0.0


@dataclass(frozen=True)
class EvalReport:
    run_id: str
    tasks: tuple[TaskResult, ...]

    @property
    def total_trials(self) -> int:
        return sum(len(t.trials) for t in self.tasks)

    @property
    def total_passes(self) -> int:
        return sum(t.passes for t in self.tasks)

    def to_json(self) -> str:
        data = {"run_id": self.run_id, "tasks": [
            {"task_id": t.task_id, "trials": [
                {"trial": r.trial, "passed": r.passed, "status": r.status, "steps": r.steps,
                 "grades": [{"grader": g.grader, "passed": g.passed, "detail": g.detail}
                            for g in r.grades]}
                for r in t.trials]}
            for t in self.tasks]}
        return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=True)

    @classmethod
    def from_json(cls, text: str) -> "EvalReport":
        """Parse a report; raise ValueError if it is not valid JSON in the report shape."""
        data = json.loads(text)
        obj = _obj(data, "report", {"run_id", "tasks"})
        run_id = _typed(obj["run_id"], str, "run_id")
        if not RUN_ID_RE.match(run_id):
            raise ValueError(f"bad run_id: {run_id!r}")
        tasks = []
        seen: set[str] = set()
        for t in _typed(obj["tasks"], list, "tasks"):
            t = _obj(t, "task", {"task_id", "trials"})
            task_id = _typed(t["task_id"], str, "task_id")
            if not RUN_ID_RE.match(task_id) or task_id.casefold() in seen:
                raise ValueError(f"bad or duplicate (ignoring case) task_id: {task_id!r}")
            seen.add(task_id.casefold())
            trials = []
            for index, r in enumerate(_typed(t["trials"], list, "trials")):
                r = _obj(r, "trial", {"trial", "passed", "status", "steps", "grades"})
                grades = tuple(
                    GradeResult(passed=_typed(g["passed"], bool, "passed"),
                                grader=_typed(g["grader"], str, "grader"),
                                detail=_typed(g["detail"], str, "detail"))
                    for g in (_obj(g, "grade", {"grader", "passed", "detail"})
                              for g in _typed(r["grades"], list, "grades")))
                trial = TrialResult(trial=_typed(r["trial"], int, "trial"),
                                    passed=_typed(r["passed"], bool, "passed"),
                                    status=_typed(r["status"], str, "status"),
                                    steps=_typed(r["steps"], int, "steps"),
                                    grades=grades)
                if trial.trial != index:
                    raise ValueError(f"{task_id}: trials must be numbered 0, 1, ... in order")
                if trial.steps < 0 or trial.status not in SESSION_STATUSES:
                    raise ValueError(f"{task_id}: bad steps or status in trial {index}")
                if not grades or trial.passed != all(g.passed for g in grades):
                    raise ValueError(f"{task_id}: trial {index} passed does not match its "
                                     f"grades")
                trials.append(trial)
            tasks.append(TaskResult(task_id=task_id, trials=tuple(trials)))
        return cls(run_id=run_id, tasks=tuple(tasks))


def _obj(value: Any, what: str, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(f"{what} must be an object with keys {sorted(keys)}")
    return value


def _typed(value: Any, kind: type, what: str) -> Any:
    if kind is int and isinstance(value, bool):
        raise ValueError(f"{what} must be an int")
    if not isinstance(value, kind):
        raise ValueError(f"{what} must be {kind.__name__}")
    return value


def _registry(workspace: Path, private: Path,
              command_allow: Iterable[Iterable[str]]) -> ToolRegistry:
    policy = Policy(workspace, read_allow=["*"], write_allow=["*"],
                    command_allow=command_allow, mode=ApprovalMode.DENY, private_dir=private)
    registry = ToolRegistry()
    for tool in builtin_tools(workspace, policy):
        registry.register(tool)
    return registry


def _grade(grader: Grader, workspace: Path, session: SessionResult) -> GradeResult:
    name = _detail(str(getattr(grader, "name", "grader")))
    try:
        result = grader.grade(workspace, session)
    except Exception as exc:  # a broken grader fails its grade, not the whole eval
        return GradeResult(False, name, _detail(f"grader raised {type(exc).__name__}: {exc}"))
    if not isinstance(result, GradeResult) or not isinstance(result.passed, bool):
        return GradeResult(False, name, "grader did not return a GradeResult")
    return GradeResult(result.passed, _detail(result.grader), _detail(result.detail))


def _failed_trial(trial: int, where: str, exc: Exception) -> TrialResult:
    return TrialResult(trial=trial, passed=False, status="error", steps=0, grades=(
        GradeResult(False, where, _detail(f"{where} raised {type(exc).__name__}: {exc}")),))


def _run_trial(task: EvalTask, trial: int, model_factory: ModelFactory, budget: Budget,
               private: Path, run_id: str,
               command_allow: Iterable[Iterable[str]]) -> TrialResult:
    workspace = Path(tempfile.mkdtemp(prefix="sports-lab-eval-")).resolve()
    try:
        try:
            task.setup(workspace)
        except Exception as exc:
            return _failed_trial(trial, "setup", exc)
        try:
            model = model_factory(task.task_id, trial)
        except Exception as exc:
            return _failed_trial(trial, "model_factory", exc)
        trial_id = f"{run_id}-{task.task_id}-{trial}"
        registry = _registry(workspace, private, command_allow)
        with TraceWriter(private / "traces" / f"{trial_id}.jsonl") as trace, \
                Ledger(private / "ledger.db") as ledger:
            session = run_session(task.prompt, model, registry, budget, trace, ledger,
                                  trial_id, branch="eval")
        grades = tuple(_grade(g, workspace, session) for g in task.graders)
        return TrialResult(trial=trial, passed=all(g.passed for g in grades),
                           status=session.status, steps=session.steps, grades=grades)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def run_eval(tasks: Iterable[EvalTask], model_factory: ModelFactory, *, budget: Budget,
             private_dir: str | Path,
             command_allow: Iterable[Iterable[str]] = DEFAULT_COMMAND_ALLOW,
             run_id: str | None = None) -> EvalReport:
    """Run every trial of every task and return the report (not saved; see save_report)."""
    tasks = list(tasks)
    if not all(isinstance(t, EvalTask) for t in tasks):
        raise TypeError("tasks must be EvalTask objects")
    # Compared ignoring case: t1 and T1 would share trace files on macOS or Windows.
    ids = [t.task_id.casefold() for t in tasks]
    if len(set(ids)) != len(ids):
        raise ValueError(f"duplicate task ids (ignoring case): "
                         f"{sorted({i for i in ids if ids.count(i) > 1})}")
    if not callable(model_factory):
        raise TypeError("model_factory must be callable")
    if not isinstance(budget, Budget):
        raise TypeError("budget must be a Budget")
    run_id = new_run_id() if run_id is None else run_id
    _check_run_id(run_id)
    if budget.max_steps is None and budget.max_wall_s is None:
        raise ValueError("budget must set max_steps or max_wall_s so each session ends")
    command_allow = tuple(tuple(p) for p in command_allow)
    # Checked before any trial, so a bad run never stops partway and loses results.
    trial_ids = [f"{run_id}-{t.task_id}-{i}" for t in tasks for i in range(t.trials)]
    for tid in trial_ids:
        if not IDENT_RE.match(tid) or has_secret(tid):
            raise ValueError(f"run_id plus task_id is too long or invalid for a trial id: "
                             f"{tid!r}")
    private = ensure_private_layout(private_dir)
    if os.path.lexists(report_path(private, run_id)):
        raise ValueError(f"an eval report already exists for run id {run_id!r}")
    with Ledger(private / "ledger.db") as ledger:
        used = [tid for tid in trial_ids if ledger.get_run(tid) is not None]
    used += [tid for tid in trial_ids
             if os.path.lexists(private / "traces" / f"{tid}.jsonl")]
    if used:
        raise ValueError(f"run id {run_id!r} was already used in this private directory")
    results = []
    for task in tasks:
        trials = tuple(_run_trial(task, i, model_factory, budget, private, run_id,
                                  command_allow) for i in range(task.trials))
        results.append(TaskResult(task_id=task.task_id, trials=trials))
    return EvalReport(run_id=run_id, tasks=tuple(results))


# --- saved reports ------------------------------------------------------------------


def _check_run_id(run_id: Any) -> None:
    # casefold: macOS and Windows file systems ignore case, so "Baseline" is baseline.json.
    if (not isinstance(run_id, str) or not RUN_ID_RE.match(run_id)
            or run_id.casefold() in RESERVED_RUN_IDS):
        raise ValueError(f"run_id must match {RUN_ID_RE.pattern} and not be reserved "
                         f"({sorted(RESERVED_RUN_IDS)}, in any case)")


def report_path(private_dir: str | Path, run_id: str) -> Path:
    _check_run_id(run_id)
    private = ensure_outside_git_repo(private_dir)
    evals = private / "evals"
    if os.path.islink(evals):
        raise ValueError(f"refusing an evals directory that is a symlink: {evals}")
    return evals / f"{run_id}.json"


def save_report(report: EvalReport, private_dir: str | Path) -> Path:
    """Write the report to <private>/evals/<run-id>.json and return its path.

    Raises FileExistsError if a report (or anything else) is already at that path.
    """
    if not isinstance(report, EvalReport):
        raise TypeError("report must be an EvalReport")
    path = report_path(private_dir, report.run_id)
    make_private_parents(path)
    if not path.parent.is_dir():
        raise ValueError(f"not a directory: {path.parent}")
    fd = open_private(path, os.O_WRONLY | os.O_EXCL)  # never overwrites a saved report
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(report.to_json() + "\n")
    return path.resolve()


def load_report(path: str | Path) -> EvalReport:
    """Read a saved report: no symlink, a regular file, at most MAX_REPORT_BYTES."""
    fd = os.open(ensure_outside_git_repo(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_REPORT_BYTES:
        os.close(fd)
        raise ValueError(f"not a regular report file of at most {MAX_REPORT_BYTES} bytes: "
                         f"{path}")
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(MAX_REPORT_BYTES + 1)
    if len(data) > MAX_REPORT_BYTES:
        raise ValueError(f"report is larger than {MAX_REPORT_BYTES} bytes: {path}")
    try:
        return EvalReport.from_json(data.decode("ascii"))
    except UnicodeDecodeError as exc:
        raise ValueError(f"report is not ASCII JSON: {path}") from exc
