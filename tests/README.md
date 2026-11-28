# tests/

Tests for the repo. Fixtures here must be tiny and synthetic. Never real data.

- `test_guards.py`: stages dummy artifacts and model-note files in a temporary git repo and checks that the guard and hooks reject them. Also covers `check_readme.py`.

Run: `python3 -m unittest discover -s tests -v`
