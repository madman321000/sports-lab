"""Tests for the GitHub workflows.

The approval logic is embedded in .github/workflows/approval.yml (the workflow never
checks out code), so these tests extract that embedded Python and test it directly.
"""

from __future__ import annotations

import re
import sys
import textwrap
import types
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
APPROVAL_YML = WORKFLOWS / "approval.yml"
CI_YML = WORKFLOWS / "ci.yml"
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import check_protected  # noqa: E402

HEAD = "0123456789abcdef0123456789abcdef01234567"


def run_block(text: str) -> str:
    """The approval step's `run: |` block (it is the last block in the file)."""
    idx = text.index("run: |")
    return text[idx:]


def load_approval_module() -> types.ModuleType:
    lines = APPROVAL_YML.read_text().splitlines()
    start = next(i for i, l in enumerate(lines) if "<<'APPROVAL_PY'" in l)
    end = next(i for i in range(start + 1, len(lines)) if lines[i].strip() == "APPROVAL_PY")
    source = textwrap.dedent("\n".join(lines[start + 1:end]))
    mod = types.ModuleType("approval_embedded")
    exec(compile(source, str(APPROVAL_YML), "exec"), mod.__dict__)
    return mod


approval = load_approval_module()


def pr(state="open", head=HEAD, labels=()):
    return {"state": state, "head": {"sha": head}, "labels": [{"name": n} for n in labels]}


class TestParseApprove(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(approval.parse_approve("/approve 0123456"), "0123456")
        self.assertEqual(approval.parse_approve("/approve " + HEAD), HEAD)

    def test_surrounding_whitespace_ignored(self):
        for body in ["/approve 0123456 ", "/approve 0123456\n", " /approve 0123456",
                     "\t/approve 0123456\r\n", "\n\n/approve 0123456  \n"]:
            with self.subTest(body=body):
                self.assertEqual(approval.parse_approve(body), "0123456")

    def test_invalid(self):
        for body in ["/approve 012345", "/approve " + HEAD + "8", "/approve 0123ABC",
                     "/approve 012345g", "/approve  0123456", "/approve\t0123456",
                     "/approve\n0123456", "/approve 0123456 now", "/approve 0123456.",
                     "/APPROVE 0123456", "lgtm /approve 0123456", "/approve", "", "   ",
                     None, "/approve 0123456\n/approve 0123456",
                     "/approve 0123456\nlooks good", "\xa0/approve 0123456",
                     "/approve 0123456\u2003", "\ufeff/approve 0123456"]:
            with self.subTest(body=body):
                self.assertIsNone(approval.parse_approve(body))


class TestOwnerAndSha(unittest.TestCase):
    def test_is_owner(self):
        self.assertTrue(approval.is_owner("octo", "octo", "OWNER"))
        self.assertFalse(approval.is_owner("octo", "octo", "MEMBER"))
        self.assertFalse(approval.is_owner("octo", "octo", "COLLABORATOR"))
        self.assertFalse(approval.is_owner("octo2", "octo", "OWNER"))
        self.assertFalse(approval.is_owner("Octo", "octo", "OWNER"))
        self.assertFalse(approval.is_owner("", "", "OWNER"))

    def test_sha_matches(self):
        self.assertTrue(approval.sha_matches("0123456", HEAD))
        self.assertTrue(approval.sha_matches(HEAD, HEAD))
        self.assertFalse(approval.sha_matches("1123456", HEAD))
        self.assertFalse(approval.sha_matches("", HEAD))
        self.assertFalse(approval.sha_matches("0123456", "0123456"))  # head must be full SHA
        self.assertFalse(approval.sha_matches("0123456", HEAD.upper()))


class TestDecide(unittest.TestCase):
    def decide(self, body="/approve 0123456", login="octo", assoc="OWNER", p=None, files=("README.md",)):
        return approval.decide(body=body, login=login, owner_login="octo", association=assoc,
                               pr=p or pr(), files=list(files))

    def test_success(self):
        state, desc = self.decide()
        self.assertEqual(state, "success")
        self.assertIn("0123456", desc)

    def test_ignored_silently(self):
        self.assertIsNone(self.decide(body="/approve please"))
        self.assertIsNone(self.decide(login="mallory", assoc="CONTRIBUTOR"))
        self.assertIsNone(self.decide(assoc="COLLABORATOR"))
        self.assertIsNone(self.decide(body="/approve 1111111"))  # stale or wrong SHA
        self.assertIsNone(self.decide(p=pr(state="closed")))

    def test_protected_needs_label(self):
        state, desc = self.decide(files=[".github/workflows/ci.yml"])
        self.assertEqual(state, "failure")
        self.assertIn(approval.LABEL, desc)
        state, _ = self.decide(files=[".github/workflows/ci.yml"],
                               p=pr(labels=[approval.LABEL]))
        self.assertEqual(state, "success")

    def test_descriptions_fit_status_limit(self):
        for files in (["README.md"], [".gitignore"]):
            _, desc = self.decide(files=files)
            self.assertLessEqual(len(desc), 140)

    def test_protected_list_matches_ci(self):
        self.assertEqual(tuple(approval.PROTECTED), tuple(check_protected.PROTECTED))
        self.assertEqual(approval.LABEL, check_protected.LABEL)


class TestWorkflowFiles(unittest.TestCase):
    def test_approval_trigger_and_permissions(self):
        text = APPROVAL_YML.read_text()
        self.assertRegex(text, r"(?m)^on:\n  issue_comment:\n    types: \[created\]\n")
        self.assertRegex(text, r"(?m)^permissions:\n  pull-requests: read\n  statuses: write\n(?!  )")
        self.assertNotIn("contents:", text)
        self.assertNotIn("pull_request_target", text)
        self.assertNotRegex(text, r"(?m)^\s*(-\s*)?uses:",
                            "approval workflow must not check out or run actions")

    def test_job_filter_allows_leading_whitespace(self):
        # The job-level filter must not skip a comment that parse_approve would accept.
        text = APPROVAL_YML.read_text()
        self.assertIn("contains(github.event.comment.body, '/approve ')", text)
        self.assertNotIn("startsWith(github.event.comment.body", text)

    def test_approval_never_interpolates_into_shell(self):
        self.assertNotIn("${{", run_block(APPROVAL_YML.read_text()))

    def test_job_names(self):
        self.assertRegex(CI_YML.read_text(), r"(?m)^  tests:\n    name: tests\n")
        self.assertRegex(CI_YML.read_text(), r"(?m)^  guards:\n    name: guards\n")
        self.assertRegex(APPROVAL_YML.read_text(), r"(?m)^  approval:\n    name: approval\n")

    def test_ci_permissions_read_only(self):
        self.assertRegex(CI_YML.read_text(), r"(?m)^permissions:\n  contents: read\n(?!  )")
        self.assertNotIn("secrets.", CI_YML.read_text())

    def test_actions_pinned_by_full_sha(self):
        for wf in WORKFLOWS.glob("*.yml"):
            for line in wf.read_text().splitlines():
                if re.match(r"\s*(-\s*)?uses:", line):
                    with self.subTest(workflow=wf.name, line=line.strip()):
                        self.assertRegex(line, r"uses: [\w.-]+/[\w.-]+@[0-9a-f]{40}(\s|$)")


if __name__ == "__main__":
    unittest.main()
