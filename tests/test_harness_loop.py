"""Fake-model acceptance tests for harness/loop.py: the agent session loop.

Each test scripts a FakeModel, runs a session against a real tool registry, policy,
budget, trace writer, and ledger, and checks the result, the messages the model saw,
the trace, and the ledger row. Everything is written to temporary directories.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.budget import Budget  # noqa: E402
from harness.ledger import Ledger  # noqa: E402
from harness.llm import FakeModel, Message, ModelResponse, ToolCall, Usage  # noqa: E402
from harness.loop import SessionResult, run_session  # noqa: E402
from harness.policy import ApprovalMode, Policy  # noqa: E402
from harness.tools import Tool, ToolRegistry, builtin_tools  # noqa: E402
from harness.trace import REDACTED, TraceWriter  # noqa: E402

FAKE_GITHUB = "ghp_" + "Z9y8" * 9  # built at run time, shaped like a guard pattern


class FakeClock:
    def __init__(self, now: float = 0.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def answer(text: str, tokens: int = 0) -> ModelResponse:
    return ModelResponse(text=text, usage=Usage(input_tokens=tokens))


def call(name: str, arguments: dict, call_id: str = "c1", tokens: int = 0) -> ModelResponse:
    return ModelResponse(text=f"calling {name}",
                         tool_calls=[ToolCall(id=call_id, name=name, arguments=arguments)],
                         usage=Usage(input_tokens=tokens))


class RaisingModel:
    def __init__(self, exc: BaseException):
        self.exc = exc

    def complete(self, messages, tool_specs):
        raise self.exc


class _ClosingLedger(Ledger):
    """A real ledger whose finish_run fails, as a locked or broken database would."""

    def __init__(self, private: Path):
        super().__init__(private / "other.db")

    def finish_run(self, *args, **kwargs):
        raise RuntimeError("database is locked")


class LoopCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.ws = root / "ws"
        self.ws.mkdir()
        (self.ws / "notes.txt").write_text("hello from the workspace\n")
        self.private = root / "private"
        self.trace_path = self.private / "traces" / "run1.jsonl"
        self.trace = TraceWriter(self.trace_path)
        self.addCleanup(self.trace.close)
        self.ledger = Ledger(self.private / "ledger.db")
        self.addCleanup(self.ledger.close)
        policy = Policy(self.ws, read_allow=["*"], write_allow=["*"],
                        command_allow=[["python3", "-c"]], mode=ApprovalMode.DENY,
                        private_dir=self.private)
        self.registry = ToolRegistry()
        for tool in builtin_tools(self.ws, policy):
            self.registry.register(tool)

    def closing_ledger(self) -> "_ClosingLedger":
        ledger = _ClosingLedger(self.private)
        self.addCleanup(ledger.close)
        return ledger

    def run_with(self, model, budget=None, **kw) -> SessionResult:
        budget = budget or Budget(max_steps=10, max_tokens=None, max_cost_usd=None,
                                  max_wall_s=None)
        return run_session("summarize notes", model, self.registry, budget, self.trace,
                           self.ledger, "run1", **kw)

    def events(self) -> list[dict]:
        return [json.loads(line) for line in self.trace_path.read_text().splitlines()]

    def kinds(self) -> list[str]:
        return [e["kind"] for e in self.events()]


class TestLoop(LoopCase):
    def test_final_answer_without_tools(self):
        model = FakeModel([answer("all done", tokens=5)])
        result = self.run_with(model)
        self.assertEqual(result, SessionResult(status="done", stop_reason="final_answer",
                                               final_text="all done", steps=1))
        messages, specs = model.requests[0]
        self.assertEqual(messages, [Message("user", "summarize notes")])
        self.assertEqual(specs, self.registry.specs())

    def test_tool_call_then_answer(self):
        model = FakeModel([call("read_file", {"path": "notes.txt"}, call_id="r1"),
                           answer("the notes say hello")])
        result = self.run_with(model)
        self.assertEqual(result.status, "done")
        self.assertEqual(result.final_text, "the notes say hello")
        self.assertEqual(result.steps, 2)
        messages = model.requests[1][0]
        self.assertEqual(messages[1], Message("assistant", "calling read_file"))
        self.assertEqual(messages[2].role, "tool")
        self.assertEqual(messages[2].tool_call_id, "r1")
        self.assertIn("hello from the workspace", messages[2].content)

    def test_denied_tool_call_reported_to_model(self):
        model = FakeModel([call("run_command", {"argv": ["git", "push"]}),
                           answer("could not push")])
        result = self.run_with(model)
        self.assertEqual(result.status, "done")
        tool_msg = model.requests[1][0][-1]
        self.assertEqual(tool_msg.role, "tool")
        self.assertIn("denied by policy", tool_msg.content)
        self.assertTrue(tool_msg.content.startswith("error: "))
        results = [e for e in self.events() if e["kind"] == "tool.result"]
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["data"]["ok"])

    def test_unknown_tool_and_bad_arguments_reported_to_model(self):
        model = FakeModel([
            ModelResponse(text="two calls", tool_calls=[
                ToolCall(id="a", name="no_such_tool", arguments={}),
                ToolCall(id="b", name="read_file", arguments={"path": 3})]),
            answer("ok")])
        result = self.run_with(model)
        self.assertEqual(result.status, "done")
        tool_msgs = [m for m in model.requests[1][0] if m.role == "tool"]
        self.assertEqual([m.tool_call_id for m in tool_msgs], ["a", "b"])
        self.assertIn("unknown tool", tool_msgs[0].content)
        self.assertIn("must be str", tool_msgs[1].content)

    def test_stops_on_step_budget(self):
        model = FakeModel([call("list_dir", {"path": "."}, call_id=f"c{i}") for i in range(5)])
        budget = Budget(max_steps=3, max_tokens=None, max_cost_usd=None, max_wall_s=None)
        result = self.run_with(model, budget)
        self.assertEqual(result.status, "budget")
        self.assertEqual(result.stop_reason, "steps")
        self.assertEqual(result.steps, 3)
        self.assertEqual(len(model.requests), 3)

    def test_stops_on_token_budget(self):
        model = FakeModel([call("list_dir", {"path": "."}, tokens=40, call_id=f"c{i}")
                           for i in range(5)])
        budget = Budget(max_steps=10, max_tokens=100, max_cost_usd=None, max_wall_s=None)
        result = self.run_with(model, budget)
        self.assertEqual(result.status, "budget")
        self.assertEqual(result.stop_reason, "tokens")
        self.assertEqual(result.steps, 3)
        row = self.ledger.get_run("run1")
        self.assertEqual(row["input_tokens"], 120)

    def test_stops_on_wall_time_budget_with_fake_clock(self):
        clock = FakeClock()

        class SlowModel:
            def complete(self, messages, tool_specs):
                clock.now += 4.0
                return call("list_dir", {"path": "."})

        budget = Budget(max_steps=None, max_tokens=None, max_cost_usd=None, max_wall_s=10)
        result = self.run_with(SlowModel(), budget, clock=clock)
        self.assertEqual(result.status, "budget")
        self.assertEqual(result.stop_reason, "wall_time")
        self.assertEqual(result.steps, 3)

    def test_tools_not_run_after_budget_hit(self):
        model = FakeModel([call("write_file", {"path": "out.txt", "content": "x"})])
        budget = Budget(max_steps=1, max_tokens=None, max_cost_usd=None, max_wall_s=None)
        result = self.run_with(model, budget)
        self.assertEqual(result.status, "budget")
        self.assertFalse((self.ws / "out.txt").exists())
        self.assertIn("tool.skipped", self.kinds())
        self.assertNotIn("tool.result", self.kinds())

    def test_final_answer_wins_when_last_step_hits_budget(self):
        model = FakeModel([answer("done at the limit")])
        budget = Budget(max_steps=1, max_tokens=None, max_cost_usd=None, max_wall_s=None)
        result = self.run_with(model, budget)
        self.assertEqual(result.status, "done")
        self.assertEqual(result.final_text, "done at the limit")

    def test_model_error_recorded(self):
        model = FakeModel([call("list_dir", {"path": "."})])  # exhausted on step 2
        result = self.run_with(model)
        self.assertEqual(result.status, "error")
        self.assertTrue(result.stop_reason.startswith("model_error: ScriptExhausted"))
        self.assertEqual(result.steps, 1)
        self.assertEqual(result.final_text, "calling list_dir")
        row = self.ledger.get_run("run1")
        self.assertEqual(row["status"], "error")
        self.assertTrue(row["stop_reason"].startswith("model_error: ScriptExhausted"))

    def test_bad_model_response_is_error(self):
        class BadModel:
            def complete(self, messages, tool_specs):
                return {"text": "not a ModelResponse"}

        result = self.run_with(BadModel())
        self.assertEqual(result.status, "error")
        self.assertIn("model_error", result.stop_reason)
        self.assertEqual(result.steps, 0)

    def test_bad_usage_is_error(self):
        model = FakeModel([ModelResponse(text="x", usage=Usage(input_tokens=-1))])
        result = self.run_with(model)
        self.assertEqual(result.status, "error")
        self.assertEqual(self.ledger.get_run("run1")["status"], "error")

    def test_bad_tool_call_entry_is_error(self):
        model = FakeModel([ModelResponse(text="x", tool_calls=["not a call"])])
        result = self.run_with(model)
        self.assertEqual(result.status, "error")
        self.assertIn("model_error", result.stop_reason)

    def test_secret_in_model_error_redacted(self):
        result = self.run_with(RaisingModel(RuntimeError(f"bad key {FAKE_GITHUB}")))
        self.assertEqual(result.status, "error")
        self.assertNotIn(FAKE_GITHUB, result.stop_reason)
        self.assertNotIn(FAKE_GITHUB, self.trace_path.read_text())
        self.assertNotIn(FAKE_GITHUB, self.ledger.get_run("run1")["stop_reason"])
        self.assertIn(REDACTED, self.ledger.get_run("run1")["stop_reason"])

    def test_interrupt_finishes_ledger_and_reraises(self):
        with self.assertRaises(KeyboardInterrupt):
            self.run_with(RaisingModel(KeyboardInterrupt()))
        row = self.ledger.get_run("run1")
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["stop_reason"], "interrupted: KeyboardInterrupt")
        self.assertEqual(self.kinds()[-1], "session.end")

    def test_interrupt_from_tool_kept_when_finish_fails(self):
        # A tool handler closes the trace and is interrupted; finishing the trace then
        # fails, but the caller still sees the interrupt and the ledger is finished.
        trace = self.trace

        def boom():
            trace.close()
            raise KeyboardInterrupt()

        self.registry.register(Tool("boom", "Interrupt.", {}, boom))
        with self.assertRaises(KeyboardInterrupt):
            self.run_with(FakeModel([call("boom", {})]))
        row = self.ledger.get_run("run1")
        self.assertEqual((row["status"], row["stop_reason"]),
                         ("error", "interrupted: KeyboardInterrupt"))

    def test_original_error_kept_when_ledger_finish_fails(self):
        with self.assertRaises(KeyboardInterrupt):
            run_session("t", RaisingModel(KeyboardInterrupt()), self.registry,
                        Budget(max_steps=2, max_tokens=None, max_cost_usd=None,
                               max_wall_s=None), self.trace, self.closing_ledger(),
                        "run1")
        self.assertEqual(self.kinds()[-1], "session.end")

    def test_trace_error_mid_loop_finishes_ledger_and_reraises(self):
        model = FakeModel([call("list_dir", {"path": "."})])
        original = self.trace.write

        def failing_write(run_id, step, kind, data):
            if kind == "tool.result":
                raise OSError("disk full")
            return original(run_id, step, kind, data)

        self.trace.write = failing_write
        with self.assertRaises(OSError):
            self.run_with(model)
        row = self.ledger.get_run("run1")
        self.assertEqual((row["status"], row["stop_reason"]),
                         ("error", "interrupted: OSError"))
        self.assertEqual(self.kinds()[-1], "session.end")

    def test_finish_errors_raise_when_no_error_in_flight(self):
        ledger = self.closing_ledger()
        with self.assertRaisesRegex(RuntimeError, "database is locked"):
            run_session("t", FakeModel([answer("ok")]), self.registry,
                        Budget(max_steps=2, max_tokens=None, max_cost_usd=None,
                               max_wall_s=None), self.trace, ledger, "run1")
        self.assertEqual(self.kinds()[-1], "session.end")  # both writes were attempted

    def test_secret_in_final_text_redacted_in_result(self):
        model = FakeModel([answer(f"the key is {FAKE_GITHUB}")])
        result = self.run_with(model)
        self.assertNotIn(FAKE_GITHUB, result.final_text)
        self.assertIn(REDACTED, result.final_text)
        self.assertNotIn(FAKE_GITHUB, self.trace_path.read_text())

    def test_registry_error_not_reported_as_model_error(self):
        class BrokenRegistry(ToolRegistry):
            def specs(self):
                raise RuntimeError("registry bug")

        with self.assertRaises(RuntimeError):
            run_session("t", FakeModel([answer("ok")]), BrokenRegistry(),
                        Budget(max_steps=2, max_tokens=None, max_cost_usd=None,
                               max_wall_s=None), self.trace, self.ledger, "run1")
        self.assertEqual(self.ledger.get_run("run1")["stop_reason"],
                         "interrupted: RuntimeError")

    def test_session_end_step_matches_charged_steps(self):
        class BadModel:
            def complete(self, messages, tool_specs):
                return "not a response"

        result = self.run_with(BadModel())
        self.assertEqual(result.steps, 0)
        self.assertEqual(self.events()[-1]["step"], 0)

    def test_trace_and_ledger_written(self):
        model = FakeModel([call("read_file", {"path": "notes.txt"}, tokens=7),
                           ModelResponse(text="summary",
                                         usage=Usage(input_tokens=3, output_tokens=2,
                                                     cost_usd=0.25))])
        result = self.run_with(model, branch="agent/run1")
        self.assertEqual(result.status, "done")
        self.assertEqual(self.kinds(), ["session.start", "model.response", "tool.result",
                                        "model.response", "session.end"])
        events = self.events()
        self.assertTrue(all(e["run_id"] == "run1" for e in events))
        self.assertEqual([e["step"] for e in events], [0, 1, 1, 2, 2])
        self.assertEqual(events[1]["data"]["tool_calls"],
                         [{"id": "c1", "name": "read_file", "arguments": {"path": "notes.txt"}}])
        self.assertEqual(events[-1]["data"]["status"], "done")
        row = self.ledger.get_run("run1")
        self.assertEqual(row["branch"], "agent/run1")
        self.assertEqual(row["task"], "summarize notes")
        self.assertEqual((row["status"], row["stop_reason"], row["steps"]),
                         ("done", "final_answer", 2))
        self.assertEqual((row["input_tokens"], row["output_tokens"], row["cost_usd"]),
                         (10, 2, 0.25))
        self.assertIsNotNone(row["ended_at"])

    def test_system_prompt_sent_first(self):
        model = FakeModel([answer("ok")])
        self.run_with(model, system_prompt="be careful")
        self.assertEqual(model.requests[0][0],
                         [Message("system", "be careful"), Message("user", "summarize notes")])

    def test_tool_output_messages_are_not_shared_with_model_state(self):
        # The loop sends the model a fresh list each step; a model that edits it
        # cannot change what the next step sees.
        class EditingModel:
            def __init__(self):
                self.seen = []
                self.n = 0

            def complete(self, messages, tool_specs):
                self.seen.append(list(messages))
                messages.clear()
                self.n += 1
                return call("list_dir", {"path": "."}) if self.n == 1 else answer("ok")

        model = EditingModel()
        self.run_with(model)
        self.assertEqual(len(model.seen[1]), 3)

    def test_unbounded_budget_refused(self):
        budget = Budget(max_steps=None, max_tokens=1000, max_cost_usd=1.0, max_wall_s=None)
        with self.assertRaises(ValueError):
            self.run_with(FakeModel([answer("x")]), budget)
        self.assertIsNone(self.ledger.get_run("run1"))

    def test_invalid_arguments_refused_before_run_starts(self):
        with self.assertRaises(TypeError):
            run_session("t", FakeModel([]), self.registry, "not a budget", self.trace,
                        self.ledger, "run1")
        with self.assertRaises(TypeError):
            run_session(3, FakeModel([]), self.registry,
                        Budget(max_steps=1, max_tokens=None, max_cost_usd=None,
                               max_wall_s=None), self.trace, self.ledger, "run1")
        self.assertIsNone(self.ledger.get_run("run1"))
        self.assertFalse(self.trace_path.read_text())

    def test_handler_tool_registered_by_caller(self):
        registry = ToolRegistry()
        registry.register(Tool("echo", "Echo text.", {"text": str}, lambda text: text))
        model = FakeModel([call("echo", {"text": "ping"}), answer("pong")])
        result = run_session("t", model, registry,
                             Budget(max_steps=5, max_tokens=None, max_cost_usd=None,
                                    max_wall_s=None), self.trace, self.ledger, "run1")
        self.assertEqual(result.status, "done")
        self.assertEqual(model.requests[1][0][-1].content, "ping")


if __name__ == "__main__":
    unittest.main()
