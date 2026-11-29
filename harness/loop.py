"""The agent session loop: model step, budget charge, tool calls, repeat.

`run_session` starts a ledger row, then repeats until a stop:
1. if a budget limit is hit, stop with status "budget" (stop reason: the limit name);
2. call the model with the messages so far and the registry's tool specs;
3. charge the step's usage to the budget and trace the response;
4. no tool calls means a final answer: stop with status "done";
5. if that step used up the budget, its tool calls are traced as skipped, not run,
   and the session stops with status "budget";
6. otherwise run each tool call through the registry (whose built-ins ask the
   policy) and append each result as a "tool" message, errors included, so the model
   sees denials and bad arguments.

A model exception, a response that is not a `ModelResponse`, a malformed tool call,
or invalid usage stops the session with status "error" and a `model_error: ...`
reason. If anything else interrupts the session (an exception in the loop itself,
or KeyboardInterrupt), the trace and ledger are still finished with status "error"
before it propagates. Every session must be bounded: the budget needs `max_steps`
or `max_wall_s`, since a model that reports no usage never reaches a token or cost
limit.

Trace events: `session.start` (step 0), `model.response`, `tool.result`, and
`tool.skipped` (step n), `session.end` (last step). Trace and ledger text is redacted
by their writers; a model error reason is redacted before it is returned as well.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

from harness.budget import Budget, BudgetTracker
from harness.ledger import Ledger
from harness.llm import Message, Model, ModelResponse, ToolCall, Usage
from harness.tools import ToolRegistry, ToolResult
from harness.trace import TraceWriter, redact, secret_env_values

STATUSES = ("done", "budget", "error")
DEFAULT_BRANCH = "local"


@dataclass(frozen=True)
class SessionResult:
    status: str  # "done", "budget", or "error"
    stop_reason: str | None  # "final_answer", a budget limit name, or "model_error: ..."
    final_text: str  # the last model text seen ("" if none)
    steps: int  # model steps charged to the budget


class _ModelError(Exception):
    pass


def _check_response(response: Any) -> ModelResponse:
    if not isinstance(response, ModelResponse):
        raise _ModelError(f"model returned {type(response).__name__}, not ModelResponse")
    if not isinstance(response.text, str):
        raise _ModelError("response text must be a string")
    if not isinstance(response.tool_calls, list):
        raise _ModelError("response tool_calls must be a list")
    for c in response.tool_calls:
        if not isinstance(c, ToolCall):
            raise _ModelError(f"tool call must be a ToolCall, not {type(c).__name__}")
        if not isinstance(c.id, str) or not isinstance(c.name, str):
            raise _ModelError("tool call id and name must be strings")
    if not isinstance(response.usage, Usage):
        raise _ModelError("response usage must be a Usage")
    return response


def _call_data(c: ToolCall) -> dict[str, Any]:
    return {"id": c.id, "name": c.name, "arguments": c.arguments}


def _tool_message(result: ToolResult) -> str:
    return result.output if result.ok else f"error: {result.error}"


def run_session(task: str, model: Model, registry: ToolRegistry, budget: Budget,
                trace: TraceWriter, ledger: Ledger, run_id: str, *,
                branch: str = DEFAULT_BRANCH, system_prompt: str | None = None,
                clock: Callable[[], float] = time.monotonic) -> SessionResult:
    """Run one agent session and record it in the trace and the ledger."""
    if not isinstance(task, str):
        raise TypeError("task must be a string")
    if system_prompt is not None and not isinstance(system_prompt, str):
        raise TypeError("system_prompt must be a string or None")
    if not isinstance(registry, ToolRegistry):
        raise TypeError("registry must be a ToolRegistry")
    if not isinstance(budget, Budget):
        raise TypeError("budget must be a Budget")
    if budget.max_steps is None and budget.max_wall_s is None:
        raise ValueError("budget must set max_steps or max_wall_s so the session ends")
    if not isinstance(trace, TraceWriter) or not isinstance(ledger, Ledger):
        raise TypeError("trace must be a TraceWriter and ledger a Ledger")

    tracker = BudgetTracker(budget, clock=clock)
    ledger.start_run(run_id, task, branch)
    step = 0
    final_text = ""
    status, reason = "error", "interrupted"
    try:
        trace.write(run_id, 0, "session.start", {"task": task, "branch": branch,
                                                 "limits": tracker.snapshot()["limits"]})
        messages: list[Message] = []
        if system_prompt is not None:
            messages.append(Message("system", system_prompt))
        messages.append(Message("user", task))
        while True:
            hit = tracker.exceeded()
            if hit is not None:
                status, reason = "budget", hit
                break
            step += 1
            try:
                response = _check_response(model.complete(list(messages), registry.specs()))
                tracker.charge(response.usage)
            except Exception as exc:  # the model failed; record it and stop
                # Redacted here too, since callers may print the reason.
                status, reason = "error", redact(f"model_error: {type(exc).__name__}: {exc}",
                                                 secret_env_values())
                break
            final_text = response.text
            trace.write(run_id, step, "model.response", {
                "text": response.text,
                "tool_calls": [_call_data(c) for c in response.tool_calls],
                "usage": {"input_tokens": response.usage.input_tokens,
                          "output_tokens": response.usage.output_tokens,
                          "cost_usd": response.usage.cost_usd}})
            messages.append(Message("assistant", response.text))
            if not response.tool_calls:
                status, reason = "done", "final_answer"
                break
            hit = tracker.exceeded()
            if hit is not None:
                for c in response.tool_calls:
                    trace.write(run_id, step, "tool.skipped",
                                {**_call_data(c), "reason": f"budget: {hit}"})
                status, reason = "budget", hit
                break
            for c in response.tool_calls:
                result = registry.call(c.name, c.arguments)
                trace.write(run_id, step, "tool.result",
                            {"id": c.id, "name": c.name, "ok": result.ok,
                             "output": result.output, "error": result.error})
                messages.append(Message("tool", _tool_message(result), tool_call_id=c.id))
    except BaseException as exc:
        status, reason = "error", f"interrupted: {type(exc).__name__}"
        raise
    finally:
        _finish(trace, ledger, tracker, run_id, step, status, reason)
    return SessionResult(status=status, stop_reason=reason, final_text=final_text,
                         steps=tracker.snapshot()["steps"])


def _finish(trace: TraceWriter, ledger: Ledger, tracker: BudgetTracker, run_id: str,
            step: int, status: str, reason: str) -> None:
    snap = tracker.snapshot()
    try:
        trace.write(run_id, step, "session.end", {"status": status, "stop_reason": reason,
                                                  "budget": snap})
    finally:
        ledger.finish_run(run_id, status=status, stop_reason=reason, steps=snap["steps"],
                          input_tokens=snap["input_tokens"],
                          output_tokens=snap["output_tokens"], cost_usd=snap["cost_usd"])
