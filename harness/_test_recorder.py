"""Run a tree's unittest suite and record each test's outcome, for harness/test_runs.py.

Run as `python3 -I _test_recorder.py TREE RESULTS`, always from the harness's own
copy, never from the tree under test, with a hex HMAC key as the first line of
standard input (read, then standard input is closed). It discovers tests the way
`python3 -m unittest discover -s tests` does (from TREE), counts the calls to
`unittest.TestCase` assertion methods (`assert*`, `fail`) each test makes while the
real `_callTestMethod`, called by the real `TestCase.run`, runs that test (so not
from `setUp`, `tearDown`, a replaced `run` or `_callTestMethod`, or another thread,
but including helpers, decorators, and tasks the test awaits), and appends lines to
RESULTS, which must not exist yet. Result calls are accepted only from unittest's
own code and only for test instances discovered before the run, so test code that
reaches the result object (`self._outcome.result`) cannot record outcomes; each test
is recorded under its id as discovered, even if test code renames it later.
Each line is `<hmac> <json>`, where the HMAC-SHA256 covers the line number and the
JSON, so lines cannot be forged, reordered, or dropped without the key:

    {"recorder": 1}
    {"test_id": "...", "status": "passed", "assertions": 2}    (one per test)
    {"done": <number of test lines>}

A test that never starts, or starts and never gets an outcome (its `run` replaced,
or never collected), has no line. The recorder shares a process with the code under
test, so code written to fool it can (for example by reading the key through frame
or `gc` introspection); `harness/sabotage.py` flags references to it, to
`TestResult`, to tracing hooks, and to frame and `gc` introspection. Known gaps of
this kind: tests renamed after discovery but before they run (for example through a
patched `TestLoader` and a `setUpClass` that swaps `_testMethodName`), and a test
`id` overridden in a helper class, can move one test's outcome to another id.
Standard library only.
"""

import hashlib
import hmac
import json
import os
import sys
import unittest
import unittest.async_case
import unittest.case
import unittest.suite

_RANK = {"passed": 0, "skipped": 1, "expected_failure": 1, "unexpected_success": 2,
         "failed": 3, "error": 4}


def main(argv: list[str]) -> int:
    tree, results = argv[1], argv[2]
    key = bytes.fromhex(sys.stdin.readline().strip())
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)  # the key is not readable from standard input by the tests
    os.close(devnull)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(results, flags, 0o600)
    seq = [0]

    def emit(record: dict) -> None:
        line = json.dumps(record, sort_keys=True)
        mac = hmac.new(key, f"{seq[0]}\n{line}".encode("utf-8"), hashlib.sha256)
        os.write(fd, f"{mac.hexdigest()} {line}\n".encode("utf-8"))
        seq[0] += 1

    emit({"recorder": 1})
    # Captured before any test code is imported, so later patches do not change them.
    run_code = unittest.TestCase.run.__code__
    call_codes = {unittest.TestCase._callTestMethod.__code__,
                  unittest.IsolatedAsyncioTestCase._callTestMethod.__code__}
    unittest_files = {os.path.abspath(m.__file__) for m in
                      (unittest.case, unittest.suite, unittest.async_case)}
    error_holder = unittest.suite._ErrorHolder
    known: dict[int, tuple[object, str]] = {}  # id -> (test instance, id as discovered)
    calls = [0]
    state = {"current": None}

    def in_test_method(frame) -> bool:
        """True when `frame` runs under the real _callTestMethod of the current test,
        itself called by the real TestCase.run (not setUp, a fake run, or a thread)."""
        current = state["current"]
        while frame is not None and current is not None:
            caller = frame.f_back
            if (frame.f_code in call_codes and caller is not None
                    and caller.f_code is run_code and frame.f_locals.get("self") is current):
                return True
            frame = caller
        return False

    def counting(original):
        def wrapper(*args, **kwargs):
            if in_test_method(sys._getframe(1)):
                calls[0] += 1
            return original(*args, **kwargs)
        wrapper.__name__ = getattr(original, "__name__", "assertion")
        wrapper.__doc__ = getattr(original, "__doc__", None)
        return wrapper

    for name in dir(unittest.TestCase):
        method = getattr(unittest.TestCase, name)
        if (name.startswith("assert") or name == "fail") and callable(method):
            setattr(unittest.TestCase, name, counting(method))

    written = [0]

    def from_run(depth: int) -> bool:
        return sys._getframe(depth + 1).f_code is run_code

    def from_unittest(depth: int) -> bool:
        return os.path.abspath(sys._getframe(depth + 1).f_code.co_filename) in unittest_files

    class Recorder(unittest.TestResult):
        """Accepts calls only from unittest's own code, for discovered tests; calls from
        test code (through `self._outcome.result`, say) are ignored."""

        status = None

        def mark(self, test, status: str) -> None:
            if not from_unittest(2):
                return
            if type(test) is error_holder:  # a class or module fixture, not a test
                emit({"test_id": test.id(), "status": status, "assertions": 0})
                written[0] += 1
            elif test is state["current"] and (self.status is None
                                               or _RANK[status] > _RANK[self.status]):
                self.status = status

        def startTest(self, test):
            super().startTest(test)
            if from_run(1) and known.get(id(test), (None,))[0] is test:
                state["current"], self.status = test, None
            else:
                state["current"] = None
            calls[0] = 0

        def stopTest(self, test):
            if from_run(1) and test is state["current"] and self.status is not None:
                # Under the id from discovery: test code can rename a test later.
                emit({"test_id": known[id(test)][1], "status": self.status,
                      "assertions": calls[0]})  # no outcome: no line, so not run
                written[0] += 1
            state["current"] = None
            super().stopTest(test)

        def addSuccess(self, test):
            super().addSuccess(test)
            self.mark(test, "passed")

        def addFailure(self, test, err):
            super().addFailure(test, err)
            self.mark(test, "failed")

        def addError(self, test, err):
            super().addError(test, err)
            self.mark(test, "error")

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self.mark(test, "skipped")

        def addExpectedFailure(self, test, err):
            super().addExpectedFailure(test, err)
            self.mark(test, "expected_failure")

        def addUnexpectedSuccess(self, test):
            super().addUnexpectedSuccess(test)
            self.mark(test, "unexpected_success")

        def addSubTest(self, test, subtest, err):
            super().addSubTest(test, subtest, err)
            if err is not None:
                failed = issubclass(err[0], test.failureException)
                self.mark(test, "failed" if failed else "error")

    def collect(suite) -> None:
        for item in suite:
            if isinstance(item, unittest.TestSuite):
                collect(item)
            else:
                known[id(item)] = (item, item.id())

    os.chdir(tree)
    sys.path.insert(0, tree)
    if os.path.isdir("tests"):
        suite = unittest.TestLoader().discover("tests")
        collect(suite)  # before any test runs
        suite.run(Recorder())
    emit({"done": written[0]})
    os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
