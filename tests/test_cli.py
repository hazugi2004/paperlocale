"""命令行首用与断点身份测试不调用模型或真实版面引擎。"""

from __future__ import annotations

import tempfile
import unittest
import contextlib
import io
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from paperlocale import __version__, cli
from paperlocale.cli import _apply_run_provider_defaults, _initialize_or_load_run, _provider_from_args, build_parser


class CliTest(unittest.TestCase):
    def test_legacy_checkpoint_dispatches_qa_and_preserves_explicit_engine(self):
        """旧清单的 QA 和显式旧模式均转移到兼容环境，整篇和已隔离进程留在原处。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "run_manifest.json"
            manifest.write_text('{"status":"rendered"}')
            external = root / "external" / "bin" / "pdf2zh_next"
            compatible = subprocess.CompletedProcess([], 0, stdout=f"{__version__} 1.25.2\n")
            args = build_parser().parse_args(["qa", "--run-dir", str(root)])
            argv = ["paperlocale", "run", "a.pdf", "--run-dir", str(root),
                    "--layout-mode", "legacy", "--pdf2zh-bin", str(external)]
            managed = root / "legacy-layout" / "bin" / "python"
            managed.parent.mkdir(parents=True)
            managed.touch()
            with (patch.object(sys, "prefix", str(root)),
                  patch("importlib.metadata.version", return_value="1.28.2"),
                  patch("subprocess.run", return_value=compatible),
                  patch("os.execv") as dispatch):
                cli._enter_legacy_environment(args)
                self.assertEqual(dispatch.call_args.args[0], str(managed))
                managed.unlink()
                with patch.object(sys, "argv", argv):
                    cli._enter_legacy_environment(build_parser().parse_args(argv[1:]))
                self.assertEqual(Path(dispatch.call_args.args[0]), external.with_name("python").resolve())
                self.assertEqual(dispatch.call_args.args[1][4:], argv[1:])
                manifest.write_text('{"status":"rendered","layout_mode":"paragraph"}')
                cli._enter_legacy_environment(args)
                with patch("importlib.metadata.version", return_value="1.25.2"):
                    cli._enter_legacy_environment(build_parser().parse_args(argv[1:]))
                self.assertEqual(dispatch.call_count, 2)

    def test_no_qa_preserves_rendered_status_and_does_not_export_as_passed(self):
        args = build_parser().parse_args(["run", "source.pdf", "--run-dir", "run", "--no-qa"])
        manifest = {"status": "rendered", "layout_mode": "paragraph"}
        with patch("paperlocale.cli._initialize_or_load_run", return_value=manifest), \
             patch("paperlocale.workflow.save_manifest"), \
             patch("paperlocale.preserved_workflow.run_preserved", return_value=manifest) as render, \
             patch("paperlocale.workflow._verify_rendered_pdf", return_value=Path("candidate.pdf")), \
             patch("paperlocale.cli.export_run_pdf") as export, patch("builtins.print"):
            self.assertEqual(cli._execute(args), 0)
        self.assertFalse(render.call_args.kwargs["generate_qa"])
        export.assert_not_called()
        self.assertEqual(manifest["status"], "rendered")

    def test_no_qa_can_save_explicit_candidate_path(self):
        args = build_parser().parse_args(["run", "source.pdf", "--run-dir", "run",
                                         "--no-qa", "--output-pdf", "中文 结果/译文.pdf"])
        manifest = {"status": "rendered", "layout_mode": "paragraph"}
        with patch("paperlocale.cli._initialize_or_load_run", return_value=manifest), \
             patch("paperlocale.workflow.save_manifest"), \
             patch("paperlocale.preserved_workflow.run_preserved", return_value=manifest), \
             patch("paperlocale.cli.export_run_pdf", return_value=Path("译文.pdf")) as export, \
             patch("builtins.print"):
            self.assertEqual(cli._execute(args), 0)
        export.assert_called_once_with(args.run_dir.resolve(), require_qa=False)
        self.assertEqual(manifest["output_pdf"], str(args.output_pdf.absolute()))
        self.assertEqual(manifest["status"], "rendered")

    def test_run_completes_and_exports_after_machine_checks(self) -> None:
        args = build_parser().parse_args(["run", "source.pdf", "--run-dir", "run"])
        result = {"status": "qa_generated", "layout_mode": "paragraph"}
        output = Path("paper_translated_by_paperlocale.pdf")
        with (
            patch("paperlocale.cli._initialize_or_load_run", return_value=result),
            patch("paperlocale.workflow.save_manifest"),
            patch("paperlocale.preserved_workflow.run_preserved", return_value=result),
            patch("paperlocale.cli.export_run_pdf", return_value=output) as export,
            patch("paperlocale.progress.emit_progress") as progress,
            patch("builtins.print") as printed,
        ):
            self.assertEqual(cli._execute(args), 0)
        export.assert_called_once_with(args.run_dir.resolve())
        progress.assert_called_once_with("完成", 1)
        printed.assert_called_once_with(f"翻译完成，机器检查通过。译文 PDF：{output}")

    def test_package_version_matches_current_release(self) -> None:
        self.assertEqual(__version__, "0.8.17")

    def test_inspect_old_cache_diagnostic_without_rewriting_checkpoint(self) -> None:
        """旧报告无需重新调用模型即可获得当前处置方法。查看不会改变诊断身份。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "error_report.json"
            old = {"error_id": "current", "category": "operation", "message": "缓存领域包不一致",
                   "classification": {"code": "operation.other"}, "actions": [], "items": []}
            path.write_text(json.dumps(old), encoding="utf-8")
            args = build_parser().parse_args(["repair-inspect", "--run-dir", directory, "--error-id", "current"])
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(cli._execute(args), 0)
            self.assertEqual(json.loads(output.getvalue())["classification"]["code"], "cache.incompatible")
            self.assertEqual(json.loads(path.read_text()), old)
            args.error_id = "previous"
            with self.assertRaisesRegex(ValueError, "当前错误已更新"):
                cli._execute(args)

    def test_qwen_csv_key_is_opaque_and_takes_explicit_precedence(self) -> None:
        """有标点的完整CSV字段传入Provider；环境变量不得替换显式选定的密钥。"""
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "key.csv"
            key = "sk-ab12.payload/with+punctuation="
            file.write_text('name,value\nkey,"' + key + '"\n')
            args = build_parser().parse_args(["run", "paper.pdf", "--run-dir", "run", "--provider", "qwen-mt",
                "--model", "qwen-mt-plus", "--base-url", "https://example.test/v1", "--api-key-csv", str(file)])
            with patch.dict("os.environ", {"PAPERLOCALE_API_KEY": "wrong-key"}):
                provider = _provider_from_args(args)
            self.assertEqual(provider.api_key, key)
            self.assertNotIn(key, str(provider.provenance()))
            for content in ['name,value\nkey,none\n', 'key,sk-first\nkey,sk-second\n']:
                file.write_text(content)
                with self.assertRaisesRegex(ValueError, "唯一"):
                    _provider_from_args(args)

    def test_csv_credentials_cannot_be_silently_ignored_by_codex(self) -> None:
        args = build_parser().parse_args(["run", "paper.pdf", "--run-dir", "run", "--provider", "codex-local",
            "--model", "example", "--api-key-csv", "key.csv"])
        with self.assertRaisesRegex(ValueError, "只适用于 qwen-mt"):
            _provider_from_args(args)

    def test_default_recovery_has_explicit_opt_out(self) -> None:
        """普通首跑不能依赖用户知道隐藏的修复开关；排障仍可显式禁用。"""
        base = ["run", "paper.pdf", "--run-dir", "run"]
        self.assertTrue(build_parser().parse_args(base).restore_source_vectors)
        self.assertFalse(build_parser().parse_args(base + ["--no-restore-source-vectors"]).restore_source_vectors)

    def test_contract_repair_switch_on_all_translation_commands(self) -> None:
        commands = [["run", "source.pdf", "--run-dir", "run"],
                    ["translate", "--run-dir", "run", "--provider", "codex-local"],
                    ["translate-segments", "--segments", "s.jsonl", "--translations", "t.jsonl", "--provider", "codex-local"]]
        for command in commands:
            self.assertTrue(build_parser().parse_args(command).contract_repair)
            self.assertFalse(build_parser().parse_args(command + ["--no-contract-repair"]).contract_repair)

    def test_cli_reports_package_version(self) -> None:
        """发布包必须能直接报告可核对的版本。"""

        with self.assertRaises(SystemExit) as raised:
            build_parser().parse_args(["--version"])
        self.assertEqual(raised.exception.code, 0)

    def test_argument_errors_explain_location_and_help_command(self) -> None:
        """缺少必填参数时，终端无需用户翻查运行日志。"""

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            build_parser().parse_args(["run"])
        self.assertEqual(raised.exception.code, 2)
        output = stderr.getvalue()
        self.assertIn("原因：", output)
        self.assertIn("位置：命令行参数", output)
        self.assertIn("解决办法：执行 paperlocale run --help", output)

    def test_run_parser_accepts_single_command_workflow_options(self) -> None:
        """一键命令必须同时接收源 PDF、运行目录和明确 Provider。"""

        args = build_parser().parse_args(
            [
                "run",
                "paper.pdf",
                "--run-dir",
                "runs/paper",
                "--provider",
                "codex-local",
                "--model",
                "gpt-5.6-sol",
                "--reasoning-effort",
                "high",
                "--domain",
                "atmospheric-science",
                "--unattended",
                "--restore-source-vectors",
            ]
        )
        self.assertEqual(args.command, "run")
        self.assertEqual(args.provider, "codex-local")
        self.assertEqual(args.domain, "atmospheric-science")
        self.assertEqual(args.reasoning_effort, "high")
        self.assertEqual(args.reference_policy, "preserve")
        self.assertTrue(args.unattended)
        self.assertTrue(args.restore_source_vectors)

    def test_confirm_references_accepts_repeated_manual_ids(self) -> None:
        """人工复核命令应把多个乱序参考文献片段明确传给工作流。"""

        args = build_parser().parse_args(
            [
                "confirm-references",
                "--run-dir",
                "run",
                "--segment-id",
                "first",
                "--segment-id",
                "second",
                "--exclude-segment-id",
                "false-positive",
                "--confirmed-by",
                "reviewer",
            ]
        )
        self.assertEqual(args.segment_id, ["first", "second"])
        self.assertEqual(args.exclude_segment_id, ["false-positive"])
        self.assertEqual(args.confirmed_by, "reviewer")

    def test_confirm_passthrough_requires_reason_and_reviewer(self) -> None:
        """透传命令必须留下片段、原因和确认人三类审计信息。"""

        args = build_parser().parse_args(
            [
                "confirm-passthrough",
                "--run-dir",
                "run",
                "--segment-id",
                "formula-id",
                "--reason",
                "pure formula",
                "--confirmed-by",
                "reviewer",
            ]
        )
        self.assertEqual(args.segment_id, ["formula-id"])
        self.assertEqual(args.reason, "pure formula")
        self.assertEqual(args.confirmed_by, "reviewer")

    def test_chatgpt_web_commands_require_explicit_model_label_on_import(self) -> None:
        """网页桥接使用独立导出/导入命令，不能冒充自动 API Provider。"""

        exported = build_parser().parse_args(
            ["chatgpt-web-export", "--run-dir", "run"]
        )
        self.assertEqual(exported.command, "chatgpt-web-export")
        self.assertEqual(exported.max_segments, 20)
        with self.assertRaises(SystemExit):
            build_parser().parse_args(
                ["chatgpt-web-import", "--run-dir", "run"]
            )

    def test_apply_text_repair_requires_explicit_geometry_and_font(self) -> None:
        """文字覆盖不得猜测页码、矩形、字体或字号。"""

        args = build_parser().parse_args(
            [
                "apply-text-repair",
                "--run-dir",
                "run",
                "--page",
                "27",
                "--rect",
                "40",
                "120",
                "500",
                "160",
                "--replacement",
                "图5 农业干旱评估",
                "--font-file",
                "NotoSansCJKsc-Regular.otf",
                "--font-size",
                "9.5",
                "--single-line",
                "--description",
                "修复跨对象碎裂图注",
            ]
        )
        self.assertEqual(args.command, "apply-text-repair")
        self.assertEqual(args.page, 27)
        self.assertEqual(args.rect, [40.0, 120.0, 500.0, 160.0])
        self.assertEqual(args.font_size, 9.5)
        self.assertTrue(args.single_line)
        # 经过实际命令分发，防止误传仅属于 run 的版面和缓存参数。
        with patch("paperlocale.cli.apply_text_repair", autospec=True) as apply, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli._execute(args), 0)
        apply.assert_called_once_with(
            Path("run"), page_number=27, rectangle=(40, 120, 500, 160),
            replacement="图5 农业干旱评估", font_file=Path("NotoSansCJKsc-Regular.otf"),
            font_size=9.5, description="修复跨对象碎裂图注", single_line=True,
            min_font_size=None,
        )

    def test_restore_source_vectors_requires_run_and_description(self) -> None:
        """源矢量重放必须通过显式、可审计的 PaperLocale 命令执行。"""

        args = build_parser().parse_args(
            [
                "restore-source-vectors",
                "--run-dir",
                "run",
                "--description",
                "restore machine-QA missing source vectors",
            ]
        )
        self.assertEqual(args.command, "restore-source-vectors")
        self.assertEqual(args.run_dir, Path("run"))

    def test_rollback_last_repair_passes_reason_and_reports_result(self) -> None:
        """CLI 必须把显式回滚原因传给工作流，并打印恢复后的 PDF 路径。"""

        restored = Path("/tmp/restored.pdf")
        with (
            patch(
                "sys.argv",
                [
                    "paperlocale",
                    "rollback-last-repair",
                    "--run-dir",
                    "run",
                    "--reason",
                    "remove audited repair",
                ],
            ),
            patch(
                "paperlocale.cli.rollback_last_repair",
                return_value=restored,
            ) as rollback,
            patch("builtins.print") as output,
        ):
            self.assertEqual(cli.main(), 0)

        rollback.assert_called_once_with(
            Path("run"),
            reason="remove audited repair",
        )
        output.assert_called_once_with(
            f"最后一次修复已回滚并记录：{restored}；请重新执行 qa"
        )

    def test_codex_provider_uses_auditable_default_and_keeps_resume_identity(self) -> None:
        """新运行默认 sol/medium；旧断点沿用当时记录的模型与档位。"""

        args = build_parser().parse_args(
            ["run", "paper.pdf", "--run-dir", "run", "--codex-bin", "/fake/codex"]
        )
        _apply_run_provider_defaults(args, {"status": "initialized"}, True)
        self.assertEqual(_provider_from_args(args).model, "gpt-6-sol")
        self.assertEqual(_provider_from_args(args).reasoning_effort, "medium")
        resumed = build_parser().parse_args(
            ["run", "paper.pdf", "--run-dir", "run", "--codex-bin", "/fake/codex"]
        )
        _apply_run_provider_defaults(resumed, {"status": "collected", "translation_provider": {
            "provider": "codex-local", "model": "gpt-5.6-sol", "reasoning_effort": "high"}}, False)
        self.assertEqual(_provider_from_args(resumed).model, "gpt-5.6-sol")
        self.assertEqual(_provider_from_args(resumed).reasoning_effort, "high")

    def test_run_parser_accepts_qwen_mt_provider(self) -> None:
        """Qwen-MT 使用独立 Provider，不能冒充通用聊天模型接口。"""

        args = build_parser().parse_args(
            [
                "run",
                "paper.pdf",
                "--run-dir",
                "runs/paper",
                "--provider",
                "qwen-mt",
                "--base-url",
                "https://example.test/compatible-mode/v1",
                "--model",
                "qwen-mt-plus",
            ]
        )
        self.assertEqual(args.provider, "qwen-mt")

    def test_existing_run_rejects_a_different_source_pdf(self) -> None:
        """复用运行目录时不能把新论文误接到旧片段、译文和 QA 证据上。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.pdf"
            second = root / "second.pdf"
            first.write_bytes(b"first")
            second.write_bytes(b"second")
            run_dir = root / "run"
            _initialize_or_load_run(
                source_pdf=first,
                run_dir=run_dir,
                source_language="en",
                target_language="zh-CN",
                pages=None,
            )
            with self.assertRaisesRegex(ValueError, "另一份源 PDF"):
                _initialize_or_load_run(
                    source_pdf=second,
                    run_dir=run_dir,
                    source_language="en",
                    target_language="zh-CN",
                    pages=None,
                )

    def test_run_resumes_after_translation_without_provider(self) -> None:
        """译文已写入清单后，续跑不应再次要求模型登录态或 API Key。"""

        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory) / "run"
            run_dir.mkdir()
            # ``main`` 先用清单是否存在区分新运行；内容由下方补丁提供。
            (run_dir / "run_manifest.json").write_text("{}", encoding="utf-8")
            translated = {
                "status": "translated",
                "source_pdf": str(Path(directory) / "paper.pdf"),
            }
            qa_generated = {
                "status": "qa_generated",
                "qa_output_dir": str(run_dir / "qa"),
                "rendered_pdf": str(run_dir / "render_output" / "translated.pdf"),
            }
            with (
                patch("paperlocale.cli._enter_legacy_environment"),
                patch(
                    "sys.argv",
                    [
                        "paperlocale",
                        "run",
                        str(Path(directory) / "paper.pdf"),
                        "--run-dir",
                        str(run_dir),
                    ],
                ),
                patch(
                    "paperlocale.cli._initialize_or_load_run",
                    return_value=translated,
                ),
                patch("paperlocale.cli.load_domain_pack"),
                patch(
                    "paperlocale.cli.run_to_qa",
                    return_value=qa_generated,
                ) as run,
                patch("paperlocale.cli.export_run_pdf", return_value=Path(directory) / "paper_translated_by_paperlocale.pdf"),
                patch("paperlocale.cli._provider_from_args") as build_provider,
                patch("builtins.print"),
            ):
                self.assertEqual(cli.main(), 0)
            build_provider.assert_not_called()
            self.assertIsNone(run.call_args.kwargs["provider"])
            self.assertFalse(run.call_args.kwargs["unattended"])


if __name__ == "__main__":
    unittest.main()
