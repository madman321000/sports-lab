"""Tests for harness/trace.py and harness/ledger.py: JSONL traces, the SQLite run ledger,
secret redaction, and refusing to write inside a git repository.

Everything is written to temporary directories. The "secrets" below are fake strings
built at run time so this file itself never contains one.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.ledger import Ledger  # noqa: E402
from harness.llm import Usage  # noqa: E402
from harness.trace import REDACTED, TraceWriter, ensure_outside_git_repo, redact  # noqa: E402

# Fake secrets assembled at run time, shaped like the guard's patterns.
FAKE_ANTHROPIC = "sk-ant-" + "a1B2" * 8
FAKE_GITHUB = "ghp_" + "Z9y8" * 9
FAKE_AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
FAKE_SLACK = "xoxb-" + "abc123def4"  # lowercase, so it fits the event-kind format


class FakeClock:
    def __init__(self, now: float = 1_700_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()

    def read_events(self, path: Path) -> list[dict]:
        return [json.loads(line) for line in path.read_text().splitlines()]


class TestTrace(TmpCase):
    def test_trace_appends_jsonl(self):
        path = self.tmp / "traces" / "run1.jsonl"
        clock = FakeClock()
        with TraceWriter(path, clock=clock) as tw:
            tw.write("run1", 0, "start", {"task": "t"})
            clock.now += 1.5
            tw.write("run1", 1, "model", {"text": "hi", "tool_calls": []})
            # Each event is flushed: it is on disk before the writer closes.
            self.assertEqual(len(self.read_events(path)), 2)
        with TraceWriter(path, clock=clock) as tw:  # reopening appends
            tw.write("run1", 2, "end", {"status": "done"})
        events = self.read_events(path)
        self.assertEqual([e["kind"] for e in events], ["start", "model", "end"])
        self.assertEqual([e["step"] for e in events], [0, 1, 2])
        self.assertEqual(set(events[0]), {"ts", "run_id", "step", "kind", "data"})
        self.assertEqual(events[0]["run_id"], "run1")
        self.assertEqual(events[0]["ts"], "2023-11-14T22:13:20+00:00")
        self.assertEqual(events[1]["ts"], "2023-11-14T22:13:21.500000+00:00")
        self.assertEqual(events[1]["data"], {"text": "hi", "tool_calls": []})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_trace_serializes_dataclasses_and_odd_values(self):
        @dataclass
        class Thing:
            name: str

        path = self.tmp / "t.jsonl"
        with TraceWriter(path) as tw:
            tw.write("r", None, "misc", {"usage": Usage(1, 2, 0.5), "thing": Thing("x"),
                                         "path": Path("a/b"), "tuple": (1, 2),
                                         "nan": math.nan, "inf": math.inf, 3: "int key"})
        data = self.read_events(path)[0]["data"]
        self.assertEqual(data["usage"], {"input_tokens": 1, "output_tokens": 2, "cost_usd": 0.5})
        self.assertEqual(data["thing"], {"name": "x"})
        self.assertEqual(data["path"], "a/b")
        self.assertEqual(data["tuple"], [1, 2])
        self.assertEqual(data["nan"], "nan")
        self.assertEqual(data["inf"], "inf")
        self.assertEqual(data["3"], "int key")
        self.assertIsNone(self.read_events(path)[0]["step"])

    def test_trace_rejects_bad_events(self):
        with TraceWriter(self.tmp / "t.jsonl") as tw:
            for args in (("", 0, "k", {}), ("r", -1, "k", {}), ("r", 1.0, "k", {}),
                         ("a b", 0, "k", {}), (FAKE_GITHUB + "!", 0, "k", {}),
                         (FAKE_GITHUB, 0, "k", {}), (FAKE_AWS, 0, "k", {}),
                         ("r", 0, FAKE_SLACK, {}),
                         ("r", 0, FAKE_GITHUB, {}), ("r", 0, "Bad Kind", {}),
                         ("r", True, "k", {}), ("r", 0, "", {}), (3, 0, "k", {}),
                         ("r", 0, "k", "not a dict")):
                with self.assertRaises((TypeError, ValueError), msg=args):
                    tw.write(*args)
        self.assertEqual((self.tmp / "t.jsonl").read_text(), "")

    def test_trace_redacts_whole_private_key_block(self):
        body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" + "x" * 40
        pem = ("-----BEGIN " + "PRIVATE KEY-----\n" + body + "\n-----END " + "PRIVATE KEY-----")
        out = redact({"output": f"before\n{pem}\nafter"})
        self.assertEqual(out["output"], f"before\n{REDACTED}\nafter")
        cut = redact({"output": "-----BEGIN " + "RSA PRIVATE KEY-----\n" + body})  # no END
        self.assertNotIn(body, cut["output"])

    def test_redact_handles_cycles(self):
        loop: list = []
        loop.append(loop)
        loop.append(loop)
        d: dict = {"name": "x"}
        d["self"] = d
        self.assertEqual(redact(loop), ["[cycle]", "[cycle]"])
        self.assertEqual(redact(d), {"name": "x", "self": "[cycle]"})
        shared = {"a": 1}
        self.assertEqual(redact([shared, shared]), [{"a": 1}, {"a": 1}])  # not a cycle

    def test_more_credential_key_names(self):
        out = redact({"Authorization": "Bearer abc", "cookie": "sid=1", "bearer": "x",
                      "github_pat": "y", "passphrase": "z", "path": "a/b", "patch": "p"})
        for k in ("Authorization", "cookie", "bearer", "github_pat", "passphrase"):
            self.assertEqual(out[k], REDACTED, k)
        self.assertEqual((out["path"], out["patch"]), ("a/b", "p"))

    def test_trace_survives_lone_surrogate(self):
        path = self.tmp / "t.jsonl"
        with TraceWriter(path) as tw:
            tw.write("r", 0, "tool", {"output": "bad \ud800 text"})
        self.assertEqual(self.read_events(path)[0]["data"]["output"], "bad \ud800 text")

    def test_new_dirs_and_files_are_private(self):
        path = self.tmp / "a" / "b" / "t.jsonl"
        TraceWriter(path).close()
        for d in (self.tmp / "a", self.tmp / "a" / "b"):
            self.assertEqual(stat.S_IMODE(d.stat().st_mode) & 0o077, 0, d)
        existing = self.tmp / "old.jsonl"
        existing.write_text("")
        os.chmod(existing, 0o644)
        TraceWriter(existing).close()
        self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o600)
        db = self.tmp / "old.db"
        db.write_bytes(b"")
        os.chmod(db, 0o644)
        Ledger(db).close()
        self.assertEqual(stat.S_IMODE(db.stat().st_mode), 0o600)

    def test_trace_write_after_close_raises(self):
        tw = TraceWriter(self.tmp / "t.jsonl")
        tw.close()
        with self.assertRaises(ValueError):
            tw.write("r", 0, "k", {})

    def test_trace_redacts_secrets(self):
        path = self.tmp / "t.jsonl"
        with TraceWriter(path) as tw:
            tw.write("r", 0, "model", {
                "text": f"use {FAKE_ANTHROPIC} now",
                "nested": [{"out": f"token {FAKE_GITHUB}"}, f"aws {FAKE_AWS}"],
                "api_key": "short",
                "authToken": 12345,
                "Password": {"inner": "x"},
                "client_secret": None,
                "api_keys": ["a", "b"], "secrets": {"x": 1}, "passwords": "p",
                "SECRETKEY": "s", "authkey": "k", "keys_seen": 3,
                "input_tokens": 10, "max_tokens": 20, "monkey": "ok", "turkey_count": 2,
            })
        raw = path.read_text()
        for secret in (FAKE_ANTHROPIC, FAKE_GITHUB, FAKE_AWS):
            self.assertNotIn(secret, raw)
        data = self.read_events(path)[0]["data"]
        self.assertEqual(data["text"], f"use {REDACTED} now")
        self.assertEqual(data["nested"][0]["out"], f"token {REDACTED}")
        self.assertEqual(data["nested"][1], f"aws {REDACTED}")
        for k in ("api_key", "authToken", "Password", "client_secret", "api_keys", "secrets",
                  "passwords", "SECRETKEY", "authkey", "keys_seen"):
            self.assertEqual(data[k], REDACTED, k)  # plurals and joined forms too
        # Token counters and words that merely end in "key" are kept.
        self.assertEqual((data["input_tokens"], data["max_tokens"]), (10, 20))
        self.assertEqual((data["monkey"], data["turkey_count"]), ("ok", 2))

    def test_trace_redacts_secret_env_values(self):
        fake = "plainvalue-" + "q" * 20  # matches no pattern; known only from the env
        prefixed = FAKE_ANTHROPIC + "!tail-part"  # a pattern matches only its start
        plain = "ordinary-value-" + "w" * 10
        env = {"SOME_SERVICE_TOKEN": fake, "OTHER_API_KEY": prefixed, "SHORT_SECRET": "abc1234",
               "HOME_DIR_X": plain}
        with mock.patch.dict(os.environ, env):
            path = self.tmp / "t.jsonl"
            with TraceWriter(path) as tw:
                tw.write("r", 0, "tool", {"output": f"echo {fake} {prefixed} abc1234 {plain}"})
        raw = path.read_text()
        self.assertNotIn(fake, raw)
        self.assertNotIn("tail-part", raw)
        # Short values and values of variables not named like secrets are kept.
        self.assertIn("abc1234", raw)
        self.assertIn(plain, raw)

    def test_redact_does_not_mutate_input(self):
        data = {"api_key": "x", "list": [f"{FAKE_AWS}"]}
        out = redact(data)
        self.assertEqual(data, {"api_key": "x", "list": [f"{FAKE_AWS}"]})
        self.assertEqual(out, {"api_key": REDACTED, "list": [REDACTED]})


class TestLedger(TmpCase):
    def test_ledger_roundtrip(self):
        clock = FakeClock()
        db = self.tmp / "ledger.db"
        with Ledger(db, clock=clock) as led:
            led.start_run("run-1", task="fix the failing test", branch="agent/run-1")
            row = led.get_run("run-1")
            self.assertEqual(row["status"], "running")
            self.assertEqual(row["started_at"], "2023-11-14T22:13:20+00:00")
            self.assertIsNone(row["ended_at"])
            clock.now += 60
            led.finish_run("run-1", status="done", stop_reason=None, steps=3,
                           input_tokens=100, output_tokens=40, cost_usd=0.25)
        with Ledger(db, clock=clock) as led:  # persisted across connections
            row = led.get_run("run-1")
        self.assertEqual(row, {
            "run_id": "run-1", "task": "fix the failing test", "branch": "agent/run-1",
            "started_at": "2023-11-14T22:13:20+00:00", "ended_at": "2023-11-14T22:14:20+00:00",
            "status": "done", "stop_reason": None, "steps": 3, "input_tokens": 100,
            "output_tokens": 40, "cost_usd": 0.25,
        })
        self.assertEqual(stat.S_IMODE(db.stat().st_mode), 0o600)
        with Ledger(db) as led:
            self.assertIsNone(led.get_run("missing"))

    def test_ledger_redacts_free_text(self):
        with Ledger(self.tmp / "ledger.db") as led:
            led.start_run("run-1", task=f"use {FAKE_AWS}", branch="agent/run-1")
            led.finish_run("run-1", status="error", stop_reason=f"model error: {FAKE_GITHUB}",
                           steps=1, input_tokens=0, output_tokens=0, cost_usd=0.0)
            row = led.get_run("run-1")
        self.assertEqual(row["task"], f"use {REDACTED}")
        self.assertEqual(row["stop_reason"], f"model error: {REDACTED}")
        fake_env = "envonly-" + "z" * 20
        with mock.patch.dict(os.environ, {"MY_SERVICE_TOKEN": fake_env}):
            with Ledger(self.tmp / "ledger.db") as led:
                led.start_run("run-2", task=f"call with {fake_env}", branch="agent/run-2")
                self.assertEqual(led.get_run("run-2")["task"], f"call with {REDACTED}")
        raw = (self.tmp / "ledger.db").read_bytes()
        self.assertNotIn(fake_env.encode(), raw)
        self.assertNotIn(FAKE_AWS.encode(), raw)
        self.assertNotIn(FAKE_GITHUB.encode(), raw)

    def test_ledger_schema(self):
        db = self.tmp / "ledger.db"
        Ledger(db).close()
        con = sqlite3.connect(db)
        cols = [r[1] for r in con.execute("PRAGMA table_info(runs)")]
        con.close()
        self.assertEqual(cols, ["run_id", "task", "branch", "started_at", "ended_at", "status",
                                "stop_reason", "steps", "input_tokens", "output_tokens",
                                "cost_usd"])

    def test_ledger_lists_runs(self):
        clock = FakeClock()
        with Ledger(self.tmp / "ledger.db", clock=clock) as led:
            self.assertEqual(led.list_runs(), [])
            for i in range(3):
                led.start_run(f"run-{i}", task=f"t{i}", branch=f"agent/run-{i}")
                clock.now += 10
            led.finish_run("run-1", status="budget", stop_reason="steps", steps=5,
                           input_tokens=1, output_tokens=1, cost_usd=0.0)
            runs = led.list_runs()
            self.assertEqual([r["run_id"] for r in runs], ["run-0", "run-1", "run-2"])
            self.assertEqual(runs[1]["status"], "budget")
            self.assertEqual(runs[1]["stop_reason"], "steps")
            self.assertEqual([r["run_id"] for r in led.list_runs(limit=2)], ["run-1", "run-2"])

    def test_ledger_rejects_bad_input(self):
        with Ledger(self.tmp / "ledger.db") as led:
            led.start_run("run-1", task="t", branch="agent/run-1")
            with self.assertRaises(ValueError):
                led.start_run("run-1", task="t", branch="agent/run-1")  # duplicate
            for bad_id in ("", "a b", "../x", "x" * 200, 5, FAKE_GITHUB, FAKE_AWS):
                with self.assertRaises((TypeError, ValueError), msg=bad_id):
                    led.start_run(bad_id, task="t", branch="b")
            for bad_branch in ("", "a b", FAKE_GITHUB, "agent/" + FAKE_AWS, 7):
                with self.assertRaises((TypeError, ValueError), msg=bad_branch):
                    led.start_run("run-9", task="t", branch=bad_branch)
            self.assertIsNone(led.get_run("run-9"))
            with self.assertRaises(KeyError):
                led.finish_run("nope", status="done", stop_reason=None, steps=0,
                               input_tokens=0, output_tokens=0, cost_usd=0.0)
            good = dict(status="done", stop_reason=None, steps=1, input_tokens=1,
                        output_tokens=1, cost_usd=0.1)
            for bad in ({"status": "running"}, {"status": "weird"}, {"steps": -1},
                        {"steps": 1.5}, {"input_tokens": True}, {"cost_usd": -1.0},
                        {"cost_usd": math.nan}, {"stop_reason": 5}):
                with self.assertRaises((TypeError, ValueError), msg=bad):
                    led.finish_run("run-1", **{**good, **bad})
            self.assertEqual(led.get_run("run-1")["status"], "running")
            led.finish_run("run-1", **good)
            with self.assertRaises(ValueError):
                led.finish_run("run-1", **good)  # already finished
            with self.assertRaises((TypeError, ValueError)):
                led.list_runs(limit=0)


class TestRefuseInsideRepo(TmpCase):
    def _git_repo(self) -> Path:
        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        return repo

    def test_refuses_path_inside_repo(self):
        repo = self._git_repo()
        (repo / "sub").mkdir()
        targets = [repo / "trace.jsonl", repo / "sub" / "deep" / "ledger.db",
                   REPO_ROOT / "traces" / "x.jsonl", REPO_ROOT / "ledger.db"]
        for target in targets:
            with self.assertRaises(ValueError, msg=target):
                TraceWriter(target)
            with self.assertRaises(ValueError, msg=target):
                Ledger(target)
            with self.assertRaises(ValueError, msg=target):
                ensure_outside_git_repo(target)
        # Nothing was created inside either repo.
        self.assertFalse((repo / "trace.jsonl").exists())
        self.assertFalse((repo / "sub" / "deep").exists())
        self.assertFalse((REPO_ROOT / "traces").exists())
        self.assertFalse((REPO_ROOT / "ledger.db").exists())

    def test_refuses_symlink_into_repo_and_worktree_file(self):
        repo = self._git_repo()
        link = self.tmp / "link"
        os.symlink(repo, link)
        with self.assertRaises(ValueError):
            TraceWriter(link / "t.jsonl")
        # A worktree has a `.git` file instead of a directory.
        wt = self.tmp / "wt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: /elsewhere\n")
        with self.assertRaises(ValueError):
            Ledger(wt / "ledger.db")

    def test_refuses_symlinked_file(self):
        target = self.tmp / "elsewhere.txt"
        target.write_text("keep\n")
        link = self.tmp / "s.jsonl"
        os.symlink(target, link)
        with self.assertRaises(ValueError):
            TraceWriter(link)
        with self.assertRaises(ValueError):
            Ledger(link)
        self.assertEqual(target.read_text(), "keep\n")

    def test_allows_path_outside_repo(self):
        path = ensure_outside_git_repo(self.tmp / "private" / "traces" / "r.jsonl")
        self.assertEqual(path, (self.tmp / "private" / "traces" / "r.jsonl").resolve())


if __name__ == "__main__":
    unittest.main()
