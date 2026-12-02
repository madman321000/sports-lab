"""Baseline predictors for walk-forward evaluation (M1 module 4, protected from module 6).

Each baseline is a predictor for `evaluate`: it takes the `History` before the target
week, a player id, and a stat, and returns a float, or None when the player has no
usable history (which `evaluate` counts as skipped, not as an error). They read rows
only through `History.values`, so they cannot see the target week or later.

- `season_to_date_mean(history, player, stat)`: the mean of the player's values in
  the target season (`history.season`) before the target week.
- `last_n_mean(history, player, stat, n=3)`: the mean of the player's last `n`
  values before the target week, across seasons and including playoff games, or of
  all of them when there are fewer than `n`.
"""

from __future__ import annotations

import math

from research.eval.walkforward import History


def _mean(values: tuple[float, ...]) -> float | None:
    return math.fsum(values) / len(values) if values else None


def season_to_date_mean(history: History, player: str, stat: str) -> float | None:
    """The player's mean `stat` in the target season so far, or None."""
    return _mean(history.values(player, stat, season=history.season))


def last_n_mean(history: History, player: str, stat: str, n: int = 3) -> float | None:
    """The player's mean `stat` over the last `n` games before the target week, or None."""
    if isinstance(n, bool) or not isinstance(n, int):
        raise TypeError(f"n must be an int, not {n!r}")
    if n < 1:
        raise ValueError(f"n must be at least 1: {n}")
    return _mean(history.values(player, stat)[-n:])
