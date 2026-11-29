"""Tests for harness/llm.py: the model interface and the scripted fake model."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.llm import (  # noqa: E402
    FakeModel,
    Message,
    Model,
    ModelResponse,
    ScriptExhausted,
    ToolCall,
    Usage,
)


def _reply(text: str, tokens: int = 0) -> ModelResponse:
    return ModelResponse(text=text, tool_calls=[], usage=Usage(input_tokens=tokens))


class TestFakeModel(unittest.TestCase):
    def test_fake_model_returns_script_in_order(self):
        model = FakeModel([_reply("one"), _reply("two")])
        msgs = [Message(role="user", content="hi")]
        self.assertEqual(model.complete(msgs, []).text, "one")
        self.assertEqual(model.complete(msgs, []).text, "two")

    def test_fake_model_records_requests(self):
        model = FakeModel([_reply("ok")])
        msgs = [Message(role="user", content="hi")]
        specs = [{"name": "read_file"}]
        model.complete(msgs, specs)
        self.assertEqual(len(model.requests), 1)
        recorded_msgs, recorded_specs = model.requests[0]
        self.assertEqual(recorded_msgs, msgs)
        self.assertEqual(recorded_specs, specs)
        # The record is a copy: later changes by the caller do not alter it.
        msgs.append(Message(role="user", content="more"))
        self.assertEqual(len(model.requests[0][0]), 1)

    def test_fake_model_raises_when_exhausted(self):
        model = FakeModel([_reply("only")])
        model.complete([], [])
        with self.assertRaises(ScriptExhausted):
            model.complete([], [])

    def test_fake_model_from_json(self):
        script = [
            {"text": "", "tool_calls": [
                {"id": "c1", "name": "run_command", "arguments": {"argv": ["true"]}}],
             "usage": {"input_tokens": 10, "output_tokens": 2, "cost_usd": 0.5}},
            {"text": "done"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "script.json"
            path.write_text(json.dumps(script), encoding="utf-8")
            model = FakeModel.from_json(path)
        first = model.complete([], [])
        self.assertEqual(first.tool_calls,
                         [ToolCall(id="c1", name="run_command", arguments={"argv": ["true"]})])
        self.assertEqual(first.usage, Usage(input_tokens=10, output_tokens=2, cost_usd=0.5))
        second = model.complete([], [])
        self.assertEqual(second.text, "done")
        self.assertEqual(second.tool_calls, [])
        self.assertEqual(second.usage, Usage())

    def test_from_json_rejects_malformed_script(self):
        call = {"id": "c1", "name": "x", "arguments": {}}
        bad_scripts = [
            {"text": "not a list"},
            [1],
            [{"text": 5}],
            [{"text": "ok", "unexpected": 1}],
            [{"tool_calls": {"id": "c1"}}],
            [{"tool_calls": [{"id": "c1", "name": "x"}]}],
            [{"tool_calls": [dict(call, extra=1)]}],
            [{"tool_calls": [dict(call, id=1)]}],
            [{"tool_calls": [dict(call, name=None)]}],
            [{"tool_calls": [dict(call, arguments=[])]}],
            [{"usage": []}],
            [{"usage": {"tokens": 1}}],
            [{"usage": {"input_tokens": -1}}],
            [{"usage": {"output_tokens": 1.5}}],
            [{"usage": {"input_tokens": True}}],
            [{"usage": {"cost_usd": -0.1}}],
            [{"usage": {"cost_usd": "1"}}],
            [{"usage": {"cost_usd": False}}],
        ]
        raw_texts = [json.dumps(s) for s in bad_scripts] + [
            # Python's json accepts these non-standard literals; costs must be finite.
            '[{"usage": {"cost_usd": NaN}}]',
            '[{"usage": {"cost_usd": Infinity}}]',
        ]
        for raw in raw_texts:
            with self.subTest(script=raw), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "script.json"
                path.write_text(raw, encoding="utf-8")
                with self.assertRaises(ValueError):
                    FakeModel.from_json(path)

    def test_caller_changes_do_not_alter_script(self):
        call = ToolCall(id="c1", name="x", arguments={"a": 1})
        model = FakeModel([ModelResponse(text="", tool_calls=[call]),
                           ModelResponse(text="", tool_calls=[call])])
        first = model.complete([], [])
        first.tool_calls[0].arguments["a"] = 2
        first.tool_calls.append(call)
        second = model.complete([], [])
        self.assertEqual(second.tool_calls, [ToolCall(id="c1", name="x", arguments={"a": 1})])

    def test_usage_defaults_to_zero(self):
        self.assertEqual(Usage(), Usage(input_tokens=0, output_tokens=0, cost_usd=0.0))
        self.assertEqual(Usage().total_tokens, 0)
        self.assertEqual(Usage(input_tokens=3, output_tokens=4).total_tokens, 7)

    def test_fake_model_satisfies_protocol(self):
        self.assertIsInstance(FakeModel([]), Model)


if __name__ == "__main__":
    unittest.main()
