"""Tests for harness/tools.py: the tool interface, the registry, and the built-in tools.

The policy module is built after this one, so these tests use a stub policy with the
same interface: `check_read(path)`, `check_write(path)`, `check_command(argv)`, each
returning an object with `allowed` and `reason`.
"""

from __future__ import annotations

import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.tools import (  # noqa: E402
    Tool,
    ToolRegistry,
    ToolResult,
    builtin_tools,
    run_argv,
)


class StubPolicy:
    """Allows or denies everything, and records every question it is asked."""

    def __init__(self, allow: bool = True):
        self.allow = allow
        self.calls: list[tuple[str, object]] = []

    def _decide(self, kind: str, value: object):
        self.calls.append((kind, value))
        return SimpleNamespace(allowed=self.allow, reason="stub " + ("allow" if self.allow else "deny"))

    def check_read(self, path):
        return self._decide("read", path)

    def check_write(self, path):
        return self._decide("write", path)

    def check_command(self, argv):
        return self._decide("command", list(argv))


def _kill_quietly(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _wait_dead(pid: int, within_s: float = 5.0) -> bool:
    """True once `pid` no longer exists (it is reaped by init after its parent dies)."""
    deadline = time.monotonic() + within_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def _echo_tool(name: str = "echo") -> Tool:
    return Tool(name=name, description="Echo text.", params={"text": str},
                handler=lambda text: f"echo: {text}")


class TestRegistry(unittest.TestCase):
    def test_register_and_call(self):
        reg = ToolRegistry()
        tool = _echo_tool()
        reg.register(tool)
        self.assertIs(reg.get("echo"), tool)
        result = reg.call("echo", {"text": "hi"})
        self.assertEqual(result, ToolResult(ok=True, output="echo: hi"))

    def test_duplicate_name_rejected(self):
        reg = ToolRegistry()
        reg.register(_echo_tool())
        with self.assertRaises(ValueError):
            reg.register(_echo_tool())

    def test_unknown_tool_returns_error(self):
        reg = ToolRegistry()
        result = reg.call("nope", {})
        self.assertFalse(result.ok)
        self.assertIn("unknown tool", result.error)
        with self.assertRaises(KeyError):
            reg.get("nope")

    def test_argument_validation(self):
        reg = ToolRegistry()
        reg.register(Tool(name="t", description="", params={"n": int, "flag": bool},
                          handler=lambda n, flag: "ran"))
        bad = [
            ({"n": 1}, "missing"),
            ({"n": 1, "flag": True, "x": 2}, "unexpected"),
            ({"n": "1", "flag": True}, "must be int"),
            ({"n": True, "flag": True}, "must be int"),  # bool is not an int here
            ({"n": 1, "flag": 1}, "must be bool"),
        ]
        for args, msg in bad:
            with self.subTest(args=args):
                result = reg.call("t", args)
                self.assertFalse(result.ok)
                self.assertIn(msg, result.error)
        non_dict = reg.call("t", ["n", 1])
        self.assertFalse(non_dict.ok)
        self.assertIn("object", non_dict.error)
        self.assertTrue(reg.call("t", {"n": 1, "flag": False}).ok)

    def test_tool_definition_validated(self):
        handler = lambda **kw: ""  # noqa: E731
        with self.assertRaises(ValueError):
            Tool(name="Bad Name", description="", params={}, handler=handler)
        with self.assertRaises(ValueError):
            Tool(name="t", description="", params={"x": set}, handler=handler)
        with self.assertRaises(TypeError):
            Tool(name="t", description="", params={}, handler="not callable")

    def test_handler_exception_becomes_error_result(self):
        def boom(text):
            raise RuntimeError("kaput")

        reg = ToolRegistry()
        reg.register(Tool(name="boom", description="", params={"text": str}, handler=boom))
        result = reg.call("boom", {"text": "x"})
        self.assertFalse(result.ok)
        self.assertIn("RuntimeError", result.error)
        self.assertIn("kaput", result.error)

    def test_handler_bad_return_becomes_error_result(self):
        reg = ToolRegistry()
        reg.register(Tool(name="bad", description="", params={}, handler=lambda: 42))
        result = reg.call("bad", {})
        self.assertFalse(result.ok)
        self.assertIn("returned", result.error)

    def test_specs_sorted(self):
        reg = ToolRegistry()
        for name in ("zeta", "alpha", "mid"):
            reg.register(_echo_tool(name))
        specs = reg.specs()
        self.assertEqual([s["name"] for s in specs], ["alpha", "mid", "zeta"])
        self.assertEqual(specs[0], {"name": "alpha", "description": "Echo text.",
                                    "params": {"text": "str"}})


class TestBuiltins(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.policy = StubPolicy(allow=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _registry(self, **kwargs) -> ToolRegistry:
        reg = ToolRegistry()
        for tool in builtin_tools(self.ws, self.policy, **kwargs):
            reg.register(tool)
        return reg

    def test_builtin_names(self):
        names = [s["name"] for s in self._registry().specs()]
        self.assertEqual(names, ["list_dir", "read_file", "run_command", "write_file"])

    def test_builtin_read_write_list(self):
        reg = self._registry()
        wrote = reg.call("write_file", {"path": "sub/a.txt", "content": "hello"})
        self.assertTrue(wrote.ok, wrote.error)
        self.assertEqual((self.ws / "sub" / "a.txt").read_text(encoding="utf-8"), "hello")
        read = reg.call("read_file", {"path": "sub/a.txt"})
        self.assertEqual(read, ToolResult(ok=True, output="hello"))
        (self.ws / "b.txt").write_text("", encoding="utf-8")
        listed = reg.call("list_dir", {"path": "."})
        self.assertTrue(listed.ok, listed.error)
        self.assertEqual(listed.output.splitlines(), ["b.txt", "sub/"])
        self.assertIn(("write", "sub/a.txt"), self.policy.calls)
        self.assertIn(("read", "sub/a.txt"), self.policy.calls)
        self.assertIn(("read", "."), self.policy.calls)

    def test_read_file_refuses_non_regular_files(self):
        os.mkfifo(self.ws / "pipe")  # opening a FIFO for reading would block forever
        (self.ws / "dir").mkdir()
        reg = self._registry()
        for path in ("pipe", "dir"):
            with self.subTest(path=path):
                result = reg.call("read_file", {"path": path})
                self.assertFalse(result.ok)
                self.assertIn("not a regular file", result.error)

    def test_builtin_missing_file_is_error(self):
        result = self._registry().call("read_file", {"path": "missing.txt"})
        self.assertFalse(result.ok)

    def test_builtins_refuse_escape_even_if_policy_allows(self):
        (self.root / "outside.txt").write_text("secret", encoding="utf-8")
        os.symlink(self.root / "outside.txt", self.ws / "link.txt")
        os.symlink(self.root, self.ws / "linkdir")
        reg = self._registry()
        attempts = [
            ("read_file", {"path": "../outside.txt"}),
            ("read_file", {"path": str(self.root / "outside.txt")}),
            ("read_file", {"path": "link.txt"}),
            ("list_dir", {"path": ".."}),
            ("write_file", {"path": "../new.txt", "content": "x"}),
            ("write_file", {"path": "linkdir/new.txt", "content": "x"}),
        ]
        for name, args in attempts:
            with self.subTest(tool=name, args=args):
                result = reg.call(name, args)
                self.assertFalse(result.ok)
                self.assertIn("outside the workspace", result.error)
        self.assertFalse((self.root / "new.txt").exists())

    def test_read_output_capped(self):
        (self.ws / "big.txt").write_text("x" * 500, encoding="utf-8")
        result = self._registry(max_output_chars=100).call("read_file", {"path": "big.txt"})
        self.assertTrue(result.ok)
        self.assertTrue(result.output.startswith("x" * 100))
        self.assertIn("[truncated", result.output)
        self.assertLess(len(result.output), 200)

    def test_run_command_no_shell_and_timeout(self):
        reg = self._registry(command_timeout_s=1.0)
        argv = [sys.executable, "-c", "import sys; print(sys.argv[1:])", "$HOME", "a;b", "*"]
        ran = reg.call("run_command", {"argv": argv})
        self.assertTrue(ran.ok, ran.error)
        self.assertIn("exit code 0", ran.output)
        self.assertIn("['$HOME', 'a;b', '*']", ran.output)
        self.assertIn(("command", argv), self.policy.calls)

        failed = reg.call("run_command", {"argv": [sys.executable, "-c", "import sys; sys.exit(3)"]})
        self.assertTrue(failed.ok)  # the command ran; its exit code is reported
        self.assertIn("exit code 3", failed.output)

        # A child that spawns a grandchild: both must be stopped at the timeout.
        grandchild = ("import os, time; open('gc.tmp', 'w').write(str(os.getpid())); "
                      "os.replace('gc.tmp', 'gc.pid'); time.sleep(60)")
        sleeper = ("import subprocess, sys, time; "
                   f"subprocess.Popen([sys.executable, '-c', {grandchild!r}]); "
                   "time.sleep(60)")
        start = time.monotonic()
        timed_out = reg.call("run_command", {"argv": [sys.executable, "-c", sleeper]})
        self.assertLess(time.monotonic() - start, 15)
        self.assertFalse(timed_out.ok)
        self.assertIn("timed out", timed_out.error)
        gc_pid = int((self.ws / "gc.pid").read_text(encoding="utf-8"))
        self.addCleanup(_kill_quietly, gc_pid)
        self.assertTrue(_wait_dead(gc_pid), "grandchild survived the timeout")

    def test_run_command_timeout_not_held_by_detached_descendant(self):
        # A descendant that leaves the process group survives the kill and keeps the
        # inherited output handles open. The call must still return near the timeout.
        detacher = ("import os, time\n"
                    "if os.fork() == 0:\n"
                    "    os.setsid(); open('d.tmp', 'w').write(str(os.getpid()))\n"
                    "    os.replace('d.tmp', 'd.pid'); time.sleep(20); os._exit(0)\n"
                    "time.sleep(20)\n")
        reg = self._registry(command_timeout_s=1.0)
        start = time.monotonic()
        result = reg.call("run_command", {"argv": [sys.executable, "-c", detacher]})
        pid_file = self.ws / "d.pid"
        if pid_file.exists():
            self.addCleanup(_kill_quietly, int(pid_file.read_text(encoding="utf-8")))
        self.assertLess(time.monotonic() - start, 6)
        self.assertFalse(result.ok)
        self.assertIn("timed out", result.error)

    def test_run_command_caps_streams_separately(self):
        reg = self._registry(max_output_chars=200)
        script = "import sys; print('o' * 5000); print('TRACEBACK-HERE', file=sys.stderr)"
        result = reg.call("run_command", {"argv": [sys.executable, "-c", script]})
        self.assertTrue(result.ok, result.error)
        self.assertIn("TRACEBACK-HERE", result.output)  # large stdout does not hide stderr
        self.assertIn("[truncated", result.output)

    def test_run_command_argv_validated(self):
        reg = self._registry()
        for argv in ("echo hi", [], ["echo", 1], [""]):
            with self.subTest(argv=argv):
                self.assertFalse(reg.call("run_command", {"argv": argv}).ok)
        self.assertEqual(self.policy.calls, [])

    def test_run_command_runs_in_workspace_and_caps_output(self):
        reg = self._registry(max_output_chars=200)
        cwd = reg.call("run_command", {"argv": [sys.executable, "-c", "import os; print(os.getcwd())"]})
        self.assertIn(str(self.ws), cwd.output)
        loud = reg.call("run_command", {"argv": [sys.executable, "-c", "print('y' * 5000)"]})
        self.assertTrue(loud.ok)
        self.assertIn("[truncated", loud.output)
        self.assertLess(len(loud.output), 400)

    def test_run_command_env_is_minimal(self):
        os.environ["SPORTS_LAB_TEST_TOKEN"] = "do-not-leak"
        try:
            reg = self._registry()
            result = reg.call("run_command", {"argv": [
                sys.executable, "-c",
                "import os; print(os.environ.get('SPORTS_LAB_TEST_TOKEN', 'absent'))"]})
        finally:
            del os.environ["SPORTS_LAB_TEST_TOKEN"]
        self.assertTrue(result.ok, result.error)
        self.assertIn("absent", result.output)
        self.assertNotIn("do-not-leak", result.output)

    def test_builtins_respect_policy_denial(self):
        (self.ws / "a.txt").write_text("hello", encoding="utf-8")
        self.policy = StubPolicy(allow=False)
        reg = self._registry()
        calls = [
            ("read_file", {"path": "a.txt"}),
            ("list_dir", {"path": "."}),
            ("write_file", {"path": "a.txt", "content": "changed"}),
            ("run_command", {"argv": [sys.executable, "-c", "open('ran.txt', 'w')"]}),
        ]
        for name, args in calls:
            with self.subTest(tool=name):
                result = reg.call(name, args)
                self.assertFalse(result.ok)
                self.assertIn("denied by policy", result.error)
                self.assertIn("stub deny", result.error)
        self.assertEqual((self.ws / "a.txt").read_text(encoding="utf-8"), "hello")
        self.assertFalse((self.ws / "ran.txt").exists())
        self.assertEqual([k for k, _ in self.policy.calls], ["read", "read", "write", "command"])


class TestRunArgv(unittest.TestCase):
    def test_stdin_data_is_passed_and_default_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = "import sys; sys.stdout.write(sys.stdin.read())"
            fed = run_argv([sys.executable, "-c", code], Path(tmp), timeout_s=30,
                           max_output_chars=1000, stdin_data=b"key\n")
            empty = run_argv([sys.executable, "-c", code], Path(tmp), timeout_s=30,
                             max_output_chars=1000)
        self.assertEqual((fed.returncode, fed.stdout), (0, "key\n"))
        self.assertEqual((empty.returncode, empty.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
