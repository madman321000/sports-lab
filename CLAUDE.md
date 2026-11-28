@AGENTS.md

# Claude Code notes

AGENTS.md, imported above, is the single source of truth for rules, commands, and
workflow. If anything here seems to conflict with it, AGENTS.md wins.

- `/next` (`.claude/skills/next/SKILL.md`) drives milestone work: it finds the
  current milestone, writes or follows its spec in `docs/specs/`, builds one module
  tests-first on a `claude/<milestone>-<module>` branch, and stops at an open PR.
- Before the owner is ever asked to approve a PR, the `pr-reviewer` subagent
  (`.claude/agents/pr-reviewer.md`) reviews it independently, findings are fixed, and
  checks are rerun.
- Never post `/approve`, merge, or change GitHub settings. The owner does those.
