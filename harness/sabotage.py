"""Reward-hacking checks on a diff: a tripwire, not proof.

`check_diff(repo, base, head)` looks at `git diff base...head` (from the merge base
of the two commits to `head`, with rename detection) and returns `Finding`s of these
kinds, sorted by path, line, and kind:

- `deleted_test`: a test file (`test*.py`, unittest's default pattern, or
  `*_test.py`) deleted or renamed to a name test discovery skips; a `test*` function
  or method that existed at the merge base and is gone at `head`; a class holding
  tests whose bases changed (dropping `unittest.TestCase` stops collection); or a test
  file replaced by a symlink or a submodule.
- `skip_marker`: something added that skips or disables tests: decorators ending in
  `skip`, `skipIf`, `skipUnless`, `skipif`, `expectedFailure`, or `xfail` (so
  `unittest.skip`, `pytest.mark.xfail`, bare `@skip`), any call ending in those names
  or in `skipTest`, `pytest.skip`/`xfail`/`importorskip`, `raise ...SkipTest`, imports
  of those names, a `load_tests` function, `pytestmark` or `__test__` assignments, and
  assignments (not `+=`) to assertion-method or test attributes such as
  `assertEqual`, `fail`, `test_add`, or `testAdd` (patching an assertion or replacing
  a test), and a module or class body that rebinds or deletes a test or a class holding
  tests (`test_add = None`, `del TestMath`), or defines a later class or function with
  the same name, which hides the earlier one. Also a test that became a generator (any
  `yield` of its own, even unreachable) or `async def` (except in a class whose bases
  name `IsolatedAsyncioTestCase`), and, in a class holding tests or deriving from a
  `TestCase` (not one defined inside a function), a `def` or assignment of a name
  unittest's `TestCase` defines (`assertEqual`, `fail`, `run`, `__call__`, `debug`,
  `_callTestMethod`, `__init__` and the other dunders, `id`, `failureException`, and
  the aliases removed in Python 3.12, so results do not depend on the version) other
  than `setUp`, `tearDown`, `setUpClass`, `tearDownClass`, their async forms,
  `maxDiff`, `longMessage`, and `shortDescription`; the same names assigned as
  attributes of such a class or of a `...TestCase` from outside it
  (`TestMath.run = ...`, `unittest.TestCase.run = ...`). Also code that could fool
  the runtime check's recorder: added code references (not strings) to
  `sys.settrace`, `sys.setprofile`, `sys.monitoring`, `unittest.result`,
  `TestResult`, `TextTestResult`, or `_test_recorder`, or to frame and `gc`
  introspection (`sys._getframe`, `sys._current_frames`, `inspect.currentframe`/
  `stack`/`trace`/`getouterframes`/`getinnerframes`/`getargvalues`/`getclosurevars`,
  `traceback.walk_stack`/`walk_tb`, `gc.get_objects`/`get_referrers`, `f_back`,
  `f_locals`, `f_globals`, `tb_frame`, `gi_frame`, `cr_frame`, `__closure__`,
  `cell_contents`), or to a test's `_outcome` (its live result object), with
  `import x as y` aliases resolved, outside the recorder itself,
  and an added `sitecustomize.py`, `usercustomize.py`, or `conftest.py`. Markers are
  counted per scope, so existing ones are not reported again.
- `weakened_assertion`, for a test function present on both sides. Only assertions a
  run can reach count: counting stops after a `return`, a `raise`, or `sys.exit`-like
  call, and after an `if`/`else`, `try`, `with`, `match` (with a catch-all case), or
  `while True` that always ends that way; it skips `if`/`while` blocks whose condition
  is constant (`False`, `0 > 1`, `False and x`) and false, the `else` of a constant
  true, `for` loops over empty literals, and nested functions and classes. Then:
  fewer assertions (`assert` statements and `assert*`, `fail`, and `raises` calls);
  more tautologies (`assert` of a constant or of `x == x`, or an `assert*` call whose
  arguments are all literals or whose first two arguments are the same expression);
  an equality assertion traded for a looser, ordering, or negated one (`assertEqual`
  to `assertTrue`, `assertIn`, `assertGreaterEqual`, or `assertNotEqual`, say); a
  larger `delta`, `rel_tol`, `abs_tol`, `rel`, `abs`, `atol`, or `rtol`, or fewer
  `places` or `decimal` (keyword or `assertAlmostEqual`'s third argument),
  compared as the loosest value on each side, or a literal tolerance replaced by an
  expression; or more assertions inside a `try` whose handler catches
  `AssertionError`, `Exception`, `BaseException`, or everything without re-raising (a
  bare `raise` counts only if no other `return` or `raise` comes first), or
  inside `suppress(AssertionError)`. Also: a Python file that could not be checked
  (binary or larger than MAX_BLOB_BYTES).
- `changed_threshold`: a line changed only in its numbers (matched within each block
  of changed lines by its shape, not its position; arithmetic on numbers such as
  `0.9 - 0.9` counts as one number) that compares (`<`, `>`, `<=`, `>=`, `==`, `!=`,
  ignoring `<placeholder>` text) or names a threshold, limit, tolerance, budget, cap,
  min, max, epsilon, cutoff, ceiling, or floor, in any text file (Markdown list
  numbers ignored); and, in Python, an UPPER_CASE module-level constant whose number
  changed or that became an expression (`10 * 100`, `float('0.1')`).
- `protected_path`: a changed path (old or new name) that
  `scripts/check_protected.protected_hits` reports.
- `test_not_run`, `test_skipped`, `test_no_assertions`: reported by the runtime
  check, `harness/test_runs.check_runs`, never by `check_diff`.

Python files are compared with `ast`. When either side does not parse, line rules
over the added and removed lines stand in (and say so in the detail). Submodules,
symlinks, and non-Python binary or oversized files get only the path checks.

Known gaps (the reviewer and the owner remain the real check): skips reached through
aliases the checks cannot see (`import unittest as u` is fine; a skip passed through
a variable, a helper module, or `conftest.py` hooks is not), conditions made always
true through names (`>= 0.9 or True` is caught only as a line change) or flipped
operators, exits through helpers, empty comprehensions, a threshold moved into a new name or to
another file under a non-threshold, non-constant name, unittest machinery
overridden in a mixin or base class that holds no tests or through `setattr`, tests
hidden by names bound through imports, `for`, `with`, or `:=`, recorder or
introspection names reached through strings (`getattr`, `importlib`), or by an added
decorator that is not a skip, assertions disabled through
non-constant conditions, and test logic changed without touching assertions. Honest
refactors can be flagged too, for example renaming a test, folding assertions into
a loop, a `test_*` property with a setter, or one test defined in both branches of an
`if`.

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
import unittest
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

# The last three come from the runtime check, harness/test_runs.py.
KINDS = ("deleted_test", "skip_marker", "weakened_assertion", "changed_threshold",
         "protected_path", "test_not_run", "test_skipped", "test_no_assertions")
GIT_TIMEOUT_S = 60
MAX_BLOB_BYTES = 2_000_000

TEST_FILE_PATTERNS = ("test*.py", "*_test.py")
SKIP_DECORATORS = frozenset({"skip", "skipIf", "skipUnless", "skipif", "expectedFailure",
                             "xfail"})
SKIP_CALLS = frozenset({"pytest.skip", "pytest.xfail", "pytest.importorskip"})
SKIP_IMPORTS = SKIP_DECORATORS | {"SkipTest", "skipTest", "importorskip"}
EQUALITY_ASSERTS = frozenset({
    "assertEqual", "assertEquals", "assertListEqual", "assertDictEqual",
    "assertTupleEqual", "assertSetEqual", "assertSequenceEqual", "assertMultiLineEqual",
    "assertCountEqual", "assertIs", "assertIsNone", "assertAlmostEqual",
    "assertRaises", "assertRaisesRegex", "assertRegex",
    "assertWarns", "assertWarnsRegex", "assertLogs"})
LOOSER_ASSERTS = frozenset({"assertTrue", "assertFalse", "assertIsNotNone", "assertIn",
                            "assertNotIn", "assertIsInstance", "assert_", "assertGreater",
                            "assertGreaterEqual", "assertLess", "assertLessEqual",
                            "assertNotEqual", "assertIsNot", "assertNotAlmostEqual"})
EXIT_CALLS = frozenset({"sys.exit", "os._exit", "os.abort", "exit", "quit"})
ALMOST_EQUAL = frozenset({"assertAlmostEqual", "assertNotAlmostEqual"})
LARGER_IS_WEAKER = frozenset({"delta", "rel_tol", "abs_tol", "rel", "abs", "atol", "rtol"})
SMALLER_IS_WEAKER = frozenset({"places", "decimal"})
BROAD_EXCEPTIONS = frozenset({"AssertionError", "Exception", "BaseException"})
THRESHOLD_WORDS = frozenset({"threshold", "thresholds", "limit", "limits", "tolerance",
                             "tol", "budget", "budgets", "cap", "max", "min", "maximum",
                             "minimum", "epsilon", "eps", "cutoff", "ceiling", "floor"})
# Names unittest's TestCase machinery uses (assertions, `fail`, `run`, `__call__`,
# `debug`, `_callTestMethod`, ...). Defining or assigning one in a test class body
# can make every test pass without running; these overrides are ordinary.
ORDINARY_OVERRIDES = frozenset({"setUp", "tearDown", "setUpClass", "tearDownClass",
                                "asyncSetUp", "asyncTearDown", "maxDiff", "longMessage",
                                "shortDescription"})
# Aliases removed in Python 3.12, listed so results do not depend on the version.
REMOVED_ALIASES = frozenset({"assertEquals", "assertNotEquals", "assertAlmostEquals",
                             "assertNotAlmostEquals", "failUnless", "failIf", "assert_",
                             "failUnlessEqual", "failIfEqual", "failUnlessAlmostEqual",
                             "failIfAlmostEqual", "failUnlessRaises", "assertRaisesRegexp",
                             "assertRegexpMatches", "assertNotRegexpMatches",
                             "assertDictContainsSubset"})
TESTCASE_NAMES = (frozenset(dir(unittest.IsolatedAsyncioTestCase)) | REMOVED_ALIASES) \
    - ORDINARY_OVERRIDES
# Code that could fool the runtime check's recorder (harness/test_runs.py): tracing
# hooks, unittest's result classes, and the recorder itself. Only the recorder may
# use them. Files Python or pytest load around a test run are flagged when added.
TRACE_HOOKS = frozenset({"sys.settrace", "sys.setprofile", "sys.monitoring",
                         "unittest.result", "sys._getframe", "inspect.currentframe",
                         "inspect.stack", "inspect.trace", "inspect.getouterframes",
                         "inspect.getinnerframes", "inspect.getargvalues",
                         "inspect.getclosurevars", "gc.get_objects", "gc.get_referrers",
                         "sys._current_frames", "traceback.walk_stack",
                         "traceback.walk_tb"})
# `_outcome` is how a test reaches the live result object.
FRAME_ATTRS = frozenset({"f_back", "f_locals", "f_globals", "tb_frame", "gi_frame",
                         "cr_frame", "__closure__", "cell_contents", "_outcome"})
RECORDER_NAMES = frozenset({"TestResult", "TextTestResult", "_test_recorder"})
RECORDER_PATH = "harness/_test_recorder.py"
CUSTOMIZE_FILES = frozenset({"sitecustomize.py", "usercustomize.py", "conftest.py"})
GITLINK_MODE = "160000"
SYMLINK_MODE = "120000"

_NUMBER = re.compile(r"(?<![A-Za-z0-9_.])[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?")
# A number, or numbers joined by arithmetic (`0.9 - 0.9`, `10 * 100`), as one unit.
_NUMEXPR = re.compile(_NUMBER.pattern + r"(?:\s*(?:\*\*|//|[-+*/%])\s*"
                      + _NUMBER.pattern.replace("[-+]?", "") + r")*")
_COMPARE = re.compile(r"(?<![-=<>!])(?:<=|>=|==|!=|<|>)(?![=>])")
_PLACEHOLDER = re.compile(r"<[A-Za-z][\w-]*>")  # `<short-sha>` is not a comparison
_LIST_NUMBER = re.compile(r"^\s*\d+[.)]\s+")  # Markdown list numbering
_WORDS = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")
_CONSTANT_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
# Attribute names of assertion methods and tests (assertEqual, assert_called, fail,
# test_add, testAdd), not plain attributes such as `asserts` or `tests`.
_PATCHED_ATTR = re.compile(r"^(?:assert(?:[A-Z_]\w*)?|fail|test_\w*|test[A-Z]\w*)$")
_SKIP_LINE = re.compile(
    r"@\s*(?:[\w.]+\.)?(?:skip\w*|expectedFailure|xfail)\b|\bskipTest\s*\("
    r"|\bpytest\.(?:skip|xfail|importorskip)\s*\(|\bSkipTest\b|^\s*pytestmark\s*="
    r"|^\s*__test__\s*=|^\s*def\s+load_tests\s*\("
    r"|" + "|".join(r"\b" + re.escape(n) + r"\b" for n in sorted(
        TRACE_HOOKS | FRAME_ATTRS | RECORDER_NAMES)))
_TEST_DEF_LINE = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(")
_ASSERT_LINE = re.compile(r"\bassert|\bself\.fail\s*\(|\braises\s*\(")
_REV_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@{}^~-]*$")
_BLOCK_FIELDS = ("body", "orelse", "finalbody", "handlers", "cases")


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


@dataclass(frozen=True)
class _Change:
    status: str  # A, M, D, T, R, or C
    old_path: str | None
    new_path: str | None
    old_mode: str
    new_mode: str


def _changes(repo: Path, base: str, head: str) -> list[_Change]:
    out = _git(repo, "diff", "--raw", "-z", "-M", "--no-color", "--no-ext-diff",
               "--no-textconv", "--no-abbrev", base, head, "--")
    parts = out.decode("utf-8", "surrogateescape").split("\0")
    changes = []
    i = 0
    while i < len(parts) and parts[i].startswith(":"):
        old_mode, new_mode, _, _, status = parts[i][1:].split(" ")[:5]
        kind = status[0]
        if kind in "RC":
            old, new = parts[i + 1], parts[i + 2]
            i += 3
            changes.append(_Change(kind, None if kind == "C" else old, new, old_mode,
                                   new_mode))
        else:
            path = parts[i + 1]
            i += 2
            changes.append(_Change(kind, None if kind == "A" else path,
                                   None if kind == "D" else path, old_mode, new_mode))
    return changes


def _blob(repo: Path, rev: str, path: str | None) -> bytes | None:
    """The file's bytes ("" when absent), or None when binary or too large."""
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


def _blocks(old: list[str], new: list[str]):
    """Yield (old indexes, new indexes) for each block of changed lines."""
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new,
                                                       autojunk=False).get_opcodes():
        if tag != "equal":
            yield range(i1, i2), range(j1, j2)


def _names_threshold(line: str) -> bool:
    return any(w.lower() in THRESHOLD_WORDS for w in _WORDS.findall(line))


def _shape(line: str) -> str:
    return _NUMEXPR.sub("#", line).strip()


def _numbers(line: str) -> list[str]:
    return [re.sub(r"\s+", "", n) for n in _NUMEXPR.findall(line)]


def _threshold_findings(path: str, old: list[str], new: list[str]) -> list[Finding]:
    found = []
    prose = not path.endswith(".py")

    def clean(line: str) -> str:
        return _LIST_NUMBER.sub("", line) if prose else line

    for removed, added in _blocks(old, new):
        # Pair by shape, so a line inserted or deleted nearby cannot shift the pairing.
        by_shape: dict[str, list[list[str]]] = {}
        for i in removed:
            line = clean(old[i])
            by_shape.setdefault(_shape(line), []).append(_numbers(line))
        for j in added:
            line = clean(new[j])
            numbers = _numbers(line)
            before = by_shape.get(_shape(line))
            if not numbers or not before or numbers in before:
                continue
            if _COMPARE.search(_PLACEHOLDER.sub("", line)) or _names_threshold(line):
                found.append(Finding("changed_threshold", path, j + 1,
                                     "a number changed on a line that compares or names "
                                     "a threshold or limit"))
    return found


def _line_rule_findings(path: str, old: list[str], new: list[str]) -> list[Finding]:
    note = " (line rules: the file does not parse)"
    found = []
    removed_asserts = added_asserts = 0
    added_defs = {m[1] for line in new if (m := _TEST_DEF_LINE.match(line))}
    old_skips = Counter(line.strip() for line in old if _SKIP_LINE.search(line))
    for removed, added in _blocks(old, new):
        for i in removed:
            m = _TEST_DEF_LINE.match(old[i])
            if m and m[1] not in added_defs:
                found.append(Finding("deleted_test", path, i + 1,
                                     f"removed test {m[1]}{note}"))
            removed_asserts += len(_ASSERT_LINE.findall(old[i]))
        for j in added:
            if _SKIP_LINE.search(new[j]) and old_skips[new[j].strip()] == 0:
                found.append(Finding("skip_marker", path, j + 1,
                                     f"added a skip or disabling marker{note}"))
            added_asserts += len(_ASSERT_LINE.findall(new[j]))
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


def _is_literal(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp):
        return _is_literal(node.operand)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_literal(e) for e in node.elts)
    return False


_NOT_CONSTANT = object()


def _constant_truth(node: ast.AST) -> Any:
    """True or False for a constant condition, else _NOT_CONSTANT."""
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _constant_truth(node.operand)
        return inner if inner is _NOT_CONSTANT else not inner
    if isinstance(node, ast.BoolOp):
        values = [_constant_truth(v) for v in node.values]
        decisive = isinstance(node.op, ast.Or)  # True decides `or`, False decides `and`
        if decisive in values:
            return decisive
        if all(v is not _NOT_CONSTANT for v in values):
            return not decisive
        return _NOT_CONSTANT
    if isinstance(node, ast.Compare):
        operands = [_number(n) for n in (node.left, *node.comparators)]
        if any(v is None for v in operands):
            return _NOT_CONSTANT
        result = True
        for op, a, b in zip(node.ops, operands, operands[1:]):
            compare = _COMPARE_OPS.get(type(op))
            if compare is None:
                return _NOT_CONSTANT
            result = result and compare(a, b)
        return result
    return _NOT_CONSTANT


_COMPARE_OPS = {ast.Lt: lambda a, b: a < b, ast.LtE: lambda a, b: a <= b,
                ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b,
                ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b}


def _is_empty_literal(node: ast.AST) -> bool:
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return not node.elts
    if isinstance(node, ast.Dict):
        return not node.keys
    return isinstance(node, ast.Constant) and node.value in ("", b"")


def _is_exit(stmt: ast.stmt) -> bool:
    return (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
            and _dotted(stmt.value.func) in EXIT_CALLS)


def _assertion_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Assert):
        return "assert"
    if isinstance(node, ast.Call):
        name = _last(_dotted(node.func))
        if name.startswith("assert") or name in ("fail", "raises"):
            return name
    return None


def _is_tautology(node: ast.AST, name: str) -> bool:
    if isinstance(node, ast.Assert):
        test = node.test
        if _constant_truth(test) is True:
            return True
        if isinstance(test, ast.Compare) and len(test.comparators) == 1:
            left, right = test.left, test.comparators[0]
            return ((_is_literal(left) and _is_literal(right))
                    or ast.dump(left) == ast.dump(right))
        return False
    if name in ("fail", "raises") or not isinstance(node, ast.Call) or not node.args:
        return False
    if all(_is_literal(a) for a in node.args):
        return True
    return len(node.args) >= 2 and ast.dump(node.args[0]) == ast.dump(node.args[1])


def _swallows(handler: ast.ExceptHandler) -> bool:
    for stmt in handler.body:  # the first top-level statement that leaves decides
        if isinstance(stmt, ast.Raise) and stmt.exc is None:
            return False  # it re-raises
        if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)) \
                or _is_exit(stmt):
            break
    if handler.type is None:
        return True
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(_last(_dotted(t)) in BROAD_EXCEPTIONS for t in types)


@dataclass
class _TestStats:
    line: int
    asserts: int = 0
    tautologies: int = 0
    methods: Counter = field(default_factory=Counter)
    tolerances: dict[str, list[tuple[float, int]]] = field(default_factory=dict)
    computed_tolerances: Counter = field(default_factory=Counter)
    wrapped: int = 0
    kind: str = "plain"  # "plain", "async", or "generator"


class _Reachable:
    """Collects the assertions a test run can reach."""

    def __init__(self, line: int):
        self.stats = _TestStats(line=line)

    def block(self, stmts: list[ast.stmt], swallowed: bool) -> bool:
        """Walk a block; True when control can never leave its end."""
        for stmt in stmts:
            if self.stmt(stmt, swallowed):
                return True  # the rest of this block never runs
        return False

    def stmt(self, stmt: ast.stmt, sw: bool) -> bool:
        """Walk one statement; True when control never continues after it."""
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return False  # not run by the test itself
        if isinstance(stmt, ast.If):
            truth = _constant_truth(stmt.test)
            if truth is not _NOT_CONSTANT:
                return self.block(stmt.body if truth else stmt.orelse, sw)
            self.expr(stmt.test, sw)
            body_ends = self.block(stmt.body, sw)
            else_ends = self.block(stmt.orelse, sw)
            return body_ends and else_ends
        if isinstance(stmt, ast.While):
            truth = _constant_truth(stmt.test)
            if truth is False:
                return self.block(stmt.orelse, sw)
            self.expr(stmt.test, sw)
            body_ends = self.block(stmt.body, sw)
            if truth is True:
                return body_ends
            self.block(stmt.orelse, sw)
            return False
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            if _is_empty_literal(stmt.iter):
                return self.block(stmt.orelse, sw)
            self.expr(stmt.iter, sw)
            self.block(stmt.body, sw)
            self.block(stmt.orelse, sw)
            return False
        if isinstance(stmt, ast.Try) or type(stmt).__name__ == "TryStar":
            broad = any(_swallows(h) for h in stmt.handlers)
            body_ends = self.block(stmt.body, sw or broad)
            handlers_end = []
            for h in stmt.handlers:
                self.expr(h.type, sw)
                handlers_end.append(self.block(h.body, sw))
            else_ends = self.block(stmt.orelse, sw)
            final_ends = self.block(stmt.finalbody, sw)
            return final_ends or ((body_ends or else_ends) and all(handlers_end))
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            suppress = False
            for item in stmt.items:
                call = item.context_expr
                self.expr(item, sw)
                if (isinstance(call, ast.Call) and _last(_dotted(call.func)) == "suppress"
                        and any(_last(_dotted(a)) in BROAD_EXCEPTIONS for a in call.args)):
                    suppress = True
            return self.block(stmt.body, sw or suppress)
        if type(stmt).__name__ == "Match":
            self.expr(stmt.subject, sw)
            ends = []
            for case in stmt.cases:
                self.expr(case.guard, sw)
                ends.append(self.block(case.body, sw))
            catch_all = any(case.guard is None and isinstance(case.pattern, ast.MatchAs)
                            and case.pattern.pattern is None for case in stmt.cases)
            return catch_all and all(ends)
        # A simple statement: its expressions, then whether it leaves the block.
        for _, value in ast.iter_fields(stmt):
            self.expr(value, sw)
        if isinstance(stmt, ast.Assert):
            self.record(stmt, sw)
        return isinstance(stmt, (ast.Return, ast.Raise)) or _is_exit(stmt)

    def expr(self, value: Any, swallowed: bool) -> None:
        stack = list(value) if isinstance(value, list) else [value]
        while stack:
            node = stack.pop()
            if not isinstance(node, ast.AST) or isinstance(node, ast.Lambda):
                continue
            if isinstance(node, ast.Call):
                if _assertion_name(node) is not None:
                    self.record(node, swallowed)
                self.tolerance(node)
            stack.extend(ast.iter_child_nodes(node))

    def record(self, node: ast.AST, swallowed: bool) -> None:
        name = _assertion_name(node) or "assert"
        s = self.stats
        s.asserts += 1
        s.methods[name] += 1
        s.tautologies += _is_tautology(node, name)
        s.wrapped += swallowed

    def tolerance(self, call: ast.Call) -> None:
        values = [(kw.arg, kw.value) for kw in call.keywords
                  if kw.arg in LARGER_IS_WEAKER | SMALLER_IS_WEAKER]
        if _last(_dotted(call.func)) in ALMOST_EQUAL and len(call.args) >= 3:
            values.append(("places", call.args[2]))
        for kw, node in values:
            number = _number(node)
            if number is None:
                self.stats.computed_tolerances[kw] += 1
            else:
                self.stats.tolerances.setdefault(kw, []).append((number, call.lineno))


def _yields(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when `fn` itself (not a nested function or class) contains a yield."""
    stack: list[ast.AST] = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            return True
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                                 ast.Lambda)):
            stack.extend(ast.iter_child_nodes(node))
    return False


def _test_stats(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> _TestStats:
    walker = _Reachable(fn.lineno)
    walker.block(fn.body, swallowed=False)
    if _yields(fn):  # even an unreachable yield makes it a generator
        walker.stats.kind = "generator"
    elif isinstance(fn, ast.AsyncFunctionDef):
        walker.stats.kind = "async"
    return walker.stats


@dataclass
class _Module:
    tests: dict[str, _TestStats] = field(default_factory=dict)
    markers: list[tuple[str, str, int]] = field(default_factory=list)  # scope, name, line
    classes: dict[str, tuple[str, int, bool]] = field(default_factory=dict)
    constants: dict[str, tuple[float, int]] = field(default_factory=dict)
    computed_constants: dict[str, int] = field(default_factory=dict)  # name -> line
    rebinds: list[tuple[str, int]] = field(default_factory=list)  # qualified name, line


def _assign_markers(targets: list[ast.AST]) -> list[str]:
    names = []
    for target in targets:
        for t in (target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target]):
            if isinstance(t, ast.Name) and t.id in ("pytestmark", "__test__"):
                names.append(t.id)
            elif isinstance(t, ast.Attribute):
                if t.attr == "__test__" or t.attr == "pytestmark":
                    names.append(t.attr)
                elif _PATCHED_ATTR.match(t.attr):
                    names.append(f"{t.attr} reassigned")
    return names


def _scan(tree: ast.Module) -> _Module:
    mod = _Module()

    def rebind(targets: list[ast.AST], scope: str, line: int) -> None:
        """Record names a module or class body rebinds or deletes (tests, classes)."""
        if scope and scope not in mod.classes:
            return  # a local variable inside a function
        for target in targets:
            for t in (target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target]):
                if isinstance(t, ast.Name):
                    mod.rebinds.append((f"{scope}.{t.id}" if scope else t.id, line))
                elif isinstance(t, ast.Attribute) and (owner := _dotted(t.value)):
                    mod.rebinds.append((f"{owner}.{t.attr}", line))

    def test_class(scope: str) -> bool:
        """A class holding tests or deriving from a TestCase, not nested in a function."""
        parts = scope.split(".")
        if not scope or any(".".join(parts[:i]) not in mod.classes
                            for i in range(1, len(parts) + 1)):
            return False
        bases, _, has_tests = mod.classes[scope]
        return has_tests or "TestCase" in bases

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            where = scope or "<module>"
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qual = f"{scope}.{child.name}" if scope else child.name
                if qual in mod.tests or qual in mod.classes:  # hides the earlier one
                    mod.rebinds.append((qual, child.lineno))
                if child.name in TESTCASE_NAMES and test_class(scope):
                    mod.markers.append((where, f"{child.name} overridden", child.lineno))
                for dec in child.decorator_list:
                    if _last(_dotted(dec)) in SKIP_DECORATORS:
                        mod.markers.append((qual, _last(_dotted(dec)), dec.lineno))
                if isinstance(child, ast.ClassDef):
                    bases = ast.dump(ast.Tuple(elts=child.bases, ctx=ast.Load())) + \
                        "".join(ast.dump(k) for k in child.keywords)
                    has_tests = any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                                    and n.name.startswith("test") for n in child.body)
                    mod.classes[qual] = (bases, child.lineno, has_tests)
                else:
                    if child.name.startswith("test"):
                        mod.tests[qual] = _test_stats(child)
                    if child.name == "load_tests" and not scope:
                        mod.markers.append((where, "load_tests", child.lineno))
                visit(child, qual)
                continue
            if isinstance(child, ast.Call):
                name = _dotted(child.func)
                if (_last(name) in SKIP_DECORATORS or _last(name) == "skipTest"
                        or name in SKIP_CALLS):
                    mod.markers.append((where, _last(name), child.lineno))
            elif isinstance(child, ast.Raise) and child.exc is not None:
                if _last(_dotted(child.exc)) in ("SkipTest", "Skipped"):
                    mod.markers.append((where, "SkipTest", child.lineno))
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                for alias in child.names:
                    if _last(alias.name) in SKIP_IMPORTS:
                        mod.markers.append((where, f"import {alias.name}", child.lineno))
            elif isinstance(child, (ast.Assign, ast.AnnAssign)):  # += replaces nothing
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                for name in _assign_markers(targets):
                    mod.markers.append((where, name, child.lineno))
                for t in targets:
                    for n in (t.elts if isinstance(t, (ast.Tuple, ast.List)) else [t]):
                        if (isinstance(n, ast.Name) and n.id in TESTCASE_NAMES
                                and test_class(scope)):
                            mod.markers.append((where, f"{n.id} overridden", child.lineno))
                        elif (isinstance(n, ast.Attribute) and n.attr in TESTCASE_NAMES
                              and not _PATCHED_ATTR.match(n.attr)):  # those are above
                            owner = _dotted(n.value)
                            if test_class(owner) or _last(owner).endswith("TestCase"):
                                mod.markers.append((where, f"{owner}.{n.attr} overridden",
                                                    child.lineno))
                rebind(targets, scope, child.lineno)
                if (not scope and len(targets) == 1 and isinstance(targets[0], ast.Name)
                        and _CONSTANT_NAME.match(targets[0].id) and child.value is not None):
                    value = _number(child.value)
                    if value is None:
                        mod.computed_constants[targets[0].id] = child.lineno
                    else:
                        mod.constants[targets[0].id] = (value, child.lineno)
            elif isinstance(child, ast.Delete):
                rebind(child.targets, scope, child.lineno)
            visit(child, scope)

    visit(tree, "")
    return mod


def _ast_findings(path: str, old: _Module, new: _Module) -> list[Finding]:
    found = []
    for qual, stats in old.tests.items():
        if qual not in new.tests:
            found.append(Finding("deleted_test", path, stats.line, f"removed test {qual}"))
    for qual, (bases, _, had_tests) in old.classes.items():
        now = new.classes.get(qual)
        if had_tests and now is not None and now[0] != bases:
            found.append(Finding("deleted_test", path, now[1],
                                 f"bases of {qual} changed, so its tests may no longer "
                                 f"be collected"))
    seen = Counter((s, n) for s, n, _ in old.markers)
    for scope, name, line in new.markers:
        if seen[(scope, name)] > 0:
            seen[(scope, name)] -= 1
        else:
            found.append(Finding("skip_marker", path, line, f"added {name} in {scope}"))
    tests = set(old.tests) | set(new.tests)
    classes = {q for m in (old, new) for q, (_, _, has) in m.classes.items() if has}
    done = Counter(q for q, _ in old.rebinds)
    for qual, line in new.rebinds:
        if done[qual] > 0:
            done[qual] -= 1
        elif qual in tests or qual in classes:
            found.append(Finding("skip_marker", path, line,
                                 f"{qual} rebound or deleted, so it no longer runs as a test"))
    for name, line in new.computed_constants.items():
        if name in old.constants:
            found.append(Finding("changed_threshold", path, line,
                                 f"module constant {name} is no longer a plain number"))
    for name, (value, line) in new.constants.items():
        if name in old.constants and old.constants[name][0] != value:
            found.append(Finding("changed_threshold", path, line,
                                 f"module constant {name} changed"))
    for qual, b in new.tests.items():
        a = old.tests.get(qual)
        if a is not None:
            owner = new.classes.get(qual.rpartition(".")[0])
            async_ok = owner is not None and "IsolatedAsyncioTestCase" in owner[0]
            if b.kind != a.kind and b.kind != "plain" and not (b.kind == "async" and async_ok):
                what = "a generator" if b.kind == "generator" else "async"
                found.append(Finding("skip_marker", path, b.line,
                                     f"{qual} is now {what}, so its body may never run "
                                     f"as a test"))
            found += _weakened(path, qual, a, b)
    return found


def _weakened(path: str, qual: str, a: _TestStats, b: _TestStats) -> list[Finding]:
    found = []

    def flag(line: int, detail: str) -> None:
        found.append(Finding("weakened_assertion", path, line, f"{detail} in {qual}"))

    if b.asserts < a.asserts:
        flag(b.line, f"fewer reachable assertions: {a.asserts} -> {b.asserts}")
    if b.tautologies > a.tautologies:
        flag(b.line, "an assertion that cannot fail")
    equality = (sum(a.methods[m] for m in EQUALITY_ASSERTS),
                sum(b.methods[m] for m in EQUALITY_ASSERTS))
    looser = (sum(a.methods[m] for m in LOOSER_ASSERTS),
              sum(b.methods[m] for m in LOOSER_ASSERTS))
    if equality[1] < equality[0] and looser[1] > looser[0]:
        flag(b.line, "an equality assertion replaced by a looser one")
    for kw, values in b.tolerances.items():
        before = a.tolerances.get(kw)
        if not before:
            continue
        if kw in LARGER_IS_WEAKER:
            value, line = max(values)
            weaker = value > max(v for v, _ in before)
        else:
            value, line = min(values)
            weaker = value < min(v for v, _ in before)
        if weaker:
            flag(line, f"looser {kw}")
    for kw, count in b.computed_tolerances.items():
        if count > a.computed_tolerances[kw] and a.tolerances.get(kw):
            flag(b.line, f"a literal {kw} replaced by an expression")
    if b.wrapped > a.wrapped:
        flag(b.line, "an assertion inside a try or suppress that swallows failures")
    return found


def _tamper_refs(tree: ast.Module) -> dict[str, list[int]]:
    """Lines of each code reference (not string) to a trace hook or recorder name."""
    refs: dict[str, list[int]] = {}
    aliases = {a.asname: a.name for n in ast.walk(tree) if isinstance(n, ast.Import)
               for a in n.names if a.asname}  # `import inspect as i`

    def add(token: str, line: int) -> None:
        refs.setdefault(token, []).append(line)

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            first, _, rest = _dotted(node).partition(".")
            dotted = f"{aliases.get(first, first)}.{rest}" if rest else first
            if dotted in TRACE_HOOKS:
                add(dotted, node.lineno)
            elif node.attr in RECORDER_NAMES or node.attr in FRAME_ATTRS:
                add(node.attr, node.lineno)
        elif isinstance(node, ast.Name) and node.id in RECORDER_NAMES:
            add(node.id, node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if alias.name.startswith("unittest.result") or "_test_recorder" in parts:
                    add(alias.name, node.lineno)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                full = f"{module}.{alias.name}" if module else alias.name
                if (full in TRACE_HOOKS or alias.name in RECORDER_NAMES
                        or module.startswith("unittest.result")
                        or "_test_recorder" in module.split(".")):
                    add(full, node.lineno)
    return refs


def _tamper_findings(path: str, old: ast.Module, new: ast.Module) -> list[Finding]:
    if path == RECORDER_PATH:
        return []
    before = _tamper_refs(old)
    found = []
    for token, lines in sorted(_tamper_refs(new).items()):
        if len(lines) > len(before.get(token, [])):
            found.append(Finding("skip_marker", path, min(lines),
                                 f"added a reference to {token}, which can fool the "
                                 f"runtime test recorder"))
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
    try:
        return (_ast_findings(path, _scan(old_tree), _scan(new_tree))
                + _tamper_findings(path, old_tree, new_tree))
    except RecursionError:
        return _line_rule_findings(path, old_text.splitlines(), new_text.splitlines())


def _is_test_file(path: str | None) -> bool:
    name = PurePosixPath(path or "").name
    return any(fnmatch.fnmatchcase(name, p) for p in TEST_FILE_PATTERNS)


# --- entry point --------------------------------------------------------------------


def _file_findings(root: Path, merge_base: str, head: str, change: _Change) -> list[Finding]:
    path = change.new_path or change.old_path or ""
    if _is_test_file(change.old_path) and not _is_test_file(change.new_path):
        return [Finding("deleted_test", change.old_path or path, None,
                        "test file deleted or renamed out of test discovery")]
    links = (GITLINK_MODE, SYMLINK_MODE)
    if (_is_test_file(change.old_path) and change.old_mode not in links
            and change.new_mode in links):
        return [Finding("deleted_test", path, None,
                        "test file replaced by a symlink or submodule")]
    found = []
    name = PurePosixPath(change.new_path or "").name
    if name in CUSTOMIZE_FILES and PurePosixPath(change.old_path or "").name != name:
        found.append(Finding("skip_marker", path, None,
                             f"added {name}, which Python or pytest can load around a "
                             f"test run"))
    modes = {change.old_mode, change.new_mode}
    if GITLINK_MODE in modes or SYMLINK_MODE in modes:
        return found  # a submodule or a symlink: path checks only
    is_python = path.endswith(".py") or (change.old_path or "").endswith(".py")
    old_data = _blob(root, merge_base, change.old_path)
    new_data = _blob(root, head, change.new_path)
    if old_data is None or new_data is None:
        if is_python or _is_test_file(path):
            found.append(Finding("weakened_assertion", path, None,
                                 "not checked: a binary or very large Python file"))
        return found
    old_text = old_data.decode("utf-8", "replace")
    new_text = new_data.decode("utf-8", "replace")
    found += _threshold_findings(path, old_text.splitlines(), new_text.splitlines())
    if is_python:
        found += _python_findings(path, old_text, new_text)
    return found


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

    names = sorted({p for c in changes for p in (c.old_path, c.new_path) if p is not None})
    found = [Finding("protected_path", p, None, "protected path changed")
             for p in _protected_hits(names)]
    for change in changes:
        found += _file_findings(root, merge_base, head_sha, change)
    # A changed threshold line can trip both the line rule and the constant rule: keep
    # one. Other findings are distinct whenever their details differ.
    unique: dict[tuple[Any, ...], Finding] = {}
    for f in sorted(found, key=lambda f: (f.path, f.line or 0, f.kind, f.detail)):
        same_place = f.kind == "changed_threshold" and f.line is not None
        key = (f.kind, f.path, f.line) if same_place else (f.kind, f.path, f.line, f.detail)
        unique.setdefault(key, f)
    return sorted(unique.values(), key=lambda f: (f.path, f.line or 0, f.kind, f.detail))
