# tests/

Tests for the repo. Fixtures here must be tiny and synthetic. Never real data.

- `test_check_protected.py`: the protected-paths check and its owner-only label.
- `test_workflows.py`: the approval logic embedded in `approval.yml` (comment parsing, owner check, SHA prefix match, protected paths), plus workflow trigger, permission, job-name, and action-pin rules.
- `test_claude_config.py`: pins the Claude Code workflow (`CLAUDE.md` imports `AGENTS.md`, `/next` steps and stop conditions, read-only `pr-reviewer`).
- `test_guards.py`: stages dummy artifacts and model-note files in a temporary git repo and checks that the guard and hooks reject them. Also covers `check_readme.py`.
- `test_harness_llm.py`: the harness model interface and the scripted fake model (ordering, request recording, exhaustion, JSON script loading and validation).
- `test_harness_readme.py`: `harness/README.md` mentions every module in `harness/`.

Run: `python3 -m unittest discover -s tests -v`
