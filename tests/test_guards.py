"""Guard tests: stage dummy artifacts in a throwaway git repo and expect rejection.

Runs with the standard library:  python3 -m unittest discover -s tests -v
(pytest also collects these.)
"""

from __future__ import annotations

import os
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD = REPO_ROOT / "scripts" / "guard.py"
CHECK_README = REPO_ROOT / "scripts" / "check_readme.py"
HOOKS = REPO_ROOT / ".githooks"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import guard  # noqa: E402


def run(cmd, cwd, **kw):
    return subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, **kw)


class TempRepo(unittest.TestCase):
    """Each test gets a fresh git repo with repo-local identity and our hooks copied in."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="guard-test-"))
        env = os.environ.copy()
        # Isolate from the user's global/system git config.
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.env = env
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Guard Test")
        self.git("config", "user.email", "guard-test@example.invalid")
        (self.dir / "scripts").mkdir()
        shutil.copy(GUARD, self.dir / "scripts" / "guard.py")
        shutil.copytree(HOOKS, self.dir / ".githooks")
        self.git("config", "core.hooksPath", ".githooks")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def git(self, *args):
        return run(["git", *args], cwd=self.dir, env=self.env)

    def write(self, rel, data: bytes | str = "hello\n"):
        p = self.dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data.encode() if isinstance(data, str) else data)

    def stage(self, *rels):
        res = self.git("add", "-f", *rels)  # -f: bypass .gitignore, test the guard itself
        self.assertEqual(res.returncode, 0, res.stdout)

    def guard_staged(self, *extra):
        return run([sys.executable, "scripts/guard.py", "--staged", *extra],
                   cwd=self.dir, env=self.env)


class TestGuardStaged(TempRepo):
    def test_rejects_joblib(self):
        self.write("x.joblib", b"\x80\x04fake model")
        self.stage("x.joblib")
        res = self.guard_staged()
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("x.joblib", res.stdout)
        self.assertIn("blocked extension '.joblib'", res.stdout)

    def test_rejects_model_card(self):
        self.write("MODEL_CARD.md", "# model card\n")
        self.stage("MODEL_CARD.md")
        res = self.guard_staged()
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("MODEL_CARD.md", res.stdout)
        self.assertIn("MODEL_CARD*", res.stdout)

    def test_normal_file_passes(self):
        self.write("src/hello.py", "print('hello')\n")
        self.stage("src/hello.py")
        res = self.guard_staged()
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertIn("guard: OK", res.stdout)

    def test_rejects_oversize_file(self):
        self.write("big.txt", "a" * 2048)
        self.stage("big.txt")
        res = self.guard_staged("--max-bytes", "1024")
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("exceeds limit", res.stdout)

    def test_rejects_secret_pattern(self):
        # Built at runtime so this test file itself contains no key-shaped string.
        # Random (high-entropy) so gitleaks treats it as real; it ignores e.g. "AAAA...".
        alphabet = string.ascii_letters + string.digits
        fake = "gh" + "p_" + "".join(secrets.choice(alphabet) for _ in range(36))
        self.write("config.py", f"TOKEN = '{fake}'\n")
        self.stage("config.py")
        res = self.guard_staged()
        self.assertEqual(res.returncode, 1, res.stdout)
        if not shutil.which("gitleaks"):
            self.assertIn("possible secret", res.stdout)
        self.assertNotIn(fake, res.stdout, "guard must never print the secret value")


class TestHooks(TempRepo):
    def test_pre_commit_hook_blocks_commit(self):
        for name in ("test.joblib", "MODEL_CARD.md"):
            with self.subTest(name=name):
                self.write(name, "dummy\n")
                self.stage(name)
                res = self.git("commit", "-q", "-m", f"try {name}")
                self.assertNotEqual(res.returncode, 0, res.stdout)
                self.assertIn("BLOCKED", res.stdout)
                self.git("rm", "-q", "--cached", name)

    def test_pre_commit_hook_allows_normal_commit(self):
        self.write("README.md", "# hi\n")
        self.stage("README.md")
        res = self.git("commit", "-q", "-m", "ok")
        self.assertEqual(res.returncode, 0, res.stdout)

    def test_pre_push_hook_scans_outgoing_commits(self):
        remote = Path(tempfile.mkdtemp(prefix="guard-remote-"))
        self.addCleanup(shutil.rmtree, remote, True)
        run(["git", "init", "-q", "--bare", str(remote)], cwd=remote, env=self.env)
        self.git("remote", "add", "origin", str(remote))
        self.write("README.md", "# hi\n")
        self.stage("README.md")
        self.assertEqual(self.git("commit", "-q", "-m", "ok").returncode, 0)
        # Sneak a blocked file past pre-commit; pre-push must still catch it.
        self.write("models/m.pkl", "dummy\n")
        self.stage("models/m.pkl")
        self.assertEqual(self.git("commit", "-q", "--no-verify", "-m", "bad").returncode, 0)
        res = self.git("push", "-q", "origin", "main")
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("models/m.pkl", res.stdout)


class TestPathRules(unittest.TestCase):
    def test_blocked(self):
        for path in ["a/b/model.pkl", "w.pt", "x.onnx", "d.parquet", "l.duckdb", "ledger.db",
                     "s.sqlite", "MODEL_CARD.md", "notes/TRAINING_LOG.md", "METHODS.md",
                     ".env", ".env.local", "data/raw.csv", "src/traces/run.jsonl",
                     "runs/1/out.txt", "artifacts/a.bin"]:
            with self.subTest(path=path):
                self.assertTrue(guard.path_violations(path), path)

    def test_allowed(self):
        for path in ["README.md", "harness/loop.py", "tests/test_guards.py",
                     "frontend/package.json", "research/experiments/README.md"]:
            with self.subTest(path=path):
                self.assertEqual(guard.path_violations(path), [], path)


class TestCheckReadme(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="readme-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        run(["git", "init", "-q"], cwd=self.dir)
        for d in ("alpha", "beta"):
            (self.dir / d).mkdir()

    def check(self):
        return run([sys.executable, str(CHECK_README), str(self.dir)], cwd=self.dir)

    def test_fails_when_dir_missing(self):
        (self.dir / "README.md").write_text("alpha/ only\n")
        res = self.check()
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("beta/", res.stdout)

    def test_passes_when_all_mentioned(self):
        (self.dir / "README.md").write_text("alpha/ and beta/\n")
        self.assertEqual(self.check().returncode, 0)


if __name__ == "__main__":
    unittest.main()
