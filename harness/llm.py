"""Model interface for the harness, and a scripted fake model for tests.

The loop only talks to a model through `Model.complete`. M0a ships only `FakeModel`;
a real API client is added by the milestone that needs one.
"""

from __future__ import annotations

import copy
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class Message:
    role: str  # "system", "user", "assistant", or "tool"
    content: str
    tool_call_id: str | None = None


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class ModelResponse:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)


@runtime_checkable
class Model(Protocol):
    def complete(self, messages: list[Message],
                 tool_specs: list[dict[str, Any]]) -> ModelResponse: ...


class ScriptExhausted(RuntimeError):
    """The fake model was called more times than its script has responses."""


class FakeModel:
    """Returns scripted responses in order and records every request."""

    def __init__(self, script: list[ModelResponse]):
        self._script = list(script)
        self._next = 0
        self.requests: list[tuple[list[Message], list[dict[str, Any]]]] = []

    def complete(self, messages: list[Message],
                 tool_specs: list[dict[str, Any]]) -> ModelResponse:
        self.requests.append((list(messages), copy.deepcopy(tool_specs)))
        if self._next >= len(self._script):
            raise ScriptExhausted(f"fake model script has {len(self._script)} response(s)")
        response = self._script[self._next]
        self._next += 1
        # A copy, so a caller that edits tool_calls or arguments cannot change the script.
        return copy.deepcopy(response)

    @classmethod
    def from_json(cls, path: str | Path) -> FakeModel:
        """Load a script: a JSON list of {"text", "tool_calls", "usage"} objects."""
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("fake model script must be a JSON list")
        return cls([_parse_response(item, i) for i, item in enumerate(data)])


def _parse_response(item: Any, index: int) -> ModelResponse:
    where = f"script[{index}]"
    if not isinstance(item, dict):
        raise ValueError(f"{where} must be an object")
    extra = set(item) - {"text", "tool_calls", "usage"}
    if extra:
        raise ValueError(f"{where} has unknown keys: {sorted(extra)}")
    text = item.get("text", "")
    if not isinstance(text, str):
        raise ValueError(f"{where}.text must be a string")
    calls_raw = item.get("tool_calls", [])
    if not isinstance(calls_raw, list):
        raise ValueError(f"{where}.tool_calls must be a list")
    calls = [_parse_call(c, f"{where}.tool_calls[{j}]") for j, c in enumerate(calls_raw)]
    usage = _parse_usage(item.get("usage", {}), f"{where}.usage")
    return ModelResponse(text=text, tool_calls=calls, usage=usage)


def _parse_call(raw: Any, where: str) -> ToolCall:
    if not isinstance(raw, dict) or set(raw) != {"id", "name", "arguments"}:
        raise ValueError(f"{where} must have exactly id, name, arguments")
    if not isinstance(raw["id"], str) or not isinstance(raw["name"], str):
        raise ValueError(f"{where}.id and .name must be strings")
    if not isinstance(raw["arguments"], dict):
        raise ValueError(f"{where}.arguments must be an object")
    return ToolCall(id=raw["id"], name=raw["name"], arguments=raw["arguments"])


def _parse_usage(raw: Any, where: str) -> Usage:
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object")
    extra = set(raw) - {"input_tokens", "output_tokens", "cost_usd"}
    if extra:
        raise ValueError(f"{where} has unknown keys: {sorted(extra)}")
    values: dict[str, Any] = {}
    for key in ("input_tokens", "output_tokens"):
        v = raw.get(key, 0)
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ValueError(f"{where}.{key} must be a non-negative integer")
        values[key] = v
    cost = raw.get("cost_usd", 0.0)
    if (not isinstance(cost, (int, float)) or isinstance(cost, bool)
            or not math.isfinite(cost) or cost < 0):
        raise ValueError(f"{where}.cost_usd must be a finite non-negative number")
    values["cost_usd"] = float(cost)
    return Usage(**values)
