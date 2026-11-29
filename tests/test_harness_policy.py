"""Tests for harness/policy.py: path and command allowlists, hard denials, approval modes.

Every test builds its own workspace in a temporary directory. Nothing here reads real
private material: the "private directory" and "holdout" are empty temp folders.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import check_protected  # noqa: E402
from harness.policy import (  # noqa: E402
    ApprovalMode,
    Decision,
    Policy,
    protected_entries,
)
from harness.tools import ToolRegistry, builtin_tools  # noqa: E402

ALL = ("*",)


class PolicyCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.ws = base / "ws"
        self.ws.mkdir()
        (self.ws / "harness").mkdir()
        (self.ws / "harness" / "a.py").write_text("x = 1\n")
        (self.ws / "AGENTS.md").write_text("rules\n")
        self.outside = base / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("no\n")
        self.private = base / "private"
        self.private.mkdir()

    def policy(self, **kw) -> Policy:
        kw.setdefault("read_allow", ALL)
        kw.setdefault("write_allow", ALL)
        kw.setdefault("command_allow", [("python3", "-m", "unittest")])
        kw.setdefault("mode", ApprovalMode.DENY)
        kw.setdefault("private_dir", self.private)
        return Policy(self.ws, **kw)

    def assertAllowed(self, decision):
        self.assertIsInstance(decision, Decision)
        self.assertTrue(decision.allowed, decision.reason)

    def assertDenied(self, decision):
        self.assertIsInstance(decision, Decision)
        self.assertFalse(decision.allowed, "expected a denial")
        self.assertTrue(decision.reason)


class TestPaths(PolicyCase):
    def test_path_escape_denied(self):
        p = self.policy()
        os.symlink(self.outside, self.ws / "link_dir")
        os.symlink(self.outside / "secret.txt", self.ws / "link_file")
        for check in (p.check_read, p.check_write):
            self.assertDenied(check("../outside/secret.txt"))
            self.assertDenied(check("harness/../../outside/secret.txt"))
            self.assertDenied(check(str(self.outside / "secret.txt")))
            self.assertDenied(check(str(self.ws / "harness" / "a.py")))  # absolute, even inside
            self.assertDenied(check("link_dir/secret.txt"))
            self.assertDenied(check("link_file"))
            self.assertDenied(check("link_dir/new.txt"))
        # Paths that stay inside are fine.
        self.assertAllowed(p.check_read("harness/a.py"))
        self.assertAllowed(p.check_read("harness/../harness/a.py"))
        self.assertAllowed(p.check_read("."))
        self.assertAllowed(p.check_write("harness/new.py"))

    def test_bad_path_values_denied(self):
        p = self.policy()
        for bad in ("", "a\x00b", None, 3, ["harness/a.py"]):
            self.assertDenied(p.check_read(bad))
            self.assertDenied(p.check_write(bad))

    def test_protected_paths_denied_for_write(self):
        p = self.policy()
        (self.ws / ".github").mkdir()
        for path in (".github/workflows/ci.yml", ".githooks/pre-push", ".claude/x.md",
                     "scripts/guard.py", "scripts/check_readme.py",
                     "scripts/check_protected.py", ".gitignore", "AGENTS.md", "CLAUDE.md",
                     "harness/../AGENTS.md", "./CLAUDE.md"):
            self.assertDenied(p.check_write(path))
        # Case tricks: on a case-insensitive filesystem these are the same files.
        for path in ("agents.md", "Claude.md", ".GitHub/workflows/ci.yml", "Scripts/Guard.py"):
            self.assertDenied(p.check_write(path))
        # The git directory is never writable: hooks and config live there.
        for path in (".git", ".git/hooks/pre-commit", ".GIT/config"):
            self.assertDenied(p.check_write(path))
        # Reading protected files is fine; similar-looking paths are writable.
        self.assertAllowed(p.check_read("AGENTS.md"))
        self.assertAllowed(p.check_write("scripts/other.py"))
        self.assertAllowed(p.check_write("docs/AGENTS.md"))
        self.assertAllowed(p.check_write(".githubx/file"))

    def test_symlink_into_protected_path_denied_for_write(self):
        p = self.policy()
        (self.ws / ".github").mkdir()
        os.symlink(self.ws / ".github", self.ws / "gh_link")
        os.symlink(self.ws / "AGENTS.md", self.ws / "agents_link")
        self.assertDenied(p.check_write("gh_link/workflows/ci.yml"))
        self.assertDenied(p.check_write("agents_link"))

    def test_protected_list_matches_check_protected(self):
        # Imported from scripts/check_protected.py, not copied.
        self.assertEqual(protected_entries(), tuple(check_protected.PROTECTED))
        self.assertIs(protected_entries(), check_protected.PROTECTED)

    def test_env_and_private_dir_unreadable(self):
        p = self.policy()
        for name in (".env", ".env.local", "harness/.env", ".ENV", "id_rsa", "id_ed25519",
                     "server.pem", "tls.key", "store.p12", ".netrc", "prod.env",
                     "credentials.json", ".aws/credentials", "putty.ppk", ".npmrc",
                     ".pypirc", ".git-credentials", ".ssh/config", ".ssh/authorized_keys",
                     ".aws/config", ".docker/config.json", ".kube/config", ".gnupg/pubring.kbx",
                     "backup.gpg", "harness/.SSH/config"):
            self.assertDenied(p.check_read(name))
            self.assertDenied(p.check_write(name))
        self.assertAllowed(p.check_read("environment.md"))
        self.assertAllowed(p.check_read("harness/keys.py"))
        # The private directory is denied even when it sits inside the workspace.
        inner_private = self.ws / "priv"
        inner_private.mkdir()
        (inner_private / "ledger.txt").write_text("x\n")
        p2 = self.policy(private_dir=inner_private)
        for path in ("priv", "priv/ledger.txt", "PRIV/ledger.txt", "harness/../priv/x"):
            self.assertDenied(p2.check_read(path))
            self.assertDenied(p2.check_write(path))
        os.symlink(inner_private, self.ws / "priv_link")
        self.assertDenied(p2.check_read("priv_link/ledger.txt"))

    def test_private_dir_defaults_to_env(self):
        inner_private = self.ws / "priv"
        inner_private.mkdir()
        with mock.patch.dict(os.environ, {"SPORTS_LAB_PRIVATE_DIR": str(inner_private)}):
            p = Policy(self.ws, read_allow=ALL, write_allow=ALL, command_allow=[],
                       mode=ApprovalMode.DENY)
        self.assertDenied(p.check_read("priv/x"))

    def test_holdout_denied(self):
        (self.ws / "research" / "holdout").mkdir(parents=True)
        p = self.policy(holdout=["research/holdout"])
        for path in ("research/holdout", "research/holdout/season.csv",
                     "research/HOLDOUT/season.csv", "research/x/../holdout/a"):
            self.assertDenied(p.check_read(path))
            self.assertDenied(p.check_write(path))
        os.symlink(self.ws / "research" / "holdout", self.ws / "h")
        self.assertDenied(p.check_read("h/season.csv"))
        self.assertAllowed(p.check_read("research/other.csv"))
        self.assertAllowed(p.check_read("research/holdout_notes.md"))

    def test_path_allowlists(self):
        p = self.policy(read_allow=["harness/", "*.md"], write_allow=["experiments/"])
        self.assertAllowed(p.check_read("harness/a.py"))
        self.assertAllowed(p.check_read("harness"))
        self.assertAllowed(p.check_read("README.md"))
        self.assertDenied(p.check_read("backend/app.py"))
        self.assertAllowed(p.check_write("experiments/run1/model.py"))
        self.assertDenied(p.check_write("harness/a.py"))
        # Allowlists match the resolved path, so a symlink cannot launder a write.
        (self.ws / "experiments").mkdir()
        os.symlink(self.ws / "harness" / "a.py", self.ws / "experiments" / "sneaky.py")
        self.assertDenied(p.check_write("experiments/sneaky.py"))


class TestCommands(PolicyCase):
    def test_command_allowlist_prefix_match(self):
        p = self.policy(command_allow=[("python3", "-m", "unittest"), ("ls", "-la")])
        self.assertAllowed(p.check_command(["python3", "-m", "unittest"]))
        self.assertAllowed(p.check_command(["python3", "-m", "unittest", "discover", "-s", "tests"]))
        self.assertAllowed(p.check_command(["ls", "-la", "harness"]))
        self.assertDenied(p.check_command(["python3", "-c", "print(1)"]))
        self.assertDenied(p.check_command(["python3", "-m"]))
        self.assertDenied(p.check_command(["python3", "-m", "unittestx"]))
        self.assertDenied(p.check_command(["/usr/bin/python3", "-m", "unittest"]))
        self.assertDenied(p.check_command(["ls"]))
        for bad in ([], None, "python3 -m unittest", ["python3", 3], ["python3", ""]):
            self.assertDenied(p.check_command(bad))

    def test_push_and_gh_never_allowed(self):
        never = [("git",), ("git", "push"), ("git", "status"), ("/usr/bin/git",), ("GIT",),
                 ("git-receive-pack",), ("gh",), ("gh", "pr"), ("curl",), ("wget",), ("ssh",),
                 ("sh",), ("bash",), ("env",), ("sudo",)]
        for prefix in never:
            with self.assertRaises(ValueError, msg=prefix):
                self.policy(command_allow=[prefix])
        with self.assertRaises(ValueError):
            self.policy(command_allow=[()])
        # A callback that approves everything cannot override the hard rules.
        p = self.policy(command_allow=[("python3",)], mode=ApprovalMode.ALLOWLIST,
                        ask=lambda kind, subject: True)
        for argv in (["git", "push"], ["git", "push", "origin", "main"], ["git", "status"],
                     ["git", "blame", "--contents", "/etc/hosts", "HEAD", "--", "a"],
                     ["git", "grep", "-Ocurl", "x"], ["git", "log", "--output=x"],
                     ["/usr/bin/git", "status"], ["Git", "log"], ["git-upload-pack", "."],
                     ["gh", "pr", "merge"], ["/opt/homebrew/bin/gh", "api"],
                     ["curl", "https://example.com"], ["bash", "-c", "gh pr list"]):
            self.assertDenied(p.check_command(argv))
        self.assertAllowed(p.check_command(["python3", "-m", "unittest"]))

    def test_launchers_never_allowed(self):
        p = self.policy(command_allow=[("python3",)], mode=ApprovalMode.ALLOWLIST,
                        ask=lambda kind, subject: True)
        for launcher in ("arch", "taskpolicy", "sandbox-exec", "setsid", "flock", "unbuffer",
                         "scalar", "hub"):
            self.assertDenied(p.check_command([launcher, "python3", "-m", "unittest"]))
            with self.assertRaises(ValueError, msg=launcher):
                self.policy(command_allow=[(launcher,)])

    def test_denied_program_anywhere_in_argv(self):
        # An approving callback cannot let an unknown wrapper start a denied program
        # named as its own argument.
        p = self.policy(command_allow=[("python3",), ("find",)], mode=ApprovalMode.ALLOWLIST,
                        ask=lambda kind, subject: True)
        for argv in (["find", ".", "-exec", "git", "push", ";"],
                     ["arch", "-arm64", "git", "push"],
                     ["mywrapper", "/usr/bin/git", "status"],
                     ["mywrapper", "git-upload-pack", "."],
                     ["python3", "run.py", "curl"], ["mywrapper", "./bash"],
                     ["git.exe", "status"], ["mywrapper", "GH.EXE", "api"]):
            self.assertDenied(p.check_command(argv))
        with self.assertRaises(ValueError):
            self.policy(command_allow=[("find", ".", "-exec", "git")])
        self.assertAllowed(p.check_command(["find", ".", "-name", "*.py"]))
        self.assertAllowed(p.check_command(["python3", "-m", "unittest", "tests.test_x"]))
        # Over-denial is deliberate: an argument named like a denied program is refused.
        self.assertDenied(p.check_command(["python3", "-m", "unittest", "-k", "env"]))

    def test_no_verify_never_allowed(self):
        p = self.policy(command_allow=[("python3",)], mode=ApprovalMode.ALLOWLIST,
                        ask=lambda kind, subject: True)
        for argv in (["python3", "x.py", "--no-verify"], ["python3", "x.py", "--no-veri"],
                     ["python3", "x.py", "--no-v"], ["make", "--no-verify=1"]):
            self.assertDenied(p.check_command(argv))
        self.assertAllowed(p.check_command(["python3", "x.py", "--no"]))

    def test_command_wrappers_denied(self):
        p = self.policy(command_allow=[("python3",)])
        for wrapper in ("timeout", "nice", "time", "stdbuf", "nohup", "caffeinate", "script",
                        "osascript", "open", "xcrun", "env", "xargs"):
            self.assertDenied(p.check_command([wrapper, "python3", "-m", "unittest"]))
            with self.assertRaises(ValueError, msg=wrapper):
                self.policy(command_allow=[(wrapper,)])


class TestModes(PolicyCase):
    def test_approval_modes(self):
        asked = []

        def yes(kind, subject):
            asked.append((kind, subject))
            return True

        # DENY: allowlisted actions run, everything else is denied, nobody is asked.
        p = self.policy(read_allow=["harness/"], mode=ApprovalMode.DENY, ask=yes)
        self.assertAllowed(p.check_read("harness/a.py"))
        self.assertDenied(p.check_read("README.md"))
        self.assertDenied(p.check_command(["python3", "-c", "1"]))
        self.assertEqual(asked, [])

        # ALLOWLIST: allowlisted actions run without asking; others go to the callback.
        p = self.policy(read_allow=["harness/"], mode=ApprovalMode.ALLOWLIST, ask=yes)
        self.assertAllowed(p.check_read("harness/a.py"))
        self.assertEqual(asked, [])
        self.assertAllowed(p.check_read("README.md"))
        self.assertAllowed(p.check_command(["python3", "-c", "1"]))
        self.assertEqual(asked, [("read", "README.md"), ("command", ["python3", "-c", "1"])])

        # ASK: every action goes to the callback, allowlisted or not.
        asked.clear()
        p = self.policy(read_allow=["harness/"], mode=ApprovalMode.ASK,
                        ask=lambda kind, subject: asked.append(kind) or False)
        self.assertDenied(p.check_read("harness/a.py"))
        self.assertDenied(p.check_write("harness/b.py"))
        self.assertDenied(p.check_command(["python3", "-m", "unittest"]))
        self.assertEqual(asked, ["read", "write", "command"])

    def test_ask_default_denies(self):
        for mode in (ApprovalMode.ASK, ApprovalMode.ALLOWLIST):
            p = self.policy(read_allow=[], mode=mode)
            self.assertDenied(p.check_read("harness/a.py"))

    def test_ask_fails_closed(self):
        def boom(kind, subject):
            raise RuntimeError("callback broke")

        for answer in (boom, lambda k, s: "yes", lambda k, s: 1, lambda k, s: None):
            p = self.policy(read_allow=[], mode=ApprovalMode.ASK, ask=answer)
            self.assertDenied(p.check_read("harness/a.py"))

    def test_hard_denials_never_reach_callback(self):
        asked = []
        p = self.policy(mode=ApprovalMode.ASK, ask=lambda k, s: asked.append(s) or True,
                        holdout=["research/holdout"])
        self.assertDenied(p.check_write("AGENTS.md"))
        self.assertDenied(p.check_read(".env"))
        self.assertDenied(p.check_read("../outside/secret.txt"))
        self.assertDenied(p.check_read("research/holdout/x"))
        self.assertDenied(p.check_command(["git", "push"]))
        self.assertEqual(asked, [])

    def test_callback_cannot_mutate_argv(self):
        def mutate(kind, subject):
            subject.append("push")
            return True

        p = self.policy(command_allow=[], mode=ApprovalMode.ASK, ask=mutate)
        argv = ["ls", "-la"]
        self.assertAllowed(p.check_command(argv))
        self.assertEqual(argv, ["ls", "-la"])

    def test_constructor_validation(self):
        with self.assertRaises(TypeError):
            self.policy(mode="deny")
        with self.assertRaises(FileNotFoundError):
            Policy(self.ws / "missing", read_allow=ALL, write_allow=ALL, command_allow=[],
                   mode=ApprovalMode.DENY)
        with self.assertRaises(TypeError):
            self.policy(read_allow="harness/")  # a bare string is not a list of patterns
        with self.assertRaises(TypeError):
            self.policy(command_allow=["python3 -m unittest"])


class TestWithBuiltinTools(PolicyCase):
    def test_builtins_use_real_policy(self):
        p = self.policy(read_allow=["harness/"], write_allow=["experiments/"])
        reg = ToolRegistry()
        for tool in builtin_tools(self.ws, p):
            reg.register(tool)
        self.assertTrue(reg.call("read_file", {"path": "harness/a.py"}).ok)
        denied = reg.call("read_file", {"path": "AGENTS.md"})
        self.assertFalse(denied.ok)
        self.assertIn("denied by policy", denied.error)
        self.assertTrue(reg.call("write_file", {"path": "experiments/x.py", "content": "1"}).ok)
        self.assertFalse(reg.call("write_file", {"path": "AGENTS.md", "content": "x"}).ok)
        self.assertEqual((self.ws / "AGENTS.md").read_text(), "rules\n")
        self.assertFalse(reg.call("run_command", {"argv": ["git", "push"]}).ok)


if __name__ == "__main__":
    unittest.main()
