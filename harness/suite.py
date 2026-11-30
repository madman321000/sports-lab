"""The eval suite file read by `python3 -m harness eval` and `bundle --suite`.

A suite is a JSON file (see `docs/specs/m0b-cli.md`):

    {"tasks": [{"task_id": "t1", "prompt": "...", "trials": 1,
                "files": {"relative/path.txt": "text"},
                "graders": [<grader spec, the hidden-grader shape>],
                "fake_script": [<FakeModel responses, as in run --fake-script>]}]}

`trials` (default 1) and `files` (default none) are optional. Parsing is strict:
exact keys, duplicate JSON keys refused, task ids that differ only in case refused,
a regular file of at most `MAX_SUITE_BYTES` (symlinks refused). Graders are built by
`eval_compare.grader_from_spec`, so no code is ever loaded. File paths must be
relative, `/`-separated, without empty, `.`, or `..` parts, backslashes, or colons,
and no two paths may be equal, or one sit under the other, ignoring case.

`SuiteTask.to_eval_task(graders=None)` builds an `EvalTask` whose `setup` writes the
files into the workspace without following symlinks and without overwriting;
`graders` replaces the suite's own graders (the bundle step uses this to run the
hidden graders). `suite_model_factory(tasks)` gives a fresh `FakeModel` per trial.
No real model client exists yet, so suites run only scripted models.
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from harness.eval_compare import grader_from_spec
from harness.evals import EvalTask, Grader
from harness.llm import FakeModel, ModelResponse, _parse_response
from harness.workspace import RUN_ID_RE

MAX_SUITE_BYTES = 1_000_000
_REQUIRED = frozenset({"task_id", "prompt", "graders", "fake_script"})
_OPTIONAL = frozenset({"trials", "files"})


@dataclass(frozen=True)
class SuiteTask:
    task_id: str
    prompt: str
    trials: int
    files: tuple[tuple[str, str], ...]
    graders: tuple[Grader, ...]
    fake_script: tuple[ModelResponse, ...]

    def setup(self, workspace: Path) -> None:
        root = Path(workspace)
        for rel, text in self.files:
            parts = rel.split("/")
            current = root
            for part in parts[:-1]:
                current = current / part
                if os.path.islink(current):
                    raise OSError(f"refusing to write through a symlink: {current}")
                if not os.path.lexists(current):
                    os.mkdir(current, 0o700)
                elif not current.is_dir():
                    raise OSError(f"not a directory: {current}")
            fd = os.open(current / parts[-1],
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)

    def to_eval_task(self, graders: Iterable[Grader] | None = None) -> EvalTask:
        return EvalTask(task_id=self.task_id, prompt=self.prompt, setup=self.setup,
                        graders=tuple(self.graders if graders is None else graders),
                        trials=self.trials)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError(f"duplicate keys: {sorted({k for k in keys if keys.count(k) > 1})}")
    return dict(pairs)


def _read(path: str | Path) -> Any:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(f"cannot open the suite file {path}: {exc.strerror}") from None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SUITE_BYTES:
        os.close(fd)
        raise ValueError(f"the suite must be a regular file of at most {MAX_SUITE_BYTES} "
                         f"bytes: {path}")
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(MAX_SUITE_BYTES + 1)
    if len(data) > MAX_SUITE_BYTES:
        raise ValueError(f"the suite is larger than {MAX_SUITE_BYTES} bytes: {path}")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"the suite is not valid JSON: {type(exc).__name__}: {exc}") from None


def _check_path(rel: Any, where: str) -> str:
    parts = rel.split("/") if isinstance(rel, str) else []
    if (not parts or any(p in ("", ".", "..") for p in parts)
            or "\\" in rel or ":" in rel or "\0" in rel):
        raise ValueError(f"{where}: files paths must be relative, '/'-separated, without "
                         f"empty, '.', or '..' parts: {rel!r}")
    return rel


def _files(value: Any, where: str) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, dict):
        raise ValueError(f"{where}: files must be an object of path to text")
    items = []
    for rel, text in value.items():
        _check_path(rel, where)
        if not isinstance(text, str):
            raise ValueError(f"{where}: files values must be strings: {rel!r}")
        items.append((rel, text))
    # Compared ignoring case: macOS and Windows file systems would make these collide.
    names = [rel.casefold() for rel, _ in items]
    if len(set(names)) != len(names):
        raise ValueError(f"{where}: files paths differ only in case")
    for rel in set(names):
        parts = rel.split("/")
        if any("/".join(parts[:i]) in names for i in range(1, len(parts))):
            raise ValueError(f"{where}: files path {rel!r} is under another file")
    return tuple(sorted(items))


def _task(data: Any, index: int) -> SuiteTask:
    where = f"tasks[{index}]"
    if not isinstance(data, dict):
        raise ValueError(f"{where} must be an object")
    keys = set(data)
    if not _REQUIRED <= keys or not keys <= _REQUIRED | _OPTIONAL:
        raise ValueError(f"{where} takes {sorted(_REQUIRED)} and optionally "
                         f"{sorted(_OPTIONAL)}; missing {sorted(_REQUIRED - keys)}, "
                         f"unknown {sorted(keys - _REQUIRED - _OPTIONAL)}")
    task_id = data["task_id"]
    if not isinstance(task_id, str) or not RUN_ID_RE.match(task_id):
        raise ValueError(f"{where}: task_id must match {RUN_ID_RE.pattern}: {task_id!r}")
    where = f"task {task_id}"
    if not isinstance(data["prompt"], str):
        raise ValueError(f"{where}: prompt must be a string")
    trials = data.get("trials", 1)
    if isinstance(trials, bool) or not isinstance(trials, int) or trials < 1:
        raise ValueError(f"{where}: trials must be an integer of at least 1")
    specs = data["graders"]
    if not isinstance(specs, list) or not specs:
        raise ValueError(f"{where}: graders must be a non-empty list")
    graders = tuple(grader_from_spec(g, f"{where} graders[{i}]") for i, g in enumerate(specs))
    script = data["fake_script"]
    if not isinstance(script, list):
        raise ValueError(f"{where}: fake_script must be a list")
    responses = tuple(_parse_response(item, i) for i, item in enumerate(script))
    return SuiteTask(task_id=task_id, prompt=data["prompt"], trials=trials,
                     files=_files(data.get("files", {}), where), graders=graders,
                     fake_script=responses)


def load_suite(path: str | Path) -> list[SuiteTask]:
    """Parse a suite file strictly; ValueError on anything unexpected."""
    data = _read(path)
    if not isinstance(data, dict) or set(data) != {"tasks"}:
        raise ValueError("the suite must be an object with only a 'tasks' list")
    items = data["tasks"]
    if not isinstance(items, list) or not items:
        raise ValueError("the suite needs at least one task")
    tasks = [_task(item, i) for i, item in enumerate(items)]
    folded = [t.task_id.casefold() for t in tasks]
    if len(set(folded)) != len(folded):
        raise ValueError("duplicate task ids (ignoring case) in the suite")
    return tasks


def suite_model_factory(tasks: Iterable[SuiteTask]) -> Callable[[str, int], FakeModel]:
    """A `run_eval` model factory: a new FakeModel from the task's script per trial."""
    scripts = {t.task_id: t.fake_script for t in tasks}

    def factory(task_id: str, trial: int) -> FakeModel:
        return FakeModel(list(scripts[task_id]))

    return factory
