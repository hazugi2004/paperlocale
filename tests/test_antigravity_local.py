"""用合成 CLI 验证请求隔离、结构化终态和断点模型身份。"""

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from paperlocale.cli import _apply_run_provider_defaults, _provider_from_args, build_parser
from paperlocale.domains import load_domain_pack
from paperlocale.providers import AntigravityLocalProvider, Segment, Translation, TranslationContext
from paperlocale.providers.antigravity_local import _terminal_output
from paperlocale.providers.base import _parse_keyed_payload
from paperlocale.workflow import _provider_resume_identity

_MODEL = "gemini-4-hydrogen-medium"
_INIT = {"event": "init", "init": {"model": _MODEL}}
_RESULT = {
    "event": "result",
    "result": {"status": "SUCCESS", "structured_output": {"translations": {"s1": "合成译文"}}},
}
_FAKE_SCRIPT = r"""
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    assert not list(Path.cwd().iterdir())
    print("agy fake-1.0")
    sys.exit(0)
assert "--mode" in args and args[args.index("--mode") + 1] == "plan"
assert "--sandbox" in args and "--no-server" in args and "--disable-slash-commands" in args
assert args[args.index("--model") + 1] == "gemini-4-hydrogen-medium"
for flag in ("--input-format", "--output-format"):
    assert args[args.index(flag) + 1] == "stream-json"
settings = json.loads(args[args.index("--settings") + 1])
assert set(settings["permissions"]["deny"]) == {
    "command(*)", "mcp(*)", "read_file(*)", "write_file(*)",
    "read_url(*)", "execute_url(*)", "search_web(*)",
}
assert "OPENAI_API_KEY" not in os.environ and "PAPERLOCALE_API_KEY" not in os.environ
assert "GEMINI_API_KEY" not in os.environ and "PAPERLOCALE_TEST_PRIVATE" not in os.environ
schema_path = Path(args[args.index("--json-schema") + 1])
assert schema_path.parent.resolve() == Path.cwd().resolve()
assert list(Path.cwd().iterdir()) == [Path("translation-schema.json").resolve()]
schema = json.loads(schema_path.read_text())
assert schema["properties"]["translations"]["required"] == ["s1", "s2"]
lines = sys.stdin.read().splitlines()
assert len(lines) == 1
request = json.loads(lines[0])
assert request["event"] == "user"
message = request["message"]["content"]
assert "Test leaf text." in message and "Test root text." in message
assert "previous_draft_1" in message and "previous_draft_not_selected" not in message
assert "dataset-private-id" not in message
print(json.dumps({"event": "init", "init": {"model": args[args.index("--model") + 1]}}))
print(json.dumps({"event": "progress", "progress": {"message": "Working"}}))
print(json.dumps({"event": "result", "result": {
    "status": "SUCCESS",
    "structured_output": {"translations": {"s2": "根", "s1": "叶"}},
}}, ensure_ascii=False))
"""


def _stream(*events):
    return "\n".join(json.dumps(event) for event in events)


@unittest.skipUnless(os.name == "posix", "local CLI process-group lifecycle")
class AntigravityLocalTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.executable = self.root / "test agy"
        self.context = TranslationContext("en", "zh-CN", load_domain_pack("atmospheric-science"))

    def make_cli(self, code):
        script = self.root / "fake_implementation.py"
        script.write_text(code, encoding="utf-8")
        launch = f'exec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"'
        self.executable.write_text(f"#!/bin/sh\n{launch}\n", encoding="utf-8")
        self.executable.chmod(0o700)

    def test_translation_uses_selected_content_and_structured_terminal_result(self):
        self.make_cli(_FAKE_SCRIPT)
        provider = AntigravityLocalProvider("gemini-4-hydrogen", "medium", self.executable)
        repair_context = TranslationContext(
            "en", "zh-CN", self.context.domain,
            repair_feedback={
                "dataset-private-id-leaf": ("previous_draft_1", ("test mismatch",)),
                "dataset-private-id-other": ("previous_draft_not_selected", ("unselected",)),
            },
        )
        with patch.dict(os.environ, {
            "OPENAI_API_KEY": "test-oai-key", "PAPERLOCALE_API_KEY": "test-other-key",
            "GEMINI_API_KEY": "test-google-key", "PAPERLOCALE_TEST_PRIVATE": "test-private-value",
        }):
            result = provider.translate(
                [Segment("dataset-private-id-leaf", "Test leaf text."),
                 Segment("dataset-private-id-root", "Test root text.")],
                repair_context,
            )
        self.assertEqual(result, [
            Translation("dataset-private-id-leaf", "叶"),
            Translation("dataset-private-id-root", "根"),
        ])
        self.assertEqual(provider.provenance(), {
            "provider": "antigravity-local", "model": _MODEL,
            "reasoning_effort": "medium", "agy_cli_version": "agy fake-1.0",
        })

    def test_does_not_accept_nonzero_exit_or_expose_cli_output(self):
        self.make_cli('import sys; print("private fixture stdout"); print("fake credential", file=sys.stderr); sys.exit(7)')
        provider = AntigravityLocalProvider(_MODEL, agy_bin=self.executable)
        with self.assertRaisesRegex(RuntimeError, "exit=7") as returned:
            provider.translate([Segment("one", "Synthetic source.")], self.context)
        self.assertNotIn("private fixture", str(returned.exception))
        self.assertNotIn("fake credential", str(returned.exception))

    def test_timeout_exits_without_returning_a_partial_stream(self):
        self.make_cli("import time; time.sleep(30)")
        provider = AntigravityLocalProvider(_MODEL, agy_bin=self.executable, timeout_seconds=0.2)
        with self.assertRaises(subprocess.TimeoutExpired):
            provider.translate([Segment("one", "Synthetic source.")], self.context)

    def test_cli_resume_restores_canonical_identity_and_keeps_other_models_separate(self):
        self.make_cli(_FAKE_SCRIPT)
        parser = build_parser()
        base_args = ["run", "test.pdf", "--run-dir", str(self.root)]
        explicit = parser.parse_args(base_args + [
            "--provider", "antigravity-local", "--model", _MODEL, "--agy-bin", str(self.executable),
        ])
        recorded = _provider_from_args(explicit).provenance()
        recovered = parser.parse_args(base_args + ["--agy-bin", str(self.executable)])
        _apply_run_provider_defaults(
            recovered, {"status": "collected", "translation_provider": recorded}, False,
        )
        self.assertEqual(_provider_from_args(recovered).provenance(), recorded)
        identity = _provider_resume_identity(recorded)
        self.assertEqual(identity, _provider_resume_identity({**recorded, "agy_cli_version": "updated"}))
        self.assertNotEqual(identity, _provider_resume_identity({**recorded, "model": "different"}))
        self.assertNotEqual(identity, _provider_resume_identity({**recorded, "provider": "codex-local"}))
        self.assertNotEqual(identity, _provider_resume_identity({**recorded, "reasoning_effort": "high"}))

        for command, extra in (
            ("translate", ["--run-dir", str(self.root)]),
            ("translate-segments", ["--segments", "segments.jsonl", "--translations", "targets.jsonl"]),
            ("provider-eval", ["--output", "eval.json"]),
        ):
            with self.subTest(command=command):
                args = parser.parse_args([command, "--provider", "antigravity-local", "--model", _MODEL,
                                          "--agy-bin", str(self.executable)] + extra)
                self.assertEqual(_provider_from_args(args).provenance(), recorded)

    def test_rejects_explicit_effort_conflicting_with_slug(self):
        with self.assertRaisesRegex(ValueError, "不一致"):
            AntigravityLocalProvider(_MODEL, "high", self.executable)


class AntigravityStreamTests(unittest.TestCase):
    def test_rejects_invalid_or_incomplete_streams(self):
        bad_model = {"event": "init", "init": {"model": "other"}}
        failed = {"event": "result", "result": {"status": "ERROR", "error": "fixture diagnostic"}}
        free_text = {"event": "result", "result": {"status": "SUCCESS", "response": "fake JSON as prose"}}
        cases = (
            (_stream(_RESULT), ValueError, "初始化"),
            (_stream(bad_model, _RESULT), ValueError, "未确认请求的模型"),
            (_stream(_INIT, _INIT, _RESULT), ValueError, "多个初始化"),
            (_stream(_INIT, _RESULT, _RESULT), ValueError, "结束事件后"),
            (_stream(_INIT), ValueError, "缺少结束事件"),
            (_stream(_INIT, failed), RuntimeError, "未成功"),
            (_stream(_INIT, free_text), ValueError, "缺少结构化译文"),
            (_stream(_INIT) + '\n{"event":"result","result":{"status":"SUCCESS",'
             '"structured_output":{"translations":{"s1":"甲","s1":"乙"}}}}',
             ValueError, "无法解析"),
        )
        for output, error, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(error, message):
                _terminal_output(output, _MODEL)

    def test_applies_exact_key_and_value_contract(self):
        segments = [Segment("one", "Synthetic.")]
        for targets in ({"s2": "额外"}, {"s1": False}, {"s1": "正确", "s2": "额外"}):
            with self.subTest(targets=targets), self.assertRaises(ValueError):
                _parse_keyed_payload({"translations": targets}, segments)
