"""Run a tree's unittest suite and record each test's outcome, for harness/test_runs.py.

Run as `python3 -I _test_recorder.py TREE RESULTS`, always from the harness's own
copy, never from the tree under test. It discovers tests the way
`python3 -m unittest discover -s tests` does (from TREE), counts the calls to
`unittest.TestCase` assertion methods (`assert*`, `fail`) each test makes, and
appends JSON lines to RESULTS, which must not exist yet:

    {"recorder": 1}
    {"test_id": "...", "status": "passed", "assertions": 2}    (one per test)
    {"done": <number of test lines>}

A test that never starts (its `run` replaced, or never collected) has no line. The
recorder shares a process with the code under test, so code written to fool it can;
`harness/sabotage.py` flags references to it, to `TestResult`, and to tracing hooks.
Standard library only.
"""

import json
import os
import sys
import unittest

_RANK = {"passed": 0, "skipped": 1, "expected_failure": 1, "unexpected_success": 2,
         "failed": 3, "error": 4}


def main(argv: list[str]) -> int:
    tree, results = argv[1], argv[2]
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(results, flags, 0o600)

    def emit(record: dict) -> None:
        os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))

    emit({"recorder": 1})
    calls = [0]

    def counting(original):
        def wrapper(*args, **kwargs):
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

    class Recorder(unittest.TestResult):
        current = None
        status = None

        def mark(self, test, status: str) -> None:
            if test is not self.current:  # a class or module fixture, not a test
                emit({"test_id": test.id(), "status": status, "assertions": 0})
                written[0] += 1
            elif self.status is None or _RANK[status] > _RANK[self.status]:
                self.status = status

        def startTest(self, test):
            super().startTest(test)
            self.current, self.status = test, None
            calls[0] = 0

        def stopTest(self, test):
            emit({"test_id": test.id(), "status": self.status or "error",
                  "assertions": calls[0]})
            written[0] += 1
            self.current = None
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

    os.chdir(tree)
    sys.path.insert(0, tree)
    if os.path.isdir("tests"):
        suite = unittest.TestLoader().discover("tests")
        suite.run(Recorder())
    emit({"done": written[0]})
    os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
