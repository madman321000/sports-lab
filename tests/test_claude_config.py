"""Tests for the Claude Code project configuration (CLAUDE.md, /next skill, pr-reviewer agent).

These pin the workflow rules so they cannot drift silently.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import check_protected  # noqa: E402

CLAUDE_MD = ROOT / "CLAUDE.md"
NEXT_SKILL = ROOT / ".claude" / "skills" / "next" / "SKILL.md"
REVIEWER = ROOT / ".claude" / "agents" / "pr-reviewer.md"


def frontmatter(path: Path) -> dict[str, str]:
    text = path.read_text()
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert m, f"{path} must start with YAML frontmatter"
    fields = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith(" "):
            key, value = line.split(":", 1)
            fields[key.strip()] = value.strip()
    return fields


class TestClaudeMd(unittest.TestCase):
    def test_imports_agents_md_first(self):
        first = next(l for l in CLAUDE_MD.read_text().splitlines() if l.strip())
        self.assertEqual(first.strip(), "@AGENTS.md")

    def test_points_to_next_and_reviewer(self):
        text = CLAUDE_MD.read_text()
        self.assertIn("/next", text)
        self.assertIn("pr-reviewer", text)


class TestNextSkill(unittest.TestCase):
    def test_frontmatter(self):
        fm = frontmatter(NEXT_SKILL)
        self.assertEqual(fm.get("name"), "next")
        self.assertTrue(fm.get("description"))
        self.assertEqual(fm.get("disable-model-invocation"), "true",
                         "/next must only run when the owner types it")

    def test_required_steps_and_rules(self):
        text = NEXT_SKILL.read_text()
        for needle in ["docs/specs/", "gh pr list --state all --limit 20", "pr-reviewer",
                       "needs owner /approve", "claude/<milestone>-<module>",
                       "Never merge", "Never post `/approve`"]:
            with self.subTest(needle=needle):
                self.assertIn(needle, text)

    def test_stop_conditions(self):
        text = NEXT_SKILL.read_text().lower()
        for needle in ["protected path", "holdout", "private data", "credentials",
                       "new accounts", "github settings", "visibility", "budget"]:
            with self.subTest(needle=needle):
                self.assertIn(needle, text)

    def test_stop_conditions_list_every_protected_path(self):
        stop = NEXT_SKILL.read_text().split("## Stop conditions", 1)[1].split("\n## ", 1)[0]
        for entry in check_protected.PROTECTED:
            with self.subTest(entry=entry):
                self.assertIn(f"`{entry}`", stop)

    def test_rereview_after_late_commits(self):
        text = NEXT_SKILL.read_text()
        publish = text[text.index("## Step 7: Publish"):]
        self.assertIn("pr-reviewer", publish, "commits after the last review must be re-reviewed")

    def test_review_runs_before_asking_for_approval(self):
        text = NEXT_SKILL.read_text()
        review = text.index("## Step 6: Independent review")
        publish = text.index("## Step 7: Publish")
        self.assertLess(review, publish)
        self.assertIn("pr-reviewer", text[review:publish])

    def test_release_tag_step_is_gated(self):
        text = NEXT_SKILL.read_text()
        start = text.index("## Release tag")
        tag = text[start:text.index("\n## ", start + 1)]
        self.assertLess(text.index("## Step 3:"), start, "no tag while a PR is waiting")
        for needle in ["annotated", "origin/main", "every other exit criterion",
                       "no PR is open", "AskUserQuestion", "git push origin <tag>",
                       "Never move, delete, or force-push a tag", "`v*`",
                       "git rev-parse <tag>^{commit}", "git rev-parse origin/main",
                       "`--no-verify`", "`--force`", "`--tags`", "`--follow-tags`",
                       "Harness agents (`agent/<run-id>`) never push", "nothing added",
                       "git cat-file -t <tag>"]:
            with self.subTest(needle=needle):
                self.assertIn(needle, tag)
        # The owner confirms before the push, and the step never touches `main` locally.
        self.assertLess(tag.index("AskUserQuestion"), tag.index("git push origin <tag>"))
        self.assertNotIn("check out", tag)
        self.assertIn("Never move, delete, or force-push a tag", text.split("## Next run")[0])


class TestAgentsTagRule(unittest.TestCase):
    def test_only_next_pushes_release_tags_with_owner_confirmation(self):
        rules = (ROOT / "AGENTS.md").read_text().split("## Hard rules", 1)[1]
        rule1 = rules.split("\n2. ", 1)[0]
        for needle in ["annotated `v*` tag", "`/next`", "confirms", "Harness agents never push tags",
                       "never move, delete, or force-push"]:
            with self.subTest(needle=needle):
                self.assertIn(needle, rule1)


class TestReviewerAgent(unittest.TestCase):
    def test_frontmatter(self):
        fm = frontmatter(REVIEWER)
        self.assertEqual(fm.get("name"), "pr-reviewer")
        self.assertTrue(fm.get("description"))

    def test_read_only(self):
        fm = frontmatter(REVIEWER)
        disallowed = {t.strip() for t in fm.get("disallowedTools", "").split(",")}
        for tool in ("Write", "Edit", "NotebookEdit", "Agent"):
            with self.subTest(tool=tool):
                self.assertIn(tool, disallowed)

    def test_never_posts_or_pushes(self):
        text = REVIEWER.read_text()
        for needle in ["Never push", "Never post", "Never modify"]:
            with self.subTest(needle=needle):
                self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
