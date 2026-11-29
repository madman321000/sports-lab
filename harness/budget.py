"""Budgets: limits on model steps, tokens, cost, and wall time for one session.

The loop calls `charge(usage)` after each model step and `exceeded()` before the next
one. A limit counts as hit once usage reaches it (`>=`): with `max_steps=3`, three
steps run and the fourth is refused. `None` means no limit.

The first limit hit is remembered and reported from then on, so the stop reason does
not change as later limits are crossed. Limits are checked on every `charge` and every
`exceeded` call; when several are crossed at the same moment, the order is steps,
tokens, cost, wall time.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Callable

from harness.llm import Usage

LIMIT_NAMES = ("steps", "tokens", "cost", "wall_time")


def _check_count(name: str, value: Any) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a positive int or None, not {value!r}")
    if value <= 0:
        raise ValueError(f"{name} must be positive, not {value!r}")


def _check_amount(name: str, value: Any) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a positive number or None, not {value!r}")
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive and finite, not {value!r}")


@dataclass(frozen=True)
class Budget:
    max_steps: int | None
    max_tokens: int | None
    max_cost_usd: float | None
    max_wall_s: float | None

    def __post_init__(self) -> None:
        _check_count("max_steps", self.max_steps)
        _check_count("max_tokens", self.max_tokens)
        _check_amount("max_cost_usd", self.max_cost_usd)
        _check_amount("max_wall_s", self.max_wall_s)


def _validate_usage(usage: Any) -> None:
    if not isinstance(usage, Usage):
        raise TypeError(f"charge needs a Usage, not {type(usage).__name__}")
    for name in ("input_tokens", "output_tokens"):
        value = getattr(usage, name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"usage.{name} must be an int, not {value!r}")
        if value < 0:
            raise ValueError(f"usage.{name} must not be negative: {value!r}")
    cost = usage.cost_usd
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        raise TypeError(f"usage.cost_usd must be a number, not {cost!r}")
    if not math.isfinite(cost) or cost < 0:
        raise ValueError(f"usage.cost_usd must be finite and not negative: {cost!r}")


class BudgetTracker:
    def __init__(self, budget: Budget, clock: Callable[[], float] = time.monotonic) -> None:
        if not isinstance(budget, Budget):
            raise TypeError("budget must be a Budget")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.budget = budget
        self._clock = clock
        self._start = clock()
        self._steps = 0
        self._input_tokens = 0
        self._output_tokens = 0
        # Costs are summed exactly with math.fsum, so rounding does not build up
        # across steps (0.7 + 0.1 + 0.1 + 0.1 reaches 1.0).
        self._costs: list[float] = []
        self._cost_usd = 0.0
        self._first_hit: str | None = None

    def charge(self, usage: Usage) -> None:
        """Record one model step and its usage. Invalid usage raises and changes nothing."""
        _validate_usage(usage)
        self._steps += 1
        self._input_tokens += usage.input_tokens
        self._output_tokens += usage.output_tokens
        self._costs.append(float(usage.cost_usd))
        self._cost_usd = math.fsum(self._costs)
        self._update(self._elapsed())

    def exceeded(self) -> str | None:
        """The first limit hit ("steps", "tokens", "cost", "wall_time"), or None."""
        self._update(self._elapsed())
        return self._first_hit

    def snapshot(self) -> dict[str, Any]:
        b = self.budget
        elapsed = self._elapsed()  # one clock read, so elapsed_s and exceeded agree
        self._update(elapsed)
        return {
            "steps": self._steps,
            "input_tokens": self._input_tokens,
            "output_tokens": self._output_tokens,
            "tokens": self._input_tokens + self._output_tokens,
            "cost_usd": self._cost_usd,
            "elapsed_s": elapsed,
            "exceeded": self._first_hit,
            "limits": {"max_steps": b.max_steps, "max_tokens": b.max_tokens,
                       "max_cost_usd": b.max_cost_usd, "max_wall_s": b.max_wall_s},
        }

    def _elapsed(self) -> float:
        return max(0.0, float(self._clock() - self._start))

    def _update(self, elapsed: float) -> None:
        if self._first_hit is not None:
            return
        b = self.budget
        hits = (
            ("steps", b.max_steps is not None and self._steps >= b.max_steps),
            ("tokens", b.max_tokens is not None
             and self._input_tokens + self._output_tokens >= b.max_tokens),
            ("cost", b.max_cost_usd is not None and self._cost_usd >= b.max_cost_usd),
            ("wall_time", b.max_wall_s is not None and elapsed >= b.max_wall_s),
        )
        for name, hit in hits:
            if hit:
                self._first_hit = name
                return
