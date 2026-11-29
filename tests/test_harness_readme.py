"""harness/README.md must mention every module in harness/ (package README drift check)."""

from __future__ import annotations

import unittest
from pathlib import Path

HARNESS = Path(__file__).resolve().parent.parent / "harness"


class TestHarnessReadme(unittest.TestCase):
    def test_harness_readme_lists_every_module(self):
        text = (HARNESS / "README.md").read_text(encoding="utf-8")
        modules = sorted(p.name for p in HARNESS.glob("*.py") if p.name != "__init__.py")
        self.assertTrue(modules, "expected at least one harness module")
        missing = [m for m in modules if f"`{m}`" not in text]
        self.assertEqual(missing, [], f"harness/README.md does not mention: {missing}")


if __name__ == "__main__":
    unittest.main()
