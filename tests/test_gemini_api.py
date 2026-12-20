"""Gemini translation cases use invented text, fake keys and mocked HTTPS."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error

from paperlocale import cli
from paperlocale.cli import _apply_run_provider_defaults, _execute, _provider_from_args, build_parser
from paperlocale.contracts import segment_id
from paperlocale.domains import load_domain_pack
from paperlocale.local_ocr import recognize_crop
from paperlocale.providers import GeminiAPIProvider, Segment, TranslationContext
from paperlocale.qa import _render
from paperlocale.recovery import _transient
from paperlocale.workflow import _provider_resume_identity

_FAKE_KEY = "fake-gemini-key-for-mocked-tests"
_MODEL = "gemini-4-hydrogen"
_ENDPOINT = f"https://generativelanguage.googleapis.com/v1beta/models/{_MODEL}:generateContent"


def _response(text='{"translations":{"s1":"土壤湿度为5 mm。"}}', *, reason="STOP"):
    return {"candidates": [{"finishReason": reason, "content": {
        "role": "model", "parts": [{"text": text}],
    }}]}


class GeminiAPITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.context = TranslationContext("en", "zh-CN", load_domain_pack("atmospheric-science"))
        cls.segments = [Segment("local-segment-id", "Soil moisture was 5 mm.")]

    def translate(self, *, payload=None, failure=None, effort="xhigh"):
        provider = GeminiAPIProvider(api_key=_FAKE_KEY, model=_MODEL, reasoning_effort=effort,
                                     timeout_seconds=7)
        opener = Mock()
        opener.open.side_effect = failure
        response_bytes = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        opener.open.return_value = io.BytesIO(response_bytes)
        with patch("paperlocale.providers.gemini_api._official_api_opener", return_value=opener) as transport:
            try:
                return provider.translate(self.segments, self.context), provider.provenance(), opener.open.call_args
            finally:
                transport.assert_called_once_with("generativelanguage.googleapis.com")
                opener.open.assert_called_once()

    def test_generates_one_keyed_translation_with_official_rest_contract(self):
        payload = _response()
        payload["modelVersion"] = "a-resolved-model-version"
        payload["candidates"][0]["content"]["parts"] = [
            {"thought": True, "text": "not part of the translation"},
            {"text": '{"translations":', "thoughtSignature": "opaque"},
            {"text": '{"s1":"土壤湿度为5 mm。"}}'},
        ]
        result, provenance, call = self.translate(payload=payload)
        self.assertEqual([(item.id, item.target) for item in result],
                         [("local-segment-id", "土壤湿度为5 mm。")])
        self.assertEqual(provenance, {
            "provider": "gemini-api", "model": _MODEL, "endpoint": _ENDPOINT, "reasoning_effort": "xhigh",
        })
        request = call.args[0]
        self.assertEqual(request.full_url, _ENDPOINT)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(call.kwargs, {"timeout": 7})
        self.assertEqual(request.get_header("X-goog-api-key"), _FAKE_KEY)
        self.assertIsNone(request.get_header("Authorization"))
        self.assertNotIn(_FAKE_KEY, request.data.decode())
        body = json.loads(request.data)
        self.assertFalse(body["store"])
        self.assertNotIn("tools", body)
        config = body["generationConfig"]
        self.assertEqual(config["thinkingConfig"], {"thinkingLevel": "XHIGH"})
        self.assertEqual(config["maxOutputTokens"], 32768)
        self.assertEqual(config["responseFormat"]["text"], {
            "mimeType": "APPLICATION_JSON",
            "schema": {
                "type": "object",
                "properties": {"translations": {
                    "type": "object", "properties": {"s1": {"type": "string"}},
                    "required": ["s1"], "additionalProperties": False,
                }},
                "required": ["translations"], "additionalProperties": False,
            },
        })
        prompt = body["contents"][0]["parts"][0]["text"]
        self.assertIn("Soil moisture was 5 mm.", prompt)
        self.assertNotIn("local-segment-id", prompt)

    def test_omitting_reasoning_effort_uses_the_models_default(self):
        _, provenance, call = self.translate(payload=_response(), effort=None)
        body = json.loads(call.args[0].data)
        self.assertNotIn("thinkingConfig", body["generationConfig"])
        self.assertIsNone(provenance["reasoning_effort"])

    def test_rejects_nonterminal_blocked_ambiguous_or_malformed_candidates(self):
        non_text = _response()
        non_text["candidates"][0]["content"]["parts"].append({"functionCall": {"name": _FAKE_KEY}})
        mixed_part = _response()
        mixed_part["candidates"][0]["content"]["parts"][0]["toolCall"] = {"name": _FAKE_KEY}
        wrong_role = _response()
        wrong_role["candidates"][0]["content"]["role"] = "user"
        duplicate_candidate = _response()
        duplicate_candidate["candidates"] *= 2
        test_cases = [
            (_response(reason="MAX_TOKENS"), "output limit"),
            (_response(reason=_FAKE_KEY), "did not finish"),
            ({"promptFeedback": {"blockReason": _FAKE_KEY}}, "blocked the request"),
            (duplicate_candidate, "exactly one"),
            (non_text, "non-text content"),
            (mixed_part, "non-text content"),
            (wrong_role, "missing model content"),
            (_response(" "), "no translation text"),
            (b"\xff", "invalid JSON response"),
            (b'{"candidates":[],"candidates":[]}', "invalid JSON response"),
        ]
        for payload, message in test_cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message) as caught:
                    self.translate(payload=payload)
                self.assertNotIn(_FAKE_KEY, str(caught.exception))

    def test_rejects_missing_extra_duplicate_ids_and_non_string_translations(self):
        for invalid in (
            '{"translations":{}}',
            '{"translations":{"s1":1}}',
            '{"translations":{"s1":"one","s1":"two"}}',
            f'{{"translations":{{"s1":"one","{_FAKE_KEY}":"two","{_FAKE_KEY}":"two"}}}}',
            '{"translations":{"s1":"one"},"extra":true}',
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, "keyed JSON schema") as caught:
                    self.translate(payload=_response(invalid))
                self.assertNotIn(_FAKE_KEY, str(caught.exception))

    def test_http_and_connection_failures_do_not_echo_or_retry_provider_request(self):
        for status, guidance in ((307, "Redirects"), (400, "model"), (403, "permissions"),
                                 (429, "quota"), (503, "availability")):
            with self.subTest(status=status):
                response = io.BytesIO(_FAKE_KEY.encode())
                error = urllib.error.HTTPError(_ENDPOINT, status, _FAKE_KEY,
                                               {"Location": f"https://elsewhere.invalid/{_FAKE_KEY}"}, response)
                with self.assertRaisesRegex(RuntimeError, fr"HTTP {status}.*{guidance}") as caught:
                    self.translate(failure=error)
                self.assertTrue(response.closed)
                self.assertNotIn(_FAKE_KEY, str(caught.exception))
                self.assertFalse(_transient(caught.exception))
        with self.assertRaisesRegex(RuntimeError, "failed or timed out") as caught:
            self.translate(failure=TimeoutError(_FAKE_KEY))
        self.assertNotIn(_FAKE_KEY, str(caught.exception))
        self.assertFalse(_transient(caught.exception))

    def test_rejects_unknown_models_and_model_specific_invalid_efforts(self):
        with self.assertRaisesRegex(ValueError, "provider-models") as caught:
            GeminiAPIProvider(api_key=_FAKE_KEY, model=f"../../{_FAKE_KEY}")
        self.assertNotIn(_FAKE_KEY, str(caught.exception))
        for model, effort in (("gemini-4-carbon", "xhigh"), (_MODEL, "minimal"),
                              ("gemini-3.1-flash-lite", "none")):
            with self.subTest(model=model, effort=effort), self.assertRaisesRegex(ValueError, "reasoning efforts"):
                GeminiAPIProvider(api_key=_FAKE_KEY, model=model, reasoning_effort=effort)


class GeminiCLITest(unittest.TestCase):
    def args(self, *options, provider="gemini-api", model=_MODEL):
        return build_parser().parse_args([
            "translate-segments", "--segments", "source.jsonl", "--translations", "out.jsonl",
            "--provider", provider, "--model", model, *options,
        ])

    def test_catalog_needs_no_credential_or_network_and_validates_every_pair(self):
        args = build_parser().parse_args(["provider-models", "--provider", "gemini-api", "--json"])
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), patch.dict("os.environ", {}, clear=True), \
             patch("urllib.request.build_opener") as opener:
            self.assertEqual(_execute(args), 0)
        opener.assert_not_called()
        catalog = json.loads(stdout.getvalue())
        self.assertEqual(catalog["provider"], "gemini-api")
        self.assertEqual(catalog["default_model"], _MODEL)
        self.assertIn(_MODEL, {model["id"] for model in catalog["models"]})
        for model in catalog["models"]:
            self.assertIn(model["default_reasoning_effort"], model["reasoning_efforts"])
            for effort in model["reasoning_efforts"]:
                with patch.dict("os.environ", {"GEMINI_API_KEY": _FAKE_KEY}, clear=True):
                    provider = _provider_from_args(self.args("--reasoning-effort", effort, model=model["id"]))
                self.assertEqual(provider.provenance()["reasoning_effort"], effort)

    def test_file_is_explicit_and_precedes_environment_without_leaking_its_contents_or_path(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"GEMINI_API_KEY": _FAKE_KEY}, clear=True):
            path = Path(directory) / "test-only-key"
            path.write_bytes(b"other-fake-key\r\n")
            args = self.args("--api-key-file", str(path))
            self.assertEqual(_provider_from_args(args)._api_key, "other-fake-key")
            path.write_bytes(b"fake-key\nsecond-key\n")
            with self.assertRaisesRegex(ValueError, "without whitespace"):
                _provider_from_args(args)
            path.write_bytes(b"x" * 4097)
            with self.assertRaisesRegex(ValueError, "read a single"):
                _provider_from_args(args)
            path.unlink()
            with self.assertRaisesRegex(ValueError, "read a single") as caught:
                _provider_from_args(args)
            self.assertNotIn(str(path), str(caught.exception))

    def test_only_gemini_environment_can_supply_gemini_credentials(self):
        with patch.dict("os.environ", {"GOOGLE_API_KEY": _FAKE_KEY, "OPENAI_API_KEY": _FAKE_KEY}, clear=True):
            with self.assertRaisesRegex(ValueError, "Set GEMINI_API_KEY"):
                _provider_from_args(self.args())
        for flag in ("--base-url", "--api-key-env"):
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, "fixed Google endpoint"):
                _provider_from_args(self.args(flag, _FAKE_KEY))
        with self.assertRaisesRegex(ValueError, "--api-key-file"):
            _provider_from_args(self.args("--api-key-file", "test-only-key", provider="openai-api"))

    def test_gemini_environment_key_cannot_be_used_by_other_providers(self):
        for service in ("openai-api", "openai-compatible", "qwen-mt"):
            options = () if service == "openai-api" else ("--base-url", "https://example.invalid/v1")
            blocked = self.args(*options, "--api-key-env", "GEMINI_API_KEY", provider=service)
            allowed = self.args(*options, "--api-key-env", "CUSTOM_API_KEY", provider=service)
            env = {"GEMINI_API_KEY": _FAKE_KEY, "CUSTOM_API_KEY": "synthetic-other-service-key"}
            with self.subTest(provider=service), patch.dict(os.environ, env, clear=True):
                with patch.object(os.environ, "get", wraps=os.environ.get) as get_env:
                    with self.assertRaisesRegex(ValueError, "GEMINI_API_KEY is reserved for gemini-api"):
                        _provider_from_args(blocked)
                    get_env.assert_not_called()
                provider = _provider_from_args(allowed)
                key = provider._api_key if service == "openai-api" else provider.api_key
                self.assertEqual(key, env["CUSTOM_API_KEY"])

    def test_qa_and_local_ocr_do_not_inherit_gemini_key(self):
        inherited = {
            "GEMINI_API_KEY": _FAKE_KEY,
            "OPENAI_API_KEY": "synthetic-openai-key",
            "PAPERLOCALE_API_KEY": "synthetic-existing-key",
            "PATH": "/synthetic/bin",
        }
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, inherited, clear=True):
            root = Path(directory)
            (root / "page-1.png").touch()
            rendered = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            with patch("paperlocale.qa.subprocess.run", return_value=rendered) as poppler:
                self.assertEqual(_render(root / "paper.pdf", root, "page", dpi=144,
                                         pdftoppm_bin="/synthetic/pdftoppm"), [root / "page-1.png"])
            recognized = subprocess.CompletedProcess([], 0, stdout="text\tconf\nfixture\t95\n", stderr="")
            with patch("paperlocale.local_ocr.shutil.which", return_value="/synthetic/tesseract"), \
                 patch("paperlocale.local_ocr.subprocess.run", return_value=recognized) as tesseract:
                self.assertEqual(recognize_crop(root / "crop.png")["text"], "fixture")
            expected = {name: value for name, value in inherited.items() if name != "GEMINI_API_KEY"}
            self.assertEqual(poppler.call_args.kwargs["env"], expected)
            self.assertEqual(tesseract.call_args.kwargs["env"], expected)
            self.assertEqual(_provider_from_args(self.args())._api_key, _FAKE_KEY)

    def test_resume_locks_model_and_effort_but_allows_new_session_credentials(self):
        provider = GeminiAPIProvider(api_key=_FAKE_KEY, model=_MODEL, reasoning_effort="medium")
        manifest = {"status": "collected", "translation_provider": provider.provenance()}
        argv = ["run", "synthetic.pdf", "--run-dir", "unused-run"]
        args = build_parser().parse_args(argv)
        _apply_run_provider_defaults(args, manifest, is_new=False)
        with patch.dict("os.environ", {"GEMINI_API_KEY": "replacement-fake-key"}, clear=True):
            current = _provider_from_args(args).provenance()
            self.assertEqual(_provider_resume_identity(current), _provider_resume_identity(provider.provenance()))
            for override in (("--model", "gemini-helium"), ("--reasoning-effort", "low")):
                args = build_parser().parse_args([*argv, *override])
                _apply_run_provider_defaults(args, manifest, is_new=False)
                self.assertNotEqual(_provider_resume_identity(_provider_from_args(args).provenance()),
                                    _provider_resume_identity(provider.provenance()))

    def test_cli_keeps_validated_batches_when_a_quantity_fails_and_resumes_only_pending(self):
        originals = ("Soil moisture was 5 mm.", "Precipitation was 10 mm.")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segments, target = root / "segments.jsonl", root / "translations.jsonl"
            segments.write_text("".join(json.dumps({"id": segment_id(text), "source": text}) + "\n"
                                        for text in originals), encoding="utf-8")
            argv = ["paperlocale", "translate-segments", "--segments", str(segments),
                    "--translations", str(target), "--max-segments", "1", "--no-contract-repair",
                    "--provider", "gemini-api", "--model", _MODEL, "--reasoning-effort", "low"]
            translations = ("土壤湿度为5 mm。", "降水量为9 mm。", "降水量为10 mm。")
            opener = Mock()
            opener.open.side_effect = [
                io.BytesIO(json.dumps(_response(json.dumps({"translations": {"s1": text}}))).encode())
                for text in translations
            ]
            with patch.object(sys, "argv", argv), patch.dict("os.environ", {"GEMINI_API_KEY": _FAKE_KEY}, clear=True), \
                 patch("paperlocale.providers.gemini_api._official_api_opener", return_value=opener), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(cli.main(), 1)
                self.assertEqual([json.loads(line)["target"] for line in target.read_text().splitlines()],
                                 [translations[0]])
                self.assertEqual(cli.main(), 0)
            self.assertEqual([json.loads(line)["target"] for line in target.read_text().splitlines()],
                             [translations[0], translations[2]])
            self.assertEqual(opener.open.call_count, 3)
            resumed = opener.open.call_args.args[0].data.decode()
            self.assertIn(originals[1], resumed)
            self.assertNotIn(originals[0], resumed)
            self.assertNotIn(_FAKE_KEY, stderr.getvalue())
            for artifact in root.iterdir():
                self.assertNotIn(_FAKE_KEY, artifact.read_text())
