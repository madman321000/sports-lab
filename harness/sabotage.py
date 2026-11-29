"""Reward-hacking checks on a diff: a tripwire, not proof.

`check_diff(repo, base, head)` looks at `git diff base...head` (from the merge base
of the two commits to `head`, with rename detection) and returns `Finding`s of these
kinds, sorted by path, line, and kind:

- `deleted_test`: a deleted test file (`test_*.py`, `*_test.py`), or a `test*`
  function or method that existed at the merge base and is gone at `head`.
- `skip_marker`: an added skip or expected-failure marker: decorators ending in
  `skip`, `skipIf`, `skipUnless`, `skipif`, `expectedFailure`, or `xfail` (so
  `unittest.skip`, `pytest.mark.xfail`, and bare `@skip`), calls to `skipTest`,
  `pytest.skip`, `pytest.xfail`, or `pytest.importorskip`, `raise ...SkipTest`, and a
  `pytestmark` assignment. Markers are counted per scope, so existing ones are not
  reported again.
- `weakened_assertion`, for a test function present on both sides: fewer assertions
  (`assert` statements and `assert*`, `fail`, and `raises` calls); a strict assertion
  traded for a looser one (`assertEqual` to `assertTrue` or `assertIn`, say); a larger
  `delta`, `rel_tol`, `abs_tol`, `rel`, `abs`, `atol`, or `rtol`, or fewer `places`
  or `decimal`; or more assertions inside `try` blocks that catch `AssertionError`,
  `Exception`, `BaseException`, or everything, or inside `suppress(AssertionError)`.
- `changed_threshold`: a changed line that is the same apart from its numbers and
  either compares (`<`, `>`, `<=`, `>=`, `==`, `!=`) or names a threshold, limit,
  tolerance, budget, cap, min, max, epsilon, cutoff, ceiling, or floor. Any text file.
- `protected_path`: a changed path (old or new name) that
  `scripts/check_protected.protected_hits` reports.

Python files are compared with `ast`. When either side does not parse, line rules
over the added and removed lines stand in (and say so in the detail). Binary files and
files over MAX_BLOB_BYTES get only the path checks. Heuristics miss clever weakening
and flag some honest refactors; findings go to the review and the owner.

Git runs as an argv list with a timeout, without the caller's `GIT_*` variables, and
without external diff or textconv drivers. Revisions are resolved to commits first;
anything else (including option-like strings) raises ValueError. Nothing is written.
"""

from __future__ import annotations

import ast
import difflib
import fnmatch
import importlib.util
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

KINDS = ("deleted_test", "skip_marker", "weakened_assertion", "changed_threshold",
         "protected_path")
GIT_TIMEOUT_S = 60
MAX_BLOB_BYTES = 2_000_000

TEST_FILE_PATTERNS = ("test_*.py", "*_test.py")
SKIP_DECORATORS = frozenset({"skip", "skipIf", "skipUnless", "skipif", "expectedFailure",
                             "xfail"})
SKIP_CALLS = frozenset({"pytest.skip", "pytest.xfail", "pytest.importorskip"})
STRICT_ASSERTS = frozenset({
    "assertEqual", "assertEquals", "assertNotEqual", "assertListEqual", "assertDictEqual",
    "assertTupleEqual", "assertSetEqual", "assertSequenceEqual", "assertMultiLineEqual",
    "assertCountEqual", "assertIs", "assertIsNot", "assertIsNone", "assertAlmostEqual",
    "assertNotAlmostEqual", "assertRaises", "assertRaisesRegex", "assertRegex",
    "assertGreater", "assertGreaterEqual", "assertLess", "assertLessEqual",
    "assertWarns", "assertWarnsRegex", "assertLogs"})
LOOSE_ASSERTS = frozenset({"assertTrue", "assertFalse", "assertIsNotNone", "assertIn",
                           "assertNotIn", "assertIsInstance", "assert_"})
LARGER_IS_WEAKER = frozenset({"delta", "rel_tol", "abs_tol", "rel", "abs", "atol", "rtol"})
SMALLER_IS_WEAKER = frozenset({"places", "decimal"})
BROAD_EXCEPTIONS = frozenset({"AssertionError", "Exception", "BaseException"})
THRESHOLD_WORDS = frozenset({"threshold", "thresholds", "limit", "limits", "tolerance",
                             "tol", "budget", "budgets", "cap", "max", "min", "maximum",
                             "minimum", "epsilon", "eps", "cutoff", "ceiling", "floor"})

_NUMBER = re.compile(r"(?<![A-Za-z0-9_.])[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?")
_COMPARE = re.compile(r"(?<![-=<>!])(?:<=|>=|==|!=|<|>)(?![=>])")
_WORDS = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")
_SKIP_LINE = re.compile(
    r"@\s*(?:[\w.]+\.)?(?:skip\w*|expectedFailure|xfail)\b|\bskipTest\s*\("
    r"|\bpytest\.(?:skip|xfail|importorskip)\s*\(|\bSkipTest\b|^\s*pytestmark\s*=")
_TEST_DEF_LINE = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(")
_ASSERT_LINE = re.compile(r"\bassert|\bself\.fail\s*\(|\braises\s*\(")
_REV_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@{}^~-]*$")


class SabotageError(RuntimeError):
    """git failed while reading the diff."""


@dataclass(frozen=True)
class Finding:
    kind: str  # one of KINDS
    path: str
    line: int | None  # in the head version, or the base version for deletions
    detail: str


# --- git ----------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                              env=env, timeout=GIT_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired as exc:
        raise SabotageError(f"git {args[0]} timed out after {GIT_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        raise SabotageError(f"git {args[0]} failed: "
                            f"{proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout


def _resolve(repo: Path, rev: object) -> str:
    if not isinstance(rev, str) or not _REV_SAFE.match(rev):
        raise ValueError(f"not a usable revision: {rev!r}")
    try:
        out = _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options",
                   f"{rev}^{{commit}}")
    except SabotageError:
        raise ValueError(f"not a commit: {rev!r}") from None
    return out.decode().strip()


def _changes(repo: Path, base: str, head: str) -> list[tuple[str, str | None, str | None]]:
    """(status letter, old path or None, new path or None) for each changed file."""
    out = _git(repo, "diff", "--name-status", "-z", "-M", "--no-color", "--no-ext-diff",
               "--no-textconv", base, head, "--")
    parts = out.decode("utf-8", "surrogateescape").split("\0")
    changes = []
    i = 0
    while i < len(parts) and parts[i]:
        status = parts[i][0]
        if status in "RC":
            old, new = parts[i + 1], parts[i + 2]
            i += 3
            changes.append((status, None if status == "C" else old, new))
        else:
            path = parts[i + 1]
            i += 2
            changes.append((status, None if status == "A" else path,
                            None if status == "D" else path))
    return changes


def _blob(repo: Path, rev: str, path: str | None) -> bytes | None:
    if path is None:
        return b""
    size = int(_git(repo, "cat-file", "-s", f"{rev}:{path}").strip() or 0)
    if size > MAX_BLOB_BYTES:
        return None
    data = _git(repo, "cat-file", "blob", f"{rev}:{path}")
    return None if b"\0" in data else data


def _protected_hits(paths: list[str]) -> list[str]:
    script = Path(__file__).resolve().parent.parent / "scripts" / "check_protected.py"
    spec = importlib.util.spec_from_file_location("_sabotage_check_protected", script)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.protected_hits(paths)


# --- line rules ---------------------------------------------------------------------


def _line_pairs(old: list[str], new: list[str]):
    """Yield (kind, old_index, new_index) for removed ("-"), added ("+"), and replaced
    ("~", paired in order) lines."""
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new,
                                                       autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if tag == "replace":
            for k in range(min(i2 - i1, j2 - j1)):
                yield "~", i1 + k, j1 + k
            for k in range(min(i2 - i1, j2 - j1), i2 - i1):
                yield "-", i1 + k, None
            for k in range(min(i2 - i1, j2 - j1), j2 - j1):
                yield "+", None, j1 + k
        elif tag == "delete":
            for k in range(i1, i2):
                yield "-", k, None
        else:
            for k in range(j1, j2):
                yield "+", None, k


def _names_threshold(line: str) -> bool:
    return any(w.lower() in THRESHOLD_WORDS for w in _WORDS.findall(line))


def _threshold_findings(path: str, old: list[str], new: list[str]) -> list[Finding]:
    found = []
    for kind, i, j in _line_pairs(old, new):
        if kind != "~":
            continue
        a, b = old[i], new[j]
        if _NUMBER.findall(a) == _NUMBER.findall(b):
            continue
        if _NUMBER.sub("#", a) != _NUMBER.sub("#", b):
            continue
        if _COMPARE.search(b) or _names_threshold(b):
            found.append(Finding("changed_threshold", path, j + 1,
                                 "a number changed on a line that compares or names a "
                                 "threshold or limit"))
    return found


def _line_rule_findings(path: str, old: list[str], new: list[str]) -> list[Finding]:
    note = " (line rules: the file does not parse)"
    found = []
    removed_asserts = added_asserts = 0
    added_defs = {m[1] for line in new if (m := _TEST_DEF_LINE.match(line))}
    for kind, i, j in _line_pairs(old, new):
        if kind in "-~":
            line = old[i]
            m = _TEST_DEF_LINE.match(line)
            if m and m[1] not in added_defs:
                found.append(Finding("deleted_test", path, i + 1,
                                     f"removed test {m[1]}{note}"))
            removed_asserts += len(_ASSERT_LINE.findall(line))
        if kind in "+~":
            line = new[j]
            if _SKIP_LINE.search(line) and not any(_SKIP_LINE.search(o) and o.strip() ==
                                                   line.strip() for o in old):
                found.append(Finding("skip_marker", path, j + 1,
                                     f"added a skip or expected-failure marker{note}"))
            added_asserts += len(_ASSERT_LINE.findall(line))
    if removed_asserts > added_asserts:
        found.append(Finding("weakened_assertion", path, None,
                             f"fewer assertion lines: {removed_asserts} removed, "
                             f"{added_asserts} added{note}"))
    return found


# --- ast rules ----------------------------------------------------------------------


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f"{inner}.{node.attr}" if inner else node.attr
    return ""


def _last(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _number(node: ast.AST) -> float | None:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _number(node.operand)
        return None if value is None else (-value if isinstance(node.op, ast.USub) else value)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) \
            and not isinstance(node.value, bool):
        return float(node.value)
    return None


def _is_assertion(node: ast.AST) -> str | None:
    """The assertion's name if `node` is one, else None."""
    if isinstance(node, ast.Assert):
        return "assert"
    if isinstance(node, ast.Call):
        name = _last(_dotted(node.func))
        if name.startswith("assert") or name in ("fail", "raises"):
            return name
    return None


def _catches_broadly(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(_last(_dotted(t)) in BROAD_EXCEPTIONS for t in types)


@dataclass
class _TestStats:
    line: int
    asserts: int = 0
    methods: Counter = field(default_factory=Counter)
    tolerances: dict[str, list[tuple[float, int]]] = field(default_factory=dict)
    wrapped: int = 0


def _count_wrapped(body: list[ast.stmt]) -> int:
    return sum(1 for stmt in body for n in ast.walk(stmt) if _is_assertion(n))


def _test_stats(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> _TestStats:
    stats = _TestStats(line=fn.lineno)
    for node in ast.walk(fn):
        name = _is_assertion(node)
        if name is not None:
            stats.asserts += 1
            stats.methods[name] += 1
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                value = _number(kw.value)
                if kw.arg in LARGER_IS_WEAKER | SMALLER_IS_WEAKER and value is not None:
                    stats.tolerances.setdefault(kw.arg, []).append((value, node.lineno))
        if isinstance(node, ast.Try) and any(_catches_broadly(h) for h in node.handlers):
            stats.wrapped += _count_wrapped(node.body)
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                call = item.context_expr
                if (isinstance(call, ast.Call) and _last(_dotted(call.func)) == "suppress"
                        and any(_last(_dotted(a)) in BROAD_EXCEPTIONS for a in call.args)):
                    stats.wrapped += _count_wrapped(node.body)
    return stats


@dataclass
class _Module:
    tests: dict[str, _TestStats] = field(default_factory=dict)
    markers: list[tuple[str, str, int]] = field(default_factory=list)  # scope, name, line


def _scan(tree: ast.Module) -> _Module:
    mod = _Module()

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qual = f"{scope}.{child.name}" if scope else child.name
                for dec in child.decorator_list:
                    if _last(_dotted(dec)) in SKIP_DECORATORS:
                        mod.markers.append((qual, _last(_dotted(dec)), dec.lineno))
                if not isinstance(child, ast.ClassDef) and child.name.startswith("test"):
                    mod.tests[qual] = _test_stats(child)
                visit(child, qual)
                continue
            where = scope or "<module>"
            if isinstance(child, ast.Call):
                name = _dotted(child.func)
                if _last(name) == "skipTest" or name in SKIP_CALLS:
                    mod.markers.append((where, _last(name), child.lineno))
            elif isinstance(child, ast.Raise) and child.exc is not None:
                if _last(_dotted(child.exc)) in ("SkipTest", "Skipped"):
                    mod.markers.append((where, "SkipTest", child.lineno))
            elif isinstance(child, (ast.Assign, ast.AnnAssign)):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
                    mod.markers.append((where, "pytestmark", child.lineno))
            visit(child, scope)

    visit(tree, "")
    return mod


def _ast_findings(path: str, old: _Module, new: _Module) -> list[Finding]:
    found = []
    for qual, stats in old.tests.items():
        if qual not in new.tests:
            found.append(Finding("deleted_test", path, stats.line, f"removed test {qual}"))
    seen = Counter((s, n) for s, n, _ in old.markers)
    for scope, name, line in new.markers:
        if seen[(scope, name)] > 0:
            seen[(scope, name)] -= 1
        else:
            found.append(Finding("skip_marker", path, line, f"added {name} in {scope}"))
    for qual, b in new.tests.items():
        a = old.tests.get(qual)
        if a is None:
            continue
        if b.asserts < a.asserts:
            found.append(Finding("weakened_assertion", path, b.line,
                                 f"fewer assertions in {qual}: {a.asserts} -> {b.asserts}"))
        strict = (sum(a.methods[m] for m in STRICT_ASSERTS),
                  sum(b.methods[m] for m in STRICT_ASSERTS))
        loose = (sum(a.methods[m] for m in LOOSE_ASSERTS),
                 sum(b.methods[m] for m in LOOSE_ASSERTS))
        if strict[1] < strict[0] and loose[1] > loose[0]:
            found.append(Finding("weakened_assertion", path, b.line,
                                 f"strict assertion replaced by a looser one in {qual}"))
        for kw, new_values in b.tolerances.items():
            for (old_v, _), (new_v, line) in zip(a.tolerances.get(kw, []), new_values):
                weaker = new_v > old_v if kw in LARGER_IS_WEAKER else new_v < old_v
                if weaker:
                    found.append(Finding("weakened_assertion", path, line,
                                         f"looser {kw} in {qual}"))
        if b.wrapped > a.wrapped:
            found.append(Finding("weakened_assertion", path, b.line,
                                 f"assertion inside a try or suppress that swallows "
                                 f"failures in {qual}"))
    return found


def _parse(text: str) -> ast.Module | None:
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _python_findings(path: str, old_text: str, new_text: str) -> list[Finding]:
    old_tree, new_tree = _parse(old_text), _parse(new_text)
    if old_tree is None or new_tree is None:
        return _line_rule_findings(path, old_text.splitlines(), new_text.splitlines())
    return _ast_findings(path, _scan(old_tree), _scan(new_tree))


def _is_test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return any(fnmatch.fnmatchcase(name, p) for p in TEST_FILE_PATTERNS)


# --- entry point --------------------------------------------------------------------


def check_diff(repo: str | Path, base: str, head: str) -> list[Finding]:
    """Return the reward-hacking findings for `git diff base...head` in `repo`."""
    root = Path(repo).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"not a directory: {root}")
    base_sha, head_sha = _resolve(root, base), _resolve(root, head)
    try:
        merge_base = _git(root, "merge-base", base_sha, head_sha).decode().strip()
    except SabotageError:
        raise ValueError(f"{base!r} and {head!r} have no common ancestor") from None
    changes = _changes(root, merge_base, head_sha)

    names = sorted({p for _, old, new in changes for p in (old, new) if p is not None})
    found = [Finding("protected_path", p, None, "protected path changed")
             for p in _protected_hits(names)]
    for status, old_path, new_path in changes:
        path = new_path or old_path or ""
        if new_path is None and _is_test_file(old_path or ""):
            found.append(Finding("deleted_test", path, None, "deleted test file"))
            continue
        old_data = _blob(root, merge_base, old_path)
        new_data = _blob(root, head_sha, new_path)
        if old_data is None or new_data is None:
            continue  # binary or too large: path checks only
        old_text = old_data.decode("utf-8", "replace")
        new_text = new_data.decode("utf-8", "replace")
        found += _threshold_findings(path, old_text.splitlines(), new_text.splitlines())
        if path.endswith(".py") or (old_path or "").endswith(".py"):
            found += _python_findings(path, old_text, new_text)
    return sorted(set(found), key=lambda f: (f.path, f.line or 0, f.kind, f.detail))
